"""四要素绑定器的验收测试：精确键 → 时间窗 → 计费方式 → 执行人。

覆盖任务书要求的三组断言：

1. **四层分别命中** —— 每一层单独成立时都能挂上，且层序与命中依据标签正确；
2. **四层全不命中** —— 返回空候选（**不默认取第一条**），并说清卡在哪一层；
3. **跨日执行** —— 跨自然日执行仍算命中，但打 ``cross_day`` 标记。

另外补了边界：计费口径冲突、科室错位、越窗、越期、作废医嘱、跨住院串行、
并列多解不自动取第一条、执行记录就近取用。
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from inpatient_fee_explain.binding.binder import (
    CHARGE_WINDOW,
    KEY_ITEM_CODE,
    KEY_ORDER_NO,
    LAYER_CHARGE,
    LAYER_EXACT,
    LAYER_SEQUENCE,
    LAYER_STAFF,
    LAYER_TIME,
    REJECT_CHARGE_CONFLICT,
    REJECT_CROSS_ADMISSION,
    REJECT_DEPT_MISMATCH,
    REJECT_ORDER_VOID,
    REJECT_OUT_OF_STAY,
    REJECT_OUT_OF_WINDOW,
    BindingCandidate,
    bind_fee_line,
    bind_fee_lines,
)
from inpatient_fee_explain.models import (
    VERDICT_AMBIGUOUS,
    VERDICT_BOUND,
    VERDICT_UNBOUND,
    AdmissionRef,
    ExecutionRef,
    FeeLine,
    OrderRef,
)

SHANGHAI = "2026-03-12 08:30:00+08:00"


def _fee(**overrides) -> FeeLine:
    values = {
        "fee_line_id": "F001",
        "admission_no": "ZY20260312001",
        "item_code": "0301001",
        "item_name": "静脉输液（含药物配置）",
        "amount": "12.50",
        "charge_type": "按次",
        "occurred_at": "2026-03-12 09:20:00+08:00",
        "category_14": "11",
        "order_no": "O20260312001",
        "source_row_ref": "费用明细!2",
    }
    values.update(overrides)
    return FeeLine(**values)


def _order(**overrides) -> OrderRef:
    values = {
        "order_no": "O20260312001",
        "admission_no": "ZY20260312001",
        "item_code": "0301001",
        "order_content": "静脉输液（含药物配置），按次",
        "order_time": SHANGHAI,
        "order_dept": "呼吸内科",
        "order_doctor": "李医生",
        "order_status": "有效",
        "source_row_ref": "医嘱!2",
    }
    values.update(overrides)
    return OrderRef(**values)


def _execution(**overrides) -> ExecutionRef:
    values = {
        "execution_no": "E20260312001",
        "order_no": "O20260312001",
        "exec_time": "2026-03-12 09:30:00+08:00",
        "exec_nurse": "护士张",
        "exec_dept": "呼吸内科",
        "exec_result": "完成",
        "source_row_ref": "护理执行!2",
    }
    values.update(overrides)
    return ExecutionRef(**values)


def _admission(**overrides) -> AdmissionRef:
    values = {
        "admission_no": "ZY20260312001",
        "admit_time": "2026-03-12 00:00:00+08:00",
        "discharge_time": "2026-03-20 00:00:00+08:00",
        "dept": "呼吸内科",
        "source_row_ref": "住院登记!2",
    }
    values.update(overrides)
    return AdmissionRef(**values)


# ---------------------------------------------------------------------------
# 一、四层分别命中
# ---------------------------------------------------------------------------


def test_all_four_layers_hit_in_order() -> None:
    """四层全中：层序、命中依据标签与出处都对得上。"""
    result = bind_fee_line(_fee(), [_order()], [_execution()])

    assert result.verdict == VERDICT_BOUND
    top = result.top
    assert isinstance(top, BindingCandidate)
    assert top.matched_layers == ["精确键:医嘱号", "时间窗", "计费方式", "执行人"]
    assert top.layer_names == (LAYER_EXACT, LAYER_TIME, LAYER_CHARGE, LAYER_STAFF)
    assert top.exact_key == KEY_ORDER_NO
    # 三项出处逐条可点回原文行
    assert top.source_row_ref == "费用明细!2"
    assert top.order.source_row_ref == "医嘱!2"
    assert top.execution is not None
    assert top.execution.source_row_ref == "护理执行!2"
    assert top.fee_line_id == "F001"
    assert top.order_no == "O20260312001"
    assert top.execution_no == "E20260312001"


def test_layer_one_only_hits_when_fee_carries_order_no() -> None:
    """第一层 · 精确键：带医嘱号就直连。"""
    result = bind_fee_line(_fee(order_no="O20260312001"), [_order()], [_execution()])

    trace = result.layer_traces[0]
    assert trace.layer == LAYER_EXACT
    assert trace.label == f"{LAYER_EXACT}:{KEY_ORDER_NO}"
    assert trace.candidates_out == 1
    assert result.top is not None
    assert result.top.exact_key == KEY_ORDER_NO


def test_layer_one_falls_back_to_item_code_when_no_order_no() -> None:
    """第一层 · 精确键：费用明细没带医嘱号时，按同住院 + 同项目码取候选。"""
    result = bind_fee_line(_fee(order_no=""), [_order()], [_execution()])

    assert result.verdict == VERDICT_BOUND
    top = result.top
    assert top is not None
    assert top.exact_key == KEY_ITEM_CODE
    assert top.matched_layers[0] == f"{LAYER_EXACT}:{KEY_ITEM_CODE}"


def test_layer_two_time_window_must_contain_the_fee() -> None:
    """第二层 · 时间窗：费用时间落在医嘱开立之后的计费窗口内。"""
    result = bind_fee_line(_fee(), [_order()], [_execution()])

    trace = result.layer_traces[1]
    assert trace.layer == LAYER_TIME
    assert trace.candidates_in == 1
    assert trace.candidates_out == 1
    assert result.top is not None
    assert any("计费窗口" in item.detail for item in result.top.layer_details)


def test_layer_three_charge_type_must_agree() -> None:
    """第三层 · 计费方式：按次 / 按日 / 按量口径必须一致。"""
    result = bind_fee_line(
        _fee(charge_type="按日"),
        [_order(order_content="床位费（普通病房），按日")],
        [_execution()],
    )

    trace = result.layer_traces[2]
    assert trace.layer == LAYER_CHARGE
    assert result.top is not None
    assert any("计费方式一致" in item.detail for item in result.top.layer_details)


def test_layer_four_attaches_execution_record() -> None:
    """第四层 · 执行人：挂上护理执行记录。"""
    result = bind_fee_line(_fee(), [_order()], [_execution()])

    trace = result.layer_traces[3]
    assert trace.layer == LAYER_STAFF
    assert result.top is not None
    assert result.top.execution is not None
    assert result.top.execution.execution_no == "E20260312001"


def test_missing_execution_record_still_binds_but_layers_are_three() -> None:
    """医嘱在但没有执行记录：依据不完整，绑到医嘱，执行人层不计入。"""
    result = bind_fee_line(_fee(), [_order()], [])

    assert result.verdict == VERDICT_BOUND
    top = result.top
    assert top is not None
    assert top.layer_names == (LAYER_EXACT, LAYER_TIME, LAYER_CHARGE)
    assert top.execution is None
    assert top.execution_no == ""
    assert "未见执行记录" in top.basis


# ---------------------------------------------------------------------------
# 二、四层全不命中
# ---------------------------------------------------------------------------


def test_all_layers_miss_returns_empty_candidates_not_first_row() -> None:
    """四层全不命中：返回空候选，绝不默认取第一条。"""
    # 时间窗（费用晚于医嘱 9 天，超出 7 天窗口）
    result = bind_fee_line(
        _fee(occurred_at="2026-03-21 09:00:00+08:00"),
        [_order()],
        [_execution()],
    )

    assert result.verdict == VERDICT_UNBOUND
    assert result.candidates == []
    assert result.top is None
    assert REJECT_OUT_OF_WINDOW in result.rejection_reasons
    assert result.layer_traces[1].candidates_out == 0
    assert result.layer_traces[1].dropped[0].order_no == "O20260312001"


def test_no_matching_order_returns_empty_candidates() -> None:
    """同住院里查无此医嘱：空候选 + 明确原因。"""
    result = bind_fee_line(_fee(), [], [])

    assert result.verdict == VERDICT_UNBOUND
    assert result.candidates == []
    assert result.layer_traces[0].candidates_out == 0


def test_charge_type_conflict_drops_candidate() -> None:
    """计费口径冲突：这一层淘汰候选，不替用户挑一个。"""
    result = bind_fee_line(
        _fee(charge_type="按量"),
        [_order(order_content="静脉输液（含药物配置），按次")],
        [_execution()],
    )

    assert result.verdict == VERDICT_UNBOUND
    assert result.candidates == []
    assert REJECT_CHARGE_CONFLICT in result.rejection_reasons
    assert result.layer_traces[2].candidates_out == 0


def test_dept_mismatch_drops_candidate() -> None:
    """执行科室与开立科室不一致：淘汰候选交人工核实。"""
    result = bind_fee_line(
        _fee(),
        [_order(order_dept="普外科")],
        [_execution(exec_dept="重症医学科")],
    )

    assert result.verdict == VERDICT_UNBOUND
    assert result.candidates == []
    assert REJECT_DEPT_MISMATCH in result.rejection_reasons
    assert result.layer_traces[3].candidates_out == 0


def test_void_order_is_not_a_basis() -> None:
    """作废医嘱即便有执行记录也不能当依据。"""
    result = bind_fee_line(
        _fee(),
        [_order(order_status="作废")],
        [_execution()],
    )

    assert result.verdict == VERDICT_UNBOUND
    assert result.candidates == []
    assert REJECT_ORDER_VOID in result.rejection_reasons


def test_cross_admission_order_is_not_a_candidate() -> None:
    """跨住院串行：先核住院号，再谈绑定。"""
    result = bind_fee_line(
        _fee(admission_no="ZY20260318003"),
        [_order(admission_no="ZY20260315002")],
        [_execution()],
    )

    assert result.verdict == VERDICT_UNBOUND
    assert result.candidates == []
    assert REJECT_CROSS_ADMISSION in result.rejection_reasons


def test_fee_outside_stay_period_is_dropped() -> None:
    """住院期间核对：出院后的补录费用当场拦下。"""
    result = bind_fee_line(
        _fee(occurred_at="2026-03-23 09:00:00+08:00"),
        [_order(order_time="2026-03-22 08:30:00+08:00")],
        [_execution(exec_time="2026-03-23 09:10:00+08:00")],
        admission=_admission(discharge_time="2026-03-22 11:00:00+08:00"),
    )

    assert result.verdict == VERDICT_UNBOUND
    assert result.candidates == []
    assert REJECT_OUT_OF_STAY in result.rejection_reasons


def test_fee_before_admission_is_dropped() -> None:
    """入院前的费用同样不在住院期间内。"""
    result = bind_fee_line(
        _fee(occurred_at="2026-03-13 08:00:00+08:00"),
        [_order(order_time="2026-03-13 07:50:00+08:00")],
        [_execution(exec_time="2026-03-13 08:05:00+08:00")],
        admission=_admission(admit_time="2026-03-14 09:00:00+08:00"),
    )

    assert result.verdict == VERDICT_UNBOUND
    assert REJECT_OUT_OF_STAY in result.rejection_reasons


def test_fee_before_admit_moment_on_admit_day_is_dropped() -> None:
    """入院当日、但早于入院时刻的费用：按时刻核入院，不按自然日。"""
    result = bind_fee_line(
        _fee(occurred_at="2026-03-14 07:00:00+08:00"),
        [_order(order_time="2026-03-13 09:40:00+08:00")],
        [_execution(exec_time="2026-03-13 09:50:00+08:00")],
        admission=_admission(admit_time="2026-03-14 09:00:00+08:00"),
    )

    assert result.verdict == VERDICT_UNBOUND
    assert REJECT_OUT_OF_STAY in result.rejection_reasons


def test_fee_on_discharge_day_is_still_in_stay() -> None:
    """出院当日的费用仍算在院（出院时间通常记 00:00，按自然日核）。"""
    result = bind_fee_line(
        _fee(occurred_at="2026-03-19 08:00:00+08:00"),
        [_order(order_time="2026-03-16 07:30:00+08:00")],
        [_execution(exec_time="2026-03-16 07:50:00+08:00")],
        admission=_admission(discharge_time="2026-03-19 00:00:00+08:00"),
    )

    assert result.verdict == VERDICT_BOUND
    assert result.top is not None


def test_admission_record_of_another_stay_is_rejected() -> None:
    """住院登记与费用行的住院号对不上：跨住院串行，不拿这份登记核住院期间。"""
    result = bind_fee_line(
        _fee(admission_no="ZY20260315002"),
        [_order(admission_no="ZY20260315002")],
        [_execution()],
        admission=_admission(admission_no="ZY20260318003"),
    )

    assert result.verdict == VERDICT_UNBOUND
    assert result.candidates == []
    assert REJECT_CROSS_ADMISSION in result.rejection_reasons
    assert result.layer_traces[0].candidates_out == 0


# ---------------------------------------------------------------------------
# 三、跨自然日执行
# ---------------------------------------------------------------------------


def test_cross_day_execution_still_binds_and_is_flagged() -> None:
    """跨自然日执行仍算命中（不拒判），但必须打 cross_day 标记。"""
    result = bind_fee_line(
        _fee(occurred_at="2026-03-13 09:20:00+08:00"),
        [_order()],
        [_execution(exec_time="2026-03-13 09:10:00+08:00")],
    )

    assert result.verdict == VERDICT_BOUND
    top = result.top
    assert top is not None
    assert top.cross_day is True
    assert top.execution is not None
    assert top.execution.exec_time.date() != top.order.order_time.date()
    assert "跨自然日执行" in top.basis
    assert top.layer_names == (LAYER_EXACT, LAYER_TIME, LAYER_CHARGE, LAYER_STAFF)


def test_same_day_execution_is_not_flagged_cross_day() -> None:
    """同一自然日执行不打 cross_day 标记。"""
    result = bind_fee_line(_fee(), [_order()], [_execution()])

    top = result.top
    assert top is not None
    assert top.cross_day is False


def test_cross_day_beyond_window_is_rejected() -> None:
    """跨自然日本身不拒判；但超窗的跨日仍然拒判。"""
    result = bind_fee_line(
        _fee(occurred_at="2026-03-21 09:20:00+08:00"),
        [_order()],
        [_execution(exec_time="2026-03-21 09:10:00+08:00")],
    )

    assert result.verdict == VERDICT_UNBOUND
    assert REJECT_OUT_OF_WINDOW in result.rejection_reasons


# ---------------------------------------------------------------------------
# 四、并列多解与就近取用
# ---------------------------------------------------------------------------


def test_parallel_candidates_are_ambiguous_and_never_auto_picked() -> None:
    """同项目两条医嘱：并列候选交人工指定，不自动取第一条。"""
    result = bind_fee_line(
        _fee(order_no="", occurred_at="2026-03-20 09:00:00+08:00"),
        [
            _order(order_no="O20260320001", order_time="2026-03-20 08:00:00+08:00"),
            _order(order_no="O20260320002", order_time="2026-03-20 08:10:00+08:00"),
        ],
        [
            _execution(execution_no="E20260320001", order_no="O20260320001"),
            _execution(execution_no="E20260320002", order_no="O20260320002"),
        ],
    )

    assert result.verdict == VERDICT_AMBIGUOUS
    assert {c.order.order_no for c in result.candidates} == {
        "O20260320001",
        "O20260320002",
    }
    assert all(c.order.source_row_ref for c in result.candidates)


def test_closest_execution_to_the_fee_is_used() -> None:
    """同一医嘱多次执行时，取离费用发生时间最近的一条。"""
    result = bind_fee_line(
        _fee(occurred_at="2026-03-18 00:00:00+08:00"),
        [_order(order_time="2026-03-16 21:00:00+08:00")],
        [
            _execution(execution_no="E1", exec_time="2026-03-17 00:00:00+08:00"),
            _execution(execution_no="E2", exec_time="2026-03-18 00:00:00+08:00"),
        ],
    )

    top = result.top
    assert top is not None
    assert top.execution_no == "E2"


def test_execution_before_order_time_is_not_used() -> None:
    """早于医嘱开立的执行记录挂不上这条医嘱。"""
    result = bind_fee_line(
        _fee(),
        [_order()],
        [_execution(exec_time="2026-03-12 08:00:00+08:00")],
    )

    top = result.top
    assert top is not None
    assert top.execution is None


# ---------------------------------------------------------------------------
# 五、层痕迹与批量入口
# ---------------------------------------------------------------------------


def test_layer_traces_cover_the_four_layers_in_order() -> None:
    """四层痕迹齐全且按顺序给出，方便界面上讲清卡在哪一层。"""
    result = bind_fee_line(_fee(), [_order()], [_execution()])

    assert [trace.layer for trace in result.layer_traces] == list(LAYER_SEQUENCE)
    assert all(trace.candidates_in >= trace.candidates_out for trace in result.layer_traces)
    assert result.layer_traces[-1].candidates_out == 1


def test_bind_fee_lines_uses_admission_map() -> None:
    """批量绑定：住院登记按住院号挂上，越期那条被拦下。"""
    fee_lines = [
        _fee(fee_line_id="F001"),
        _fee(
            fee_line_id="F002",
            source_row_ref="费用明细!3",
            order_no="O20260322001",
            occurred_at="2026-03-23 09:00:00+08:00",
        ),
    ]
    orders = [
        _order(),
        _order(order_no="O20260322001", order_time="2026-03-22 08:30:00+08:00"),
    ]
    executions = [
        _execution(),
        _execution(execution_no="E2", order_no="O20260322001", exec_time="2026-03-23 09:10:00+08:00"),
    ]

    results = bind_fee_lines(
        fee_lines,
        orders,
        executions,
        admissions={"ZY20260312001": _admission(discharge_time="2026-03-22 11:00:00+08:00")},
    )

    assert results[0].verdict == VERDICT_BOUND
    assert results[1].verdict == VERDICT_UNBOUND
    assert REJECT_OUT_OF_STAY in results[1].rejection_reasons


def test_charge_window_is_seven_days() -> None:
    """计费窗口口径固定 7 天（金标准口径，不得随意改）。"""
    assert CHARGE_WINDOW == timedelta(days=7)
