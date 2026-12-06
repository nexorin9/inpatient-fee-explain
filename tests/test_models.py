"""统一实体模型与边界强校验的验收测试。

这一组测试守住四件事：

* **字段硬要求**：金额是 ``Decimal``、时间带 ``Asia/Shanghai``、必填字段不为空；
* **脏数据隔离**：金额非数 / 时间无时区 / 字段越界都变成**带 HIS 行号的脏行对象**，
  不抛裸异常、不中断整批取数，也不许悄悄进索引；
* **推断有标记**：计费方式缺失时按项目码目录推断，并显式标「推断」；字典未覆盖就不猜；
* **明文住院号不外泄**：``model_dump`` / ``model_dump_json`` / ``repr`` / 落盘产物里
  只见加盐 HMAC，查不到明文住院号。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from inpatient_fee_explain.adapters.dropfile import read_sample_workbook
from inpatient_fee_explain.audit.hmac import admission_hash, get_salt
from inpatient_fee_explain.models import (
    AdmissionRef,
    ExecutionRef,
    FeeLine,
    NoteSnippet,
    OrderRef,
    build_entities,
    build_entity,
    make_dirty_row,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
MAIN_FIXTURE = FIXTURES / "admission_A.xlsx"
ADMISSION_NO = "ZY20260312001"


def _fee_values(**overrides):
    values = {
        "fee_line_id": "F001",
        "admission_no": ADMISSION_NO,
        "item_code": "0301001",
        "item_name": "静脉输液（含药物配置）",
        "amount": Decimal("12.50"),
        "charge_type": "按次",
        "occurred_at": datetime(2026, 3, 12, 9, 20, tzinfo=timezone.utc),
        "category_14": "11",
        "source_row_ref": "费用明细!2",
        "order_no": "O20260312001",
    }
    values.update(overrides)
    return values


@pytest.fixture(autouse=True)
def _fixed_salt(monkeypatch):
    """固定盐，HMAC 结果可复现。"""
    monkeypatch.setenv("FEE_INDEX_SALT", "unit-test-salt")


# ---------------------------------------------------------------------------
# 字段硬要求
# ---------------------------------------------------------------------------


def test_amount_is_decimal_and_time_is_shanghai_aware() -> None:
    fee = FeeLine(**_fee_values())
    assert isinstance(fee.amount, Decimal)
    assert fee.amount == Decimal("12.50")
    assert fee.occurred_at.tzinfo is not None
    assert fee.occurred_at.utcoffset().total_seconds() == 8 * 3600
    # UTC 入参归一到上海时区
    assert fee.occurred_at.strftime("%Y-%m-%d %H:%M") == "2026-03-12 17:20"


def test_float_amount_does_not_leak_binary_noise() -> None:
    fee = FeeLine(**_fee_values(amount=0.1))
    assert fee.amount == Decimal("0.1")
    assert str(fee.amount) == "0.1"


def test_missing_required_field_is_rejected() -> None:
    values = _fee_values()
    del values["source_row_ref"]
    entity, dirty = build_entity(FeeLine, values, entity="fee", source_row_ref="费用明细!9")
    assert entity is None
    assert dirty is not None
    assert dirty.source_row_ref == "费用明细!9"
    assert "source_row_ref" in dirty.reason


def test_order_execution_note_entities_validate() -> None:
    order = OrderRef(
        order_no="O1",
        admission_no=ADMISSION_NO,
        item_code="0301001",
        order_content="静脉输液，按次",
        order_time=datetime(2026, 3, 12, 8, 30, tzinfo=timezone.utc),
        order_dept="呼吸内科",
        order_doctor="李医生",
        source_row_ref="医嘱!2",
    )
    execution = ExecutionRef(
        execution_no="E1",
        order_no="O1",
        exec_time=datetime(2026, 3, 12, 9, 18, tzinfo=timezone.utc),
        exec_nurse="张护士",
        exec_dept="呼吸内科",
        exec_result="已执行",
        source_row_ref="护理执行!2",
    )
    note = NoteSnippet(
        note_id="N1",
        admission_no=ADMISSION_NO,
        note_type="首次病程记录",
        segment="患者神志清楚。",
        note_time=datetime(2026, 3, 12, 9, 0, tzinfo=timezone.utc),
        author="李医生",
        source_row_ref="病程记录!3",
    )
    assert order.source_row_ref == "医嘱!2"
    assert execution.exec_nurse == "张护士"
    assert note.note_type == "首次病程记录"


# ---------------------------------------------------------------------------
# 医嘱状态与住院登记（R1 / R2 的权威依据）
# ---------------------------------------------------------------------------


def test_void_order_is_flagged() -> None:
    def _order(status: str) -> OrderRef:
        return OrderRef(
            order_no="O1",
            admission_no=ADMISSION_NO,
            item_code="0301001",
            order_content="静脉输液，按次",
            order_time=datetime(2026, 3, 12, 8, 30, tzinfo=timezone.utc),
            order_dept="呼吸内科",
            order_status=status,
            source_row_ref="医嘱!2",
        )

    assert _order("作废").is_void is True
    assert _order("已作废").is_void is True
    assert _order("有效").is_void is False
    # 源系统没给状态时不能当成作废，也不能当成有效——由拒判规则自己判
    assert _order("").is_void is False


def test_admission_ref_gives_stay_days_and_period() -> None:
    admission = AdmissionRef(
        admission_no=ADMISSION_NO,
        admit_time=datetime(2026, 3, 12, 9, 0, tzinfo=timezone.utc),
        discharge_time=datetime(2026, 3, 15, 11, 0, tzinfo=timezone.utc),
        dept="呼吸内科",
        source_row_ref="住院登记!2",
    )
    # 入院日与出院日都算（自然日）
    assert admission.stay_days == 4
    assert admission.contains(datetime(2026, 3, 13, 9, 0, tzinfo=timezone.utc)) is True
    assert admission.contains(datetime(2026, 3, 20, 9, 0, tzinfo=timezone.utc)) is False
    assert admission.contains(datetime(2026, 3, 10, 9, 0, tzinfo=timezone.utc)) is False


def test_admission_ref_allows_missing_discharge_time() -> None:
    admission = AdmissionRef(
        admission_no=ADMISSION_NO,
        admit_time=datetime(2026, 3, 12, 9, 0, tzinfo=timezone.utc),
    )
    assert admission.discharge_time is None
    assert admission.stay_days >= 1


# ---------------------------------------------------------------------------
# 脏数据隔离：不抛裸异常，报行号
# ---------------------------------------------------------------------------


def test_non_numeric_amount_is_isolated_with_row_ref() -> None:
    entity, dirty = build_entity(
        FeeLine,
        _fee_values(amount="壹拾贰元"),
        entity="fee",
        source_row_ref="费用明细!7",
    )
    assert entity is None
    assert dirty is not None
    assert dirty.source_row_ref == "费用明细!7"
    assert dirty.field == "amount"
    assert "金额不是数值" in dirty.reason


def test_naive_timestamp_is_isolated() -> None:
    entity, dirty = build_entity(
        FeeLine,
        _fee_values(occurred_at=datetime(2026, 3, 12, 9, 20)),
        entity="fee",
        source_row_ref="费用明细!8",
    )
    assert entity is None
    assert dirty is not None
    assert "时间无时区" in dirty.reason
    assert dirty.source_row_ref == "费用明细!8"


def test_out_of_range_fields_are_isolated() -> None:
    long_name = "静" * 201
    entity, dirty = build_entity(
        FeeLine, _fee_values(item_name=long_name), entity="fee", source_row_ref="费用明细!11"
    )
    assert entity is None and dirty is not None
    assert "长度越界" in dirty.reason

    entity, dirty = build_entity(
        FeeLine,
        _fee_values(amount=Decimal("99999999")),
        entity="fee",
        source_row_ref="费用明细!12",
    )
    assert entity is None and dirty is not None
    assert "金额越界" in dirty.reason


def test_batch_build_splits_clean_and_dirty() -> None:
    rows = [
        _fee_values(fee_line_id="F001", source_row_ref="费用明细!2"),
        _fee_values(fee_line_id="F002", amount="不是数", source_row_ref="费用明细!3"),
        _fee_values(fee_line_id="F003", source_row_ref="费用明细!4"),
    ]
    entities, dirty = build_entities(FeeLine, rows, entity="fee")
    assert [e.fee_line_id for e in entities] == ["F001", "F003"]
    assert len(dirty) == 1
    assert dirty[0].source_row_ref == "费用明细!3"


def test_extra_columns_are_ignored_not_treated_as_dirty() -> None:
    values = _fee_values()
    values["视图里多出来的列"] = "某厂商的扩展字段"
    entity, dirty = build_entity(FeeLine, values, entity="fee")
    assert dirty is None
    assert entity is not None


# ---------------------------------------------------------------------------
# 计费方式推断
# ---------------------------------------------------------------------------


def test_charge_type_inferred_from_catalog_and_marked() -> None:
    fee = FeeLine(**_fee_values(item_code="0306001", charge_type=""))
    assert fee.charge_type == "按次"
    assert fee.charge_type_inferred is True
    assert "推断" in fee.charge_type_display


def test_charge_type_not_inferred_when_catalog_misses() -> None:
    fee = FeeLine(**_fee_values(item_code="9999999", charge_type=""))
    assert fee.charge_type == ""
    assert fee.charge_type_inferred is False


def test_explicit_charge_type_is_not_marked_as_inferred() -> None:
    fee = FeeLine(**_fee_values(item_code="0306001", charge_type="按日"))
    assert fee.charge_type == "按日"
    assert fee.charge_type_inferred is False


# ---------------------------------------------------------------------------
# 住院号明文不外泄
# ---------------------------------------------------------------------------


def test_plaintext_admission_never_leaves_the_model() -> None:
    fee = FeeLine(**_fee_values())
    dumped = fee.model_dump()
    assert ADMISSION_NO not in json.dumps(dumped, ensure_ascii=False, default=str)
    assert dumped["admission_hash"] == admission_hash(ADMISSION_NO)

    assert ADMISSION_NO not in fee.model_dump_json()
    assert ADMISSION_NO not in repr(fee)
    assert ADMISSION_NO not in json.dumps(fee.persist_dict(), ensure_ascii=False)


def test_admission_hash_is_stable_and_salt_dependent(monkeypatch) -> None:
    first = admission_hash(ADMISSION_NO)
    assert first == admission_hash(ADMISSION_NO)
    assert len(first) == 64
    monkeypatch.setenv("FEE_INDEX_SALT", "another-salt")
    assert admission_hash(ADMISSION_NO) != first
    assert get_salt() == "another-salt"


def test_dirty_row_snippet_has_no_plaintext_admission() -> None:
    dirty = make_dirty_row(
        entity="fee",
        reason="金额为空",
        values={"住院号": ADMISSION_NO, "费用行号": "F011", "金额": ""},
        source_row_ref="费用明细!13",
    )
    assert ADMISSION_NO not in dirty.raw_snippet
    assert "admission_hash=" in dirty.raw_snippet
    assert dirty.admission_hash == admission_hash(ADMISSION_NO)


def test_persisted_payload_cannot_be_searched_for_plaintext(tmp_path) -> None:
    bundle = read_sample_workbook(MAIN_FIXTURE)
    target = tmp_path / "fee_index.jsonl"
    with target.open("w", encoding="utf-8") as handle:
        for fee in bundle.fee_lines:
            handle.write(json.dumps(fee.persist_dict(), ensure_ascii=False) + "\n")
    raw = target.read_text(encoding="utf-8")
    assert ADMISSION_NO not in raw
    assert raw.count("admission_hash") >= len(bundle.fee_lines)


# ---------------------------------------------------------------------------
# 与投递文件主链路联通
# ---------------------------------------------------------------------------


def test_dropfile_entities_pass_model_validation() -> None:
    bundle = read_sample_workbook(MAIN_FIXTURE)
    assert bundle.fee_lines and all(isinstance(f, FeeLine) for f in bundle.fee_lines)
    assert bundle.orders and all(isinstance(o, OrderRef) for o in bundle.orders)
    assert bundle.executions and all(isinstance(e, ExecutionRef) for e in bundle.executions)
    # 投递文件里的脏行仍带 HIS 行号，且留档内容已脱敏
    dirty_refs = {row.source_row_ref for row in bundle.dirty_rows}
    assert "费用明细!13" in dirty_refs
    for row in bundle.dirty_rows:
        assert ADMISSION_NO not in row.raw_snippet
