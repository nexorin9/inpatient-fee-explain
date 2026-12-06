"""歧义拒绝与拒判的验收测试。

覆盖任务书要求的三组断言：

1. **歧义** —— 多解时输出候选清单（各带命中层与 HIS 行号），
   ``verdict=ambiguous``、**不自动取第一条**、标「需人工指定」；
2. **拒判** —— 无医嘱命中 → 拒判并标「无依据」（**不判违规**）；
   医嘱已作废 → 拒判并标原因；
3. **人工指定后收敛** —— 选定候选后结论转「已绑定」，结果落库（幂等）、
   审计留痕，且**可复现**；指定清单外的医嘱必须报错且不落库。

另外用 G1 人工标注金标准里的歧义样例做交叉验证：并列多解必须一律
判成 ambiguous（不自动取第一条），这是金标准 8 条歧义样例的硬要求。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from inpatient_fee_explain.audit.hmac import admission_hash
from inpatient_fee_explain.audit.ledger import (
    ACTION_ATTRIBUTION_AMBIGUOUS,
    ACTION_ATTRIBUTION_REJECTED,
    ACTION_MANUAL_SELECTION,
    AuditLedger,
)
from inpatient_fee_explain.binding.ambiguity import (
    DECISION_AMBIGUOUS,
    DECISION_BOUND,
    DECISION_REJECTED,
    JUDGEMENT_NO_BASIS,
    JUDGEMENT_ORDER_VOID,
    ManualBindingStore,
    SelectionNotAllowedError,
    SelectionNotRequiredError,
    basis_fingerprint,
    decide,
    record_decision_audit,
    resolve_manual_selection,
    summarize,
)
from inpatient_fee_explain.binding.binder import (
    REJECT_NO_ORDER,
    REJECT_ORDER_VOID,
    bind_fee_line,
)
from inpatient_fee_explain.models import (
    AdmissionRef,
    ExecutionRef,
    FeeLine,
    OrderRef,
    build_entity,
)

GOLD_DIR = Path(__file__).resolve().parent / "gold" / "binding"


# ---------------------------------------------------------------------------
# 场景构造
# ---------------------------------------------------------------------------


def _fee(**overrides) -> FeeLine:
    values = {
        "fee_line_id": "F1601",
        "admission_no": "ZY20260315002",
        "item_code": "0306001",
        "item_name": "雾化吸入",
        "amount": "18.00",
        "charge_type": "按次",
        "occurred_at": "2026-03-20 09:00:00+08:00",
        "category_14": "09",
        "order_no": "",
        "source_row_ref": "费用明细!2",
    }
    values.update(overrides)
    return FeeLine(**values)


def _order(**overrides) -> OrderRef:
    values = {
        "order_no": "O20260320001",
        "admission_no": "ZY20260315002",
        "item_code": "0306001",
        "order_content": "雾化吸入，按次",
        "order_time": "2026-03-20 08:00:00+08:00",
        "order_dept": "呼吸内科",
        "order_doctor": "李医生",
        "order_status": "有效",
        "source_row_ref": "医嘱!2",
    }
    values.update(overrides)
    return OrderRef(**values)


def _execution(**overrides) -> ExecutionRef:
    values = {
        "execution_no": "E20260320001",
        "order_no": "O20260320001",
        "exec_time": "2026-03-20 08:30:00+08:00",
        "exec_nurse": "护士张",
        "exec_dept": "呼吸内科",
        "exec_result": "完成",
        "source_row_ref": "护理执行!2",
    }
    values.update(overrides)
    return ExecutionRef(**values)


def _admission(**overrides) -> AdmissionRef:
    values = {
        "admission_no": "ZY20260315002",
        "admit_time": "2026-03-15 00:00:00+08:00",
        "discharge_time": "2026-03-25 00:00:00+08:00",
        "dept": "呼吸内科",
        "source_row_ref": "住院登记!2",
    }
    values.update(overrides)
    return AdmissionRef(**values)


def _ambiguous_result():
    """同住院同项目两条医嘱，先后开立，都有执行记录 —— 四层过后仍并列。"""
    orders = [
        _order(order_no="O20260320001", order_time="2026-03-20 08:00:00+08:00", source_row_ref="医嘱!2"),
        _order(order_no="O20260320002", order_time="2026-03-20 08:10:00+08:00", source_row_ref="医嘱!3"),
    ]
    executions = [
        _execution(execution_no="E20260320001", order_no="O20260320001", source_row_ref="护理执行!2"),
        _execution(execution_no="E20260320002", order_no="O20260320002", source_row_ref="护理执行!3"),
    ]
    return bind_fee_line(_fee(), orders, executions, admission=_admission())


# ---------------------------------------------------------------------------
# 1. 歧义
# ---------------------------------------------------------------------------


def test_ambiguous_lists_candidates_and_never_picks_first():
    """多解时输出候选清单，且**不自动取第一条**。"""
    result = _ambiguous_result()
    assert result.verdict == "ambiguous"

    decision = decide(result)
    assert decision.verdict == DECISION_AMBIGUOUS
    assert decision.requires_manual_selection is True
    assert decision.judgement == "需人工指定"

    # 候选清单：两条都在，各带命中层与 HIS 行号
    assert decision.candidate_order_nos == ("O20260320001", "O20260320002")
    for candidate in decision.candidates:
        assert candidate.matched_layers  # 命中了哪几层说得清
        assert candidate.source_row_refs["fee"] == "费用明细!2"
        assert candidate.source_row_refs["order"].startswith("医嘱!")
        assert candidate.source_row_refs["execution"].startswith("护理执行!")

    # **没有**任何候选被自动选中
    assert decision.selected is None
    assert all(item.selected is False for item in decision.candidates)
    assert decision.selected_order_no == ""

    # 候选清单写进事件流后依然没有选中项
    payload = decision.as_dict()
    assert payload["verdict"] == DECISION_AMBIGUOUS
    assert payload["requires_manual_selection"] is True
    assert not any(item["selected"] for item in payload["candidates"])


def test_ambiguous_basis_says_needs_human_selection():
    """歧义结论要讲清「哪两条并列、分别在哪一行」。"""
    decision = decide(_ambiguous_result())
    assert "O20260320001" in decision.basis
    assert "O20260320002" in decision.basis
    assert "医嘱!" in decision.basis
    assert any("人工指定" in note for note in decision.notes)


def test_ambiguous_gold_cases_all_rejected_from_auto_pick():
    """G1 金标准里的 8 条歧义样例：一律判 ambiguous，且不指定唯一医嘱。"""
    cases = []
    for path in sorted(GOLD_DIR.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        cases.extend(payload.get("cases", []))
    ambiguous_cases = [c for c in cases if c["expected_verdict"] == "ambiguous"]
    assert len(ambiguous_cases) >= 5

    for case in ambiguous_cases:
        payload = case["input"]
        fee, _ = build_entity(FeeLine, payload["fee_line"], entity="fee")
        orders = [
            build_entity(OrderRef, item, entity="order")[0] for item in payload["orders"]
        ]
        executions = [
            build_entity(ExecutionRef, item, entity="execution")[0]
            for item in payload["executions"]
        ]
        admission = build_entity(AdmissionRef, payload["admission"], entity="admission")[0]
        result = bind_fee_line(fee, orders, executions, admission=admission)
        decision = decide(result)

        assert decision.verdict == DECISION_AMBIGUOUS, case["case_id"]
        assert decision.requires_manual_selection is True
        assert decision.selected is None
        assert len(decision.candidates) >= 2, case["case_id"]
        # 金标准列出的并列候选必须都在清单里
        expected = case["expected_binding"].get("candidates") or []
        assert set(expected) <= set(decision.candidate_order_nos), case["case_id"]


# ---------------------------------------------------------------------------
# 2. 拒判
# ---------------------------------------------------------------------------


def test_rejected_when_no_order_found_marks_no_basis_not_violation():
    """无医嘱命中 → 拒判并标「无依据」，**不判违规**。"""
    result = bind_fee_line(_fee(), [], [], admission=_admission())
    assert result.verdict == "unbound"

    decision = decide(result)
    assert decision.verdict == DECISION_REJECTED
    assert decision.judgement == JUDGEMENT_NO_BASIS
    assert decision.violation_suspected is False
    assert decision.candidates == ()
    assert "无依据" in decision.basis
    # 讲不清也要讲得清：说清卡在哪一层
    assert any(item.code == REJECT_NO_ORDER for item in decision.rejection_reasons)


def test_rejected_when_order_voided_marks_reason():
    """医嘱已作废 → 拒判并标原因（带 HIS 行号）。"""
    orders = [_order(order_status="作废", source_row_ref="医嘱!2")]
    result = bind_fee_line(_fee(), orders, [], admission=_admission())

    decision = decide(result)
    assert decision.verdict == DECISION_REJECTED
    assert decision.judgement == JUDGEMENT_ORDER_VOID
    assert decision.violation_suspected is False
    reasons = {item.code: item for item in decision.rejection_reasons}
    assert REJECT_ORDER_VOID in reasons
    assert reasons[REJECT_ORDER_VOID].source_row_ref == "医嘱!2"
    assert "作废" in decision.basis


def test_rejected_never_marks_violation():
    """拒判层只判「依据能否回溯」，不判违规（违规由判定算子给）。"""
    cases = [
        bind_fee_line(_fee(), [], [], admission=_admission()),
        bind_fee_line(
            _fee(),
            [_order(order_status="作废")],
            [],
            admission=_admission(),
        ),
        bind_fee_line(
            _fee(),
            [_order(order_dept="神经内科")],
            [_execution(exec_dept="呼吸内科")],
            admission=_admission(),
        ),
    ]
    for result in cases:
        decision = decide(result)
        assert decision.verdict == DECISION_REJECTED
        assert decision.violation_suspected is False
        assert decision.rejection_reasons


def test_summarize_reports_rejection_rate():
    """拒判率可度量（任务 25 的混淆矩阵要用同一口径）。"""
    decisions = [
        decide(_ambiguous_result()),
        decide(bind_fee_line(_fee(), [], [], admission=_admission())),
        decide(bind_fee_line(_fee(), [_order()], [_execution()], admission=_admission())),
    ]
    stats = summarize(decisions)
    assert stats["total"] == 3
    assert stats["ambiguous"] == 1
    assert stats["rejected"] == 1
    assert stats["bound"] == 1
    assert stats["rejection_rate"] == pytest.approx(2 / 3)


# ---------------------------------------------------------------------------
# 3. 人工指定后收敛
# ---------------------------------------------------------------------------


def test_manual_selection_converges_to_bound_and_persists():
    """人工指定候选 → 结论收敛为已绑定，结果落库并记审计。"""
    decision = decide(_ambiguous_result())
    store = ManualBindingStore()
    audit = AuditLedger()
    moment = datetime.fromisoformat("2026-03-20 10:00:00+08:00")

    resolved = resolve_manual_selection(
        decision,
        "O20260320002",
        actor="收费员张三",
        store=store,
        audit=audit,
        at=moment,
    )

    assert resolved.verdict == DECISION_BOUND
    assert resolved.requires_manual_selection is False
    assert resolved.selected_order_no == "O20260320002"
    assert resolved.resolved_by == "收费员张三"
    assert resolved.resolved_at == moment.isoformat(timespec="seconds")
    # 只有被指定的那条被选中
    assert resolved.selected is not None
    assert resolved.selected.order_no == "O20260320002"
    assert [item.selected for item in resolved.candidates] == [False, True]

    # 落库：一条当前结论，指到 HIS 行
    assert store.count() == 1
    row = store.get(
        admission_hash=decision.admission_hash, fee_line_id=decision.fee_line_id
    )
    assert row is not None
    assert row["selected_order_no"] == "O20260320002"
    assert row["selected_execution_no"] == "E20260320002"
    assert row["source_row_ref"] == "医嘱!3"
    assert row["basis_fingerprint"] == basis_fingerprint(
        next(item for item in decision.candidates if item.order_no == "O20260320002")
    )

    # 审计留痕：谁、何时、选了哪条、指向哪一行
    events = audit.events(action=ACTION_MANUAL_SELECTION)
    assert len(events) == 1
    assert events[0]["actor"] == "收费员张三"
    assert events[0]["result"] == DECISION_BOUND
    assert events[0]["detail_ref"] == "医嘱!3"
    assert events[0]["admission_hash"] == admission_hash("ZY20260315002")


def test_manual_selection_is_idempotent_and_reproducible():
    """反复指定同一费用行：只有一份当前结论；同样输入结果一致。"""
    decision = decide(_ambiguous_result())
    store = ManualBindingStore()
    audit = AuditLedger()
    moment = datetime.fromisoformat("2026-03-20 10:00:00+08:00")

    first = resolve_manual_selection(
        decision,
        "O20260320002",
        actor="收费员张三",
        store=store,
        audit=audit,
        at=moment,
    )
    second = resolve_manual_selection(
        decision,
        "O20260320002",
        actor="收费员张三",
        store=store,
        audit=audit,
        at=moment,
    )

    assert store.count() == 1  # 不叠出第二份结论
    assert first == second  # 同样输入 → 同样结论，可复现
    assert audit.count(action=ACTION_MANUAL_SELECTION) == 2  # 每次人工动作都留痕


def test_manual_selection_outside_candidate_list_is_refused():
    """指定候选清单外的医嘱必须报错，且不落库、不写审计。"""
    decision = decide(_ambiguous_result())
    store = ManualBindingStore()
    audit = AuditLedger()

    with pytest.raises(SelectionNotAllowedError) as excinfo:
        resolve_manual_selection(
            decision,
            "O99999999",
            actor="收费员张三",
            store=store,
            audit=audit,
        )
    assert "O99999999" in str(excinfo.value)
    assert "O20260320001" in str(excinfo.value)  # 报错要列出候选
    assert store.count() == 0
    assert audit.count() == 0


def test_manual_selection_on_settled_decision_is_refused():
    """已绑定 / 已拒判的结论不需要人工指定，再指定没有意义。"""
    bound = decide(
        bind_fee_line(_fee(order_no="O20260320001"), [_order()], [_execution()], admission=_admission())
    )
    rejected = decide(bind_fee_line(_fee(), [], [], admission=_admission()))
    for decision in (bound, rejected):
        with pytest.raises(SelectionNotRequiredError):
            resolve_manual_selection(decision, "O20260320001", actor="收费员张三")


def test_manual_binding_store_keeps_plaintext_admission_out_of_disk():
    """落库只留加盐 HMAC，明文住院号不落盘。"""
    decision = decide(_ambiguous_result())
    store = ManualBindingStore(":memory:")
    resolve_manual_selection(
        decision,
        "O20260320001",
        actor="收费员张三",
        store=store,
        audit=AuditLedger(),
    )
    row = store.get(admission_hash=decision.admission_hash, fee_line_id=decision.fee_line_id)
    assert row["admission_hash"] == admission_hash("ZY20260315002")
    assert "ZY20260315002" not in json.dumps(row, ensure_ascii=False)


def test_audit_ledger_records_rejections_and_ambiguity():
    """被拒的访问也记（拒判与歧义各一条），审计只记元数据不记明细。"""
    audit = AuditLedger()
    rejected = decide(bind_fee_line(_fee(), [], [], admission=_admission()))
    ambiguous = decide(_ambiguous_result())

    assert record_decision_audit(rejected, audit, actor="收费员张三") is not None
    assert record_decision_audit(ambiguous, audit, actor="收费员张三") is not None
    # 已绑定的结论不在这里记
    bound = decide(
        bind_fee_line(_fee(order_no="O20260320001"), [_order()], [_execution()], admission=_admission())
    )
    assert record_decision_audit(bound, audit, actor="收费员张三") is None

    assert audit.count(action=ACTION_ATTRIBUTION_REJECTED) == 1
    assert audit.count(action=ACTION_ATTRIBUTION_AMBIGUOUS) == 1
    events = audit.events()
    assert all(event["actor"] == "收费员张三" for event in events)
    # 审计里不出现患者明细文本，也不出现明文住院号
    blob = json.dumps(events, ensure_ascii=False)
    assert "ZY20260315002" not in blob
    assert "雾化吸入" not in blob
    assert all(event["admission_hash"] for event in events)


def test_audit_ledger_write_failure_is_not_swallowed(tmp_path: Path):
    """审计写不进去要报错，不能假装记上了。"""
    audit = AuditLedger(tmp_path / "audit.db")
    audit.close()
    with pytest.raises(sqlite3.Error):
        audit.record(
            action=ACTION_MANUAL_SELECTION,
            actor="收费员张三",
            admission_hash="abc",
            result=DECISION_BOUND,
            detail_ref="医嘱!2",
        )
