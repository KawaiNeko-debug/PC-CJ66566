"""Windows desktop launcher. Network work is confined to one background thread."""

import json
import os
import queue
import re
import threading
import tkinter as tk
from collections import Counter
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import requests
from dotenv import load_dotenv

from .accounts import read_accounts
from .controller import Controller
from .storage import Store, now, protect


HELP = """使用流程
1. 首次在终端执行 gh auth login，登录有仓库写权限的 GitHub 账号。
2. 选择 Excel；只读“签到汇总”，按“客编/密码/签到情况”表头识别。
3. 只有精确为“签到成功”的账号可以选择；冲突或空密码会排除。
4. 输入本次账号数量，预览后启动。账号从上至下选取，自动排除已用及待确认账号。
5. 本机需保持运行并能读取源表；账号在 GitHub 托管机器登录和抽奖。
6. 关闭窗口仅停止本机传递，不取消已启动的远程操作。重启点“恢复同步”。

每号沿用周年完整流程：先抽已有次数，再最多兑换3次并抽完。
每次账号执行最多5分钟，另有环境安装和本机传递等待时间；最多3轮新机器重试。
“结果待确认”表示可能已提交兑换/抽奖，程序不会自动重抽；请人工查看活动记录。
首次导入无法推断过去或其他程序的抽奖，请用“标记已使用”排除历史已抽账号。
待确认状态不自动解锁；已部分抽奖账号也不进入新的批次。
数据库记录保存在本机用户目录，密码只从源表内存读取，不写数据库。
请保留用户目录中的 manager.sqlite3 及其关联文件，删除后无法恢复历史使用记录。
图形界面、日志不显示密码；GitHub 只上传密文。执行机器仍需要临时解密账号。
活动域名继续用 BRAND_TOKEN 配置；旧账号组工作流仍可独立使用。
GitHub 仓库继续保留已有 BRAND_TOKEN；新的入口不读取任何账号 Secret。
Telegram 可在本机设置，Token 用 Windows DPAPI 加密保存；仅本地发送报告。
"""


def state_directory():
    directory = Path(os.getenv("LOCALAPPDATA", str(Path.home()))) / "AccountLotteryManager"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


