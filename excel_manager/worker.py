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
from .safe_logs import failure_reason, runner_log, safe_message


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


def github_input(context, deadline, max_bytes=1_000_000, asset_name=None):
    repository = os.environ["GITHUB_REPOSITORY"]
    tag = "transport-" + context["batch"]
    headers = {"Authorization": "Bearer " + os.environ["GH_TOKEN"], "Accept": "application/vnd.github+json"}
    next_log = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            response = requests.get(f"https://api.github.com/repos/{repository}/releases/tags/{tag}", headers=headers, timeout=20)
            if response.status_code == 200:
                name = asset_name or f"in-{context['run']}-{context['slot']}-{context['attempt']}.json"
                asset = next((a for a in response.json().get("assets", []) if a["name"] == name), None)
                if asset:
                    if asset["size"] > max_bytes:
                        raise ValueError("密文过大")
                    download = requests.get(asset["url"], headers=dict(headers, Accept="application/octet-stream"), timeout=20)
                    download.raise_for_status()
                    return download.json()
        except (requests.RequestException, ValueError, KeyError):
            pass
        if time.monotonic() >= next_log:
            runner_log(context, f"仍在等待本机传递数据，剩余约 {max(0, int(deadline - time.monotonic()))} 秒；尚未启动浏览器")
            next_log = time.monotonic() + 30
        time.sleep(5)
    raise TimeoutError("等待本机加密数据超时")


def child_execute(connection, payload, simulation):
    # Silence libraries, login errors, raw responses and any accidental credential prints.
    if os.name != "nt":
        os.setsid()
    with open(os.devnull, "w") as sink:
        os.dup2(sink.fileno(), 1)
        os.dup2(sink.fileno(), 2)
        for name in ("GH_TOKEN", "GITHUB_TOKEN", "BATCH_TRANSPORT_KEY", "LOTTERY_CHECKPOINT_PATH", "ACCOUNT_USERNAME", "ACCOUNT_PASSWORD"):
            os.environ.pop(name, None)
        os.environ.update(LOTTERY_MODE="campaign", TOKEN_CHECK_ONLY="false", HEADLESS="true", GROUP_NAME="excel")
        import lottery

        def log(message):
            cleaned = safe_message(message, payload["customer"], payload["password"])
            if cleaned:
                connection.send(("log", {"message": cleaned}))

        lottery.log = log

        def observe(stage, data):
            connection.send((stage, data))
            # Parent persists an encrypted checkpoint before allowing a mutation to proceed.
            if connection.recv() != "saved":
                raise RuntimeError("进度保存失败")

        lottery.EXECUTION_OBSERVER = observe
        if simulation:
            log("已提交模拟登录表单（虚构账号，不访问活动接口）")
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
        self.result.pop("detail", None)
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
            for name in ("success", "status", "final_points", "remaining_chances", "final_chance_check",
                         "unfinished", "activity_code", "exchange_used_before", "exchange_max",
                         "blind_box_coupons", "blind_box_can_popup", "blind_box_detail"):
                if name in data:
                    self.result[name] = data[name]
            for name in ("initial_points", "initial_chances"):
                if name not in self.result and name in data:
                    self.result[name] = data[name]
            self.result["detail"] = "已完成" if data.get("success") else failure_reason(data.get("detail", ""))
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
        value["detail"] = "请求已提交但结果待确认" if self.pending else self.result.get("detail") or self.stage
        value["retryable"] = not self.pending and not value.get("success")
        return value


