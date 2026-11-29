"""One encrypted upload per batch; hosted retries do not call the desktop coordinator."""

import json
import re
import time
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric import x25519

from .protocol import binding, decoded, unseal, verify


def secret_name(batch):
    if not re.fullmatch(r"[a-f0-9]{32}", batch):
        raise ValueError("批次编号无效")
    return "BATCH_TRANSPORT_" + batch.upper()


def bulk_context(batch, sha):
    return binding(batch, "bulk", sha, 0, 0)


def result_history(root, key, context):
    """Verify every earlier attempt before allowing a new draw on another runner."""
    slot = context["slot"]
    results = []
    for attempt in range(1, context["attempt"]):
        expected = dict(context, attempt=attempt)
        tickets = list(Path(root).rglob(f"ticket-{slot}-{attempt}/ticket.json"))
        packets = list(Path(root).rglob(f"result-{slot}-{attempt}/result.enc.json"))
        if len(tickets) != 1 or len(packets) != 1:
            raise ValueError("缺少前轮可验证结果，禁止自动重抽")
        ticket = json.loads(tickets[0].read_text(encoding="utf-8"))
        if ticket.get("context") != expected:
            raise ValueError("前轮公钥上下文不匹配")
        envelope = verify(json.loads(packets[0].read_text(encoding="utf-8")), ticket["verification_key"])
        result = unseal(key, envelope, expected)
        if result.get("uncertain") or result.get("success") or not result.get("retryable"):
            raise ValueError("前轮已成功或结果不确定，禁止自动重抽")
        if results and result.get("draw_count", 0) < results[-1].get("draw_count", 0):
            raise ValueError("前轮累计抽奖记录不连续")
        results.append(result)
    return results[-1] if results else {}


def receive(context, key_text, previous_root="previous"):
    from .worker import github_input
    key = x25519.X25519PrivateKey.from_private_bytes(decoded(key_text))
    envelope = github_input(context, time.monotonic() + 60, max_bytes=20_000_000, asset_name="batch-input.json")
    package = unseal(key, envelope, bulk_context(context["batch"], context["sha"]))
    accounts = package.get("accounts", {})
    payload = accounts.get(str(context["slot"]))
    if not isinstance(payload, dict) or payload.get("slot") != context["slot"]:
        raise ValueError("批次中不存在当前槽位")
    payload = dict(payload)
    payload["previous"] = result_history(previous_root, key, context)
    if payload["previous"].get("customer_code") not in (None, payload.get("customer")):
        raise ValueError("前轮账号不匹配")
    return payload


def collect(root, key, batch, run, sha, first, count):
    """Final report uses latest authenticated cumulative result, never sums attempts twice."""
    results = []
    for slot in range(first, first + count):
        latest = None
        for attempt in range(1, 5):
            expected = binding(batch, run, sha, slot, attempt)
            packets = list(Path(root).rglob(f"result-{slot}-{attempt}/result.enc.json"))
            tickets = list(Path(root).rglob(f"ticket-{slot}-{attempt}/ticket.json"))
            statuses = list(Path(root).rglob(f"result-{slot}-{attempt}/status.json"))
            if not packets and not tickets and not statuses:
                continue
            try:
                if len(tickets) != 1 or len(packets) != 1:
                    raise ValueError("缺少结果")
                ticket = json.loads(tickets[0].read_text(encoding="utf-8"))
                if ticket.get("context") != expected:
                    raise ValueError("上下文不匹配")
                packet = json.loads(packets[0].read_text(encoding="utf-8"))
                value = unseal(key, verify(packet, ticket["verification_key"]), expected)
                if value.get("account_index") != slot:
                    raise ValueError("槽位不匹配")
                if latest and value.get("draw_count", 0) < latest.get("draw_count", 0):
                    latest = dict(latest, success=bool(value.get("success")),
                                  uncertain=bool(value.get("uncertain")), detail=value.get("detail", ""))
                else:
                    latest = value
            except Exception:
                latest = dict(latest or {}, success=False, uncertain=True, detail="缺少可验证结果，需人工确认")
            latest["retry_count"] = attempt - 1
        latest = dict(latest or {}, account_index=slot)
        if not latest.get("success"):
            latest["detail"] = f"已重试 {latest.get('retry_count', 0)} 次；{latest.get('detail') or '未启动或未返回结果'}"
        results.append(latest)
    return results


def report(root="returned", directory="bulk-report"):
    import contextlib
    import io
    import os
    from .worker import atomic
    from report import build_telegram_summary, send_telegram_document, send_telegram_message, write_xlsx

    output = Path(directory)
    output.mkdir(parents=True, exist_ok=True)
    receipt = {"message_sent": False, "document_sent": False, "state": "failed"}
    path = output / "lottery-summary.xlsx"
    try:
        key = x25519.X25519PrivateKey.from_private_bytes(decoded(os.environ.pop("BATCH_TRANSPORT_KEY")))
        records = collect(root, key, os.environ["BATCH_ID"], os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_SHA"],
                          int(os.environ["SLOT_START"]), int(os.environ["ACCOUNT_COUNT"]))
        write_xlsx(path, records)
        if os.getenv("SIMULATION") == "true":
            receipt["state"] = "simulation"
            print("虚构批次已完成报告生成验证；未发送TG、未登录真实账号", flush=True)
            return
        for attempt in range(3):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                if not receipt["message_sent"]:
                    receipt["message_sent"] = send_telegram_message(build_telegram_summary(records))
                atomic(output / "notification.json", receipt)
                if not receipt["document_sent"]:
                    receipt["document_sent"] = send_telegram_document(path)
                atomic(output / "notification.json", receipt)
            if receipt["message_sent"] and receipt["document_sent"]:
                break
            if attempt < 2:
                time.sleep(5)
        receipt["state"] = "sent" if receipt["message_sent"] and receipt["document_sent"] else "failed"
        print(f"[telegram] 文本：{'已发送' if receipt['message_sent'] else '失败'}；XLSX：{'已发送' if receipt['document_sent'] else '失败'}", flush=True)
    except Exception:
        print("[telegram] 批次报告生成或发送失败，回到客户端仍可补发", flush=True)
    finally:
        path.unlink(missing_ok=True)
        atomic(output / "notification.json", receipt)


if __name__ == "__main__":
    report()
