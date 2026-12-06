"""竖切验收测试：真实形态投递文件 → 带 HIS 行号出处的绑定结论 → 落盘产物。

覆盖六件事：

* 投递文件能按真实形态读进来（重复表头跳过、缺可选列留痕、脏行隔离带行号）；
* 金额是 Decimal、时间带 Asia/Shanghai 时区、生僻字不炸；
* 缺**必需列**必须报错，不静默补空；
* 绑定结论带 HIS 行号出处，跨自然日执行要打标记；
* 多解时判「歧义」并列候选，**不自动取第一条**；
* CLI 落盘结论，明文住院号不落盘。
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest
from click.testing import CliRunner

from inpatient_fee_explain.adapters.dropfile import (
    DropFileFormatError,
    read_sample_workbook,
)
from inpatient_fee_explain.binding.binder import bind_fee_lines
from inpatient_fee_explain.cli import cli
from inpatient_fee_explain.models import VERDICT_AMBIGUOUS, VERDICT_BOUND

FIXTURES = Path(__file__).resolve().parent / "fixtures"
MAIN_FIXTURE = FIXTURES / "admission_A.xlsx"
BROKEN_FIXTURE = FIXTURES / "broken" / "admission_B_broken.xlsx"


@pytest.fixture()
def bundle():
    return read_sample_workbook(MAIN_FIXTURE)


def test_reads_real_shaped_workbook(bundle) -> None:
    assert len(bundle.fee_lines) == 10
    assert len(bundle.orders) == 11
    assert len(bundle.executions) == 9
    # 重复表头被认出来跳过，而不是当成数据行
    assert any(note.issue == "重复表头已跳过" for note in bundle.structural_notes)
    # 缺可选列要留痕，不能静默补默认值
    assert any(note.issue == "缺可选列" for note in bundle.structural_notes)


def test_amount_decimal_and_timezone_aware(bundle) -> None:
    first = bundle.fee_lines[0]
    assert first.amount == Decimal("12.50")
    assert first.occurred_at.tzinfo is not None
    assert first.occurred_at.utcoffset().total_seconds() == 8 * 3600


def test_excel_serial_and_text_timestamps_both_parse(bundle) -> None:
    by_id = {fee.fee_line_id: fee for fee in bundle.fee_lines}
    # 文本时间
    assert by_id["F002"].occurred_at.strftime("%Y-%m-%d %H:%M") == "2026-03-12 10:05"
    # Excel 日期序列号
    assert by_id["F003"].occurred_at.strftime("%Y-%m-%d %H:%M") == "2026-03-12 11:40"


def test_rare_character_survives_reading(bundle) -> None:
    names = [fee.item_name for fee in bundle.fee_lines]
    assert any("𤭢" in name for name in names)


def test_charge_type_inferred_from_catalog(bundle) -> None:
    inferred = [fee for fee in bundle.fee_lines if fee.charge_type_inferred]
    assert len(inferred) == 1
    assert inferred[0].fee_line_id == "F006"
    assert inferred[0].charge_type == "按次"


def test_dirty_rows_isolated_with_row_number(bundle) -> None:
    reasons = {row.source_row_ref: row.reason for row in bundle.dirty_rows}
    assert reasons["费用明细!13"] == "金额为空"
    assert "缺列" in reasons["费用明细!14"]
    # 脏行不进索引
    assert all(fee.fee_line_id not in {"F011", "F012"} for fee in bundle.fee_lines)


def test_missing_required_column_raises() -> None:
    with pytest.raises(DropFileFormatError) as excinfo:
        read_sample_workbook(BROKEN_FIXTURE)
    assert "金额" in excinfo.value.missing


def test_binding_carries_his_row_refs(bundle) -> None:
    results = bind_fee_lines(bundle.fee_lines, bundle.orders, bundle.executions)
    bound = [r for r in results if r.verdict == VERDICT_BOUND]
    assert len(bound) == 9
    top = bound[0].top
    assert top is not None
    assert top.source_row_ref == "费用明细!2"
    assert top.order.source_row_ref == "医嘱!2"
    assert top.execution is not None and top.execution.source_row_ref == "护理执行!2"
    assert top.matched_layers == ["精确键:医嘱号", "时间窗", "计费方式", "执行人"]


def test_cross_day_execution_is_flagged(bundle) -> None:
    results = bind_fee_lines(bundle.fee_lines, bundle.orders, bundle.executions)
    result = next(r for r in results if r.fee_line.fee_line_id == "F005")
    assert result.top is not None
    assert result.top.cross_day is True
    assert result.top.execution is not None
    assert result.top.execution.exec_time.date() != result.top.order.order_time.date()


def test_ambiguity_lists_candidates_and_never_picks_first(bundle) -> None:
    results = bind_fee_lines(bundle.fee_lines, bundle.orders, bundle.executions)
    result = next(r for r in results if r.fee_line.fee_line_id == "F009")
    assert result.verdict == VERDICT_AMBIGUOUS
    assert {c.order.order_no for c in result.candidates} == {"O20260312008", "O20260312009"}
    assert all(c.order.source_row_ref for c in result.candidates)


def test_cli_replay_writes_verdicts_jsonl(tmp_path) -> None:
    out = tmp_path / "verdicts.jsonl"
    runner = CliRunner()
    result = runner.invoke(cli, ["replay", "--sample", str(FIXTURES), "--out", str(out)])
    assert result.exit_code == 0, result.output

    raw = out.read_text(encoding="utf-8")
    records = [json.loads(line) for line in raw.strip().splitlines()]
    assert len(records) == 10
    first = records[0]
    assert first["source_row_ref"] == "费用明细!2"
    assert first["order_no"] == "O20260312001"
    assert first["execution_no"] == "E20260312001"
    assert first["amount"] == "12.50"
    # 明文住院号不落盘
    assert "ZY20260312001" not in raw
    assert first["admission_hash"]