class App:
    def __init__(self, root, directory=None):
        self.root = root
        self.directory = directory or state_directory()
        self.path = self.directory / "manager.sqlite3"
        self.store = Store(self.path)
        Controller(self.store)
        self.accounts = []
        self.events = queue.Queue()
        self.stop = threading.Event()
        self.thread = None
        self.root.title("Excel 账号抽奖管理")
        self.root.geometry("1160x760")
        self.root.minsize(1080, 620)
        self.source = tk.StringVar()
        self.repo = tk.StringVar()
        self.activity = tk.StringVar(value="LAJH1")
        self.brand = tk.StringVar(value=os.getenv("BRAND_TOKEN", ""))
        self.count = tk.StringVar(value="1")
        self.status = tk.StringVar(value="请选择 Excel；源文件不会被修改")
        self.stats = tk.StringVar()
        for name, variable in (("source", self.source), ("repository", self.repo), ("brand", self.brand), ("activity", self.activity)):
            setting = self.store.db.execute("SELECT value FROM settings WHERE name=?", (name,)).fetchone()
            if setting:
                variable.set(setting[0])
        if not self.repo.get():
            try:
                import subprocess
                remote = subprocess.run(["git", "remote", "get-url", "origin"], cwd=Path(__file__).resolve().parents[1],
                                        capture_output=True, text=True, timeout=5,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()
                match = re.search(r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?$", remote)
                if match:
                    self.repo.set(match[1])
            except (OSError, subprocess.TimeoutExpired):
                pass
        frame = ttk.Frame(root, padding=14)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(1, weight=1)
        for row, label, variable in ((0, "源 Excel", self.source), (1, "GitHub 仓库 owner/repository", self.repo),
                                     (2, "域名三字母 BRAND_TOKEN", self.brand), (3, "活动码", self.activity)):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="w", pady=5)
            ttk.Entry(frame, textvariable=variable).grid(row=row, column=1, sticky="ew", padx=10)
        ttk.Button(frame, text="选择表格", command=self.choose).grid(row=0, column=2)
        ttk.Button(frame, text="读取当前活动", command=self.read_activity).grid(row=3, column=2)
        controls = ttk.Frame(frame)
        controls.grid(row=4, column=0, columnspan=3, sticky="w", pady=12)
        ttk.Label(controls, text="本次账号数").pack(side="left")
        ttk.Spinbox(controls, from_=1, to=100000, textvariable=self.count, width=8).pack(side="left", padx=8)
        buttons = [("预览批次", self.preview), ("启动 GitHub 抽奖", self.start), ("恢复同步", self.resume),
                   ("刷新状态", self.refresh), ("标记已使用", self.mark), ("导出报告", self.export),
                   ("Telegram", self.telegram_settings), ("帮助", lambda: messagebox.showinfo("使用说明", HELP))]
        for label, command in buttons:
            ttk.Button(controls, text=label, command=command).pack(side="left", padx=3)
        ttk.Label(frame, textvariable=self.stats, wraplength=1100).grid(row=5, column=0, columnspan=3, sticky="w", pady=8)
        columns = ("account", "rows", "eligibility", "state", "attempt", "prizes", "updated")
        self.table = ttk.Treeview(frame, columns=columns, show="headings", selectmode="extended")
        for name, title, width in zip(columns, ("脱敏客编", "来源行", "资格/排除原因", "使用状态", "尝试次数", "奖品", "更新时间"),
                                      (120, 80, 190, 110, 65, 220, 180)):
            self.table.heading(name, text=title)
            self.table.column(name, width=width, minwidth=55)
        self.table.grid(row=6, column=0, columnspan=3, sticky="nsew")
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.table.yview)
        scroll.grid(row=6, column=3, sticky="ns")
        self.table.configure(yscrollcommand=scroll.set)
        frame.rowconfigure(6, weight=1)
        ttk.Label(frame, textvariable=self.status, wraplength=1100).grid(row=7, column=0, columnspan=3, sticky="w", pady=8)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.after(200, self.drain)
        if self.source.get():
            self.refresh()

    def save_settings(self):
        for name, value in (("source", self.source.get()), ("repository", self.repo.get()),
                            ("activity", self.activity.get()), ("brand", self.brand.get())):
            self.store.db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (name, value))
        self.store.db.commit()

    def choose(self):
        path = filedialog.askopenfilename(filetypes=[("Excel", "*.xlsx")])
        if path:
            self.source.set(path)
            self.refresh()

    def refresh(self):
        try:
            self.accounts = read_accounts(self.source.get())
            activity = self.activity.get().strip()
            self.table.delete(*self.table.get_children())
            counts = Counter()
            for index, account in enumerate(self.accounts):
                state = self.store.state(activity, account.customer)
                counts["总数"] += 1
                counts[state] += 1
                if not account.eligible or state == "已排除":
                    counts["排除"] += 1
                if account.eligible:
                    counts["合格"] += 1
                    if state in {"未使用", "失败可重试"}:
                        counts["可选"] += 1
                stored = self.store.db.execute("SELECT * FROM accounts WHERE activity=? AND customer=?", (activity, account.customer)).fetchone()
                recent = self.store.db.execute("SELECT s.* FROM slots s JOIN batches b ON b.id=s.batch WHERE b.activity=? AND s.customer=? ORDER BY b.created DESC LIMIT 1", (activity, account.customer)).fetchone()
                result = json.loads(recent["result"] or "{}") if recent else {}
                prizes = "、".join(str(p.get("title", "")) for p in result.get("prizes", []))
                self.table.insert("", "end", iid=str(index), values=(account.masked, ",".join(map(str, account.rows)),
                    "签到成功" if account.eligible else account.reason, "已排除" if not account.eligible and state == "未使用" else state,
                    recent["attempt"] if recent else 0, prizes, stored["updated"] if stored else ""))
            self.stats.set(f"去重账号 {counts['总数']}  |  签到成功可读 {counts['合格']}  |  排除 {counts['排除']}  |  "
                f"表内已使用 {counts['已使用']}  |  未使用可选 {counts['可选']}  |  "
                f"预留/执行中 {counts['已预留'] + counts['执行中']}  |  失败 {counts['失败可重试']}  |  待确认 {counts['结果待确认']}")
            cumulative = self.store.db.execute("SELECT COUNT(*) FROM accounts WHERE activity=? AND state='已使用'", (activity,)).fetchone()[0]
            self.stats.set(self.stats.get() + f"\n本活动累计已使用账号：{cumulative}（包含此前导入的其他表格）")
            self.save_settings()
        except Exception as error:
            self.accounts = []
            self.status.set(str(error) if isinstance(error, ValueError) else "无法读取表格，请检查文件路径或占用情况")

    def preview(self):
        self.refresh()
        try:
            count = int(self.count.get())
            available = [a for a in self.accounts if a.eligible and self.store.state(self.activity.get(), a.customer) in {"未使用", "失败可重试"}]
            if count < 1 or count > len(available):
                raise ValueError(f"请输入 1 至 {len(available)} 的账号数")
            messagebox.showinfo("批次预览", f"将选 {count} 个账号，按源表顺序。\n" + "\n".join(a.masked for a in available[:min(count, 15)]))
        except ValueError as error:
            messagebox.showerror("不能选择", str(error))

    def busy(self):
        return self.thread is not None and self.thread.is_alive()

    def background(self, function):
        if self.busy():
            messagebox.showinfo("任务进行中", "请等待当前操作；同步任务可通过关闭窗口暂停本机传递")
            return
        def work():
            try:
                function()
            except Exception as error:
                text = str(error) if isinstance(error, (ValueError, RuntimeError)) else "操作失败，未输出原始错误或凭据"
                self.events.put(("status", text))
        self.thread = threading.Thread(target=work, daemon=True)
        self.thread.start()

    def read_activity(self):
        brand = self.brand.get().strip()
        if not re.fullmatch("[A-Za-z]{3}", brand):
            messagebox.showerror("配置错误", "BRAND_TOKEN 必须为三个英文字母")
            return
        def work():
            response = requests.post(f"https://www.{brand.lower()}.com/api/integral/twentieth/anniversary/ns/selectActivityConfig", json={},
                                     headers={"secretkey": "defaultKeyId".encode().hex()}, timeout=30)
            payload = response.json()
            code = payload.get("data", {}).get("lotteryActivityId", "")
            if not payload.get("success") or not re.fullmatch(r"[A-Za-z0-9_-]+", code):
                raise ValueError("无法读取当前活动码")
            self.events.put(("activity", code))
        self.background(work)

    def start(self):
        if self.busy():
            return
        self.refresh()
        try:
            count = int(self.count.get())
            if count < 1:
                raise ValueError()
        except ValueError:
            messagebox.showerror("数量错误", "本次数量必须为正整数")
            return
        if not messagebox.askyesno("启动抽奖", f"将为 {count} 个账号执行周年完整抽奖流程，可能消耗每号最多15金豆。\n继续启动 GitHub 任务？"):
            return
        source, repo, activity = self.source.get(), self.repo.get().strip(), self.activity.get().strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]+", activity):
            messagebox.showerror("活动码错误", "请先读取当前活动或填写有效活动码")
            return
        def work():
            store = Store(self.path)
            try:
                controller = Controller(store)
                batch = controller.create(source, count, repo, activity)
                self.events.put(("status", "已预留批次 " + batch[:8] + "，开始同步"))
                self.sync_loop(controller, [batch])
            finally:
                store.close()
        self.background(work)

    def resume(self):
        def work():
            store = Store(self.path)
            try:
                controller = Controller(store)
                batches = [r[0] for r in store.db.execute("SELECT id FROM batches WHERE done!=2")]
                if not batches:
                    self.events.put(("status", "没有未完成批次；已完成批次可导出报告"))
                self.sync_loop(controller, batches)
            finally:
                store.close()
        self.background(work)

    def sync_loop(self, controller, batches):
        failures = 0
        while batches and not self.stop.is_set():
            for batch in list(batches):
                try:
                    text = controller.sync(batch)
                    failures = 0
                    run_ids = [r[0] for r in controller.store.db.execute("SELECT run FROM runs WHERE batch=? AND run IS NOT NULL", (batch,))]
                    self.events.put(("status", batch[:8] + "：" + text + ("；GitHub运行 " + ", ".join(run_ids) if run_ids else "")))
                    self.events.put(("refresh", None))
                    row = controller.store.db.execute("SELECT done FROM batches WHERE id=?", (batch,)).fetchone()
                    if row[0]:
                        path = export_batch(controller.store, batch, self.directory / "reports")
                        self.events.put(("status", "报告已保存：" + str(path)))
                        controller.cleanup(batch)
                        batches.remove(batch)
                except Exception:
                    failures += 1
                    self.events.put(("status", "网络同步暂未完成，保留账号预留状态，稍后自动重连"))
            self.stop.wait(min(60, 12 + failures * 5))

    def drain(self):
        while not self.events.empty():
            kind, value = self.events.get_nowait()
            if kind == "status":
                self.status.set(value)
            elif kind == "refresh":
                self.refresh()
            elif kind == "activity":
                self.activity.set(value)
                self.refresh()
        if not self.stop.is_set():
            self.root.after(250, self.drain)

    def mark(self):
        selected = self.table.selection()
        if not selected:
            return
        if not messagebox.askyesno("历史记录", f"将选中的 {len(selected)} 个账号标记为当前活动已使用？"):
            return
        try:
            for item in selected:
                self.store.manual_used(self.activity.get(), self.accounts[int(item)].customer)
            self.refresh()
        except ValueError as error:
            messagebox.showerror("不能修改", str(error))

    def export(self):
        row = self.store.db.execute("SELECT id FROM batches ORDER BY created DESC LIMIT 1").fetchone()
        if not row:
            messagebox.showinfo("没有结果", "请先运行一个批次")
            return
        directory = filedialog.askdirectory()
        if directory:
            try:
                path = export_batch(self.store, row[0], Path(directory), send=False)
                self.status.set("报告已保存：" + str(path))
            except Exception:
                self.status.set("导出失败，请检查文件是否被 Excel 占用")

    def telegram_settings(self):
        dialog = tk.Toplevel(self.root)
        dialog.title("本机 Telegram 配置（可选）")
        token, chat = tk.StringVar(), tk.StringVar()
        for index, (label, value) in enumerate((("Bot Token", token), ("Chat ID", chat))):
            ttk.Label(dialog, text=label).grid(row=index, column=0, padx=10, pady=8)
            ttk.Entry(dialog, textvariable=value, show="*" if index == 0 else "", width=48).grid(row=index, column=1)
        def save():
            payload = json.dumps({"token": token.get().strip(), "chat": chat.get().strip()}).encode()
            self.store.db.execute("INSERT OR REPLACE INTO settings VALUES('telegram',?)", (protect(payload),))
            self.store.db.commit()
            dialog.destroy()
        ttk.Button(dialog, text="保存/留空禁用", command=save).grid(row=2, column=1, pady=10)

    def close(self):
        if self.busy() and not messagebox.askyesno("暂停本机同步", "远程已发出的操作仍可能完成；下次打开需恢复同步。关闭窗口？"):
            return
        self.stop.set()
        self.store.close()
        self.root.destroy()


