"""生成真实形态的投递样例（收费科离线导出长什么样，这里就长什么样）。

产物：

* ``admission_A.xlsx`` —— 主样例：费用明细 / 医嘱 / 护理执行三个 sheet，
  故意带上真实导出里常见的毛病：
  分页导出造成的**重复表头**、一行**金额为空**、一行**必填列缺值**、
  **生僻字**项目名（GB18030 收录、GBK 不收录）、**跨自然日执行**、
  一笔**同项目多医嘱**导致的多解、一处**计费方式为空**。
* ``broken/admission_B_broken.xlsx`` —— 缺必需列的坏样例，供失败路径测试用。

跑法：``python tests/fixtures/build_fixture.py``（可重复执行，结果一致）。

注意：这是**样例数据**，不是金标准。判定 truth 来自任务 4 的人工标注
（``tests/gold/``）；本文件只供竖切回放、失败路径与后续压力集使用。
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from openpyxl import Workbook

HERE = Path(__file__).resolve().parent
EXCEL_EPOCH = datetime(1899, 12, 30)

ADMISSION_NO = "ZY20260312001"

#: HIS 项目目录里由扫描件录入产生的生僻字：GB18030 能编码，GBK 不能
RARE_CHAR = "𤭢"

FEE_HEADER = ["费用行号", "住院号", "项目编码", "项目名称", "金额", "计费方式", "发生时间", "费用类别14", "医嘱号"]
ORDER_HEADER = ["医嘱号", "住院号", "项目编码", "医嘱内容", "开立时间", "医嘱科室"]
EXEC_HEADER = ["执行号", "医嘱号", "执行时间", "执行护士", "执行科室", "执行结果"]


def _serial(moment: datetime) -> float:
    """Excel 日期序列号（部分导出把时间写成数字）。"""
    return (moment - EXCEL_EPOCH).total_seconds() / 86400.0


def _fee_rows() -> list:
    return [
        ["F001", ADMISSION_NO, "0301001", "静脉输液（含药物配置）", 12.50, "按次", datetime(2026, 3, 12, 9, 20), "11", "O20260312001"],
        ["F002", ADMISSION_NO, "0302005", "血常规检查", 25.00, "按次", "2026-03-12 10:05", "08", "O20260312002"],
        ["F003", ADMISSION_NO, "0303009", "一次性注射器", 3.20, "按量", _serial(datetime(2026, 3, 12, 11, 40)), "07", "O20260312003"],
        list(FEE_HEADER),  # 分页导出重复的表头
        ["F004", ADMISSION_NO, "0304002", "床位费", 45.00, "按日", datetime(2026, 3, 12, 0, 0), "01", "O20260312004"],
        ["F005", ADMISSION_NO, "0305008", f"{RARE_CHAR}口腔护理液（特殊配方）", 15.00, "按次", datetime(2026, 3, 13, 8, 10), "09", "O20260312005"],
        ["F006", ADMISSION_NO, "0306001", "雾化吸入", 18.00, None, datetime(2026, 3, 13, 9, 0), "09", "O20260312006"],
        ["F007", ADMISSION_NO, "0307003", "生命体征监测", 6.00, "按日", datetime(2026, 3, 13, 0, 0), "12", None],
        ["F008", ADMISSION_NO, "0308006", "导尿管留置", 30.00, "按日", datetime(2026, 3, 13, 0, 0), "10", "O20260312008"],
        ["F009", ADMISSION_NO, "0308006", "导尿管留置", 30.00, "按日", datetime(2026, 3, 14, 0, 0), "10", None],
        ["F010", ADMISSION_NO, "0309002", "肌肉注射", 6.50, "按次", datetime(2026, 3, 14, 9, 30), "07", None],
        # 脏行一：金额为空
        ["F011", ADMISSION_NO, "0310001", "微量泵泵入", None, "按次", datetime(2026, 3, 14, 15, 0), "07", "O20260312011"],
        # 脏行二：必填列缺值（项目名称为空）
        ["F012", ADMISSION_NO, "0311002", None, 20.00, "按次", datetime(2026, 3, 14, 16, 0), "07", None],
    ]


def _order_rows() -> list:
    return [
        ["O20260312001", ADMISSION_NO, "0301001", "静脉输液（含药物配置），按次", datetime(2026, 3, 12, 8, 30), "呼吸内科"],
        ["O20260312002", ADMISSION_NO, "0302005", "血常规检查，按次", datetime(2026, 3, 12, 8, 50), "检验科"],
        ["O20260312003", ADMISSION_NO, "0303009", "一次性注射器（低值耗材），按量", datetime(2026, 3, 12, 9, 0), "呼吸内科"],
        list(ORDER_HEADER),  # 分页导出重复的表头
        ["O20260312004", ADMISSION_NO, "0304002", "床位费（普通病房），按日", datetime(2026, 3, 11, 22, 0), "呼吸内科"],
        ["O20260312005", ADMISSION_NO, "0305008", "特殊口腔护理，按次", datetime(2026, 3, 12, 22, 50), "呼吸内科"],
        ["O20260312006", ADMISSION_NO, "0306001", "雾化吸入，按次", datetime(2026, 3, 13, 8, 30), "呼吸内科"],
        ["O20260312007", ADMISSION_NO, "0307003", "生命体征监测，按日", datetime(2026, 3, 12, 21, 0), "呼吸内科"],
        ["O20260312008", ADMISSION_NO, "0308006", "导尿管留置，按日", datetime(2026, 3, 12, 21, 30), "泌尿外科"],
        ["O20260312009", ADMISSION_NO, "0308006", "导尿管留置，按日", datetime(2026, 3, 13, 8, 0), "泌尿外科"],
        ["O20260312010", ADMISSION_NO, "0309002", "肌肉注射，按次", datetime(2026, 3, 14, 9, 0), "呼吸内科"],
        ["O20260312011", ADMISSION_NO, "0310001", "微量泵泵入，按次", datetime(2026, 3, 14, 14, 30), "呼吸内科"],
    ]


def _exec_rows() -> list:
    return [
        ["E20260312001", "O20260312001", datetime(2026, 3, 12, 9, 18), "张护士", "呼吸内科", "已执行"],
        ["E20260312002", "O20260312003", datetime(2026, 3, 12, 11, 38), "李护士", "呼吸内科", "已执行"],
        # 跨自然日执行：医嘱 03-12 22:50 开立，执行在 03-13 00:20
        ["E20260312003", "O20260312005", datetime(2026, 3, 13, 0, 20), "张护士", "呼吸内科", "已执行"],
        ["E20260312004", "O20260312006", datetime(2026, 3, 13, 8, 58), "李护士", "呼吸内科", "已执行"],
        ["E20260312005", "O20260312007", datetime(2026, 3, 13, 0, 5), "王护士", "呼吸内科", "已执行"],
        ["E20260312006", "O20260312008", datetime(2026, 3, 12, 22, 10), "赵护士", "泌尿外科", "已执行"],
        ["E20260312007", "O20260312009", datetime(2026, 3, 13, 9, 30), "赵护士", "泌尿外科", "已执行"],
        ["E20260312008", "O20260312010", datetime(2026, 3, 14, 9, 28), "王护士", "呼吸内科", "已执行"],
        ["E20260312009", "O20260312011", datetime(2026, 3, 14, 14, 50), "李护士", "呼吸内科", "已执行"],
    ]


def build_main_fixture(path: Path) -> None:
    workbook = Workbook()
    fee_sheet = workbook.active
    fee_sheet.title = "费用明细"
    fee_sheet.append(FEE_HEADER)
    for row in _fee_rows():
        fee_sheet.append(row)

    order_sheet = workbook.create_sheet("医嘱")
    order_sheet.append(ORDER_HEADER)
    for row in _order_rows():
        order_sheet.append(row)

    exec_sheet = workbook.create_sheet("护理执行")
    exec_sheet.append(EXEC_HEADER)
    for row in _exec_rows():
        exec_sheet.append(row)

    path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(path)


def build_broken_fixture(path: Path) -> None:
    """费用明细缺「金额」列 —— 用于失败路径：缺必需列必须报错，不静默补空。"""
    workbook = Workbook()
    fee_sheet = workbook.active
    fee_sheet.title = "费用明细"
    fee_sheet.append([c for c in FEE_HEADER if c != "金额"])
    fee_sheet.append(["F900", ADMISSION_NO, "0301001", "静脉输液（含药物配置）", "按次", datetime(2026, 3, 12, 9, 20), "11", "O20260312001"])

    order_sheet = workbook.create_sheet("医嘱")
    order_sheet.append(ORDER_HEADER)
    for row in _order_rows():
        order_sheet.append(row)

    exec_sheet = workbook.create_sheet("护理执行")
    exec_sheet.append(EXEC_HEADER)
    for row in _exec_rows():
        exec_sheet.append(row)

    path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(path)


def main() -> None:
    # 生僻字自检：GB18030 必须能编（投递文件常见 GB18030 编码），GBK 编不了（这才是坑）
    RARE_CHAR.encode("gb18030")
    try:
        RARE_CHAR.encode("gbk")
    except UnicodeEncodeError:
        pass
    else:  # pragma: no cover - 自检提示
        raise SystemExit("生僻字自检失败：期望 GBK 编不了")

    main_path = HERE / "admission_A.xlsx"
    broken_path = HERE / "broken" / "admission_B_broken.xlsx"
    build_main_fixture(main_path)
    build_broken_fixture(broken_path)
    print(f"已生成 {main_path}")
    print(f"已生成 {broken_path}")


if __name__ == "__main__":
    main()
