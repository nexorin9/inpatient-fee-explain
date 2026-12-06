"""判定算子 R1 / R2 / R5 的验收测试。

覆盖任务书要求的三组断言：

1. **R1 住院期间** —— 越期（晚于出院、早于入院）产出带依据条款的疑点；
   入院当日 / 出院当日**不得误报**；缺住院登记判「不可判定」，不猜；
2. **R2 按日计费天数** —— 超计产出疑点并给出超计天数；等于住院天数不得误报；
   按量计费不受住院天数约束；计费方式未标注的行不纳入核算；
3. **R5 与医嘱相符** —— 无医嘱命中只标「无依据」、有医嘱无执行标「未见执行记录」，
   **两者都不判违规**（``violation_suspected`` 恒为 False）。

另外用 G2 算子金标准（``tests/gold/operators/``，人工标注 + 官方案例集复用）
逐条对拍 R1 / R2 / R5 的 10 条样例：verdict 与疑点性质必须逐条一致，
依据的文件与文号必须对得上 —— 这是「凭什么说它判得对」的证据。
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest

from inpatient_fee_explain.binding.ambiguity import decide
from inpatient_fee_explain.binding.binder import bind_fee_line
from inpatient_fee_explain.binding.operators import (
    BASIS_R1,
    BASIS_R2,
    BASIS_R5,
    FLAG_KIND_EVIDENCE_MISSING,
    FLAG_KIND_VIOLATION,
    OP_FLAG,
    OP_PASS,
    OP_UNDECIDABLE,
    RULE_R1,
    RULE_R2,
    RULE_R5,
    STAY_DAYS_MODE_CALENDAR,
    STAY_DAYS_MODE_CHARGE,
    basis_matches,
    evaluate_r1,
    evaluate_r2,
    evaluate_r5,
    evaluate_r5_from_decision,
    per_day_stay_days,
)
from inpatient_fee_explain.models import (
    AdmissionRef,
    ExecutionRef,
    FeeLine,
    OrderRef,
    build_entity,
)

GOLD_OPERATOR_DIR = Path(__file__).resolve().parent / "gold" / "operators"

#: 金标准里的时间不带时区（人工标注写法），落到实体前统一补 +08:00
TZ_SUFFIX = "+08:00"


# ---------------------------------------------------------------------------
# 场景构造
# ---------------------------------------------------------------------------


def _with_tz(text: str) -> str:
    """给「2026-03-15 00:00」这种不带时区的时间补上 Asia/Shanghai。"""
    if not text:
        return text
    if text.endswith("Z") or "+" in text[10:] or text[10:].count("-") > 0:
        return text
    return f"{text}:00{TZ_SUFFIX}" if len(text) == 16 else f"{text}{TZ_SUFFIX}"


def _admission(payload: Dict[str, Any], **overrides: Any) -> AdmissionRef:
    values = {
        "admission_no": payload["admission_no"],
        "admit_time": _with_tz(payload["admit_time"]),
        "discharge_time": _with_tz(payload.get("discharge_time", "")),
        "dept": payload.get("dept", "心内科"),
        "source_row_ref": payload.get("source_row_ref", "住院登记!2"),
    }
    values.update(overrides)
    built, dirty = build_entity(AdmissionRef, values, entity="admission")
    assert built is not None and dirty is None, dirty
    return built


def _fee(payload: Dict[str, Any], *, admission_no: str = "ZY20260315002", ref: str = "费用明细!2", **overrides: Any) -> FeeLine:
    values = {
        "fee_line_id": payload.get("fee_line_id", "F-TEST-001"),
        "admission_no": admission_no,
        "item_code": payload.get("item_code", "0302005"),
        "item_name": payload.get("item_name", "血常规检查"),
        "amount": payload.get("amount", "25.00"),
        "charge_type": payload.get("charge_type", "按次"),
        "occurred_at": _with_tz(payload.get("occurred_at", "2026-03-20 09:00")),
        "category_14": payload.get("category_14", "04"),
        "source_row_ref": ref,
        "order_no": payload.get("order_no", ""),
    }
    values.update(overrides)
    built, dirty = build_entity(FeeLine, values, entity="fee")
    assert built is not None and dirty is None, dirty
    return built


def _order(**overrides: Any) -> OrderRef:
    values = {
        "order_no": "ORD-0001",
        "admission_no": "ZY20260315002",
        "item_code": "0302005",
        "order_content": "血常规检查（按次）",
        "order_time": "2026-03-20 08:00:00+08:00",
        "order_dept": "心内科",
        "order_doctor": "李四",
        "order_status": "有效",
        "source_row_ref": "医嘱!2",
    }
    values.update(overrides)
    built, dirty = build_entity(OrderRef, values, entity="order")
    assert built is not None and dirty is None, dirty
    return built


def _execution(**overrides: Any) -> ExecutionRef:
    values = {
        "execution_no": "EXE-0001",
        "order_no": "ORD-0001",
        "exec_time": "2026-03-20 09:30:00+08:00",
        "exec_nurse": "王五",
        "exec_dept": "心内科",
        "exec_result": "完成",
        "source_row_ref": "护理执行!2",
    }
    values.update(overrides)
    built, dirty = build_entity(ExecutionRef, values, entity="execution")
    assert built is not None and dirty is None, dirty
    return built


_STAY = {
    "admission_no": "ZY20260315002",
    "admit_time": "2026-03-15 00:00",
    "discharge_time": "2026-03-24 00:00",
}


def _per_day_lines(
    item: Dict[str, Any],
    *,
    admission_no: str = "ZY20260315002",
    amount: str = "10.00",
) -> List[FeeLine]:
    """把金标准里的「按日项目 + 日期清单」落成费用行。"""
    lines: List[FeeLine] = []
    for index, moment in enumerate(item.get("dates", []), start=1):
        lines.append(
            _fee(
                {
                    "fee_line_id": f"F-{item['item_code']}-{index:03d}",
                    "item_code": item["item_code"],
                    "item_name": item.get("item_name", ""),
                    "amount": amount,
                    "charge_type": item.get("charge_type", "按日"),
                    "occurred_at": moment,
                    "category_14": "09",
                },
                admission_no=admission_no,
                ref=f"费用明细!{index + 1}",
            )
        )
    return lines


# ---------------------------------------------------------------------------
# R1 · 费用须落在住院期间
# ---------------------------------------------------------------------------


def test_r1_flags_fee_after_discharge_with_basis_and_row_ref():
    """晚于出院的费用行：产出带依据条款的越期疑点，带 HIS 行号与越期天数。"""
    admission = _admission(_STAY)
    fee = _fee({"occurred_at": "2026-03-26 09:00"})

    result = evaluate_r1(fee, admission)

    assert result.rule_id == RULE_R1
    assert result.verdict == OP_FLAG
    assert result.flag_kind == FLAG_KIND_VIOLATION
    assert result.violation_suspected is True
    assert result.reason == "费用日期不在住院期间"
    assert result.days == 2
    assert result.source_row_ref == "费用明细!2"
    assert result.amount == Decimal("25.00")
    evidence = result.evidence
    assert evidence["文件"] == "domain/rules/医保违规负面清单.md"
    assert "国务院令第 735 号" in evidence["文号"]
    assert "§4 智能审核规则条目第 6 项" in evidence["条款"]
    assert basis_matches(RULE_R1, evidence)


def test_r1_flags_fee_before_admission():
    """早于入院时间的费用行同样越期。"""
    admission = _admission(_STAY)
    fee = _fee({"occurred_at": "2026-03-13 09:00"})

    result = evaluate_r1(fee, admission)

    assert result.verdict == OP_FLAG
    assert result.flag_kind == FLAG_KIND_VIOLATION
    assert result.days == 2
    assert "早于入院" in result.detail


def test_r1_passes_on_admission_day_and_discharge_day():
    """边界：入院当日与出院当日都在住院期间内，不得误报。"""
    admission = _admission(_STAY)

    on_admission = evaluate_r1(_fee({"occurred_at": "2026-03-15 00:00"}), admission)
    on_discharge = evaluate_r1(_fee({"occurred_at": "2026-03-24 00:00"}), admission)
    after_discharge_day = evaluate_r1(_fee({"occurred_at": "2026-03-24 23:59"}), admission)

    assert on_admission.verdict == OP_PASS
    assert on_discharge.verdict == OP_PASS
    assert after_discharge_day.verdict == OP_PASS


def test_r1_is_undecidable_without_admission_or_with_mismatched_admission():
    """缺住院登记 / 住院登记对不上 → 不可判定，不猜。"""
    fee = _fee({"occurred_at": "2026-03-26 09:00"})

    missing = evaluate_r1(fee, None)
    assert missing.verdict == OP_UNDECIDABLE
    assert missing.violation_suspected is False
    assert "住院登记缺失" in missing.reason

    other = _admission({**_STAY, "admission_no": "ZY20260999999"})
    mismatched = evaluate_r1(fee, other)
    assert mismatched.verdict == OP_UNDECIDABLE
    assert "不属于同一次住院" in mismatched.reason


# ---------------------------------------------------------------------------
# R2 · 按日计费数量 ≤ 实际住院天数
# ---------------------------------------------------------------------------


def test_r2_flags_per_day_charge_over_stay_days():
    """按日计费 12 天 > 住院 9 天：产出疑点并给出超计天数与金额。"""
    admission = _admission({**_STAY, "admission_no": "ZY20260312001",
                            "admit_time": "2026-03-12 00:00",
                            "discharge_time": "2026-03-21 00:00"})
    lines = _per_day_lines(
        {
            "item_code": "0307003",
            "item_name": "生命体征监测",
            "charge_type": "按日",
            "dates": [f"2026-03-{day:02d} 00:00" for day in range(12, 24)],
        },
        admission_no="ZY20260312001",
    )

    result = evaluate_r2(admission, lines)

    assert result.rule_id == RULE_R2
    assert result.verdict == OP_FLAG
    assert result.flag_kind == FLAG_KIND_VIOLATION
    assert result.violation_suspected is True
    assert result.days == 3          # 12 天收费 vs 住院 9 天
    assert result.amount == Decimal("120.00")
    assert result.source_row_ref == "费用明细!2"
    assert "§3.3" in result.evidence["条款"]
    assert "超标准收费" in result.evidence["条款"]
    assert basis_matches(RULE_R2, result.evidence)
    assert result.items and result.items[0].charge_days == 12
    assert result.items[0].stay_days == 9


def test_r2_passes_when_per_day_equals_or_below_stay_days():
    """边界：等于住院天数不超、少于不超 —— 不得误报。"""
    admission = _admission(_STAY)
    equal = _per_day_lines(
        {
            "item_code": "0304002",
            "item_name": "床位费（普通病房）",
            "charge_type": "按日",
            "dates": [f"2026-03-{day:02d} 00:00" for day in range(15, 24)],
        }
    )
    less = _per_day_lines(
        {
            "item_code": "0307003",
            "item_name": "生命体征监测",
            "charge_type": "按日",
            "dates": [f"2026-03-{day:02d} 00:00" for day in range(15, 23)],
        }
    )

    equal_result = evaluate_r2(admission, equal)
    less_result = evaluate_r2(admission, less)

    assert equal_result.verdict == OP_PASS
    assert equal_result.days == 0
    assert less_result.verdict == OP_PASS
    assert less_result.days == 0


def test_r2_only_covers_per_day_charge_type():
    """口径限定：按量计费不受住院天数约束，出现次数多于住院天数也不判超标准。"""
    admission = _admission(_STAY)
    lines = _per_day_lines(
        {
            "item_code": "0303009",
            "item_name": "一次性注射器",
            "charge_type": "按量",
            "dates": [f"2026-03-{day:02d} 09:00" for day in range(15, 27)],
        }
    )

    result = evaluate_r2(admission, lines)

    assert result.verdict == OP_PASS
    assert "无按日计费项目" in result.reason


def test_r2_skips_lines_with_unknown_charge_type_and_says_so():
    """计费方式未标注且目录未覆盖 → 不纳入核算，但要在说明里讲清楚。"""
    admission = _admission(_STAY)
    unknown = _fee(
        {
            "fee_line_id": "F-UNKNOWN-1",
            "item_code": "0999999",
            "item_name": "院内自定义项目",
            "charge_type": "",
            "occurred_at": "2026-03-16 09:00",
        }
    )
    per_day = _per_day_lines(
        {
            "item_code": "0307003",
            "item_name": "生命体征监测",
            "charge_type": "按日",
            "dates": ["2026-03-15 00:00"],
        }
    )

    result = evaluate_r2(admission, [unknown, *per_day])

    assert result.verdict == OP_PASS
    assert result.items and result.items[0].item_code == "0307003"
    assert any("计费方式未标注" in note for note in result.notes)
    assert not any(item.item_code == "0999999" for item in result.items)


def test_r2_counts_same_day_lines_once_and_notes_duplicates():
    """同一自然日多笔按日计费：天数去重不重复计，但要提示重复计费走 R3/R4。"""
    admission = _admission(_STAY)
    same_day = _per_day_lines(
        {
            "item_code": "0304002",
            "item_name": "床位费（普通病房）",
            "charge_type": "按日",
            "dates": ["2026-03-15 00:00", "2026-03-15 00:00"],
        }
    )

    result = evaluate_r2(admission, same_day)

    assert result.verdict == OP_PASS
    assert result.items[0].charge_days == 1
    assert result.items[0].charge_lines == 2
    assert any("同日多笔按日计费" in note for note in result.notes)


def test_r2_is_undecidable_without_admission():
    """缺住院登记 → 取不到实际住院天数，不可判定。"""
    result = evaluate_r2(None, [])
    assert result.verdict == OP_UNDECIDABLE
    assert result.violation_suspected is False


def test_stay_days_modes_differ_by_one_day():
    """两种住院天数口径只差出院当日这 1 天，默认取按日计费天数口径。"""
    admission = _admission(_STAY)
    assert per_day_stay_days(admission, STAY_DAYS_MODE_CHARGE) == 9
    assert per_day_stay_days(admission, STAY_DAYS_MODE_CALENDAR) == 10


# ---------------------------------------------------------------------------
# R5 · 费用记录须与医嘱 / 实际使用相符
# ---------------------------------------------------------------------------


def test_r5_without_order_hit_marks_no_basis_but_never_violation():
    """无医嘱命中：标「无依据」，但不判违规。"""
    fee = _fee({"fee_line_id": "F-G2-007", "item_code": "0312004",
                "item_name": "手术费（腹腔镜阑尾切除）", "amount": "1800.00"})

    result = evaluate_r5(fee, order_hit=False, execution_present=False)

    assert result.rule_id == RULE_R5
    assert result.verdict == OP_FLAG
    assert result.flag_kind == FLAG_KIND_EVIDENCE_MISSING
    assert result.violation_suspected is False
    assert result.reason == "无依据"
    assert "不判违规" in result.detail
    assert result.amount == Decimal("1800.00")
    assert result.source_row_ref == "费用明细!2"
    assert basis_matches(RULE_R5, result.evidence)


def test_r5_with_order_but_no_execution_marks_missing_execution():
    """有医嘱但无执行记录：标「未见执行记录」，同样不判违规。"""
    fee = _fee({"fee_line_id": "F-G2-A09", "item_code": "0311002",
                "item_name": "换药（中号）", "amount": "20.00"})

    result = evaluate_r5(fee, order_hit=True, execution_present=False)

    assert result.verdict == OP_FLAG
    assert result.flag_kind == FLAG_KIND_EVIDENCE_MISSING
    assert result.violation_suspected is False
    assert result.reason == "未见执行记录"
    assert "需人工核实" in result.detail


def test_r5_passes_when_order_and_execution_both_found():
    """医嘱与执行记录都回溯到：相符，判通过。"""
    fee = _fee({"occurred_at": "2026-03-20 09:00"})

    result = evaluate_r5(
        fee,
        order_hit=True,
        execution_present=True,
        order_ref="医嘱!2",
        execution_ref="护理执行!2",
    )

    assert result.verdict == OP_PASS
    assert result.violation_suspected is False
    assert "医嘱!2" in result.detail


def test_r5_from_decision_maps_rejected_and_bound():
    """从归因结论推 R5：拒判 → 无依据；已绑定但无执行 → 未见执行记录。"""
    fee = _fee({"occurred_at": "2026-03-20 09:00"})
    order = _order()

    rejected = evaluate_r5_from_decision(
        decide(bind_fee_line(fee, [], [])), fee
    )
    assert rejected.verdict == OP_FLAG
    assert rejected.flag_kind == FLAG_KIND_EVIDENCE_MISSING
    assert rejected.reason == "无依据"

    bound_without_exec = evaluate_r5_from_decision(
        decide(bind_fee_line(fee, [order], [])), fee
    )
    assert bound_without_exec.verdict == OP_FLAG
    assert bound_without_exec.reason == "未见执行记录"

    bound_with_exec = evaluate_r5_from_decision(
        decide(bind_fee_line(fee, [order], [_execution()])), fee
    )
    assert bound_with_exec.verdict == OP_PASS


# ---------------------------------------------------------------------------
# 统一输出结构
# ---------------------------------------------------------------------------


def test_every_operator_result_has_unified_shape():
    """三条算子的输出形状一致：编号 / 结论 / 依据 / 出处 / 金额或天数。"""
    admission = _admission(_STAY)
    fee = _fee({"occurred_at": "2026-03-26 09:00"})
    results = [
        evaluate_r1(fee, admission),
        evaluate_r2(admission, _per_day_lines({
            "item_code": "0307003", "item_name": "生命体征监测", "charge_type": "按日",
            "dates": [f"2026-03-{day:02d} 00:00" for day in range(15, 27)],
        })),
        evaluate_r5(fee, order_hit=False, execution_present=False),
    ]

    for result in results:
        assert result.rule_id in (RULE_R1, RULE_R2, RULE_R5)
        assert result.verdict in (OP_FLAG, OP_PASS, OP_UNDECIDABLE)
        assert set(result.evidence) == {"文件", "文号", "条款"}
        assert result.evidence["文件"].endswith("医保违规负面清单.md")
        assert result.evidence["文号"]
        assert result.evidence["条款"]
        assert result.source_row_ref
        assert result.amount is not None or result.days is not None
        payload = result.as_dict()
        assert payload["rule_id"] == result.rule_id
        assert payload["evidence"]["条款"]
        assert "admission_hash" in payload
        # 结果里不带明文住院号
        assert "ZY20260315002" not in json.dumps(payload, ensure_ascii=False)


# ---------------------------------------------------------------------------
# G2 算子金标准逐条对拍
# ---------------------------------------------------------------------------


def _load_g2() -> List[dict]:
    cases: List[dict] = []
    for path in sorted(GOLD_OPERATOR_DIR.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        cases.extend(payload.get("cases", []))
    return cases


def _run_g2_case(case: dict):
    """把一条 G2 金标准样例喂给对应算子，返回算子结论。"""
    payload = case["input"]
    rule_id = case["rule_id"]

    if rule_id == RULE_R1:
        admission = _admission(payload["admission"])
        fee = _fee(payload["fee_line"], admission_no=admission.admission_no)
        return evaluate_r1(fee, admission)

    if rule_id == RULE_R2:
        admission = _admission(payload["admission"])
        lines: List[FeeLine] = []
        for item in payload.get("per_day_items", []):
            lines.extend(_per_day_lines(item, admission_no=admission.admission_no))
        return evaluate_r2(
            admission,
            lines,
            stay_days=payload["admission"].get("stay_days"),
        )

    if rule_id == RULE_R5:
        admission_no = payload["fee_line"].get("admission_no", "ZY20260315002")
        fee = _fee(payload["fee_line"], admission_no=admission_no)
        return evaluate_r5(
            fee,
            order_hit=bool(payload["order_hit"]),
            execution_present=bool(payload["execution_present"]),
        )

    raise AssertionError(f"未覆盖的规则：{rule_id}")


def test_g2_gold_cases_for_r1_r2_r5_all_match():
    """G2 金标准里的 R1 / R2 / R5 样例逐条对拍：结论与疑点性质必须一致。"""
    cases = [case for case in _load_g2() if case["rule_id"] in (RULE_R1, RULE_R2, RULE_R5)]
    assert len(cases) == 10, f"R1/R2/R5 金标准样例数不对：{len(cases)}"

    for case in cases:
        result = _run_g2_case(case)
        assert result.verdict == case["expected_verdict"], (
            f"{case['case_id']} 结论不符：期望 {case['expected_verdict']}，"
            f"实际 {result.verdict}（{result.reason}）"
        )
        assert result.flag_kind == case.get("flag_kind", ""), case["case_id"]
        assert basis_matches(case["rule_id"], case["expected_basis"]), (
            f"{case['case_id']} 依据对不上：{result.evidence} vs {case['expected_basis']}"
        )


def test_g2_r2_stay_days_matches_admission_derivation():
    """金标准给的住院天数必须与住院登记推导的一致（口径不漂移）。"""
    for case in _load_g2():
        if case["rule_id"] != RULE_R2:
            continue
        admission = _admission(case["input"]["admission"])
        assert per_day_stay_days(admission, STAY_DAYS_MODE_CHARGE) == (
            case["input"]["admission"]["stay_days"]
        ), case["case_id"]


def test_g2_r5_gold_cases_never_mark_violation():
    """金标准里的 R5 样例：依据不足恒不判违规（flag_kind 恒为 evidence_missing）。"""
    for case in _load_g2():
        if case["rule_id"] != RULE_R5:
            continue
        result = _run_g2_case(case)
        assert result.flag_kind == FLAG_KIND_EVIDENCE_MISSING
        assert result.violation_suspected is False
