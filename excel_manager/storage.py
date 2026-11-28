"""Transactional local state. No passwords or live session tokens are persisted."""

import ctypes
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone


def now():
    return datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds")


def protect(value, decrypt=False):
    if os.name != "nt":
        raise RuntimeError("本地私钥保护需要 Windows DPAPI")

    class Blob(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    buffer = ctypes.create_string_buffer(value)
    source = Blob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output = Blob()
    crypt = ctypes.windll.crypt32
    if decrypt:
        ok = crypt.CryptUnprotectData(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output))
    else:
        ok = crypt.CryptProtectData(ctypes.byref(source), "Batch key", None, None, None, 1, ctypes.byref(output))
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(output.data, output.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(output.data, ctypes.c_void_p))


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS accounts (
                activity TEXT, customer TEXT, state TEXT, updated TEXT, manual INTEGER DEFAULT 0,
                PRIMARY KEY(activity,customer));
            CREATE TABLE IF NOT EXISTS batches (
                id TEXT PRIMARY KEY, activity TEXT, source TEXT, repo TEXT, sha TEXT,
                key BLOB, public_key TEXT, created TEXT, done INTEGER DEFAULT 0,
                owner TEXT, heartbeat REAL DEFAULT 0, reported INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS slots (
                batch TEXT, slot INTEGER, customer TEXT, source_rows TEXT, run TEXT,
                attempt INTEGER DEFAULT 0, result TEXT, ticket TEXT,
                delivered INTEGER DEFAULT 0, PRIMARY KEY(batch,slot));
            CREATE TABLE IF NOT EXISTS events (
                time TEXT, activity TEXT, customer TEXT, action TEXT);
            CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value BLOB);
        """)

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def state(self, activity, customer):
        row = self.db.execute("SELECT state FROM accounts WHERE activity=? AND customer=?", (activity, customer)).fetchone()
        return row[0] if row else "未使用"

    def reserve(self, activity, source, repo, sha, accounts, count, key, public_key):
        if count < 1:
            raise ValueError("本次账号数必须为正整数")
        batch = uuid.uuid4().hex
        with self.transaction():
            available = [a for a in accounts if a.eligible and self.state(activity, a.customer) in {"未使用", "失败可重试"}]
            if len(available) < count:
                raise ValueError(f"可选择账号不足：需要 {count}，仅有 {len(available)}")
            selected = available[:count]
            self.db.execute("INSERT INTO batches(id,activity,source,repo,sha,key,public_key,created) VALUES(?,?,?,?,?,?,?,?)",
                            (batch, activity, str(source), repo, sha, key, public_key, now()))
            for slot, account in enumerate(selected, 1):
                self.db.execute("INSERT INTO accounts VALUES(?,?,?,?,0) ON CONFLICT(activity,customer) DO UPDATE SET state=excluded.state,updated=excluded.updated",
                                (activity, account.customer, "已预留", now()))
                self.db.execute("INSERT INTO slots(batch,slot,customer,source_rows) VALUES(?,?,?,?)",
                                (batch, slot, account.customer, json.dumps(account.rows)))
        return batch

    def manual_used(self, activity, customer):
        with self.transaction():
            if self.state(activity, customer) in {"已预留", "执行中", "结果待确认"}:
                raise ValueError("该账号有执行中或待确认任务，请先处理原任务")
            self.db.execute("INSERT INTO accounts VALUES(?,?,?,?,1) ON CONFLICT(activity,customer) DO UPDATE SET state=excluded.state,updated=excluded.updated,manual=1",
                            (activity, customer, "已使用", now()))
            self.db.execute("INSERT INTO events VALUES(?,?,?,?)", (now(), activity, customer, "人工标记已使用"))

    def apply(self, batch, slot, attempt, result):
        with self.transaction():
            row = self.db.execute("SELECT * FROM slots WHERE batch=? AND slot=?", (batch, slot)).fetchone()
            activity = self.db.execute("SELECT activity FROM batches WHERE id=?", (batch,)).fetchone()[0]
            if not row or attempt < row["attempt"]:
                return
            if result.get("activity_code") and result["activity_code"] != activity:
                raise ValueError("结果活动码与批次不一致")
            previous = json.loads(row["result"] or "{}")
            # Each attempt contains the cumulative confirmed progress handed to it.
            if previous.get("draw_count", 0) > result.get("draw_count", 0):
                result = dict(previous, uncertain=result.get("uncertain", False), detail=result.get("detail", ""))
            if result.get("uncertain"):
                state = "结果待确认"
            elif result.get("draw_count", 0) > 0:
                state = "已使用"
            elif result.get("success"):
                state = "已排除"  # No confirmed draw and no remaining entitlement.
            else:
                state = "执行中"
            self.db.execute("UPDATE slots SET attempt=?,result=? WHERE batch=? AND slot=?",
                            (attempt, json.dumps(result, ensure_ascii=False), batch, slot))
            self.db.execute("UPDATE accounts SET state=?,updated=? WHERE activity=? AND customer=?",
                            (state, now(), activity, row["customer"]))

    def finish(self, batch):
        with self.transaction():
            activity = self.db.execute("SELECT activity FROM batches WHERE id=?", (batch,)).fetchone()[0]
            for row in self.db.execute("SELECT * FROM slots WHERE batch=?", (batch,)).fetchall():
                result = json.loads(row["result"] or "{}")
                state = self.state(activity, row["customer"])
                if state == "执行中" or state == "已预留":
                    # Delivered credentials without a returned result are never made available again.
                    delivered = self.db.execute("SELECT delivered FROM slots WHERE batch=? AND slot=?", (batch, row["slot"])).fetchone()[0]
                    state = "结果待确认" if delivered else "失败可重试"
                    if result and not result.get("uncertain"):
                        state = "失败可重试" if not result.get("draw_count") else "已使用"
                    self.db.execute("UPDATE accounts SET state=?,updated=? WHERE activity=? AND customer=?", (state, now(), activity, row["customer"]))
            self.db.execute("UPDATE batches SET done=1 WHERE id=?", (batch,))

    def close(self):
        self.db.close()
