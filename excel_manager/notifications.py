"""Durable Telegram delivery; local settings first, otherwise use a hosted report job."""

import base64
import contextlib
import io
import json
import time

from .github import GitHub
from .protocol import binding, seal, validate_ticket
from .storage import protect


def records(store, batch):
    info = store.db.execute("SELECT * FROM batches WHERE id=?", (batch,)).fetchone()
    rows = []
    for slot in store.db.execute("SELECT * FROM slots WHERE batch=? ORDER BY slot", (batch,)):
        result = json.loads(slot["result"] or "{}")
        state = store.state(info["activity"], slot["customer"])
        result.update(account_index=slot["slot"], customer_code=slot["customer"],
                      masked_username=slot["customer"][:3] + "****" + slot["customer"][-3:],
                      retry_count=max(0, slot["attempt"] - 1))
        if not result.get("success"):
            result["detail"] = f"已重试 {result['retry_count']} 次；{result.get('detail') or state}"
        rows.append(result)
    return rows


class Notifications:
    def __init__(self, store):
        self.store = store
        store.db.execute("""CREATE TABLE IF NOT EXISTS notifications (
            batch TEXT PRIMARY KEY, route TEXT, round INTEGER DEFAULT 0, run TEXT, sha TEXT,
            dispatch_started INTEGER DEFAULT 0, sent INTEGER DEFAULT 0, ticket TEXT,
            message_sent INTEGER DEFAULT 0, document_sent INTEGER DEFAULT 0,
            state TEXT DEFAULT 'pending', next_retry REAL DEFAULT 0)""")
        store.db.execute("CREATE TABLE IF NOT EXISTS notification_runs (batch TEXT, run TEXT, PRIMARY KEY(batch,run))")
        store.db.commit()

    def reset(self, batch):
        self.store.db.execute("UPDATE notifications SET round=0,next_retry=0,state='pending',run=NULL,sha=NULL,ticket=NULL,sent=0,dispatch_started=0 WHERE batch=? AND state IN ('failed','unconfigured')", (batch,))
        self.store.db.commit()

    def status(self, batch):
        row = self.store.db.execute("SELECT * FROM notifications WHERE batch=?", (batch,)).fetchone()
        return dict(row) if row else {}

    def update(self, batch, **values):
        assignments = ",".join(f"{key}=?" for key in values)
        self.store.db.execute(f"UPDATE notifications SET {assignments} WHERE batch=?", (*values.values(), batch))
        self.store.db.commit()

    def credentials(self):
        from report import telegram_credentials
        row = self.store.db.execute("SELECT value FROM settings WHERE name='telegram'").fetchone()
        if row:
            value = json.loads(protect(row[0], decrypt=True))
            return value.get("token", ""), value.get("chat", "")
        return telegram_credentials()

    def sync(self, batch, path):
        from report import build_telegram_summary
        info = self.store.db.execute("SELECT * FROM batches WHERE id=?", (batch,)).fetchone()
        if info["reported"]:
            return "sent", "Telegram 文本和 XLSX 已发送"
        self.store.db.execute("INSERT OR IGNORE INTO notifications(batch) VALUES(?)", (batch,))
        self.store.db.commit()
        row = self.status(batch)
        if row["next_retry"] > time.time():
            return "pending", "Telegram 发送失败，稍后自动重试；本地报告已保存"
        if row["state"] in {"failed", "unconfigured"}:
            return row["state"], "Telegram 未配置或三次发送失败；配置后点“补发TG”"
        summary = build_telegram_summary(records(self.store, batch))
        token, chat = self.credentials()
        if token and chat:
            state, text = self.local(batch, path, summary, token, chat, row)
        else:
            state, text = self.remote(batch, path, summary, info, row)
        if state == "sent":
            self.store.db.execute("UPDATE batches SET reported=1 WHERE id=?", (batch,))
            self.store.db.commit()
        return state, text

    def local(self, batch, path, summary, token, chat, row):
        from report import send_telegram_document, send_telegram_message
        # Explicit credentials avoid changing the process environment from a background thread.
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            message_sent = row["message_sent"] or send_telegram_message(summary, credentials=(token, chat))
            self.update(batch, route="local", message_sent=int(bool(message_sent)))
            document_sent = row["document_sent"] or send_telegram_document(path, credentials=(token, chat))
        self.update(batch, document_sent=int(bool(document_sent)))
        if message_sent and document_sent:
            self.update(batch, state="sent")
            return "sent", "Telegram 文本和 XLSX 已发送（本机）"
        return self.retry(batch, row["round"] + 1)

    def retry(self, batch, round_number, remote=False):
        exhausted = round_number >= 3
        self.update(batch, state="failed" if exhausted else "pending", round=round_number + int(remote and not exhausted),
                    run=None, ticket=None, sent=0, dispatch_started=0,
                    next_retry=0 if exhausted else time.time() + 60)
        return ("failed", "Telegram 三次发送失败；报告已保存，点“补发TG”重试") if exhausted else ("pending", "Telegram 发送失败，60 秒后自动补发未成功部分")

    def remote(self, batch, path, summary, info, row):
        github = GitHub(info["repo"])
        round_number = row["round"] or 1
        if not row["run"]:
            if not row["sha"] or not row["dispatch_started"]:
                branch, sha = github.preflight()
                # The report runner must download this batch's ciphertext input from a release.
                github.ensure_release(batch, info["sha"])
                self.update(batch, route="github", round=round_number, sha=sha, dispatch_started=time.time())
                github.dispatch_notification(batch, round_number, branch)
                return "pending", "已启动 GitHub 报告推送，沿用仓库 TG Secrets"
            run = github.discover_notification(batch, round_number, row["sha"])
            if not run:
                if time.time() - row["dispatch_started"] > 300:
                    return self.retry(batch, round_number, remote=True)
                return "pending", "等待 GitHub 报告推送任务启动"
            self.update(batch, run=str(run["id"]))
            self.store.db.execute("INSERT OR IGNORE INTO notification_runs VALUES(?,?)", (batch, str(run["id"])))
            self.store.db.commit()
            row = self.status(batch)
        remote = github.run(row["run"])
        if remote["head_sha"] != row["sha"] or remote["event"] != "workflow_dispatch":
            raise ValueError("报告任务提交不匹配")
        named = {a["name"]: a for a in github.artifacts(row["run"])}
        returned = named.get("notification-status")
        if returned:
            result = github.artifact(returned, "notification.json")
            message_sent = bool(result.get("message_sent")) or bool(row["message_sent"])
            document_sent = bool(result.get("document_sent")) or bool(row["document_sent"])
            self.update(batch, message_sent=int(message_sent), document_sent=int(document_sent))
            if message_sent and document_sent:
                self.update(batch, state="sent")
                return "sent", "Telegram 文本和 XLSX 已发送（GitHub）"
            if result.get("state") == "unconfigured":
                self.update(batch, state="unconfigured")
                return "unconfigured", "仓库未配置 TG Secrets；也可在客户端 Telegram 中配置后补发"
            return self.retry(batch, round_number, remote=True)
        ticket_artifact = named.get("report-ticket")
        if ticket_artifact and not row["sent"] and remote["status"] != "completed":
            context = binding(batch, row["run"], row["sha"], 0, 1)
            ticket = github.artifact(ticket_artifact, "ticket.json")
            validate_ticket(ticket, context)
            payload = {"summary": summary, "document": base64.b64encode(path.read_bytes()).decode("ascii"),
                       "message_sent": bool(row["message_sent"]), "document_sent": bool(row["document_sent"])}
            github.upload_input(batch, f"in-{row['run']}-0-1.json", seal(ticket["encryption_key"], payload, context))
            self.update(batch, sent=1, ticket=json.dumps(ticket))
        if remote["status"] == "completed":
            return self.retry(batch, round_number, remote=True)
        return "pending", "GitHub 正在推送 Telegram 汇总和 XLSX，报告任务不执行抽奖"
