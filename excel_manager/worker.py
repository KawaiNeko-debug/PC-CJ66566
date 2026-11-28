"""Hosted worker: credentials arrive encrypted and never enter stdout or artifacts."""

import argparse
import json
import multiprocessing
import os
import signal
import time
from pathlib import Path

import requests
from cryptography.hazmat.primitives.asymmetric import ed25519, x25519

from .protocol import binding, decoded, encoded, private, public, seal, signed, unseal


def atomic(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    temp.replace(path)


def context_from_env():
    return binding(os.environ["BATCH_ID"], os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_SHA"],
                   os.environ["SLOT"], os.environ["ATTEMPT"])


def prepare(directory, key_path):
    context = context_from_env()
    encryption = x25519.X25519PrivateKey.generate()
    signing = ed25519.Ed25519PrivateKey.generate()
    ticket = {"context": context, "expires_at": int(time.time()) + 1500,
              "encryption_key": public(encryption), "verification_key": public(signing)}
    atomic(key_path, {"context": context, "encryption": encoded(private(encryption)), "signing": encoded(private(signing))})
    os.chmod(key_path, 0o600)
    atomic(Path(directory) / "ticket.json", ticket)


def github_input(context, deadline):
    repository = os.environ["GITHUB_REPOSITORY"]
    tag = "transport-" + context["batch"]
    headers = {"Authorization": "Bearer " + os.environ["GH_TOKEN"], "Accept": "application/vnd.github+json"}
    while time.monotonic() < deadline:
        try:
            response = requests.get(f"https://api.github.com/repos/{repository}/releases/tags/{tag}", headers=headers, timeout=20)
            if response.status_code == 200:
                name = f"in-{context['run']}-{context['slot']}-{context['attempt']}.json"
                asset = next((a for a in response.json().get("assets", []) if a["name"] == name), None)
                if asset:
                    if asset["size"] > 1_000_000:
                        raise ValueError("密文过大")
                    download = requests.get(asset["url"], headers=dict(headers, Accept="application/octet-stream"), timeout=20)
                    download.raise_for_status()
                    return download.json()
        except (requests.RequestException, ValueError, KeyError):
            pass
        time.sleep(5)
    raise TimeoutError("等待本机加密数据超时")


def child_execute(connection, payload, simulation):
    # Silence libraries, login errors, raw responses and any accidental credential prints.
    if os.name != "nt":
        os.setsid()
    with open(os.devnull, "w") as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
        for name in ("GH_TOKEN", "GITHUB_TOKEN", "LOTTERY_CHECKPOINT_PATH", "ACCOUNT_USERNAME", "ACCOUNT_PASSWORD"):
            os.environ.pop(name, None)
        os.environ.update(LOTTERY_MODE="campaign", TOKEN_CHECK_ONLY="false", HEADLESS="true", GROUP_NAME="excel")
        import lottery

        lottery.log = lambda message: None

        def observe(stage, data):
            connection.send((stage, data))
            # Parent persists an encrypted checkpoint before allowing a mutation to proceed.
            if connection.recv() != "saved":
                raise RuntimeError("进度保存失败")

        lottery.EXECUTION_OBSERVER = observe
        if simulation:
            # Real login and network APIs are not invoked in transport verification.
            if int(os.environ["ATTEMPT"]) < 3:
                result = {"success": False, "status": "failed", "detail": "模拟登录失败", "prizes": [], "draw_count": 0}
            else:
                result = {"success": True, "status": "completed", "detail": "模拟执行成功", "prizes": [], "draw_count": 0}
            observe("result", result)
            return
        try:
            result = lottery.execute_account(payload["customer"], payload["password"], int(payload["slot"]))
            observe("result", result)
        except BaseException:
            observe("child_error", {})


class Progress:
    def __init__(self, payload):
        self.payload = payload
        self.result = dict(payload.get("previous") or {})
        self.result.update(success=False, status="failed", uncertain=False)
        self.prizes = list(self.result.get("prizes") or [])
        self.draws = int(self.result.get("draw_count") or 0)
        self.exchanges = int(self.result.get("exchange_succeeded") or 0)
        self.pending = False
        self.stage = "登录"
        self.finished = False
        self.last_response_known = True

    def handle(self, stage, data):
        import lottery
        if stage == "configuration":
            if data["activity_code"] != self.payload["activity"]:
                raise ValueError("活动码发生变化，停止执行")
            self.stage = "已登录"
        elif stage == "mutation_pending":
            self.pending = True
            self.last_response_known = False
            self.stage = "抽奖请求中" if data["operation"] == "draw" else "兑换请求中"
        elif stage == "mutation_response":
            response = data["payload"]
            # Only an explicit recognized business response settles a mutation.
            explicit = isinstance(response.get("success"), bool) and response.get("code", 200) in (0, 200)
            if not explicit and not lottery.is_auth_failure(200, response):
                raise ValueError("变更请求响应无法判定")
            if lottery.is_auth_failure(200, response):
                pass
            elif lottery.api_succeeded(response):
                if data["operation"] == "draw":
                    self.draws += 1
                    self.prizes.extend(vars(p) for p in lottery.parse_turn_prizes(response, self.draws))
                else:
                    self.exchanges += 1
            self.pending = False
            self.last_response_known = True
            self.stage = "请求已确认"
        elif stage == "result":
            # Whitelist fields; raw errors, passwords, customer codes and sessions are discarded.
            for name in ("success", "status", "initial_points", "final_points", "initial_chances",
                         "remaining_chances", "final_chance_check", "unfinished", "activity_code"):
                if name in data:
                    self.result[name] = data[name]
            self.finished = True
            self.stage = "已完成" if data.get("success") else "执行失败"
        elif stage == "child_error":
            self.finished = True
            self.stage = "账号进程异常"

    def snapshot(self):
        value = dict(self.result, account_index=self.payload["slot"], username=self.payload["customer"],
                     customer_code=self.payload["customer"], activity_code=self.payload["activity"],
                     activity_name="20周年好运转盘", group_name="excel", prizes=self.prizes,
                     draw_count=self.draws, exchange_succeeded=self.exchanges,
                     uncertain=self.pending, stage=self.stage)
        from lottery import utc8_now
        value["completed_at"] = utc8_now().strftime("%Y-%m-%d %H:%M:%S")
        value["detail"] = "请求已提交但结果待确认" if self.pending else self.stage
        value["retryable"] = not self.pending and not value.get("success")
        return value


def persist(directory, context, recipient, signing, result):
    result = dict(result, attempt_number=context["attempt"])
    atomic(Path(directory) / "result.enc.json", signed(seal(recipient, result, context), signing))
    # Deliberately limited public metadata: no credentials, prize names, or error strings.
    atomic(Path(directory) / "status.json", {
        "slot": context["slot"], "attempt": context["attempt"], "run": context["run"],
        "success": bool(result.get("success")), "uncertain": bool(result.get("uncertain")),
        "retryable": bool(result.get("retryable")), "stage": result.get("stage", "等待本机"),
    })


def execute(directory, key_path, simulation=False, seconds=300):
    key_path = Path(key_path)
    keys = json.loads(key_path.read_text(encoding="utf-8"))
    key_path.unlink()
    context = context_from_env()
    if keys["context"] != context:
        raise ValueError("密钥绑定错误")
    decryptor = x25519.X25519PrivateKey.from_private_bytes(decoded(keys["encryption"]))
    signer = ed25519.Ed25519PrivateKey.from_private_bytes(decoded(keys["signing"]))
    recipient = os.environ["RESULT_PUBLIC_KEY"]
    default = {"success": False, "status": "failed", "retryable": True, "uncertain": False,
               "stage": "等待本机超时", "detail": "本机未传递数据", "draw_count": 0, "prizes": []}
    persist(directory, context, recipient, signer, default)
    try:
        payload = unseal(decryptor, github_input(context, time.monotonic() + 600), context)
        if payload.get("slot") != context["slot"] or payload.get("activity") != os.environ["ACTIVITY_CODE"]:
            raise ValueError("数据绑定错误")
        if not isinstance(payload.get("customer"), str) or not isinstance(payload.get("password"), str):
            raise ValueError("凭据格式错误")
        if payload.get("previous", {}).get("uncertain"):
            raise ValueError("待确认账号禁止重新提交")
        progress = Progress(payload)
        if os.environ.get("DEPENDENCIES_OUTCOME") != "success":
            progress.stage = "安装依赖失败或超时"
            persist(directory, context, recipient, signer, progress.snapshot())
            return
        # Honour remaining per-account exchange quota across confirmed partial attempts.
        os.environ["LOTTERY_EXCHANGE_SAFETY_CAP"] = str(max(0, 3 - progress.exchanges))
        parent, child = multiprocessing.get_context("spawn").Pipe()
        process = multiprocessing.get_context("spawn").Process(target=child_execute, args=(child, payload, simulation))
        process.start()
        child.close()
        deadline = time.monotonic() + seconds
        persist(directory, context, recipient, signer, progress.snapshot())
        while time.monotonic() < deadline and (process.is_alive() or parent.poll()):
            if parent.poll(0.2):
                try:
                    stage, data = parent.recv()
                except EOFError:
                    break
                progress.handle(stage, data)
                persist(directory, context, recipient, signer, progress.snapshot())
                parent.send("saved")
        if process.is_alive():
            if os.name == "nt":
                process.kill()
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    process.kill()
            progress.stage = "账号执行超过 300 秒" if not progress.finished else progress.stage
        process.join(timeout=5)
        parent.close()
        if not progress.finished and progress.stage not in {"账号执行超过 300 秒", "执行中断"}:
            progress.stage = "账号进程提前退出"
        persist(directory, context, recipient, signer, progress.snapshot())
    except BaseException:
        if "process" in locals() and process.is_alive():
            process.kill()
            process.join(timeout=5)
        if "progress" in locals():
            progress.stage = "执行中断"
            persist(directory, context, recipient, signer, progress.snapshot())
        else:
            persist(directory, context, recipient, signer, default)


def plan_round(root, count, attempt, start=1):
    statuses = {}
    for path in Path(root).rglob("status.json"):
        row = json.loads(path.read_text(encoding="utf-8"))
        slot = int(row["slot"])
        if slot not in statuses or row["attempt"] > statuses[slot]["attempt"]:
            statuses[slot] = row
    selected = []
    for slot in range(start, start + count):
        row = statuses.get(slot)
        if row and (row["success"] or row["uncertain"] or not row["retryable"]):
            continue
        # No returned status after a previous attempt: it may have submitted a request.
        if not row and attempt > 1:
            continue
        if row and row["attempt"] != attempt - 1:
            continue
        selected.append({"slot": slot})
    return {"include": selected}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["prepare", "execute", "plan"])
    parser.add_argument("--directory", default="exchange")
    parser.add_argument("--key-path", default="runner-key.json")
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(args.directory, args.key_path)
    elif args.command == "execute":
        execute(args.directory, args.key_path, os.getenv("SIMULATION") == "true")
    else:
        matrix = plan_round(args.directory, int(os.environ["ACCOUNT_COUNT"]), int(os.environ["ATTEMPT"]), int(os.environ.get("SLOT_START", "1")))
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write("matrix=" + json.dumps(matrix, separators=(",", ":")) + "\n")
            output.write("has_accounts=" + str(bool(matrix["include"])).lower() + "\n")


if __name__ == "__main__":
    main()
