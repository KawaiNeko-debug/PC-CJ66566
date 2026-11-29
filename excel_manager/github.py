"""Small GitHub CLI adapter; payloads are files, never shell interpolation."""

import io
import json
import re
import subprocess
import tempfile
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path


class GitHub:
    def __init__(self, repository):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
            raise ValueError("仓库格式应为 owner/repository")
        self.repository = repository
        self._archives = {}

    def command(self, arguments, data=None, binary=False):
        try:
            result = subprocess.run(["gh", *arguments], input=data, capture_output=True, timeout=60,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired):
            raise RuntimeError("GitHub CLI 不可用或连接超时，请检查 gh auth status") from None
        if result.returncode:
            # stderr may include HTTP headers or URLs: do not expose it to GUI/logs.
            raise RuntimeError("GitHub 操作失败，请检查网络及 gh 登录权限")
        return result.stdout if binary else result.stdout.decode("utf-8")

    def api(self, path, method="GET", payload=None):
        arguments = ["api", path, "--method", method]
        data = None
        if payload is not None:
            arguments += ["--input", "-"]
            data = json.dumps(payload).encode()
        text = self.command(arguments, data)
        return json.loads(text) if text.strip() else None

    def pages(self, path):
        result = []
        for page in range(1, 101):
            separator = "&" if "?" in path else "?"
            payload = self.api(f"{path}{separator}per_page=100&page={page}")
            rows = payload if isinstance(payload, list) else next(payload[k] for k in ("artifacts", "workflow_runs") if k in payload)
            result.extend(rows)
            if len(rows) < 100:
                return result
        raise RuntimeError("GitHub 返回分页过多，已停止同步")

    def preflight(self):
        repo = self.api(f"repos/{self.repository}")
        if not repo.get("permissions", {}).get("push"):
            raise ValueError("需要仓库写入权限以启动任务和上传密文")
        branch = repo["default_branch"]
        sha = self.api(f"repos/{self.repository}/commits/{branch}")["sha"]
        return branch, sha

    def ensure_release(self, batch, sha):
        tag = "transport-" + batch
        releases = self.pages(f"repos/{self.repository}/releases")
        match = next((r for r in releases if r["tag_name"] == tag), None)
        if match:
            if match["target_commitish"] != sha:
                raise ValueError("传递附件绑定的提交不匹配")
            return match["id"]
        return self.api(f"repos/{self.repository}/releases", "POST", {
            "tag_name": tag, "target_commitish": sha, "name": "Encrypted temporary batch " + batch,
            "body": "Temporary authenticated ciphertext only. No spreadsheet or credentials.",
            "prerelease": True, "make_latest": "false",
        })["id"]

    def dispatch(self, batch, offset, count, branch, public_key, activity, simulation, bulk=False):
        self.api(f"repos/{self.repository}/actions/workflows/excel-lottery.yml/dispatches", "POST", {
            # The temporary tag pins the exact preflight commit even after main advances.
            "ref": "transport-" + batch, "inputs": {"batch_id": batch, "slot_start": str(offset), "account_count": str(count),
                "result_public_key": public_key, "activity_code": activity, "simulation": str(simulation).lower(),
                "bulk_upload": str(bulk).lower()},
        })

    def set_batch_key(self, batch, key):
        from .bulk import secret_name
        self.command(["secret", "set", secret_name(batch), "--repo", self.repository], data=key.encode("ascii"))

    def delete_batch_key(self, batch):
        from .bulk import secret_name
        self.command(["secret", "delete", secret_name(batch), "--repo", self.repository])

    def discover(self, batch, offset, sha):
        runs = self.api(f"repos/{self.repository}/actions/workflows/excel-lottery.yml/runs?per_page=100")["workflow_runs"]
        title = f"Excel batch {batch}-{offset}"
        matches = [r for r in runs if r.get("display_title") == title and r["head_sha"] == sha and r["event"] == "workflow_dispatch"]
        if len(matches) > 1:
            raise ValueError("发现重复批次运行，停止发送账号")
        return matches[0] if matches else None

    def dispatch_notification(self, batch, round_number, branch):
        self.api(f"repos/{self.repository}/actions/workflows/excel-notify.yml/dispatches", "POST", {
            "ref": branch, "inputs": {"batch_id": batch, "delivery_round": str(round_number)},
        })

    def discover_notification(self, batch, round_number, sha):
        runs = self.api(f"repos/{self.repository}/actions/workflows/excel-notify.yml/runs?per_page=100")["workflow_runs"]
        title = f"Excel report {batch}-{round_number}"
        matches = [r for r in runs if r.get("display_title") == title and r["head_sha"] == sha and r["event"] == "workflow_dispatch"]
        if len(matches) > 1:
            raise ValueError("发现重复报告推送任务，请检查运行记录")
        return matches[0] if matches else None

    def run(self, run):
        return self.api(f"repos/{self.repository}/actions/runs/{run}")

    def artifacts(self, run):
        return self.pages(f"repos/{self.repository}/actions/runs/{run}/artifacts")

    def artifact(self, artifact, filename):
        if artifact.get("expired") or artifact.get("size_in_bytes", 0) > 5_000_000:
            raise ValueError("运行附件已过期或超过大小限制")
        data = self._archives.get(artifact["id"])
        if data is None:
            data = self.command(["api", f"repos/{self.repository}/actions/artifacts/{artifact['id']}/zip", "--allow-escape-sequences"], binary=True)
            if len(self._archives) >= 512:
                self._archives.pop(next(iter(self._archives)))
            self._archives[artifact["id"]] = data
        if len(data) > 5_000_000:
            raise ValueError("运行附件过大")
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            info = archive.getinfo(filename)
            if info.file_size > 2_000_000:
                raise ValueError("消息过大")
            return json.loads(archive.read(filename))

    def prefetch_artifacts(self, artifacts, heartbeat=None):
        """Download ciphertext/public tickets in parallel; SQLite stays on its owner thread."""
        pending = {a["id"]: a for a in artifacts if a["id"] not in self._archives}
        def download(artifact):
            if artifact.get("expired") or artifact.get("size_in_bytes", 0) > 5_000_000:
                raise ValueError("运行附件已过期或超过大小限制")
            data = self.command(["api", f"repos/{self.repository}/actions/artifacts/{artifact['id']}/zip", "--allow-escape-sequences"], binary=True)
            if len(data) > 5_000_000:
                raise ValueError("运行附件过大")
            return data
        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = {pool.submit(download, a): key for key, a in pending.items()}
            next_heartbeat = time.monotonic() + 30
            for future in as_completed(futures):
                if heartbeat is not None and time.monotonic() >= next_heartbeat:
                    heartbeat()
                    next_heartbeat = time.monotonic() + 30
                try:
                    data = future.result()
                except Exception:
                    continue  # The slot handler will retry this download, without blocking other slots.
                if len(self._archives) >= 512:
                    self._archives.pop(next(iter(self._archives)))
                self._archives[futures[future]] = data

    def upload_input(self, batch, name, envelope):
        with tempfile.TemporaryDirectory(prefix="encrypted-input-") as directory:
            path = Path(directory) / name
            path.write_text(json.dumps(envelope), encoding="utf-8")
            # Same name retry is safe: ciphertext binds the same worker, slot and attempt.
            self.command(["release", "upload", "transport-" + batch, str(path), "--repo", self.repository, "--clobber"])

    def cleanup(self, batch, run_ids):
        for run in run_ids:
            for artifact in self.artifacts(run):
                self.api(f"repos/{self.repository}/actions/artifacts/{artifact['id']}", "DELETE")
        releases = self.pages(f"repos/{self.repository}/releases")
        if any(r["tag_name"] == "transport-" + batch for r in releases):
            self.command(["release", "delete", "transport-" + batch, "--repo", self.repository, "--cleanup-tag", "--yes"])
