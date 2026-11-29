"""Resumable desktop coordinator. Each sync is idempotent under a SQLite lease."""

import json
import time
import uuid
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric import x25519

from .accounts import read_accounts
from .github import GitHub
from .protocol import binding, encoded, private, public, seal, unseal, validate_ticket, verify
from .storage import now, protect


class Controller:
    def __init__(self, store, protect_key=protect):
        self.store = store
        self.protect = protect_key
        self.owner = uuid.uuid4().hex
        self._githubs = {}
        self.store.db.executescript("""
            CREATE TABLE IF NOT EXISTS runs (
                batch TEXT, offset INTEGER, count INTEGER, branch TEXT, run TEXT,
                dispatch_started TEXT, complete INTEGER DEFAULT 0,
                PRIMARY KEY(batch,offset));
            CREATE TABLE IF NOT EXISTS messages (
                batch TEXT, slot INTEGER, attempt INTEGER, run TEXT, ticket TEXT,
                sent INTEGER DEFAULT 0, applied INTEGER DEFAULT 0,
                PRIMARY KEY(batch,slot,attempt));
            CREATE TABLE IF NOT EXISTS bulk_inputs (
                batch TEXT PRIMARY KEY, envelope TEXT, uploaded INTEGER DEFAULT 0);
        """)

    def create(self, source, count, repository, activity, simulation=False, bulk=True):
        accounts = read_accounts(source)
        github = GitHub(repository)
        branch, sha = github.preflight()
        key = x25519.X25519PrivateKey.generate()
        batch = self.store.reserve(activity, Path(source).resolve(), repository, sha, accounts, count,
                                   self.protect(private(key)), public(key))
        # Record the dispatch intent before a network request; never blindly redispatch after a timeout.
        with self.store.transaction():
            for offset in range(1, count + 1, 200):
                self.store.db.execute("INSERT INTO runs(batch,offset,count,branch) VALUES(?,?,?,?)",
                                      (batch, offset, min(200, count - offset + 1), branch))
            self.store.db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ("simulation:" + batch, str(simulation)))
            if bulk:
                from .bulk import bulk_context
                accounts_by_id = {a.customer: a for a in accounts}
                payload = {str(row["slot"]): {"slot": row["slot"], "customer": row["customer"],
                           "password": accounts_by_id[row["customer"]].password, "activity": activity}
                           for row in self.store.db.execute("SELECT slot,customer FROM slots WHERE batch=?", (batch,))}
                envelope = seal(public(key), {"accounts": payload}, bulk_context(batch, sha))
                self.store.db.execute("INSERT INTO bulk_inputs(batch,envelope) VALUES(?,?)", (batch, json.dumps(envelope)))
        return batch

    def lease(self, batch):
        with self.store.transaction():
            row = self.store.db.execute("SELECT owner,heartbeat FROM batches WHERE id=?", (batch,)).fetchone()
            if row["owner"] not in (None, self.owner) and row["heartbeat"] > time.time() - 180:
                raise ValueError("另一个程序正在同步这个批次")
            self.store.db.execute("UPDATE batches SET owner=?,heartbeat=? WHERE id=?", (self.owner, time.time(), batch))

    def sync(self, batch):
        self.lease(batch)
        try:
            return self._sync(batch)
        finally:
            self.store.db.execute("UPDATE batches SET owner=NULL WHERE id=? AND owner=?", (batch, self.owner))
            self.store.db.commit()

    def _sync(self, batch):
        db = self.store.db
        info = db.execute("SELECT * FROM batches WHERE id=?", (batch,)).fetchone()
        if info["done"]:
            return "批次已完成"
        if info["repo"] not in self._githubs:
            self._githubs[info["repo"]] = GitHub(info["repo"])
        github = self._githubs[info["repo"]]
        github.ensure_release(batch, info["sha"])
        private_key = x25519.X25519PrivateKey.from_private_bytes(self.protect(info["key"], decrypt=True))
        bulk = db.execute("SELECT * FROM bulk_inputs WHERE batch=?", (batch,)).fetchone()
        if bulk and not bulk["uploaded"]:
            github.set_batch_key(batch, encoded(private(private_key)))
            github.upload_input(batch, "batch-input.json", json.loads(bulk["envelope"]))
            db.execute("UPDATE bulk_inputs SET uploaded=1 WHERE batch=?", (batch,))
            db.commit()
        try:
            source = {} if bulk else {a.customer: a for a in read_accounts(info["source"])}
        except (OSError, ValueError):
            source = {}  # Returning results do not require access to the original passwords.
        simulation = db.execute("SELECT value FROM settings WHERE name=?", ("simulation:" + batch,)).fetchone()[0] == "True"
        runs = db.execute("SELECT * FROM runs WHERE batch=? ORDER BY offset", (batch,)).fetchall()
        for run in runs:
            if not run["run"]:
                existing = github.discover(batch, run["offset"], info["sha"])
                if not existing and not run["dispatch_started"]:
                    db.execute("UPDATE runs SET dispatch_started=? WHERE batch=? AND offset=?", (now(), batch, run["offset"]))
                    db.commit()
                    github.dispatch(batch, run["offset"], run["count"], run["branch"], info["public_key"], info["activity"], simulation, bulk=bool(bulk))
                    continue
                if not existing:
                    continue
                db.execute("UPDATE runs SET run=? WHERE batch=? AND offset=?", (str(existing["id"]), batch, run["offset"]))
                db.execute("UPDATE slots SET run=? WHERE batch=? AND slot>=? AND slot<?",
                           (str(existing["id"]), batch, run["offset"], run["offset"] + run["count"]))
                if bulk:
                    db.execute("UPDATE slots SET delivered=1 WHERE batch=? AND run=?", (batch, str(existing["id"])))
                db.commit()
        runs = db.execute("SELECT * FROM runs WHERE batch=?", (batch,)).fetchall()
        sync_errors = 0
        for run in runs:
            if not run["run"]:
                continue
            remote = github.run(run["run"])
            if remote["head_sha"] != info["sha"] or remote["event"] != "workflow_dispatch":
                raise ValueError("GitHub 运行提交或触发方式不匹配")
            artifacts = github.artifacts(run["run"])
            named = {a["name"]: a for a in artifacts}
            pending_artifacts = []
            for artifact in artifacts:
                parts = artifact["name"].split("-")
                if len(parts) != 3 or parts[0] not in {"ticket", "result"}:
                    continue
                if not parts[1].isdigit() or not parts[2].isdigit():
                    continue
                message = db.execute("SELECT applied FROM messages WHERE batch=? AND slot=? AND attempt=?",
                                     (batch, int(parts[1]), int(parts[2]))).fetchone()
                if not message or (parts[0] == "result" and not message["applied"]):
                    pending_artifacts.append(artifact)
            self.lease(batch)
            github.prefetch_artifacts(pending_artifacts, heartbeat=lambda: self.lease(batch))
            self.lease(batch)
            slot_errors = 0
            for slot in db.execute("SELECT * FROM slots WHERE batch=? AND run=?", (batch, run["run"])).fetchall():
                for attempt in range(1, 5):
                    try:
                        self.lease(batch)
                        expected = binding(batch, run["run"], info["sha"], slot["slot"], attempt)
                        message = db.execute("SELECT * FROM messages WHERE batch=? AND slot=? AND attempt=?", (batch, slot["slot"], attempt)).fetchone()
                        ticket_artifact = named.get(f"ticket-{slot['slot']}-{attempt}")
                        if not message and ticket_artifact:
                            ticket = github.artifact(ticket_artifact, "ticket.json")
                            # Expired tickets may still verify completed results, but must never receive new credentials.
                            if ticket.get("context") != expected:
                                raise ValueError("公钥附件绑定不匹配")
                            db.execute("INSERT INTO messages(batch,slot,attempt,run,ticket) VALUES(?,?,?,?,?)",
                                       (batch, slot["slot"], attempt, run["run"], json.dumps(ticket)))
                            db.commit()
                            message = db.execute("SELECT * FROM messages WHERE batch=? AND slot=? AND attempt=?", (batch, slot["slot"], attempt)).fetchone()
                        result_artifact = named.get(f"result-{slot['slot']}-{attempt}")
                        if not message and result_artifact:
                            status = github.artifact(result_artifact, "status.json")
                            if status.get("stage") == "未启动执行" and status.get("retryable") and not ticket_artifact:
                                self.store.apply(batch, slot["slot"], attempt, {
                                    "success": False, "status": "failed", "uncertain": False,
                                    "activity_code": info["activity"], "stage": "未启动执行",
                                    "detail": "Runner 安装依赖或初始化失败，未收到凭据",
                                })
                                db.execute("INSERT INTO messages(batch,slot,attempt,run,ticket,applied) VALUES(?,?,?,?,?,1)",
                                           (batch, slot["slot"], attempt, run["run"], "{}"))
                                db.commit()
                            continue
                        if message and result_artifact and not message["applied"]:
                            ticket = json.loads(message["ticket"])
                            envelope = verify(github.artifact(result_artifact, "result.enc.json"), ticket["verification_key"])
                            result = unseal(private_key, envelope, expected)
                            if result.get("customer_code") not in (None, slot["customer"]):
                                raise ValueError("加密结果中的账号不匹配")
                            result["account_index"] = slot["slot"]
                            result["attempt_number"] = attempt
                            result["simulation"] = simulation
                            self.store.apply(batch, slot["slot"], attempt, result)
                            db.execute("UPDATE messages SET applied=1 WHERE batch=? AND slot=? AND attempt=?", (batch, slot["slot"], attempt))
                            db.commit()
                        elif not bulk and message and message["sent"] != 1 and remote["status"] != "completed" and not result_artifact:
                            ticket = json.loads(message["ticket"])
                            try:
                                validate_ticket(ticket, expected)
                            except ValueError:
                                continue
                            current = db.execute("SELECT * FROM slots WHERE batch=? AND slot=?", (batch, slot["slot"])).fetchone()
                            previous = json.loads(current["result"] or "{}")
                            if previous.get("uncertain") or previous.get("success"):
                                continue
                            # A later attempt requires authenticated results from EVERY earlier worker.
                            applied = db.execute("SELECT COUNT(*) FROM messages WHERE batch=? AND slot=? AND attempt<? AND applied=1", (batch, slot["slot"], attempt)).fetchone()[0]
                            if applied != attempt - 1:
                                continue
                            account = source.get(slot["customer"])
                            if not account or not account.eligible:
                                continue
                            payload = {"slot": slot["slot"], "customer": account.customer, "password": account.password,
                                       "activity": info["activity"], "previous": previous}
                            # Mark delivery conservatively before upload: network loss may hide a successful send.
                            db.execute("UPDATE slots SET delivered=1 WHERE batch=? AND slot=?", (batch, slot["slot"]))
                            db.execute("UPDATE messages SET sent=2 WHERE batch=? AND slot=? AND attempt=?", (batch, slot["slot"], attempt))
                            db.commit()
                            github.upload_input(batch, f"in-{run['run']}-{slot['slot']}-{attempt}.json", seal(ticket["encryption_key"], payload, expected))
                            db.execute("UPDATE messages SET sent=1 WHERE batch=? AND slot=? AND attempt=?", (batch, slot["slot"], attempt))
                            db.execute("UPDATE accounts SET state='执行中',updated=? WHERE activity=? AND customer=? AND state!='已使用'",
                                       (now(), info["activity"], account.customer))
                            db.commit()
                    except Exception:
                        slot_errors += 1
                        # Bad/missing attachment for one worker must not starve every later worker.
                        # Never acknowledge an unverifiable result or send this slot's next credential.
                        break
            if slot_errors:
                sync_errors += slot_errors
                continue
            if remote["status"] == "completed":
                # Unreturned later attempts must not fall back to a previous safe failure.
                for artifact in artifacts:
                    if not artifact["name"].startswith("ticket-"):
                        continue
                    _, slot_number, attempt_number = artifact["name"].split("-")
                    message = db.execute("SELECT applied,sent FROM messages WHERE batch=? AND slot=? AND attempt=?",
                                         (batch, int(slot_number), int(attempt_number))).fetchone()
                    if message and not message["applied"] and (message["sent"] or bulk):
                        self.store.apply(batch, int(slot_number), int(attempt_number), {
                            "success": False, "status": "failed", "uncertain": True,
                            "detail": "Runner 未返回可验证结果，需人工确认", "activity_code": info["activity"],
                        })
                if bulk:
                    receipt_artifact = named.get("bulk-notification-status")
                    if receipt_artifact:
                        receipt = github.artifact(receipt_artifact, "notification.json")
                        if receipt.get("message_sent") and receipt.get("document_sent"):
                            db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", ("bulk-notified:" + batch + ":" + run["run"], "true"))
                db.execute("UPDATE runs SET complete=1 WHERE batch=? AND offset=?", (batch, run["offset"]))
                db.commit()
        if sync_errors:
            return f"同步部分完成：{sync_errors} 个槽位附件暂不可用/验证未通过，其余账号继续；稍后自动重试收取"
        remaining = db.execute("SELECT COUNT(*) FROM runs WHERE batch=? AND complete=0", (batch,)).fetchone()[0]
        if not remaining:
            self.store.finish(batch)
            if bulk:
                total = db.execute("SELECT COUNT(*) FROM runs WHERE batch=?", (batch,)).fetchone()[0]
                notified = db.execute("SELECT COUNT(*) FROM settings WHERE name LIKE ? AND value='true'", ("bulk-notified:" + batch + ":%",)).fetchone()[0]
                if notified == total:
                    db.execute("UPDATE batches SET reported=1 WHERE id=?", (batch,))
                    db.commit()
            return "批次已完成，可导出报告"
        if bulk:
            received = db.execute("SELECT COUNT(*) FROM messages WHERE batch=? AND applied=1", (batch,)).fetchone()[0]
            return f"账号已一次性上传；GitHub 自行执行/重试并推送TG，本机已收回 {received} 个结果；可关闭本机后恢复同步"
        if not source:
            return "源表暂不可读取：可继续收取结果，恢复原路径后继续发送账号"
        counts = db.execute("SELECT COUNT(*) total,SUM(sent=1) delivered,SUM(applied=1) received FROM messages WHERE batch=?", (batch,)).fetchone()
        return f"同步中：已发现 {counts['total']} 个轮次，已传递 {counts['delivered'] or 0}，已收回 {counts['received'] or 0}；请保持本机在线"

    def cleanup(self, batch):
        info = self.store.db.execute("SELECT * FROM batches WHERE id=?", (batch,)).fetchone()
        if not info["done"]:
            raise ValueError("任务未结束，不能清理传递附件")
        github = GitHub(info["repo"])
        runs = [r[0] for r in self.store.db.execute("SELECT run FROM runs WHERE batch=? AND run IS NOT NULL", (batch,))]
        if self.store.db.execute("SELECT 1 FROM sqlite_master WHERE name='notification_runs'").fetchone():
            runs += [r[0] for r in self.store.db.execute("SELECT run FROM notification_runs WHERE batch=?", (batch,))]
        github.cleanup(batch, runs)
        bulk = self.store.db.execute("SELECT 1 FROM bulk_inputs WHERE batch=?", (batch,)).fetchone()
        if bulk and info["done"] != 2:
            github.delete_batch_key(batch)
            self.store.db.execute("DELETE FROM bulk_inputs WHERE batch=?", (batch,))
        self.store.db.execute("UPDATE batches SET done=2,key=? WHERE id=?", (b"", batch))
        self.store.db.commit()
