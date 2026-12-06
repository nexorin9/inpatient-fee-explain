"""判定算子 R6 / R8 / R9 / R10 / R11 的验收测试。

覆盖任务书要求的五类算子 + R9 缺表降级：

1. **R6 解释单必填项** —— 齐全则通过；缺项**逐项报出缺哪一项**；
2. **R8 结算单据必填项** —— 同一套结构校验扩到医保结算单据；
3. **R9 自费同意** —— 知情同意表单未接入 → **不可判定 · 需人工核实**
   （不得默认「已同意」）；已接入且有记录 → 通过；已接入但查无记录 → 标疑点
   且**不判违规**；
4. **R10 14 类归集** —— 字典命中 → 通过并给出归集口径行；字典未覆盖 → 不可判定，
   **不猜类别**；字典不可用 → 不可判定；
5. **R11 导出脱敏** —— 导出物含明文住院号 / 未掩码姓名 → 疑点并拒导出；
   未授权科室导出 → 拒导出；掩码后放行；**导出物与结论里查不到明文住院号**。

另外用 G2 算子金标准（``tests/gold/operators/``，人工标注 + 官方案例集复用）
逐条对拍 R6 / R8 / R9 / R10 / R11 的 6 条样例：verdict 与疑点性质必须逐条一致，
依据的文件与文号必须对得上 —— 这是「凭什么说它判得对」的证据。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from inpatient_fee_explain.binding.matrix import (
    STATUS_COVERED,
    STATUS_MISS,
    STATUS_UNAVAILABLE,
    Category14Dictionary,
    load_category14_dictionary,
)
from inpatient_fee_explain.binding.operators import (
    BASIS_R10,
    BASIS_R11,
    BASIS_R6,
    BASIS_R8,
    BASIS_R9,
    FLAG_KIND_EVIDENCE_MISSING,
    FLAG_KIND_VIOLATION,
    OP_FLAG,
    OP_PASS,
    OP_UNDECIDABLE,
    RULE_R10,
    RULE_R11,
    RULE_R6,
    RULE_R8,
    RULE_R9,
    basis_matches,
)
from inpatient_fee_explain.binding.operators_documents import (
    DOCUMENT_REQUIRED_FIELDS,
    ConsentRecord,
    ConsentSource,
    category_line,
    evaluate_r6,
    evaluate_r8,
    evaluate_r9,
    evaluate_r10,
    evaluate_r11,
    find_export_leaks,
    missing_document_fields,
)
from inpatient_fee_explain.models import FeeLine, build_entity
from inpatient_fee_explain.outbound.masking import (
    EXPORT_DEPARTMENTS_ENV,
    ExportGuard,
    ExportNotAllowedError,
    mask_export_payload,
    mask_name,
)

GOLD_OPERATOR_DIR = Path(__file__).resolve().parent / "gold" / "operators"

#: 测试用住院号（明文，只在内存里活着，不应出现在任何落盘产物里）
ADMISSION_NO = "ZY20260320001"


# ---------------------------------------------------------------------------
# 场景构造
# ---------------------------------------------------------------------------


def _with_tz(text: str) -> str:
    """给「2026-03-20 09:00」这种不带时区的时间补上 Asia/Shanghai。"""
    if not text:
        return text
    if text.endswith("Z") or "+" in text[10:] or text[10:].count("-") > 0:
        return text
    return f"{text}:00+08:00" if len(text) == 16 else f"{text}+08:00"


def _fee(payload: Optional[Dict[str, Any]] = None, **overrides: Any) -> FeeLine:
    payload = payload or {}
    values = {
        "fee_line_id": payload.get("fee_line_id", "F-R6R11-001"),
        "admission_no": payload.get("admission_no", ADMISSION_NO),
        "item_code": payload.get("item_code", "0302005"),
        "item_name": payload.get("item_name", "血常规检查"),
        "amount": payload.get("amount", "25.00"),
        "charge_type": payload.get("charge_type", "按次"),
        "occurred_at": _with_tz(payload.get("occurred_at", "2026-03-20 09:00")),
        "category_14": payload.get("category_14", ""),
        "source_row_ref": payload.get("source_row_ref", "费用明细!2"),
    }
    values.update(overrides)
    built, dirty = build_entity(FeeLine, values, entity="fee")
    assert built is not None and dirty is None, dirty
    return built


def _document(**overrides: Any) -> Dict[str, Any]:
    fields = {
        "fee_line_id": "F-R6R11-001",
        "item_name": "血常规检查",
        "amount": "25.00",
        "occurred_at": "2026-03-20 09:00",
        "order_no": "ORD-0001",
        "execution_no": "EXE-0001",
    }
    fields.update(overrides.pop("fields", {}))
    payload: Dict[str, Any] = {"kind": "explanation", "fields": fields}
    payload.update(overrides)
    return payload


def _export(**overrides: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "kind": "住院费用明细导出",
        "columns": ["住院号", "姓名", "项目名称", "金额"],
        "rows": [[ADMISSION_NO, "张*", "血常规检查", "25.00"]],
    }
    payload.update(overrides)
    return payload


def _gold_cases() -> List[dict]:
    cases: List[dict] = []
    for path in sorted(GOLD_OPERATOR_DIR.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        cases.extend(payload.get("cases", []))
    return [
        case
        for case in cases
        if case.get("rule_id") in {RULE_R6, RULE_R8, RULE_R9, RULE_R10, RULE_R11}
    ]


# ---------------------------------------------------------------------------
# R6 · 如实出具费用单据
# ---------------------------------------------------------------------------


def test_r6_pass_when_all_required_fields_present():
    result = evaluate_r6(_document())
    assert result.verdict == OP_PASS
    assert result.rule_id == RULE_R6
    assert result.violation_suspected is False
    assert result.evidence["文件"] == BASIS_R6.file
    assert "第十五条" in result.evidence["条款"]


@pytest.mark.parametrize(
    "missing_key, missing_label",
    [
        ("item_name", "项目名"),
        ("amount", "金额"),
        ("occurred_at", "发生时间"),
        ("order_no", "医嘱号"),
        ("execution_no", "执行记录号"),
    ],
)
def test_r6_reports_which_required_field_is_missing(missing_key, missing_label):
    fields = {
        "item_name": "血常规检查",
        "amount": "25.00",
        "occurred_at": "2026-03-20 09:00",
        "order_no": "ORD-0001",
        "execution_no": "EXE-0001",
    }
    fields[missing_key] = ""
    result = evaluate_r6({"kind": "explanation", "fields": fields})
    assert result.verdict == OP_FLAG
    assert result.flag_kind == FLAG_KIND_VIOLATION
    assert missing_label in result.reason
    assert missing_label in result.detail
    # 只报缺的那一项，不把齐全的项也报成缺
    for key, label in DOCUMENT_REQUIRED_FIELDS:
        if key == missing_key:
            continue
        assert label not in result.reason


def test_r6_reports_non_numeric_amount_as_missing():
    result = evaluate_r6({"kind": "explanation", "fields": {"amount": "详见医嘱"}})
    assert result.verdict == OP_FLAG
    assert "金额" in result.reason


def test_r6_missing_document_fields_lists_every_missing_item():
    missing = missing_document_fields({"item_name": "血常规检查"})
    assert missing == ["金额", "发生时间", "医嘱号", "执行记录号"]


# ---------------------------------------------------------------------------
# R8 · 医保直接结算须提供结算单据
# ---------------------------------------------------------------------------


def test_r8_pass_when_settlement_fields_complete():
    result = evaluate_r8({"kind": "settlement", "fields": _document()["fields"]})
    assert result.verdict == OP_PASS
    assert result.rule_id == RULE_R8
    assert result.evidence["文件"] == BASIS_R8.file
    assert "第二十三条" in result.evidence["条款"]


def test_r8_flags_missing_settlement_field():
    fields = dict(_document()["fields"])
    fields["execution_no"] = ""
    result = evaluate_r8({"kind": "settlement", "fields": fields})
    assert result.verdict == OP_FLAG
    assert result.flag_kind == FLAG_KIND_VIOLATION
    assert "执行记录号" in result.reason


# ---------------------------------------------------------------------------
# R9 · 自费项须经参保人或近亲属同意
# ---------------------------------------------------------------------------


def test_r9_undecidable_when_consent_form_not_connected():
    """表单未接入 → 不可判定 · 需人工核实，**不得**默认「已同意」。"""
    result = evaluate_r9(
        _fee({"item_code": "0399100", "item_name": "自费药品（丙类）", "amount": "860.00"}),
        self_pay=True,
        consent_source=ConsentSource(records=()),
    )
    assert result.verdict == OP_UNDECIDABLE
    assert result.rule_id == RULE_R9
    assert result.violation_suspected is False
    assert "知情同意表单" in result.reason
    assert "不可判定" in result.detail
    assert result.evidence["文件"] == BASIS_R9.file


def test_r9_undecidable_when_consent_source_is_none():
    result = evaluate_r9(_fee(), self_pay=True, consent_source=None)
    assert result.verdict == OP_UNDECIDABLE
    assert "不可判定" in result.detail


def test_r9_pass_when_consent_record_found():
    fee = _fee({"fee_line_id": "F-CONSENT-1", "item_code": "0399100"})
    source = ConsentSource(
        records=(
            ConsentRecord(
                fee_line_id="F-CONSENT-1",
                item_code="0399100",
                consent_time=datetime.fromisoformat("2026-03-20 08:30:00+08:00"),
                consented_by="张三（近亲属）",
                source_row_ref="知情同意!3",
            ),
        )
    )
    result = evaluate_r9(fee, self_pay=True, consent_source=source)
    assert result.verdict == OP_PASS
    assert result.rule_id == RULE_R9
    assert "知情同意!3" in result.detail
    # 签署人姓名属患者明细文本，**不进结论**
    assert "张三" not in result.detail
    assert "张三" not in json.dumps(result.as_dict(), ensure_ascii=False)


def test_r9_flags_missing_consent_record_without_claiming_violation():
    fee = _fee({"fee_line_id": "F-CONSENT-2", "item_code": "0399100"})
    source = ConsentSource(
        records=(
            ConsentRecord(
                fee_line_id="F-OTHER",
                item_code="0399200",
                source_row_ref="知情同意!9",
            ),
        ),
        connected=True,
    )
    result = evaluate_r9(fee, self_pay=True, consent_source=source)
    assert result.verdict == OP_FLAG
    assert result.flag_kind == FLAG_KIND_EVIDENCE_MISSING
    assert result.violation_suspected is False
    assert "未见知情同意记录" in result.reason


def test_r9_pass_for_non_self_pay_line():
    result = evaluate_r9(_fee(), self_pay=False, consent_source=ConsentSource(records=()))
    assert result.verdict == OP_PASS
    assert "不适用" in result.reason


def test_r9_undecidable_when_self_pay_scope_unknown():
    """连是不是自费都不知道 → 判不了，不猜。"""
    result = evaluate_r9(_fee(), self_pay=None, self_pay_codes=())
    assert result.verdict == OP_UNDECIDABLE
    assert "自费口径" in result.reason


def test_r9_uses_self_pay_directory_when_scope_provided():
    fee = _fee({"item_code": "0399100"})
    source = ConsentSource(records=())
    hit = evaluate_r9(fee, self_pay_codes=("0399100",), consent_source=source)
    assert hit.verdict == OP_UNDECIDABLE
    assert "自费" in hit.detail

    miss = evaluate_r9(
        _fee({"item_code": "0302005"}),
        self_pay_codes=("0399100",),
        consent_source=source,
    )
    assert miss.verdict == OP_PASS


# ---------------------------------------------------------------------------
# R10 · 14 类费用归集口径
# ---------------------------------------------------------------------------


def test_r10_pass_when_dictionary_covers_item_code():
    result = evaluate_r10(
        _fee({"item_code": "0304002", "item_name": "床位费（普通病房）"}),
        category_map={"0304002": "01"},
    )
    assert result.verdict == OP_PASS
    assert result.rule_id == RULE_R10
    assert "01" in result.reason
    assert "床位" in result.reason
    assert result.evidence["文件"] == BASIS_R10.file


def test_r10_undecidable_when_dictionary_does_not_cover_item_code():
    """字典未覆盖 → 不可判定，**不猜类别**。"""
    result = evaluate_r10(
        _fee({"item_code": "0399900", "item_name": "其他诊疗费"}),
        category_map={},
    )
    assert result.verdict == OP_UNDECIDABLE
    assert result.violation_suspected is False
    assert "未覆盖" in result.reason
    assert "不可判定" in result.detail
    assert "0399900" in result.detail


def test_r10_undecidable_when_dictionary_unavailable():
    result = evaluate_r10(_fee({"item_code": "0302005"}))
    assert result.verdict == OP_UNDECIDABLE
    assert "字典不可用" in result.reason


def test_r10_baseline_dictionary_resolves_real_item_code():
    """随包 14 类字典（官方顺序号口径）能覆盖投递样例里的项目码。"""
    dictionary = load_category14_dictionary()
    assert dictionary.available
    result = evaluate_r10(
        _fee({"item_code": "0301001", "item_name": "静脉输液（含药物配置）"}),
        dictionary=dictionary,
    )
    assert result.verdict == OP_PASS
    assert "治疗" in result.reason


def test_r10_category_line_carries_basis_for_evidence_card():
    line = category_line(
        _fee({"item_code": "0304002"}),
        category_map={"0304002": "01"},
    )
    assert line["status"] == STATUS_COVERED
    assert line["category_code"] == "01"
    assert line["category_name"] == "床位"
    assert line["label"] == "床位（01）"
    assert line["basis"]["文件"] == BASIS_R10.file


def test_r10_category_line_marks_uncovered_without_guessing():
    line = category_line(_fee({"item_code": "0399900"}), category_map={})
    assert line["status"] == STATUS_MISS
    assert line["covered"] is False
    assert line["category_code"] == ""
    assert line["category_name"] == ""


def test_r10_does_not_mix_local_connotation_category_codes():
    """费用行自带的 category_14 是**院内内涵分组**，不能当官方 14 类用。"""
    fee = _fee({"item_code": "0399900", "category_14": "09"})
    result = evaluate_r10(fee, category_map={})
    assert result.verdict == OP_UNDECIDABLE
    assert "治疗" not in result.reason


# ---------------------------------------------------------------------------
# R11 · 费用明细不得违规外流
# ---------------------------------------------------------------------------


def test_r11_flags_export_containing_plain_admission_no():
    result = evaluate_r11(_export(), admission_nos=(ADMISSION_NO,))
    assert result.verdict == OP_FLAG
    assert result.rule_id == RULE_R11
    assert result.flag_kind == FLAG_KIND_VIOLATION
    assert result.violation_suspected is True
    assert "住院号" in result.detail
    # 结论里不回显明文住院号
    assert ADMISSION_NO not in result.detail
    assert ADMISSION_NO not in json.dumps(result.as_dict(), ensure_ascii=False)


def test_r11_flags_export_with_unmasked_name():
    payload = _export(rows=[[ADMISSION_NO, "张三", "血常规检查", "25.00"]])
    result = evaluate_r11(payload)
    assert result.verdict == OP_FLAG
    assert "姓名" in result.detail
    assert "张三" not in result.detail


def test_r11_flags_export_from_unauthorized_department():
    result = evaluate_r11(
        _export(),
        requesting_dept="财务科",
        allowed_departments=("住院收费处",),
    )
    assert result.verdict == OP_FLAG
    assert result.flag_kind == FLAG_KIND_VIOLATION
    assert "授权" in result.detail


def test_r11_passes_for_masked_export_from_authorized_department():
    masked = mask_export_payload(_export())
    result = evaluate_r11(
        masked,
        admission_nos=(ADMISSION_NO,),
        requesting_dept="住院收费处",
        allowed_departments=("住院收费处",),
    )
    assert result.verdict == OP_PASS
    assert result.violation_suspected is False


def test_r11_masked_export_contains_no_plain_admission_no():
    masked = mask_export_payload(_export())
    flat = json.dumps(masked, ensure_ascii=False)
    assert ADMISSION_NO not in flat
    assert "张*" in flat
    assert "血常规检查" in flat  # 金额与项目名保留 —— 家属要看的正是这些


def test_r11_export_guard_denies_when_authorization_missing(monkeypatch):
    monkeypatch.delenv(EXPORT_DEPARTMENTS_ENV, raising=False)
    guard = ExportGuard.from_env()
    with pytest.raises(ExportNotAllowedError) as excinfo:
        guard.check("住院收费处")
    assert excinfo.value.code == "EXPORT_NOT_ALLOWED"
    assert "住院收费处" not in str(excinfo.value)


def test_r11_export_guard_allows_configured_department(monkeypatch):
    monkeypatch.setenv(EXPORT_DEPARTMENTS_ENV, "住院收费处,财务科")
    guard = ExportGuard.from_env()
    guard.check("住院收费处")
    with pytest.raises(ExportNotAllowedError):
        guard.check("信息科")


def test_r11_find_export_leaks_reports_row_and_column():
    leaks = find_export_leaks(_export())
    assert len(leaks) == 1
    assert leaks[0].row_index == 1
    assert leaks[0].column == "住院号"
    assert leaks[0].kind == "明文住院号"


def test_r11_mask_name_keeps_surname_only():
    assert mask_name("张三") == "张*"
    assert mask_name("欧阳明月") == "欧***"
    assert mask_name("") == ""


# ---------------------------------------------------------------------------
# G2 算子金标准逐条对拍（R6 / R8 / R9 / R10 / R11 共 6 条）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", _gold_cases(), ids=lambda case: case["case_id"])
def test_gold_operator_cases_match(case):
    """金标准逐条对拍：结论、疑点性质、依据三样都要对上。"""
    payload = case["input"]

    if case["rule_id"] == RULE_R6:
        result = evaluate_r6(payload["document"])
    elif case["rule_id"] == RULE_R8:
        result = evaluate_r8(payload["document"])
    elif case["rule_id"] == RULE_R9:
        fee_payload = dict(payload["fee_line"])
        fee = _fee(fee_payload)
        source = ConsentSource(
            records=tuple(
                ConsentRecord(
                    fee_line_id=record.get("fee_line_id", ""),
                    item_code=record.get("item_code", ""),
                    source_row_ref=record.get("source_row_ref", ""),
                )
                for record in payload.get("consent_records", [])
            )
        )
        result = evaluate_r9(
            fee,
            self_pay=bool(fee_payload.get("self_pay", False)),
            consent_source=source,
        )
    elif case["rule_id"] == RULE_R10:
        fee = _fee(payload["fee_line"])
        result = evaluate_r10(fee, category_map=payload.get("category_map", {}))
    elif case["rule_id"] == RULE_R11:
        result = evaluate_r11(payload["export"])
    else:  # pragma: no cover - 参数已按规则过滤
        pytest.skip(f"未覆盖的规则 {case['rule_id']}")

    assert result.verdict == case["expected_verdict"], case["case_id"]
    assert result.flag_kind == (case.get("flag_kind") or ""), case["case_id"]
    assert basis_matches(case["rule_id"], case["expected_basis"]), (
        f"{case['case_id']} 依据不符：{result.evidence} vs {case['expected_basis']}"
    )


def test_gold_cases_cover_all_five_operators():
    rules = {case["rule_id"] for case in _gold_cases()}
    assert rules == {RULE_R6, RULE_R8, RULE_R9, RULE_R10, RULE_R11}
    assert len(_gold_cases()) == 6
