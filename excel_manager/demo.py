"""Create a fictional, clearly labelled workbook for testing the import UI."""

from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill


def create(path):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "签到汇总"
    sheet.append(["序号", "金豆数量", "2026年底到期金豆", "客编", "密码", "组别", "账号类别", "执行模式", "签到情况"])
    for row in (
        [1, 10, 0, "DEMO001A", "Fictional-Only.1", "demo", "虚构账号", "full", "签到成功"],
        [2, 20, 0, "DEMO002A", "Fictional-Only.2", "demo", "虚构账号", "full", "签到风控"],
        [3, 30, 0, "DEMO003A", "Fictional-Only.3", "demo", "虚构账号", "full", "签到成功"],
    ):
        sheet.append(row)
    for cell in sheet[1]:
        cell.fill = PatternFill("solid", fgColor="DCE6F1")
        cell.font = Font(bold=True)
        cell.alignment = Alignment(horizontal="center")
    for column in "ABCDEFGHI":
        sheet.column_dimensions[column].width = 20
    sheet.column_dimensions["E"].width = 26
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    other = workbook.create_sheet("忽略的其他表")
    other.append(["此文件为虚构演示，严禁用于真实抽奖；仅用于读取和加密模拟验证。"])
    workbook.save(path)
    workbook.close()
    return Path(path)


if __name__ == "__main__":
    target = Path(__file__).resolve().parents[1] / "示例-虚构账号.xlsx"
    create(target)
    print(target.name)