def persist(directory, context, recipient, signing, result):
    result = dict(result, account_index=context["slot"], attempt_number=context["attempt"])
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
    wait_seconds = min(600, max(30, int(os.environ.get("CREDENTIAL_WAIT_SECONDS", "180"))))
    bulk = os.environ.get("BULK_UPLOAD") == "true"
    runner_log(context, "从已上传账号包读取本槽位，无需本机在线" if bulk else f"等待本机传递账号，最长 {wait_seconds} 秒；账号执行另限时 300 秒")
    try:
        if not bulk and os.environ.get("DEPENDENCIES_OUTCOME") != "success":
            default.update(stage="安装依赖失败或超时", detail="安装依赖失败或超时，未接收账号")
            persist(directory, context, recipient, signer, default)
            runner_log(context, "安装依赖失败或超时，直接结束本轮，不再等待账号")
            return
        if bulk:
            from .bulk import receive
            transport_key = os.environ.pop("BATCH_TRANSPORT_KEY", "")
            try:
                payload = receive(context, transport_key)
            except Exception:
                default.update(retryable=False, uncertain=context["attempt"] > 1,
                               stage="账号包或前轮结果无法验证", detail="账号包或前轮结果无法验证，禁止盲目重抽")
                raise
        else:
            payload = unseal(decryptor, github_input(context, time.monotonic() + wait_seconds), context)
        if payload.get("slot") != context["slot"] or payload.get("activity") != os.environ["ACTIVITY_CODE"]:
            raise ValueError("数据绑定错误")
        if not isinstance(payload.get("customer"), str) or not isinstance(payload.get("password"), str):
            raise ValueError("凭据格式错误")
        if payload.get("previous", {}).get("uncertain"):
            raise ValueError("待确认账号禁止重新提交")
        progress = Progress(payload)
        runner_log(context, "已收到账号，开始执行" if context["attempt"] == 1 else "新 Runner 重试已开始，接续已确认的抽奖记录")
        if os.environ.get("DEPENDENCIES_OUTCOME") != "success":
            progress.stage = "安装依赖失败或超时"
            persist(directory, context, recipient, signer, progress.snapshot())
            runner_log(context, progress.stage + "，转交下一轮新 Runner")
            return
        # Honour remaining per-account exchange quota across confirmed partial attempts.
        os.environ["LOTTERY_EXCHANGE_SAFETY_CAP"] = str(max(0, 3 - progress.exchanges))
        parent, child = multiprocessing.get_context("spawn").Pipe()
        process = multiprocessing.get_context("spawn").Process(target=child_execute, args=(child, payload, simulation))
        process.start()
        child.close()
        deadline = time.monotonic() + seconds
        started = time.monotonic()
        next_log = started + 15
        persist(directory, context, recipient, signer, progress.snapshot())
        while time.monotonic() < deadline and (process.is_alive() or parent.poll()):
            if time.monotonic() >= next_log:
                runner_log(context, f"执行进度：{progress.stage}；耗时 {int(time.monotonic() - started)} 秒；剩余 {max(0, int(deadline - time.monotonic()))} 秒")
                next_log = time.monotonic() + 15
            if parent.poll(0.2):
                try:
                    stage, data = parent.recv()
                except EOFError:
                    break
                if stage == "log":
                    cleaned = safe_message(data.get("message", ""), payload["customer"], payload["password"])
                    if cleaned:
                        runner_log(context, cleaned)
                    continue
                progress.handle(stage, data)
                persist(directory, context, recipient, signer, progress.snapshot())
                parent.send("saved")
                if stage == "mutation_pending":
                    runner_log(context, progress.stage)
        if progress.finished:
            process.join(timeout=2)
        if process.is_alive():
            timed_out = time.monotonic() >= deadline
            if os.name == "nt":
                process.kill()
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    process.kill()
            if not progress.finished:
                progress.stage = "账号执行超过 300 秒" if timed_out else "账号进程通信中断"
                runner_log(context, "达到 300 秒执行上限，已终止账号进程" if timed_out else "账号通信中断，终止本轮进程")
            else:
                runner_log(context, "执行结果已保存，终止未退出的浏览器清理进程")
        process.join(timeout=5)
        parent.close()
        if not progress.finished and progress.stage not in {"账号执行超过 300 秒", "执行中断", "账号进程通信中断"}:
            progress.stage = "账号进程提前退出"
        persist(directory, context, recipient, signer, progress.snapshot())
        result = progress.snapshot()
        action = "已完成" if result["success"] else "结果待确认，不自动重抽" if result["uncertain"] else "转交下一轮新 Runner" if context["attempt"] < 4 else "已耗尽 3 次重试"
        runner_log(context, f"{action}；累计抽奖 {progress.draws} 次，兑换 {progress.exchanges} 次；{result['detail']}")
    except BaseException:
        if "process" in locals() and process.is_alive():
            process.kill()
            process.join(timeout=5)
        if "progress" in locals():
            progress.stage = "执行中断"
            persist(directory, context, recipient, signer, progress.snapshot())
        else:
            persist(directory, context, recipient, signer, default)
        runner_log(context, "本轮执行中断，状态已保存；后续按是否已提交请求决定重试")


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
            print(f"账号槽位 {slot}：{'已完成' if row['success'] else '请求结果待确认，停止自动重抽' if row['uncertain'] else '不满足重试条件'}", flush=True)
            continue
        # No returned status after a previous attempt: it may have submitted a request.
        if not row and attempt > 1:
            continue
        if row and row["attempt"] != attempt - 1:
            continue
        selected.append({"slot": slot})
    print(f"第 {attempt}/4 轮：选中 {len(selected)}/{count} 个账号；{'首次执行' if attempt == 1 else '每个账号使用新 Runner 重试'}", flush=True)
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
