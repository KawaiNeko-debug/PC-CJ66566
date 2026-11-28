"""Read exactly one worksheet; passwords stay in memory and are never displayed."""

from dataclasses import dataclass, field
from pathlib import Path
import re

from openpyxl import load_workbook


@dataclass
class Account:
    customer: str
    password: str = field(repr=False)
    rows: list[int] = field(default_factory=list)
    eligible: bool = False
    reason: str = ""

    @property
    def masked(self):
        return self.customer[:3] + "****" + self.customer[-3:] if len(self.customer) > 6 else "****"


def read_accounts(path):
    if Path(path).suffix.lower() != ".xlsx":
        raise ValueError("请选择 .xlsx 文件")
    workbook = load_workbook(path, read_only=True, data_only=False, keep_links=False)
    try:
        if "签到汇总" not in workbook.sheetnames:
            raise ValueError("找不到工作表“签到汇总”，未读取其他工作表")
        sheet = workbook["签到汇总"]
        iterator = sheet.iter_rows()
        header = next(iterator, ())
        names = [str(cell.value or "").strip() for cell in header]
        needed = ("客编", "密码", "签到情况")
        if any(names.count(name) != 1 for name in needed):
            raise ValueError("第一行必须各有一个“客编”“密码”“签到情况”表头")
        positions = [names.index(name) for name in needed]
        grouped = {}
        for number, cells in enumerate(iterator, 2):
            chosen = [cells[p] for p in positions]
            if not any(cell.value is not None for cell in chosen):
                continue
            customer, password, status = [cell.value for cell in chosen]
            if not isinstance(customer, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", customer.strip()):
                raise ValueError(f"第 {number} 行客编必须为字母数字组成的非空文本")
            customer = customer.strip().upper()
            bad_formula = any(cell.data_type == "f" for cell in chosen)
            password = password if isinstance(password, str) else ""
            status = str(status or "").strip()
            grouped.setdefault(customer, []).append((number, password, status, bad_formula))
        result = []
        for customer, values in grouped.items():
            rows = [v[0] for v in values]
            passwords = {v[1] for v in values}
            statuses = {v[2] for v in values}
            reason = ""
            if any(v[3] for v in values):
                reason = "凭据或签到状态不可使用公式"
            elif len(passwords) != 1 or len(statuses) != 1:
                reason = "重复客编的密码或签到状态冲突"
            elif statuses != {"签到成功"}:
                reason = "非签到成功，不参与"
            elif not next(iter(passwords)).strip():
                reason = "密码为空"
            result.append(Account(customer, values[0][1], rows, not reason, reason))
        return result
    finally:
        workbook.close()
