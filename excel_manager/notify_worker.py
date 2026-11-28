"""Send one batch report using the repository's existing Telegram secrets."""

import base64
import json
import os
import time
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric import x25519

from .protocol import decoded, unseal
from .worker import atomic, context_from_env, github_input


def execute(directory="exchange", key_path="runner-key.json"):
    from report import send_telegram_document, send_telegram_message, telegram_credentials

    output = Path(directory) / "notification.json"
    result = {"message_sent": False, "document_sent": False, "state": "failed"}
    atomic(output, result)
    path = Path(key_path)
    try:
        keys = json.loads(path.read_text(encoding="utf-8"))
        path.unlink()
        context = context_from_env()
        if keys["context"] != context:
            raise ValueError("绑定不匹配")
        if not all(telegram_credentials()):
            result["state"] = "unconfigured"
            print("[telegram] 仓库未配置 Bot Token 或 Chat ID，等待配置后补发", flush=True)
            return
        print("[telegram] 等待本机报告，最长 600 秒；不执行登录或抽奖", flush=True)
        envelope = github_input(context, time.monotonic() + 600, max_bytes=20_000_000)
        key = x25519.X25519PrivateKey.from_private_bytes(decoded(keys["encryption"]))
        payload = unseal(key, envelope, context)
        summary = payload["summary"]
        if not isinstance(summary, str) or len(summary) > 100_000:
            raise ValueError("报告格式错误")
        report = Path(directory) / "lottery-summary.xlsx"
        report.write_bytes(base64.b64decode(payload["document"], validate=True))
        result["message_sent"] = bool(payload.get("message_sent"))
        result["document_sent"] = bool(payload.get("document_sent"))
        atomic(output, result)
        try:
            # Raw API diagnostics may contain a bot token. Only controlled statuses are printed.
            import contextlib
            import io
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                if not result["message_sent"]:
                    result["message_sent"] = send_telegram_message(summary)
                atomic(output, result)
                if not result["document_sent"]:
                    result["document_sent"] = send_telegram_document(report)
                atomic(output, result)
        finally:
            report.unlink(missing_ok=True)
        result["state"] = "sent" if result["message_sent"] and result["document_sent"] else "failed"
        print(f"[telegram] 文本：{'已发送' if result['message_sent'] else '失败'}；XLSX：{'已发送' if result['document_sent'] else '失败'}", flush=True)
    except Exception:
        print("[telegram] 报告传递或发送失败，本机保留报告供自动补发", flush=True)
    finally:
        path.unlink(missing_ok=True)
        atomic(output, result)


if __name__ == "__main__":
    directory = os.getenv("NOTIFICATION_DIRECTORY", "exchange")
    execute(directory, os.environ["NOTIFICATION_KEY_PATH"])
    receipt = json.loads((Path(directory) / "notification.json").read_text(encoding="utf-8"))
    raise SystemExit(0 if receipt["state"] == "sent" else 1)
