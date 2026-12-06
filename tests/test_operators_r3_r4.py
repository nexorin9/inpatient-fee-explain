"""判定算子 R3 / R4 的验收测试。

覆盖任务书要求的三组断言：

1. **R3 重复收费** —— 矩阵覆盖到 (主项 A, 单独收取项 B) 且 A、B 都已收费 →
   产出带矩阵条目与依据条款的疑点；传递闭包命中同样算命中。
2. **R4 分解项目收费** —— 同一主项的内涵覆盖 ≥2 项已收费项目 → 产出疑点；
   R3 与 R4 形态**互斥**（同一组不会既报 R3 又报 R4，避免同一笔钱重复计入退费建议）。
3. **半判定** —— 矩阵未覆盖 → ``undecidable``，理由写「矩阵未覆盖，需人工核实」，
   并给出待补矩阵条目建议；矩阵不可用 → 不可判定，不静默当空矩阵。

另外用 G2 算子金标准（``tests/gold/operators/``，人工标注 + 官方案例集复用）
逐条对拍 R3 / R4 的 4 条样例：verdict 与疑点性质必须逐条一致，
依据的文件与文号必须对得上 —— 这是「凭什么说它判得对」的证据。
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest

from inpatient_fee_explain.binding.matrix import (
    ConnotationEdge,
    ConnotationMatrix,
    MATRIX_MISS,
    MATRIX_UNAVAILABLE,
    NOTE_UNCOVERED,
)
from inpatient_fee_explain.binding.operators import (
    BASIS_R3,
    BASIS_R4,
    FLAG_KIND_VIOLATION,
    OP_FLAG,
    OP_PASS,
    OP_UNDECIDABLE,
    RULE_R3,
    RULE_R4,
    SPLIT_MIN_FOR_R4,
    analyze_connotation,
    basis_matches,
    evaluate_r3,
    evaluate_r4,
    main_item_from_mapping,
    suggest_matrix_entries,
)
from inpatient_fee_explain.models import AdmissionRef, FeeLine, build_entity

GOLD_OPERATOR_DIR = Path(__file__).resolve().parent / "gold" / "operators"

#: 测试用的住院号（明文，只在内存里活着，不应出现在任何落盘产物里）
ADMISSION_NO = "ZY20260315002"


# ---------------------------------------------------------------------------
# 场景构造
# ---------------------------------------------------------------------------


def _with_tz(text: str) -> str:
    """给「2026-03-15 00:00」这种不带时区的时间补上 Asia/Shanghai。"""
    if not text:
        return text
    if text.endswith("Z") or "+" in text[10:] or text[10:].count("-") > 0:
        return text
    return f"{text}:00+08:00" if len(text) == 16 else f"{text}+08:00"


def _fee(
    payload: Dict[str, Any],
    *,
    index: int = 2,
    admission_no: str = ADMISSION_NO,
    **overrides: Any,
) -> FeeLine:
    values = {
        "fee_line_id": payload.get("fee_line_id", f"F-R34-{index:03d}"),
        "admission_no": admission_no,
        "item_code": payload.get("item_code", "0302005"),
        "item_name": payload.get("item_name", "血常规检查"),
        "amount": payload.get("amount", "25.00"),
        "charge_type": payload.get("charge_type", "按次"),
        "occurred_at": _with_tz(payload.get("occurred_at", "2026-03-20 09:00")),
        "category_14": payload.get("category_14", "04"),
        "source_row_ref": payload.get("source_row_ref", f"费用明细!{index}"),
        "order_no": payload.get("order_no", ""),
    }
    values.update(overrides)
    built, dirty = build_entity(FeeLine, values, entity="fee")
    assert built is not None and dirty is None, dirty
    return built


def _admission(admission_no: str = ADMISSION_NO) -> AdmissionRef:
    values = {
        "admission_no": admission_no,
        "admit_time": "2026-03-15 00:00:00+08:00",
        "discharge_time": "2026-03-24 00:00:00+08:00",
        "dept": "普外科",
        "source_row_ref": "住院登记!2",
    }
    built, dirty = build_entity(AdmissionRef, values, entity="admission")
    assert built is not None and dirty is None, dirty
    return built


def _matrix(pairs: Dict[str, Sequence[str]]) -> ConnotationMatrix:
    """按「主项 → 已包含项」构造矩阵（与金标准 input.matrix 同构）。"""
    edges = [
        ConnotationEdge(
            parent=parent,
            child=child,
            basis_type="院内口径基线",
            basis=f"{parent} 的项目内涵包含 {child}",
            confirmed=False,
        )
        for parent, children in pairs.items()
        for child in children
    ]
    return ConnotationMatrix(edges=edges, items={})


def _gold_cases() -> List[Dict[str, Any]]:
    cases: List[Dict[str, Any]] = []
    for name in ("g2-domain-cases.json", "g2-added-cases.json"):
        payload = json.loads((GOLD_OPERATOR_DIR / name).read_text(encoding="utf-8"))
        cases.extend(payload["cases"] if isinstance(payload, dict) else payload)
    return cases


def _gold_case(case_id: str) -> Dict[str, Any]:
    for case in _gold_cases():
        if case["case_id"] == case_id:
            return case
    raise AssertionError(f"金标准里没有 {case_id}")


# ---------------------------------------------------------------------------
# R3 重复收费
# ---------------------------------------------------------------------------


def test_r3_flags_repeat_charge_when_matrix_covers_pair() -> None:
    """矩阵覆盖 (主项, 单独收取项) 且两者都收费 → 疑点。"""
    matrix = _matrix({"0301001": ["0303009"]})
    fees = [
        _fee(
            {
                "item_code": "0301001",
                "item_name": "静脉输液（含药物配置）",
                "amount": "12.50",
                "occurred_at": "2026-03-20 09:00",
                "category_14": "05",
            },
            index=2,
        ),
        _fee(
            {
                "item_code": "0303009",
                "item_name": "一次性注射器",
                "amount": "3.20",
                "occurred_at": "2026-03-20 09:30",
                "category_14": "08",
            },
            index=3,
        ),
    ]

    result = evaluate_r3(None, fees, matrix)

    assert result.verdict == OP_FLAG
    assert result.flag_kind == FLAG_KIND_VIOLATION
    assert result.violation_suspected is True
    assert result.rule_id == RULE_R3
    assert result.reason == "已收取主项费用，又单独收取其内涵已包含的项目"
    # 疑点指向被单独收取的那一行，收费员能点回 HIS 原文
    assert result.source_row_ref == "费用明细!3"
    assert result.fee_line_id == "F-R34-003"
    assert result.amount == Decimal("3.20")
    assert result.evidence == BASIS_R3.as_dict()
    assert result.evidence["文件"] == "domain/rules/医保违规负面清单.md"
    assert "§3.3" in result.evidence["条款"]
    # 依据卡要给出矩阵条目与出处
    assert len(result.findings) == 1
    finding = result.findings[0]
    assert finding.parent_code == "0301001"
    assert finding.parent_refs == ("费用明细!2",)
    assert finding.child_codes == ("0303009",)
    assert finding.split_count == 1
    assert finding.relation == "直接包含"


def test_r3_flags_repeat_charge_through_transitive_closure() -> None:
    """传递闭包命中同样算命中，并给出证据链。"""
    matrix = _matrix({"0329002": ["0312004"], "0312004": ["0305008"]})
    fees = [
        _fee({"item_code": "0329002", "item_name": "特级护理", "amount": "60.00"}, index=2),
        _fee({"item_code": "0305008", "item_name": "特殊口腔护理", "amount": "20.00"}, index=3),
    ]

    result = evaluate_r3(None, fees, matrix)

    assert result.verdict == OP_FLAG
    assert result.flag_kind == FLAG_KIND_VIOLATION
    finding = result.findings[0]
    assert finding.relation == "传递包含"
    assert finding.path == ("0329002", "0312004", "0305008")
    assert any("证据链" in note for note in result.notes)


def test_r3_requires_main_item_also_charged() -> None:
    """主项本身没收费 → 不构成「已收取主项又重复收取」，不报 R3。"""
    matrix = _matrix({"0301001": ["0303009"]})
    fees = [
        _fee({"item_code": "0303009", "item_name": "一次性注射器", "amount": "3.20"}, index=3),
        _fee({"item_code": "0302005", "item_name": "血常规检查", "amount": "25.00"}, index=4),
    ]

    result = evaluate_r3(None, fees, matrix)

    # 0301001 没收费 → 不是「已收主项又重复收取」；但两项之间矩阵没覆盖 → 不可判定
    assert result.verdict == OP_UNDECIDABLE
    assert result.reason == NOTE_UNCOVERED
    assert not result.findings


# ---------------------------------------------------------------------------
# R4 分解项目收费
# ---------------------------------------------------------------------------


def test_r4_flags_split_item_charge_for_multiple_children() -> None:
    """同一主项的内涵覆盖 ≥2 项已收费项目 → 分解项目收费疑点。"""
    matrix = _matrix({"0315009": ["0315010", "0315011"]})
    fees = [
        _fee(
            {
                "item_code": "0315009",
                "item_name": "肺功能检查（含通气测定）",
                "amount": "300.00",
                "occurred_at": "2026-03-18 10:00",
                "category_14": "03",
            },
            index=2,
        ),
        _fee(
            {
                "item_code": "0315010",
                "item_name": "肺功能通气测定",
                "amount": "220.00",
                "occurred_at": "2026-03-18 10:00",
                "category_14": "03",
            },
            index=3,
        ),
        _fee(
            {
                "item_code": "0315011",
                "item_name": "肺功能残气量测定",
                "amount": "200.00",
                "occurred_at": "2026-03-18 10:00",
                "category_14": "03",
            },
            index=4,
        ),
    ]

    result = evaluate_r4(None, fees, matrix)

    assert result.verdict == OP_FLAG
    assert result.flag_kind == FLAG_KIND_VIOLATION
    assert result.violation_suspected is True
    assert result.rule_id == RULE_R4
    assert result.reason == "同一诊疗被拆成多项分别收费"
    # 金额只算被拆开的那两项（主项本身不算疑点）
    assert result.amount == Decimal("420.00")
    assert len(result.findings) == 1
    finding = result.findings[0]
    assert finding.split_count == SPLIT_MIN_FOR_R4
    assert finding.child_codes == ("0315010", "0315011")
    assert finding.parent_code == "0315009"
    assert finding.parent_refs == ("费用明细!2",)


def test_r4_accepts_explicit_main_item_not_charged() -> None:
    """主项可显式给出（被拆分的那一项本身未必单独收费）。"""
    matrix = _matrix({"0315009": ["0315010", "0315011"]})
    fees = [
        _fee({"item_code": "0315010", "item_name": "肺功能通气测定", "amount": "220.00"}, index=2),
        _fee({"item_code": "0315011", "item_name": "肺功能残气量测定", "amount": "200.00"}, index=3),
    ]
    main_item = main_item_from_mapping(
        {
            "item_code": "0315009",
            "item_name": "肺功能检查（含通气测定）",
            "amount": "300.00",
        }
    )

    result = evaluate_r4(None, fees, matrix, main_item=main_item)

    assert result.verdict == OP_FLAG
    assert result.findings[0].parent_code == "0315009"
    assert result.findings[0].parent_name == "肺功能检查（含通气测定）"


def test_r3_and_r4_shapes_are_mutually_exclusive() -> None:
    """同一组不既报 R3 又报 R4 —— 同一笔钱不能被重复计入退费建议。"""
    matrix = _matrix({"0315009": ["0315010", "0315011"]})
    fees = [
        _fee({"item_code": "0315009", "item_name": "肺功能检查（含通气测定）", "amount": "300.00"}, index=2),
        _fee({"item_code": "0315010", "item_name": "肺功能通气测定", "amount": "220.00"}, index=3),
        _fee({"item_code": "0315011", "item_name": "肺功能残气量测定", "amount": "200.00"}, index=4),
    ]

    r3 = evaluate_r3(None, fees, matrix)
    r4 = evaluate_r4(None, fees, matrix)

    assert r4.verdict == OP_FLAG
    assert r3.verdict == OP_PASS
    assert not r3.findings
    assert any("R4" in note for note in r3.notes)


def test_r4_defers_single_child_to_r3() -> None:
    """只覆盖 1 项 → R4 不报（那是 R3 的形态）。"""
    matrix = _matrix({"0301001": ["0303009"]})
    fees = [
        _fee({"item_code": "0301001", "item_name": "静脉输液（含药物配置）", "amount": "12.50"}, index=2),
        _fee({"item_code": "0303009", "item_name": "一次性注射器", "amount": "3.20"}, index=3),
    ]

    r4 = evaluate_r4(None, fees, matrix)
    r3 = evaluate_r3(None, fees, matrix)

    assert r3.verdict == OP_FLAG
    assert r4.verdict == OP_PASS
    assert any("R3" in note for note in r4.notes)


# ---------------------------------------------------------------------------
# 半判定：矩阵未覆盖 / 矩阵不可用
# ---------------------------------------------------------------------------


def test_r3_undecidable_when_matrix_not_covered() -> None:
    """矩阵未覆盖 → 不可判定，理由写「矩阵未覆盖，需人工核实」，并给待补建议。"""
    matrix = _matrix({})
    fees = [
        _fee(
            {
                "item_code": "0312004",
                "item_name": "手术费（腹腔镜阑尾切除）",
                "amount": "1800.00",
                "occurred_at": "2026-03-24 13:00",
                "category_14": "06",
            },
            index=2,
        ),
        _fee(
            {
                "item_code": "0399001",
                "item_name": "特需材料使用费",
                "amount": "150.00",
                "occurred_at": "2026-03-24 13:00",
                "category_14": "08",
            },
            index=3,
        ),
    ]

    result = evaluate_r3(None, fees, matrix)

    assert result.verdict == OP_UNDECIDABLE
    assert result.reason == NOTE_UNCOVERED
    assert "矩阵未覆盖，需人工核实" in result.reason
    assert result.violation_suspected is False
    assert result.flag_kind == ""
    assert not result.findings
    # 待补矩阵条目建议：这一组组合要点名
    joined = " ".join(result.notes)
    assert "待补矩阵条目建议" in joined
    assert "0312004" in joined and "0399001" in joined


def test_r4_undecidable_when_matrix_not_covered() -> None:
    """矩阵未覆盖 → 不可判定，不猜结论。"""
    matrix = _matrix({})
    fees = [
        _fee(
            {
                "item_code": "0399002",
                "item_name": "肺功能报告解读费",
                "amount": "60.00",
                "occurred_at": "2026-03-18 10:00",
                "category_14": "03",
            },
            index=3,
        ),
    ]
    main_item = main_item_from_mapping(
        {
            "item_code": "0315009",
            "item_name": "肺功能检查（含通气测定）",
            "amount": "300.00",
        }
    )

    result = evaluate_r4(None, fees, matrix, main_item=main_item)

    assert result.verdict == OP_UNDECIDABLE
    assert result.reason == NOTE_UNCOVERED
    assert result.violation_suspected is False
    assert "待补矩阵条目建议" in " ".join(result.notes)


def test_matrix_unavailable_is_undecidable_not_empty_matrix() -> None:
    """矩阵不可用 → 不可判定（矩阵不可用），**不静默当空矩阵**。"""
    matrix = ConnotationMatrix(
        edges=[],
        items={},
        available=False,
        degraded_reason="矩阵文件读不到：/tmp/connotation_matrix.json",
    )
    fees = [
        _fee({"item_code": "0301001", "item_name": "静脉输液（含药物配置）", "amount": "12.50"}, index=2),
        _fee({"item_code": "0303009", "item_name": "一次性注射器", "amount": "3.20"}, index=3),
    ]

    r3 = evaluate_r3(None, fees, matrix)
    r4 = evaluate_r4(None, fees, matrix)

    assert r3.verdict == OP_UNDECIDABLE
    assert r3.reason == "矩阵不可用"
    assert "读不到" in r3.detail
    assert r4.verdict == OP_UNDECIDABLE
    assert r4.reason == "矩阵不可用"


def test_single_item_admission_passes_without_comparison() -> None:
    """只有一种项目时无可比对组合 → 通过，不制造噪音疑点。"""
    matrix = _matrix({})
    fees = [
        _fee({"item_code": "0302005", "item_name": "血常规检查", "amount": "25.00"}, index=2),
    ]

    result = evaluate_r3(None, fees, matrix)

    assert result.verdict == OP_PASS
    assert result.reason == "本次导出中无可比对的组合"


# ---------------------------------------------------------------------------
# 待补矩阵条目建议
# ---------------------------------------------------------------------------


def test_suggest_matrix_entries_lists_uncovered_pairs() -> None:
    """待补建议只列同时出现、矩阵没覆盖的组合。"""
    matrix = _matrix({"0301001": ["0303009"]})
    fees = [
        _fee({"item_code": "0301001", "item_name": "静脉输液（含药物配置）", "category_14": "05"}, index=2),
        _fee({"item_code": "0303009", "item_name": "一次性注射器", "category_14": "08"}, index=3),
        _fee({"item_code": "0302005", "item_name": "血常规检查", "category_14": "04"}, index=4),
    ]

    entries, total = suggest_matrix_entries(fees, matrix)

    # 已被矩阵覆盖的那一对不再列
    pairs = {(entry.code_a, entry.code_b) for entry in entries}
    assert ("0301001", "0303009") not in pairs
    assert ("0303009", "0301001") not in pairs
    assert total == 2  # 031? 剩 0301001×0302005、0302005×0303009 两组
    assert all(entry.reason for entry in entries)


def test_suggest_matrix_entries_prefers_same_category() -> None:
    """同归集类别的组合优先补录。"""
    matrix = _matrix({})
    fees = [
        _fee({"item_code": "0302005", "item_name": "血常规检查", "category_14": "04"}, index=2),
        _fee({"item_code": "0302006", "item_name": "尿常规检查", "category_14": "04"}, index=3),
        _fee({"item_code": "0301001", "item_name": "静脉输液（含药物配置）", "category_14": "05"}, index=4),
    ]

    entries, _total = suggest_matrix_entries(fees, matrix)

    assert entries[0].same_category is True
    assert {entries[0].code_a, entries[0].code_b} == {"0302005", "0302006"}


# ---------------------------------------------------------------------------
# 明文住院号不外泄
# ---------------------------------------------------------------------------


def test_result_dict_carries_no_plaintext_admission_no() -> None:
    """落盘 / 出站形态里查不到明文住院号。"""
    matrix = _matrix({"0301001": ["0303009"]})
    fees = [
        _fee({"item_code": "0301001", "item_name": "静脉输液（含药物配置）", "amount": "12.50"}, index=2),
        _fee({"item_code": "0303009", "item_name": "一次性注射器", "amount": "3.20"}, index=3),
    ]

    result = evaluate_r3(None, fees, matrix)
    payload = json.dumps(result.as_dict(), ensure_ascii=False)

    assert ADMISSION_NO not in payload
    assert "ZY2026" not in payload


# ---------------------------------------------------------------------------
# G2 算子金标准逐条对拍
# ---------------------------------------------------------------------------


def _gold_matrix(case: Dict[str, Any]) -> ConnotationMatrix:
    pairs = case["input"].get("matrix") or {}
    return _matrix({str(k): list(v) for k, v in pairs.items()})


def _gold_fees(case: Dict[str, Any]) -> List[FeeLine]:
    fees: List[FeeLine] = []
    for index, payload in enumerate(case["input"].get("fee_lines") or []):
        fees.append(_fee(payload, index=index + 2))
    return fees


@pytest.mark.parametrize(
    "case_id,rule_id",
    [
        ("G2-FRAUD-003", RULE_R3),
        ("G2-FRAUD-005", RULE_R4),
        ("G2-ADD-007", RULE_R3),
        ("G2-ADD-008", RULE_R4),
    ],
)
def test_gold_operator_cases_match(case_id: str, rule_id: str) -> None:
    """G2 金标准逐条对拍：verdict、疑点性质、依据三件套都要对得上。"""
    case = _gold_case(case_id)
    matrix = _gold_matrix(case)
    fees = _gold_fees(case)
    main_payload = case["input"].get("main_item")
    main_item = main_item_from_mapping(main_payload) if main_payload else None

    if rule_id == RULE_R3:
        result = evaluate_r3(None, fees, matrix, main_item=main_item)
    else:
        result = evaluate_r4(None, fees, matrix, main_item=main_item)

    assert result.verdict == case["expected_verdict"], case_id
    assert result.flag_kind == (case.get("flag_kind") or ""), case_id
    assert basis_matches(rule_id, case["expected_basis"]), case_id
    assert result.evidence["文件"] == case["expected_basis"]["文件"]
    assert result.evidence["文号"] == case["expected_basis"]["文号"]
    if case["expected_verdict"] == OP_UNDECIDABLE:
        assert result.violation_suspected is False
        assert not result.findings


def test_gold_case_g2_fraud_003_is_repeat_charge() -> None:
    """官方案例 fraud-003：手术费已含术中器械，又单独收「术中器械使用费」。"""
    case = _gold_case("G2-FRAUD-003")
    result = evaluate_r3(None, _gold_fees(case), _gold_matrix(case))

    assert result.verdict == OP_FLAG
    assert result.flag_kind == FLAG_KIND_VIOLATION
    assert result.evidence["条款"] == BASIS_R3.clause
    finding = result.findings[0]
    assert finding.parent_code == "0312004"
    assert finding.child_codes == ("0316005",)
    assert finding.amount == Decimal("120.00")


def test_gold_case_g2_fraud_005_is_split_charge() -> None:
    """官方案例 fraud-005：检查项目 300 元含 A+B 两步骤，被拆开收费合计 420 元。"""
    case = _gold_case("G2-FRAUD-005")
    main_item = main_item_from_mapping(case["input"]["main_item"])
    result = evaluate_r4(
        None, _gold_fees(case), _gold_matrix(case), main_item=main_item
    )

    assert result.verdict == OP_FLAG
    assert result.flag_kind == FLAG_KIND_VIOLATION
    assert result.evidence["条款"] == BASIS_R4.clause
    assert result.amount == Decimal("420.00")
    assert result.findings[0].split_count == 2


def test_gold_case_g2_add_007_matrix_not_covered() -> None:
    """半判定样本：矩阵缺项时宁可不可判定，也不输出猜出来的重复收费。"""
    case = _gold_case("G2-ADD-007")
    result = evaluate_r3(None, _gold_fees(case), _gold_matrix(case))

    assert result.verdict == OP_UNDECIDABLE
    assert result.reason == NOTE_UNCOVERED
    assert not result.findings


def test_gold_case_g2_add_008_matrix_not_covered() -> None:
    """半判定样本：分解项目收费同样受矩阵约束。"""
    case = _gold_case("G2-ADD-008")
    main_item = main_item_from_mapping(case["input"]["main_item"])
    result = evaluate_r4(
        None, _gold_fees(case), _gold_matrix(case), main_item=main_item
    )

    assert result.verdict == OP_UNDECIDABLE
    assert result.reason == NOTE_UNCOVERED
    assert not result.findings


# ---------------------------------------------------------------------------
# 底座行为
# ---------------------------------------------------------------------------


def test_analysis_skips_other_admission_and_notes_it() -> None:
    """不属于本次住院的费用行不进判定，但要在说明里点名。"""
    matrix = _matrix({"0301001": ["0303009"]})
    fees = [
        _fee({"item_code": "0301001", "item_name": "静脉输液（含药物配置）"}, index=2),
        _fee(
            {"item_code": "0303009", "item_name": "一次性注射器"},
            index=3,
            admission_no="ZY20260909009",
        ),
    ]

    analysis = analyze_connotation(fees, matrix, admission_no=ADMISSION_NO)
    result = evaluate_r3(_admission(), fees, matrix)

    assert analysis.skipped_other_admission == 1
    assert any("不属于本次住院" in note for note in result.notes)
    # 过滤后只剩一项 → 无可比对组合 → 通过，不制造假疑点
    assert result.verdict == OP_PASS


def test_same_code_duplicate_charges_are_flagged_for_manual_review() -> None:
    """同一项目码多笔收取：不在 R3 口径内，但要留说明让人工核实。"""
    matrix = _matrix({})
    fees = [
        _fee({"item_code": "0302005", "item_name": "血常规检查"}, index=2),
        _fee({"item_code": "0302005", "item_name": "血常规检查"}, index=3),
    ]

    result = evaluate_r3(None, fees, matrix)

    assert any("同一项目码" in note for note in result.notes)
    assert any("需人工核实" in note for note in result.notes)


def test_matrix_verdict_status_is_respected() -> None:
    """底座只用矩阵给出的结论：未覆盖不猜、不可用不静默当空集。"""
    matrix = _matrix({})
    assert matrix.verdict("0301001", "0303009").status == MATRIX_MISS
    unavailable = ConnotationMatrix(edges=[], items={}, available=False)
    assert unavailable.verdict("0301001", "0303009").status == MATRIX_UNAVAILABLE
