"""取数适配层 · 形态一（投递文件 xlsx / csv）验收。

覆盖任务 6 的六个要点：

* **端口**：xlsx 与 csv 两个适配器实现同一个 ``FeeDataAdapter`` 端口，
  产出同一个内部结构 ``AdapterResult``（四类实体 + 脏数据区 + 结构说明）；
* **xlsx 真实脏形态**：多 sheet、**两行合并表头**、**合并单元格**、
  Excel 日期序列号、空值与脏行；
* **csv 真实脏形态**：UTF-8 与 **GB18030** 自动探测、**生僻字**、
  **超长字段**、**列数不齐**；
* **失败路径四类各有断言**：编码错、缺列、脏行、合并表头；
* **脏行隔离**：带 HIS 行号与原因，**不进实体列表**（也就是不进索引）；
* **两条路一致**：同源数据走 xlsx 与 csv，产出逐字段相等的实体
  —— 这是任务 17 三路 conformance 的地基。
"""

from __future__ import annotations

import csv
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Sequence

import pytest
from openpyxl import Workbook

from inpatient_fee_explain.adapters import (
    AdapterResult,
    DropFileFormatError,
    EncodingError,
    FeeDataAdapter,
    ErrorCode,
)
from inpatient_fee_explain.adapters.base import EXCEL_EPOCH, detect_encoding
from inpatient_fee_explain.adapters.dropfile import DropFileAdapter, read_sample_workbook
from inpatient_fee_explain.adapters.dropfile_csv import CsvDropFileAdapter, read_csv_file

ADMISSION_NO = "ZY20260312001"

#: HIS 项目目录里由扫描件录入产生的生僻字：GB18030 能编码，GBK 不能
RARE_CHAR = "𤭢"

FEE_HEADER = [
    "费用行号",
    "住院号",
    "项目编码",
    "项目名称",
    "金额",
    "计费方式",
    "发生时间",
    "费用类别14",
    "医嘱号",
]
ORDER_HEADER = ["医嘱号", "住院号", "项目编码", "医嘱内容", "开立时间", "医嘱科室"]
EXEC_HEADER = ["执行号", "医嘱号", "执行时间", "执行护士", "执行科室", "执行结果"]
NOTE_HEADER = ["文书号", "住院号", "文书类型", "文书内容", "文书时间", "作者"]

FEE_ROWS: List[List[Any]] = [
    [
        "F001",
        ADMISSION_NO,
        "0301001",
        "静脉输液（含药物配置）",
        12.50,
        "按次",
        datetime(2026, 3, 12, 9, 20),
        "11",
        "O20260312001",
    ],
    [
        "F002",
        ADMISSION_NO,
        "0302005",
        "血常规检查",
        25.00,
        "按次",
        "2026-03-12 10:05",
        "08",
        "O20260312002",
    ],
]
ORDER_ROWS: List[List[Any]] = [
    [
        "O20260312001",
        ADMISSION_NO,
        "0301001",
        "静脉输液（含药物配置），按次",
        datetime(2026, 3, 12, 8, 30),
        "呼吸内科",
    ],
    [
        "O20260312002",
        ADMISSION_NO,
        "0302005",
        "血常规检查，按次",
        "2026-03-12 08:50",
        "检验科",
    ],
]
EXEC_ROWS: List[List[Any]] = [
    [
        "E20260312001",
        "O20260312001",
        datetime(2026, 3, 12, 9, 18),
        "张护士",
        "呼吸内科",
        "已执行",
    ],
    [
        "E20260312002",
        "O20260312002",
        "2026-03-12 10:03",
        "李护士",
        "检验科",
        "已执行",
    ],
]
NOTE_ROWS: List[List[Any]] = [
    [
        "N20260312001",
        ADMISSION_NO,
        "首次病程记录",
        "患者神志清楚，予静脉输液治疗。",
        datetime(2026, 3, 12, 9, 30),
        "王医生",
    ],
    [
        "N20260312002",
        ADMISSION_NO,
        "日常病程记录",
        f"口腔护理使用{RARE_CHAR}配方护理液。",
        "2026-03-13 08:00",
        "王医生",
    ],
]