def export_batch(store, batch, directory, send=True):
    from report import build_telegram_summary, send_telegram_document, send_telegram_message, write_xlsx
    from openpyxl import load_workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    directory.mkdir(parents=True, exist_ok=True)
    info = store.db.execute("SELECT * FROM batches WHERE id=?", (batch,)).fetchone()
    rows = []
    ledger = []
    for slot in store.db.execute("SELECT * FROM slots WHERE batch=? ORDER BY slot", (batch,)):
        result = json.loads(slot["result"] or "{}")
        state = store.state(info["activity"], slot["customer"])
        result.update(account_index=slot["slot"], customer_code=slot["customer"],
                      masked_username=slot["customer"][:3] + "****" + slot["customer"][-3:],
                      retry_count=max(0, slot["attempt"] - 1))
        if not result.get("success"):
            result["detail"] = f"已重试 {result['retry_count']} 次；{result.get('detail') or state}"
        rows.append(result)
    for account in store.db.execute("SELECT * FROM accounts WHERE activity=? ORDER BY customer", (info["activity"],)):
        ledger.append((account["customer"], account["state"], account["updated"], "人工标记" if account["manual"] else "程序记录"))
    path = directory / f"lottery-{batch[:8]}-{now()[:10]}.xlsx"
    write_xlsx(path, rows)
    workbook = load_workbook(path)
    sheet = workbook.create_sheet("累计使用记录")
    sheet.append(["客编", "使用状态", "更新时间", "记录来源"])
    for values in ledger:
        sheet.append(values)
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="305496")
        cell.alignment = Alignment(horizontal="center")
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    for column, width in (("A", 22), ("B", 18), ("C", 30), ("D", 18)):
        sheet.column_dimensions[column].width = width
    workbook.save(path)
    workbook.close()
    if send and not info["reported"]:
        setting = store.db.execute("SELECT value FROM settings WHERE name='telegram'").fetchone()
        if setting:
            value = json.loads(protect(setting[0], decrypt=True))
            if value["token"] and value["chat"]:
                previous = {name: os.environ.get(name) for name in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")}
                try:
                    os.environ.update(TELEGRAM_BOT_TOKEN=value["token"], TELEGRAM_CHAT_ID=value["chat"])
                    import contextlib
                    import io
                    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                        sent = send_telegram_message(build_telegram_summary(rows))
                        sent = send_telegram_document(path) and sent
                    if sent:
                        store.db.execute("UPDATE batches SET reported=1 WHERE id=?", (batch,))
                        store.db.commit()
                finally:
                    for name, item in previous.items():
                        if item is None:
                            os.environ.pop(name, None)
                        else:
                            os.environ[name] = item
    return path


def main():
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
