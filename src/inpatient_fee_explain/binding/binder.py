"""四要素绑定器：精确键 → 时间窗 → 计费方式 → 执行人。

一条费用行要能对家属讲清楚，必须能回答四件事：对应哪条医嘱、哪天执行的、
谁执行的、病历里哪一段。这四件事在 HIS 里是分表存的，绑定器就是把它们接上。

四层按顺序收敛，每过一层候选就少一批：

1. **精确键**：费用行带医嘱号就直接命中；没带就退回「同住院 + 同项目码」取候选
   （真实导出里费用明细常常不带医嘱号，这一层才真正干活）。
2. **时间窗**：费用发生时间必须落在医嘱开立之后的计费窗口内；若给了住院登记，
   还要落在住院期间内（越期收费的硬约束在时间窗这一层就地拦下）。
3. **计费方式**：按次 / 按日 / 按量，费用行与医嘱内容判出来的一致才算数。
4. **执行人**：执行科室与医嘱开立科室一致；跨自然日执行要打 cross_day 标记。

**多解不自动取第一条**：四层过后仍有并列候选 → 判「歧义」，把候选连同各自出处
一起列出来交人工指定。依据卡带错出处比没有出处更糟。

**每一层都留下痕迹**：进来多少候选、留下多少、淘汰的那条为什么被淘汰，都记在
``BindingResult.layer_traces`` / ``BindingResult.rejected`` 里。绑不上要能说清
「卡在哪一层」，否则收费员只能看到一句「无依据」，还是得自己去翻 HIS。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..catalog import infer_charge_type_from_order_text
from ..models import (
    VERDICT_AMBIGUOUS,
    VERDICT_BOUND,
    VERDICT_UNBOUND,
    AdmissionRef,
    ExecutionRef,
    FeeLine,
    OrderRef,
)

#: 医嘱开立后，费用仍可归属于它的计费窗口
CHARGE_WINDOW = timedelta(days=7)

# ---------------------------------------------------------------------------
# 四层的层名（业务口径）
# ---------------------------------------------------------------------------

LAYER_EXACT = "精确键"
LAYER_TIME = "时间窗"
LAYER_CHARGE = "计费方式"
LAYER_STAFF = "执行人"

#: 四层的固定顺序
LAYER_SEQUENCE: Tuple[str, ...] = (LAYER_EXACT, LAYER_TIME, LAYER_CHARGE, LAYER_STAFF)

#: 精确键的两种取法
KEY_ORDER_NO = "医嘱号"
KEY_ITEM_CODE = "项目码"

# ---------------------------------------------------------------------------
# 淘汰原因码
# ---------------------------------------------------------------------------
# 绑定层只负责给出「卡在哪一层、为什么」的证据；结论定性（可解释 / 疑点 /
# 不可判定）与拒判措辞由拒判模块（``binding/ambiguity.py``）按这些原因码决定。

REJECT_NO_ORDER = "无对应医嘱"
REJECT_CROSS_ADMISSION = "医嘱属于另一次住院"
REJECT_ORDER_VOID = "医嘱已作废"
REJECT_OUT_OF_WINDOW = "费用时间不在计费窗口内"
REJECT_OUT_OF_STAY = "费用时间不在住院期间内"
REJECT_CHARGE_CONFLICT = "计费方式口径冲突"
REJECT_DEPT_MISMATCH = "执行科室与开立科室不一致"

#: 全部淘汰原因码（供拒判模块与自检遍历）
REJECT_REASONS: Tuple[str, ...] = (
    REJECT_NO_ORDER,
    REJECT_CROSS_ADMISSION,
    REJECT_ORDER_VOID,
    REJECT_OUT_OF_WINDOW,
    REJECT_OUT_OF_STAY,
    REJECT_CHARGE_CONFLICT,
    REJECT_DEPT_MISMATCH,
)


@dataclass(frozen=True)
class LayerDetail:
    """一层命中的具体依据：收费员能直接看懂的一句话。"""

    layer: str
    label: str
    detail: str


@dataclass(frozen=True)
class DroppedCandidate:
    """被某层淘汰的候选：留下淘汰原因，别让「没绑上」变成黑箱。"""

    order_no: str
    layer: str
    reason: str
    source_row_ref: str = ""

    def as_text(self) -> str:
        return f"{self.reason}（{self.order_no}）" if self.order_no else self.reason


@dataclass(frozen=True)
class LayerTrace:
    """一层收敛的痕迹：进来多少 → 留下多少 → 淘汰的原因。"""

    layer: str
    label: str
    candidates_in: int
    candidates_out: int
    dropped: Tuple[DroppedCandidate, ...] = ()
    detail: str = ""


@dataclass
class BindingCandidate:
    """一个候选绑定：费用行 ↔ 医嘱 ↔ 执行记录。"""

    fee_line: FeeLine
    order: OrderRef
    execution: Optional[ExecutionRef]
    matched_layers: List[str] = field(default_factory=list)
    cross_day: bool = False
    basis: str = ""
    exact_key: str = ""
    layer_details: List[LayerDetail] = field(default_factory=list)
    matched_layer_names: List[str] = field(default_factory=list)

    @property
    def fee_line_id(self) -> str:
        return self.fee_line.fee_line_id

    @property
    def order_no(self) -> str:
        return self.order.order_no

    @property
    def execution_no(self) -> str:
        return self.execution.execution_no if self.execution else ""

    @property
    def source_row_ref(self) -> str:
        """主出处：费用行所在的 HIS 行号。"""
        return self.fee_line.source_row_ref

    @property
    def layer_names(self) -> Tuple[str, ...]:
        """业务口径的层名序列（与金标准 ``layers`` 对齐，不带实现标签）。

        只含**命中的层**：没查到执行记录时执行人层未命中，不计入序列。
        """
        return tuple(self.matched_layer_names)

    @property
    def refs(self) -> Dict[str, str]:
        """逐项出处，收费员能一条条点回原文行。"""
        return {
            "fee": self.fee_line.source_row_ref,
            "order": self.order.source_row_ref,
            "execution": self.execution.source_row_ref if self.execution else "",
        }


@dataclass
class BindingResult:
    """一条费用行的归因结论。"""

    verdict: str
    fee_line: FeeLine
    candidates: List[BindingCandidate] = field(default_factory=list)
    basis: str = ""
    layer_traces: List[LayerTrace] = field(default_factory=list)
    rejected: List[DroppedCandidate] = field(default_factory=list)

    @property
    def is_bound(self) -> bool:
        return self.verdict == VERDICT_BOUND

    @property
    def top(self) -> Optional[BindingCandidate]:
        return self.candidates[0] if self.candidates else None

    @property
    def rejection_reasons(self) -> List[str]:
        """去重后的淘汰原因码（按出现顺序）。"""
        reasons: List[str] = []
        for item in self.rejected:
            if item.reason not in reasons:
                reasons.append(item.reason)
        return reasons


# ---------------------------------------------------------------------------
# 中间态：还没走完四层的候选
# ---------------------------------------------------------------------------


@dataclass
class _Partial:
    """走到第 N 层时的候选（携带已命中的层与依据）。"""

    fee: FeeLine
    order: OrderRef
    execution: Optional[ExecutionRef] = None
    layers: List[str] = field(default_factory=list)
    labels: List[str] = field(default_factory=list)
    details: List[LayerDetail] = field(default_factory=list)
    exact_key: str = ""
    cross_day: bool = False

    def extend(self, layer: str, label: str, detail: str) -> "_Partial":
        self.layers.append(layer)
        self.labels.append(label)
        self.details.append(LayerDetail(layer=layer, label=label, detail=detail))
        return self

    def to_candidate(self) -> BindingCandidate:
        return BindingCandidate(
            fee_line=self.fee,
            order=self.order,
            execution=self.execution,
            matched_layers=list(self.labels),
            cross_day=self.cross_day,
            basis="；".join(item.detail for item in self.details),
            exact_key=self.exact_key,
            layer_details=list(self.details),
            matched_layer_names=list(self.layers),
        )


# ---------------------------------------------------------------------------
# 四层
# ---------------------------------------------------------------------------


def _layer_exact(
    fee: FeeLine,
    orders: Sequence[OrderRef],
    *,
    admission: Optional[AdmissionRef] = None,
) -> Tuple[List[_Partial], List[DroppedCandidate], LayerTrace]:
    """第一层 · 精确键：医嘱号直连；没带就退回同住院 + 同项目码。"""
    same_admission = [o for o in orders if o.admission_no == fee.admission_no]
    dropped: List[DroppedCandidate] = []

    if fee.order_no:
        key = KEY_ORDER_NO
        label = f"{LAYER_EXACT}:{KEY_ORDER_NO}"
        detail = f"费用行携带医嘱号 {fee.order_no}"
        matched = [o for o in same_admission if o.order_no == fee.order_no]
        if not matched:
            # 医嘱号查无此单：先看是不是挂到了另一次住院上
            for order in orders:
                if order.order_no == fee.order_no and order.admission_no != fee.admission_no:
                    dropped.append(
                        DroppedCandidate(
                            order_no=order.order_no,
                            layer=LAYER_EXACT,
                            reason=REJECT_CROSS_ADMISSION,
                            source_row_ref=order.source_row_ref,
                        )
                    )
    else:
        key = KEY_ITEM_CODE
        label = f"{LAYER_EXACT}:{KEY_ITEM_CODE}"
        detail = f"费用行未带医嘱号，按住院号 + 项目码 {fee.item_code} 取候选医嘱"
        matched = [o for o in same_admission if o.item_code == fee.item_code]

    # 住院登记与费用行的住院号对不上：这份登记不是这次住院的，不能拿来核住院期间
    if admission is not None and admission.admission_no != fee.admission_no:
        for order in matched:
            dropped.append(
                DroppedCandidate(
                    order_no=order.order_no,
                    layer=LAYER_EXACT,
                    reason=REJECT_CROSS_ADMISSION,
                    source_row_ref=order.source_row_ref,
                )
            )
        matched = []
        detail = "住院登记与费用行的住院号对不上（跨住院串行），本次不取候选医嘱"

    partials: List[_Partial] = []
    for order in matched:
        if order.is_void:
            # 作废医嘱不能当费用依据（依据本身已失效，不是"讲不清"）
            dropped.append(
                DroppedCandidate(
                    order_no=order.order_no,
                    layer=LAYER_EXACT,
                    reason=REJECT_ORDER_VOID,
                    source_row_ref=order.source_row_ref,
                )
            )
            continue
        partial = _Partial(fee=fee, order=order, exact_key=key)
        partial.extend(LAYER_EXACT, label, detail)
        partials.append(partial)

    trace = LayerTrace(
        layer=LAYER_EXACT,
        label=label,
        candidates_in=len(same_admission),
        candidates_out=len(partials),
        dropped=tuple(dropped),
        detail=detail,
    )
    return partials, dropped, trace


def _layer_time(
    fee: FeeLine,
    partials: Sequence[_Partial],
    *,
    window: timedelta,
    admission: Optional[AdmissionRef],
) -> Tuple[List[_Partial], List[DroppedCandidate], LayerTrace]:
    """第二层 · 时间窗：费用时间落在计费窗口内；给了住院登记还要落在住院期间内。"""
    survivors: List[_Partial] = []
    dropped: List[DroppedCandidate] = []

    for partial in partials:
        order = partial.order
        if order.order_time > fee.occurred_at:
            dropped.append(
                DroppedCandidate(
                    order_no=order.order_no,
                    layer=LAYER_TIME,
                    reason=REJECT_OUT_OF_WINDOW,
                    source_row_ref=order.source_row_ref,
                )
            )
            continue
        if fee.occurred_at - order.order_time > window:
            dropped.append(
                DroppedCandidate(
                    order_no=order.order_no,
                    layer=LAYER_TIME,
                    reason=REJECT_OUT_OF_WINDOW,
                    source_row_ref=order.source_row_ref,
                )
            )
            continue
        if admission is not None and not admission.covers_fee(fee.occurred_at):
            dropped.append(
                DroppedCandidate(
                    order_no=order.order_no,
                    layer=LAYER_TIME,
                    reason=REJECT_OUT_OF_STAY,
                    source_row_ref=order.source_row_ref,
                )
            )
            continue

        detail = (
            f"费用发生 {fee.occurred_at:%Y-%m-%d %H:%M} 落在医嘱开立 "
            f"{order.order_time:%Y-%m-%d %H:%M} 之后的 {int(window.days)} 天计费窗口内"
        )
        if admission is not None:
            stay_end = (
                f"{admission.discharge_time:%Y-%m-%d %H:%M}"
                if admission.discharge_time is not None
                else "至今"
            )
            detail += (
                f"，且落在住院期间 {admission.admit_time:%Y-%m-%d %H:%M} ~ {stay_end} 内"
            )
        partial.extend(LAYER_TIME, LAYER_TIME, detail)
        survivors.append(partial)

    trace = LayerTrace(
        layer=LAYER_TIME,
        label=LAYER_TIME,
        candidates_in=len(partials),
        candidates_out=len(survivors),
        dropped=tuple(dropped),
        detail=f"计费窗口 {int(window.days)} 天" + ("（含住院期间核对）" if admission else ""),
    )
    return survivors, dropped, trace


def _layer_charge(
    fee: FeeLine, partials: Sequence[_Partial]
) -> Tuple[List[_Partial], List[DroppedCandidate], LayerTrace]:
    """第三层 · 计费方式：按次 / 按日 / 按量，费用行与医嘱口径须一致。"""
    survivors: List[_Partial] = []
    dropped: List[DroppedCandidate] = []

    for partial in partials:
        order = partial.order
        order_charge_type = infer_charge_type_from_order_text(order.order_content)
        if fee.charge_type and order_charge_type and fee.charge_type != order_charge_type:
            dropped.append(
                DroppedCandidate(
                    order_no=order.order_no,
                    layer=LAYER_CHARGE,
                    reason=REJECT_CHARGE_CONFLICT,
                    source_row_ref=order.source_row_ref,
                )
            )
            continue

        if not fee.charge_type:
            detail = f"费用行计费方式为空且目录未覆盖（不猜），医嘱口径 {order_charge_type or '未标注'}"
        else:
            detail = (
                f"计费方式一致（费用 {fee.charge_type_display}"
                f" / 医嘱 {order_charge_type or '未标注'}）"
            )
        partial.extend(LAYER_CHARGE, LAYER_CHARGE, detail)
        survivors.append(partial)

    trace = LayerTrace(
        layer=LAYER_CHARGE,
        label=LAYER_CHARGE,
        candidates_in=len(partials),
        candidates_out=len(survivors),
        dropped=tuple(dropped),
        detail="按次 / 按日 / 按量 口径比对",
    )
    return survivors, dropped, trace


def _layer_staff(
    partials: Sequence[_Partial],
    executions: Sequence[ExecutionRef],
    *,
    window: timedelta,
) -> Tuple[List[_Partial], List[DroppedCandidate], LayerTrace]:
    """第四层 · 执行人：挂上护理执行记录；执行科室要与开立科室一致。"""
    survivors: List[_Partial] = []
    dropped: List[DroppedCandidate] = []

    for partial in partials:
        order = partial.order
        order_executions = [
            e
            for e in executions
            if e.order_no == order.order_no
            and order.order_time <= e.exec_time <= order.order_time + window
        ]
        if not order_executions:
            # 医嘱在、依据前三层成立，只是没有执行记录：依据不完整，不判违规。
            # 这一层**未命中**，只留一句说明，不进层序列。
            partial.details.append(
                LayerDetail(
                    layer=LAYER_STAFF,
                    label=LAYER_STAFF,
                    detail="未见执行记录（该医嘱在本窗口内没有护理执行记录）",
                )
            )
            survivors.append(partial)
            continue

        compatible = [
            e
            for e in order_executions
            if not (order.order_dept and e.exec_dept and order.order_dept != e.exec_dept)
        ]
        if not compatible:
            dropped.append(
                DroppedCandidate(
                    order_no=order.order_no,
                    layer=LAYER_STAFF,
                    reason=REJECT_DEPT_MISMATCH,
                    source_row_ref=order.source_row_ref,
                )
            )
            continue

        execution = _closest_execution(compatible, partial.fee.occurred_at)
        assert execution is not None  # compatible 非空，_closest_execution 必返一条
        cross_day = execution.exec_time.date() != order.order_time.date()
        detail = (
            f"执行科室 {execution.exec_dept or '未标注'} 与医嘱开立科室 "
            f"{order.order_dept or '未标注'} 一致，执行时间 {execution.exec_time:%Y-%m-%d %H:%M}"
        )
        if cross_day:
            detail += "（跨自然日执行）"
        partial.execution = execution
        partial.cross_day = cross_day
        partial.extend(LAYER_STAFF, LAYER_STAFF, detail)
        survivors.append(partial)

    trace = LayerTrace(
        layer=LAYER_STAFF,
        label=LAYER_STAFF,
        candidates_in=len(partials),
        candidates_out=len(survivors),
        dropped=tuple(dropped),
        detail="执行记录挂接与执行科室核对",
    )
    return survivors, dropped, trace


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def bind_fee_line(
    fee: FeeLine,
    orders: Sequence[OrderRef],
    executions: Sequence[ExecutionRef],
    *,
    window: timedelta = CHARGE_WINDOW,
    admission: Optional[AdmissionRef] = None,
) -> BindingResult:
    """对一条费用行跑四层绑定，返回结论与候选。

    ``admission`` 可选：给了住院登记就多核一道住院期间（越期收费当场拦下）；
    没有住院登记时只核计费窗口。
    """
    partials, dropped, trace = _layer_exact(fee, orders, admission=admission)
    traces: List[LayerTrace] = [trace]

    partials, layer_dropped, trace = _layer_time(
        fee, partials, window=window, admission=admission
    )
    dropped.extend(layer_dropped)
    traces.append(trace)

    partials, layer_dropped, trace = _layer_charge(fee, partials)
    dropped.extend(layer_dropped)
    traces.append(trace)

    partials, layer_dropped, trace = _layer_staff(partials, executions, window=window)
    dropped.extend(layer_dropped)
    traces.append(trace)

    if not partials:
        return BindingResult(
            verdict=VERDICT_UNBOUND,
            fee_line=fee,
            candidates=[],
            basis=_unbound_basis(dropped),
            layer_traces=traces,
            rejected=dropped,
        )

    candidates = [partial.to_candidate() for partial in partials]
    best = max(len(candidate.layer_names) for candidate in candidates)
    winners = [c for c in candidates if len(c.layer_names) == best]

    if len(winners) == 1:
        winner = winners[0]
        return BindingResult(
            verdict=VERDICT_BOUND,
            fee_line=fee,
            candidates=[winner] + [c for c in candidates if c is not winner],
            basis=winner.basis,
            layer_traces=traces,
            rejected=dropped,
        )

    return BindingResult(
        verdict=VERDICT_AMBIGUOUS,
        fee_line=fee,
        candidates=candidates,
        basis=(
            f"匹配到 {len(candidates)} 条并列医嘱，无法自动区分，需人工指定："
            + "；".join(f"{c.order.order_no}（{c.order.source_row_ref}）" for c in candidates)
        ),
        layer_traces=traces,
        rejected=dropped,
    )


def bind_fee_lines(
    fee_lines: Iterable[FeeLine],
    orders: Sequence[OrderRef],
    executions: Sequence[ExecutionRef],
    *,
    window: timedelta = CHARGE_WINDOW,
    admissions: Optional[Mapping[str, AdmissionRef]] = None,
) -> List[BindingResult]:
    """批量绑定（同一住院的所有费用行）。

    ``admissions`` 是住院号 → 住院登记的映射；给了就逐条核住院期间。
    """
    results: List[BindingResult] = []
    for fee in fee_lines:
        admission = None
        if admissions is not None:
            admission = admissions.get(fee.admission_no)
        results.append(
            bind_fee_line(fee, orders, executions, window=window, admission=admission)
        )
    return results


def _unbound_basis(dropped: Sequence[DroppedCandidate]) -> str:
    """绑不上时把「卡在哪一层、为什么」讲清楚，别只丢一句「无依据」。"""
    if not dropped:
        return "未找到可绑定的医嘱（同一住院内没有同项目码的医嘱）"
    reasons: List[str] = []
    for item in dropped:
        text = item.as_text()
        if text not in reasons:
            reasons.append(text)
    return "未绑定：" + "；".join(reasons)


def _closest_execution(
    executions: Sequence[ExecutionRef], occurred_at: datetime
) -> Optional[ExecutionRef]:
    """同一条医嘱有多次执行时，取离费用发生时间最近的一条（并列取最早）。"""
    if not executions:
        return None
    return min(executions, key=lambda e: (abs((e.exec_time - occurred_at).total_seconds()), e.exec_time))