# ---------------------------------------------------------------------------
# 造样例
# ---------------------------------------------------------------------------


def _write_workbook(
    path: Path,
    *,
    merged_header: bool = False,
    merged_cells: bool = False,
    with_notes: bool = True,
    dirty: bool = False,
    fee_header: Sequence[str] = FEE_HEADER,
    fee_rows: Sequence[Sequence[Any]] = None,  # type: ignore[assignment]
) -> Path:
    """造一份 xlsx 投递文件。"""
    workbook = Workbook()

    if merged_header:
        # 两行合并表头：第 1 行是分组名（横跨两列合并），第 2 行才是子列名
        fee_sheet = workbook.active
        fee_sheet.title = "费用明细"
        fee_sheet.append(["费用行号", "住院号", "项目信息", None, "金额", "发生时间"])
        fee_sheet.append([None, None, "项目编码", "项目名称", None, None])
        fee_sheet.append(
            ["F001", ADMISSION_NO, "0301001", "静脉输液（含药物配置）", 12.50, "2026-03-12 09:20"]
        )
        fee_sheet.merge_cells("C1:D1")
    else:
        fee_sheet = workbook.active
        fee_sheet.title = "费用明细"
        fee_sheet.append(list(fee_header))
        for row in (FEE_ROWS if fee_rows is None else fee_rows):
            fee_sheet.append(list(row))
        if merged_cells:
            # 住院号跨 3 行合并：Excel 读进来只有左上角（B4）有值
            fee_sheet.append(["F003", ADMISSION_NO, "0303009", "一次性注射器", 3.20, "按量", "2026-03-12 11:40", "07", "O20260312003"])
            fee_sheet.append(["F004", None, "0303009", "一次性注射器", 3.20, "按量", "2026-03-12 11:50", "07", "O20260312003"])
            fee_sheet.append(["F005", None, "0303009", "一次性注射器", 3.20, "按量", "2026-03-12 11:55", "07", "O20260312003"])
            first_data_row = len(FEE_ROWS) + 2
            fee_sheet.merge_cells(
                start_row=first_data_row,
                start_column=2,
                end_row=first_data_row + 2,
                end_column=2,
            )
        if dirty:
            # 金额为空
            fee_sheet.append(["F900", ADMISSION_NO, "0310001", "微量泵泵入", None, "按次", "2026-03-14 15:00", "07", "O20260312011"])
            # 必填列缺值（项目名称为空）
            fee_sheet.append(["F901", ADMISSION_NO, "0311002", None, 20.00, "按次", "2026-03-14 16:00", "07", None])

    order_sheet = workbook.create_sheet("医嘱")
    order_sheet.append(ORDER_HEADER)
    for row in ORDER_ROWS:
        order_sheet.append(row)

    exec_sheet = workbook.create_sheet("护理执行")
    exec_sheet.append(EXEC_HEADER)
    for row in EXEC_ROWS:
        exec_sheet.append(row)

    if with_notes:
        note_sheet = workbook.create_sheet("病历文书")
        note_sheet.append(NOTE_HEADER)
        for row in NOTE_ROWS:
            note_sheet.append(row)

    path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(path)
    return path


def _write_csv(
    path: Path,
    header: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    encoding: str = "utf-8",
) -> Path:
    """造一份 csv 投递文件（可指定 GB18030）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding=encoding, newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(list(header))
        for row in rows:
            writer.writerow(["" if cell is None else cell for cell in row])
    return path


# ---------------------------------------------------------------------------
# 端口与内部结构
# ---------------------------------------------------------------------------


def test_both_adapters_implement_the_same_port(tmp_path) -> None:
    xlsx = _write_workbook(tmp_path / "a.xlsx")
    csv_path = _write_csv(tmp_path / "b.csv", FEE_HEADER, FEE_ROWS)

    xlsx_adapter = DropFileAdapter(xlsx)
    csv_adapter = CsvDropFileAdapter(csv_path)
    assert isinstance(xlsx_adapter, FeeDataAdapter)
    assert isinstance(csv_adapter, FeeDataAdapter)
    assert "xlsx" in xlsx_adapter.describe()
    assert "csv" in csv_adapter.describe()

    xlsx_result = xlsx_adapter.fetch()
    csv_result = csv_adapter.fetch()
    assert isinstance(xlsx_result, AdapterResult)
    assert isinstance(csv_result, AdapterResult)
    # 同一份数据，两个形态产出的实体条数一致
    assert xlsx_result.counts()["fee"] == csv_result.counts()["fee"] == 2


def test_adapter_result_carries_four_entity_kinds(tmp_path) -> None:
    path = _write_workbook(tmp_path / "a.xlsx")
    result = read_sample_workbook(path)
    counts = result.counts()
    assert counts == {"fee": 2, "order": 2, "execution": 2, "note": 2}
    assert result.is_clean is True
    assert set(result.entities) == {"fee", "order", "execution", "note"}


# ---------------------------------------------------------------------------
# xlsx：合并表头 / 合并单元格 / 脏行
# ---------------------------------------------------------------------------


def test_merged_two_row_header_is_recognised(tmp_path) -> None:
    """两行合并表头：分组名 + 子列名，按子列名照样认得出列。"""
    path = _write_workbook(tmp_path / "merged_header.xlsx", merged_header=True)
    result = read_sample_workbook(path)

    assert len(result.fee_lines) == 1
    fee = result.fee_lines[0]
    assert fee.item_code == "0301001"
    assert fee.item_name == "静脉输液（含药物配置）"
    assert fee.amount == Decimal("12.50")
    assert fee.source_row_ref == "费用明细!3"
    assert any(note.issue == "合并表头已识别" for note in result.structural_notes)


def test_merged_cells_are_filled_across_rows(tmp_path) -> None:
    """住院号跨 3 行合并：不能读丢，否则三条费用全都成脏行。"""
    path = _write_workbook(tmp_path / "merged_cells.xlsx", merged_cells=True)
    result = read_sample_workbook(path)

    assert len(result.fee_lines) == 5
    assert [fee.fee_line_id for fee in result.fee_lines[-3:]] == ["F003", "F004", "F005"]
    assert all(fee.admission_no == ADMISSION_NO for fee in result.fee_lines[-3:])
    assert result.dirty_rows == []


def test_dirty_rows_are_isolated_with_row_number_and_reason(tmp_path) -> None:
    path = _write_workbook(tmp_path / "dirty.xlsx", dirty=True)
    result = read_sample_workbook(path)

    reasons = {row.source_row_ref: row.reason for row in result.dirty_rows}
    assert "金额为空" in reasons.values()
    assert any(reason.startswith("缺列：") for reason in reasons.values())
    # 每条脏行都带 HIS 行号
    assert all(row.source_row_ref.startswith("费用明细!") for row in result.dirty_rows)
    # 脏行不进实体列表（也就是不进索引）
    assert all(fee.fee_line_id not in {"F900", "F901"} for fee in result.fee_lines)
    assert result.is_clean is False


def test_missing_required_column_raises_with_missing_list(tmp_path) -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "费用明细"
    sheet.append([column for column in FEE_HEADER if column != "金额"])
    sheet.append(["F001", ADMISSION_NO, "0301001", "静脉输液", "按次", "2026-03-12 09:20"])
    path = tmp_path / "broken.xlsx"
    workbook.save(path)

    with pytest.raises(DropFileFormatError) as excinfo:
        read_sample_workbook(path)
    assert "金额" in excinfo.value.missing
    assert excinfo.value.code == ErrorCode.SCHEMA_ERROR


def test_excel_serial_and_text_timestamps_both_parse(tmp_path) -> None:
    """Excel 日期序列号与文本时间都要认。"""
    serial = (datetime(2026, 3, 12, 9, 20) - EXCEL_EPOCH).total_seconds() / 86400.0
    rows = [
        ["F001", ADMISSION_NO, "0301001", "静脉输液", 12.5, "按次", serial, "11", None],
        ["F002", ADMISSION_NO, "0302005", "血常规", 25.0, "按次", "2026-03-12 10:05", "08", None],
    ]
    path = _write_workbook(tmp_path / "serial.xlsx", fee_rows=rows)

    result = read_sample_workbook(path)
    by_id = {fee.fee_line_id: fee for fee in result.fee_lines}
    assert by_id["F001"].occurred_at.strftime("%Y-%m-%d %H:%M") == "2026-03-12 09:20"
    assert by_id["F002"].occurred_at.strftime("%Y-%m-%d %H:%M") == "2026-03-12 10:05"


def test_missing_optional_sheet_is_noted_but_not_fatal(tmp_path) -> None:
    path = _write_workbook(tmp_path / "no_notes.xlsx", with_notes=False)
    result = read_sample_workbook(path)
    assert result.notes == []
    assert any(note.issue == "缺可选 sheet" for note in result.structural_notes)
    assert len(result.fee_lines) == 2


# ---------------------------------------------------------------------------
# csv：编码探测 / 生僻字 / 超长字段 / 列数不齐
# ---------------------------------------------------------------------------


def test_csv_utf8_is_detected(tmp_path) -> None:
    path = _write_csv(tmp_path / "utf8.csv", FEE_HEADER, FEE_ROWS, encoding="utf-8")
    encoding, reason = detect_encoding(path.read_bytes())
    assert encoding == "utf-8"
    assert "UTF-8" in reason

    result = read_csv_file(path)
    assert len(result.fee_lines) == 2
    assert result.fee_lines[0].amount == Decimal("12.50")


def test_csv_gb18030_is_detected_and_rare_character_survives(tmp_path) -> None:
    """老 HIS 导出的 GB18030 csv：生僻字必须原样读出来，不能炸也不能丢。"""
    rows = [
        [
            "F001",
            ADMISSION_NO,
            "0305008",
            f"{RARE_CHAR}口腔护理液（特殊配方）",
            15.00,
            "按次",
            "2026-03-13 08:10",
            "09",
            "O20260312005",
        ]
    ]
    path = _write_csv(tmp_path / "gb18030.csv", FEE_HEADER, rows, encoding="gb18030")

    encoding, reason = detect_encoding(path.read_bytes())
    assert encoding == "gb18030"
    assert "GB18030" in reason

    result = read_csv_file(path)
    assert len(result.fee_lines) == 1
    assert RARE_CHAR in result.fee_lines[0].item_name


def test_csv_unknown_encoding_raises_encoding_error(tmp_path) -> None:
    """UTF-8 与 GB18030 都解不开 → 报编码错，不猜、不静默吞字节。"""
    path = tmp_path / "broken_bytes.csv"
    path.write_bytes(b"\x80\x81\xfe\xff,1,2\n")

    with pytest.raises(EncodingError) as excinfo:
        read_csv_file(path)
    assert excinfo.value.code == ErrorCode.ENCODING_ERROR
    assert "编码" in excinfo.value.message


def test_csv_missing_column_raises_with_missing_list(tmp_path) -> None:
    header = [column for column in FEE_HEADER if column != "金额"]
    path = _write_csv(tmp_path / "no_amount.csv", header, [["F001", ADMISSION_NO, "0301001", "静脉输液", "按次", "2026-03-12 09:20"]])

    with pytest.raises(DropFileFormatError) as excinfo:
        read_csv_file(path)
    assert "金额" in excinfo.value.missing


def test_csv_overlong_field_is_dirty_not_crashing(tmp_path) -> None:
    """超长字段（项目名称 300 字）判脏，不崩、不截断。"""
    long_name = "长" * 300
    rows = [
        [
            "F001",
            ADMISSION_NO,
            "0301001",
            long_name,
            12.50,
            "按次",
            "2026-03-12 09:20",
            "11",
            "O20260312001",
        ]
    ]
    path = _write_csv(tmp_path / "long.csv", FEE_HEADER, rows)
    result = read_csv_file(path)

    assert result.fee_lines == []
    assert len(result.dirty_rows) == 1
    assert "长度越界" in result.dirty_rows[0].reason
    assert result.dirty_rows[0].source_row_ref == "费用明细!2"


def test_csv_ragged_row_is_dirty_with_column_count(tmp_path) -> None:
    rows = [
        ["F001", ADMISSION_NO, "0301001", "静脉输液", 12.50, "按次", "2026-03-12 09:20", "11", "O20260312001"],
        ["F002", ADMISSION_NO, "0302005", "血常规"],
    ]
    path = _write_csv(tmp_path / "ragged.csv", FEE_HEADER, rows)
    result = read_csv_file(path)

    assert len(result.fee_lines) == 1
    assert len(result.dirty_rows) == 1
    assert "列数与表头不一致" in result.dirty_rows[0].reason
    assert "4 列" in result.dirty_rows[0].reason
    assert result.dirty_rows[0].source_row_ref == "费用明细!3"


def test_csv_table_kind_is_detected_from_header(tmp_path) -> None:
    """一份目录里四张表分四个 csv：靠表头列名认出是哪张表，合并成一份投递。"""
    files = {
        "费用明细.csv": (FEE_HEADER, FEE_ROWS),
        "医嘱.csv": (ORDER_HEADER, ORDER_ROWS),
        "护理执行.csv": (EXEC_HEADER, EXEC_ROWS),
        "病历文书.csv": (NOTE_HEADER, NOTE_ROWS),
    }
    for name, (header, rows) in files.items():
        _write_csv(tmp_path / name, header, rows)

    from inpatient_fee_explain.adapters.dropfile_csv import read_csv_directory

    merged = read_csv_directory(tmp_path)
    assert merged.counts() == {"fee": 2, "order": 2, "execution": 2, "note": 2}
    # 合并成一份投递后，费用行才找得到医嘱与执行记录
    from inpatient_fee_explain.binding.binder import bind_fee_lines
    from inpatient_fee_explain.models import VERDICT_BOUND

    results = bind_fee_lines(merged.fee_lines, merged.orders, merged.executions)
    assert any(result.verdict == VERDICT_BOUND for result in results)


# ---------------------------------------------------------------------------
# 两条路一致（任务 17 conformance 的地基）
# ---------------------------------------------------------------------------


def _signature(entity: Any) -> Dict[str, Any]:
    """实体落盘形态（住院号已换 HMAC）；金额按数值比较，不按字面。"""
    data = entity.persist_dict()
    if "amount" in data:
        data["amount"] = Decimal(str(data["amount"])).normalize()
    return data


def test_xlsx_and_csv_produce_field_equal_entities(tmp_path) -> None:
    """同源数据走两条路，实体逐字段相等（含 source_row_ref）。"""
    xlsx = _write_workbook(tmp_path / "same.xlsx")
    csv_path = _write_csv(tmp_path / "same.csv", FEE_HEADER, FEE_ROWS)

    from_xlsx = read_sample_workbook(xlsx)
    from_csv = read_csv_file(csv_path)

    assert len(from_xlsx.fee_lines) == len(from_csv.fee_lines) == 2
    for left, right in zip(from_xlsx.fee_lines, from_csv.fee_lines):
        assert _signature(left) == _signature(right)
