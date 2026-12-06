"""歧义拒绝与拒判：多解时列候选，绝不自动取第一条。

绑定器（``binder.py``）只负责「接得上的接上了、接不上的说清卡在哪一层」，
**结论定性留给本模块**：一条费用行到底是「有依据可解释」「多解要人工指定」
还是「没有依据可回溯」，由这里说了算。

三条铁律（都写进了 spec.md 的闭环维度「权威数据源与实体绑定」）：

1. **多解不自动取第一条。** 同一住院内同项目命中多条医嘱、时间窗与执行人都
   分不开时，输出**并列候选清单**（各自的命中层与 HIS 行号都在），
   标「需人工指定」，等收费员点了才算数。依据卡带错出处比没有出处更糟。
2. **拒判是一等公民。** 无医嘱命中 → 拒判并标「无依据」；医嘱已作废 → 拒判
   并标原因。**本层只判定「依据能否回溯」，不判定是否违规** —— 违规与否
   由判定算子（R1–R11）按医保规则给出，混在一起说会把「讲不清」讲成
   「查到了违规」，那是两回事。
3. **人工指定要留痕。** 人工选定某候选后，绑定结果落库（幂等，同一费用行
   只有一份当前结论）并写审计（谁、何时、选了哪条医嘱、指向哪一行）。

本模块**不含业务规则判定**（项目内涵矩阵、14 类归集等在 ``matrix.py`` 与
``operators.py``），只做结论定性与人工指定的闭环。
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from ..audit.hmac import admission_hash
from ..audit.ledger import (
    ACTION_ATTRIBUTION_AMBIGUOUS,
    ACTION_ATTRIBUTION_REJECTED,
    ACTION_MANUAL_SELECTION,
    AuditLedger,
)
from ..models import (
    SHANGHAI_TZ,
    VERDICT_AMBIGUOUS,
    VERDICT_BOUND,
    VERDICT_UNBOUND,
)
from .binder import (
    REJECT_CHARGE_CONFLICT,
    REJECT_CROSS_ADMISSION,
    REJECT_DEPT_MISMATCH,
    REJECT_NO_ORDER,
    REJECT_ORDER_VOID,
    REJECT_OUT_OF_STAY,
    REJECT_OUT_OF_WINDOW,
    BindingCandidate,
    BindingResult,
    DroppedCandidate,
)

# ---------------------------------------------------------------------------
# 结论词表
# ---------------------------------------------------------------------------

#: 有依据，可解释
DECISION_BOUND = VERDICT_BOUND            # "bound"
#: 多解，需人工指定
DECISION_AMBIGUOUS = VERDICT_AMBIGUOUS    # "ambiguous"
#: 拒判：没有依据可回溯
DECISION_REJECTED = "rejected"

#: 绑定器结论 → 决策层结论
_VERDICT_MAP: Dict[str, str] = {
    VERDICT_BOUND: DECISION_BOUND,
    VERDICT_AMBIGUOUS: DECISION_AMBIGUOUS,
    VERDICT_UNBOUND: DECISION_REJECTED,
}

#: 拒判的三种定性（中文短语，直接给收费员看）
JUDGEMENT_NO_BASIS = "无依据"
JUDGEMENT_ORDER_VOID = "医嘱已作废"
JUDGEMENT_NO_BASIS_OTHER = "依据不成立"

#: 拒判层的固定提醒：本层不判违规
NO_VIOLATION_NOTE = (
    "本层只判定依据能否回溯，不判定是否违规；违规与否由判定算子按医保规则给出。"
)

#: 淘汰原因码 → 中文短标签
REASON_LABELS: Dict[str, str] = {
    REJECT_NO_ORDER: "无对应医嘱",
    REJECT_CROSS_ADMISSION: "医嘱属于另一次住院",
    REJECT_ORDER_VOID: "医嘱已作废",
    REJECT_OUT_OF_WINDOW: "费用时间不在计费窗口内",
    REJECT_OUT_OF_STAY: "费用日期不在住院期间",
    REJECT_CHARGE_CONFLICT: "计费方式口径冲突",
    REJECT_DEPT_MISMATCH: "执行科室与开立科室不一致",
}


class ManualSelectionError(Exception):
    """人工指定环节出错（指定不存在 / 不该指定的场合）。"""


class SelectionNotAllowedError(ManualSelectionError):
    """指定的医嘱不在候选清单里 —— 不能指定一条根本没匹配上的医嘱。"""


class SelectionNotRequiredError(ManualSelectionError):
    """这条结论本来就不需要人工指定（已绑定或已拒判）。"""


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RejectionReason:
    """一条拒判理由：为什么讲不清、指向哪一行。"""

    code: str
    label: str
    detail: str
    source_row_ref: str = ""
    order_no: str = ""

    def as_text(self) -> str:
        if self.source_row_ref:
            return f"{self.label}（{self.source_row_ref}）"
        return self.label


@dataclass(frozen=True)
class CandidateView:
    """候选医嘱的对外视图：命中了哪几层、指向哪几行。"""

    order_no: str
    execution_no: str
    matched_layers: Tuple[str, ...]
    source_row_refs: Dict[str, str]
    basis: str
    cross_day: bool = False
    exact_key: str = ""
    selected: bool = False

    @property
    def fee_ref(self) -> str:
        return self.source_row_refs.get("fee", "")

    @property
    def order_ref(self) -> str:
        return self.source_row_refs.get("order", "")

    @property
    def execution_ref(self) -> str:
        return self.source_row_refs.get("execution", "")


@dataclass(frozen=True)
class AttributionDecision:
    """一条费用行的归因结论（决策层形态）。"""

    verdict: str
    fee_line_id: str
    fee_source_row_ref: str
    admission_hash: str
    candidates: Tuple[CandidateView, ...] = ()
    rejection_reasons: Tuple[RejectionReason, ...] = ()
    basis: str = ""
    judgement: str = ""
    requires_manual_selection: bool = False
    selected_order_no: str = ""
    resolved_by: str = ""
    resolved_at: str = ""
    violation_suspected: bool = False
    notes: Tuple[str, ...] = ()

    @property
    def is_bound(self) -> bool:
        return self.verdict == DECISION_BOUND

    @property
    def is_ambiguous(self) -> bool:
        return self.verdict == DECISION_AMBIGUOUS

    @property
    def is_rejected(self) -> bool:
        return self.verdict == DECISION_REJECTED

    @property
    def selected(self) -> Optional[CandidateView]:
        for item in self.candidates:
            if item.selected:
                return item
        return None

    @property
    def candidate_order_nos(self) -> Tuple[str, ...]:
        return tuple(item.order_no for item in self.candidates)

    def as_dict(self) -> Dict[str, Any]:
        """可 JSON 化的形态（给事件流、界面与导出用）。不含患者明细文本。"""
        return {
            "verdict": self.verdict,
            "fee_line_id": self.fee_line_id,
            "fee_source_row_ref": self.fee_source_row_ref,
            "admission_hash": self.admission_hash,
            "candidates": [
                {
                    "order_no": item.order_no,
                    "execution_no": item.execution_no,
                    "matched_layers": list(item.matched_layers),
                    "source_row_refs": dict(item.source_row_refs),
                    "cross_day": item.cross_day,
                    "exact_key": item.exact_key,
                    "selected": item.selected,
                    "basis": item.basis,
                }
                for item in self.candidates
            ],
            "rejection_reasons": [
                {
                    "code": item.code,
                    "label": item.label,
                    "detail": item.detail,
                    "source_row_ref": item.source_row_ref,
                    "order_no": item.order_no,
                }
                for item in self.rejection_reasons
            ],
            "basis": self.basis,
            "judgement": self.judgement,
            "requires_manual_selection": self.requires_manual_selection,
            "selected_order_no": self.selected_order_no,
            "resolved_by": self.resolved_by,
            "resolved_at": self.resolved_at,
            "violation_suspected": self.violation_suspected,
            "notes": list(self.notes),
        }


# ---------------------------------------------------------------------------
# 决策
# ---------------------------------------------------------------------------


def _to_view(candidate: BindingCandidate) -> CandidateView:
    return CandidateView(
        order_no=candidate.order_no,
        execution_no=candidate.execution_no,
        matched_layers=tuple(candidate.layer_names),
        source_row_refs=dict(candidate.refs),
        basis=candidate.basis,
        cross_day=candidate.cross_day,
        exact_key=candidate.exact_key,
    )


def rejection_reasons(result: BindingResult) -> List[RejectionReason]:
    """把绑定层的淘汰原因码翻成带中文标签的拒判理由。

    绑定层只在「候选被淘汰」时留原因码；**连候选都没有**（同住院内根本没有
    同项目医嘱、费用行带的医嘱号查无此单）那一路，它留的是一句总结而不是
    原因码。这一路在本层补齐成 ``无对应医嘱`` —— 拒判必须说得出
    「为什么讲不清」，不能只丢一句「未绑定」。
    """
    reasons: List[RejectionReason] = []
    seen: set = set()
    for dropped in result.rejected:
        if dropped.reason in seen:
            continue
        seen.add(dropped.reason)
        reasons.append(
            RejectionReason(
                code=dropped.reason,
                label=REASON_LABELS.get(dropped.reason, dropped.reason),
                detail=dropped.as_text(),
                source_row_ref=dropped.source_row_ref,
                order_no=dropped.order_no,
            )
        )
    if not reasons:
        reasons.append(_no_order_reason(result.fee_line))
    return reasons


def _no_order_reason(fee) -> RejectionReason:
    """「压根没有候选医嘱」这一路的拒判理由：说得清是哪一种没有。"""
    if fee.order_no:
        detail = f"费用行携带的医嘱号 {fee.order_no} 在本次导出中查无此单"
    else:
        detail = (
            f"同一住院内没有项目码 {fee.item_code} 的医嘱，费用行也未带医嘱号"
        )
    return RejectionReason(
        code=REJECT_NO_ORDER,
        label=REASON_LABELS[REJECT_NO_ORDER],
        detail=detail,
        source_row_ref=fee.source_row_ref,
        order_no=fee.order_no,
    )


def _judgement_of(reasons: Sequence[RejectionReason]) -> str:
    """拒判定性：无医嘱 → 无依据；医嘱作废 → 医嘱已作废；其余 → 依据不成立。"""
    codes = {item.code for item in reasons}
    if REJECT_NO_ORDER in codes:
        return JUDGEMENT_NO_BASIS
    if REJECT_ORDER_VOID in codes:
        return JUDGEMENT_ORDER_VOID
    if not codes:
        return JUDGEMENT_NO_BASIS
    return JUDGEMENT_NO_BASIS_OTHER


def _rejection_basis(result: BindingResult, reasons: Sequence[RejectionReason]) -> str:
    """拒判时给收费员的一句话：讲不清在哪、为什么。"""
    judgement = _judgement_of(reasons)
    if judgement == JUDGEMENT_NO_BASIS:
        head = "无依据：本次导出中找不到可回溯的医嘱（费用行未带医嘱号，同住院内也没有同项目医嘱）"
    elif judgement == JUDGEMENT_ORDER_VOID:
        head = "医嘱已作废：作为依据的医嘱已被作废，依据不成立"
    else:
        head = "依据不成立：四层匹配后没有可用候选"
    if reasons:
        tail = "；".join(item.as_text() for item in reasons)
        return f"{head}（{tail}）。{NO_VIOLATION_NOTE}"
    return f"{head}。{NO_VIOLATION_NOTE}"


def decide(result: BindingResult) -> AttributionDecision:
    """把绑定结果定性成一条决策结论。

    * ``bound`` → 有依据，候选里第一条是绑定器选出的那一条；
    * ``ambiguous`` → **不选**：并列候选全部带出，标「需人工指定」；
    * ``unbound`` → 拒判，带拒判理由与定性短语，**不判违规**。
    """
    fee = result.fee_line
    verdict = _VERDICT_MAP.get(result.verdict, result.verdict)

    if verdict == DECISION_BOUND:
        views = [_to_view(item) for item in result.candidates]
        if views:
            views = [replace(views[0], selected=True)] + list(views[1:])
        winner = views[0] if views else None
        return AttributionDecision(
            verdict=DECISION_BOUND,
            fee_line_id=fee.fee_line_id,
            fee_source_row_ref=fee.source_row_ref,
            admission_hash=admission_hash(fee.admission_no),
            candidates=tuple(views),
            basis=result.basis,
            judgement="依据可回溯",
            selected_order_no=winner.order_no if winner else "",
        )

    if verdict == DECISION_AMBIGUOUS:
        views = [_to_view(item) for item in result.candidates]
        return AttributionDecision(
            verdict=DECISION_AMBIGUOUS,
            fee_line_id=fee.fee_line_id,
            fee_source_row_ref=fee.source_row_ref,
            admission_hash=admission_hash(fee.admission_no),
            candidates=tuple(views),
            basis=result.basis,
            judgement="需人工指定",
            requires_manual_selection=True,
            notes=(
                f"匹配到 {len(views)} 条并列医嘱，无法自动区分，需人工指定",
                NO_VIOLATION_NOTE,
            ),
        )

    reasons = rejection_reasons(result)
    return AttributionDecision(
        verdict=DECISION_REJECTED,
        fee_line_id=fee.fee_line_id,
        fee_source_row_ref=fee.source_row_ref,
        admission_hash=admission_hash(fee.admission_no),
        candidates=(),
        rejection_reasons=tuple(reasons),
        basis=_rejection_basis(result, reasons),
        judgement=_judgement_of(reasons),
        violation_suspected=False,
        notes=(NO_VIOLATION_NOTE,),
    )


def decide_all(results: Iterable[BindingResult]) -> List[AttributionDecision]:
    """批量定性。"""
    return [decide(item) for item in results]


def summarize(decisions: Iterable[AttributionDecision]) -> Dict[str, Any]:
    """汇总一批结论：各结论条数与拒判率（任务 25 的混淆矩阵要用）。"""
    items = list(decisions)
    total = len(items)
    counts = {DECISION_BOUND: 0, DECISION_AMBIGUOUS: 0, DECISION_REJECTED: 0}
    for item in items:
        counts[item.verdict] = counts.get(item.verdict, 0) + 1
    rejected = counts[DECISION_REJECTED] + counts[DECISION_AMBIGUOUS]
    return {
        "total": total,
        "bound": counts[DECISION_BOUND],
        "ambiguous": counts[DECISION_AMBIGUOUS],
        "rejected": counts[DECISION_REJECTED],
        "rejection_rate": (rejected / total) if total else 0.0,
    }


# ---------------------------------------------------------------------------
# 人工指定落库
# ---------------------------------------------------------------------------

#: 人工指定结论表（幂等：同一住院同一费用行只保留当前结论）
MANUAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS manual_bindings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admission_hash TEXT NOT NULL,
    fee_line_id TEXT NOT NULL,
    selected_order_no TEXT NOT NULL,
    selected_execution_no TEXT NOT NULL,
    basis_fingerprint TEXT NOT NULL,
    source_row_ref TEXT NOT NULL,
    resolved_by TEXT NOT NULL,
    resolved_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_manual_bindings_fee
    ON manual_bindings (admission_hash, fee_line_id);
"""


def basis_fingerprint(candidate: CandidateView) -> str:
    """依据指纹：候选依据内容的 sha256。

    退费写回的幂等键要含「依据指纹」（spec.md 闭环维度「幂等与并发重试」）：
    依据变了就是另一件事，不能拿旧幂等键把新单子吞掉。
    """
    payload = "|".join(
        [
            candidate.order_no,
            candidate.execution_no,
            candidate.fee_ref,
            candidate.order_ref,
            candidate.execution_ref,
            candidate.basis,
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class ManualBindingStore:
    """人工指定结论落库（SQLite ``manual_bindings`` 表）。

    默认落内存库（``:memory:``）；传路径即落盘。写入按
    ``(admission_hash, fee_line_id)`` 幂等 upsert：同一条费用行反复指定，
    只有一份当前结论，不叠出多张单子。
    """

    def __init__(self, db_path: Any = ":memory:") -> None:
        self.db_path = str(db_path)
        self._connection = sqlite3.connect(self.db_path)
        self._connection.row_factory = sqlite3.Row
        self._connection.executescript(MANUAL_SCHEMA)
        self._connection.commit()

    def record(
        self,
        *,
        admission_hash: str,
        fee_line_id: str,
        candidate: CandidateView,
        resolved_by: str,
        resolved_at: str,
    ) -> Dict[str, Any]:
        """写入（或覆盖）一条人工指定结论，返回落库后的行。"""
        fingerprint = basis_fingerprint(candidate)
        self._connection.execute(
            "INSERT INTO manual_bindings "
            "(admission_hash, fee_line_id, selected_order_no, selected_execution_no, "
            " basis_fingerprint, source_row_ref, resolved_by, resolved_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(admission_hash, fee_line_id) DO UPDATE SET "
            " selected_order_no = excluded.selected_order_no, "
            " selected_execution_no = excluded.selected_execution_no, "
            " basis_fingerprint = excluded.basis_fingerprint, "
            " source_row_ref = excluded.source_row_ref, "
            " resolved_by = excluded.resolved_by, "
            " resolved_at = excluded.resolved_at",
            (
                admission_hash,
                fee_line_id,
                candidate.order_no,
                candidate.execution_no,
                fingerprint,
                candidate.order_ref,
                resolved_by,
                resolved_at,
            ),
        )
        self._connection.commit()
        row = self.get(admission_hash=admission_hash, fee_line_id=fee_line_id)
        assert row is not None  # 刚写入，必有一行
        return row

    def get(self, *, admission_hash: str, fee_line_id: str) -> Optional[Dict[str, Any]]:
        """取一条人工指定结论（没有则返回 ``None``）。"""
        cursor = self._connection.execute(
            "SELECT admission_hash, fee_line_id, selected_order_no, selected_execution_no, "
            "basis_fingerprint, source_row_ref, resolved_by, resolved_at "
            "FROM manual_bindings WHERE admission_hash = ? AND fee_line_id = ?",
            (admission_hash, fee_line_id),
        )
        row = cursor.fetchone()
        return dict(row) if row else None

    def count(self) -> int:
        return int(self._connection.execute("SELECT COUNT(*) FROM manual_bindings").fetchone()[0])

    def close(self) -> None:
        try:
            self._connection.close()
        except Exception:  # pragma: no cover - 关闭失败不该盖掉主流程
            pass

    def __enter__(self) -> "ManualBindingStore":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def resolve_manual_selection(
    decision: AttributionDecision,
    selected_order_no: str,
    *,
    actor: str,
    store: Optional[ManualBindingStore] = None,
    audit: Optional[AuditLedger] = None,
    at: Optional[datetime] = None,
) -> AttributionDecision:
    """人工指定一条候选医嘱：结论收敛为「已绑定」，并落库 + 记审计。

    * 只能指定**候选清单里**的医嘱 —— 指定一条压根没匹配上的医嘱会凭空造出处；
    * 只有歧义结论才需要指定（已绑定 / 已拒判的结论再指定没有意义）；
    * 落库幂等：同一费用行反复指定只有一份当前结论；
    * 审计留痕：谁、何时、选了哪条医嘱、指向哪一行。
    """
    if decision.verdict != DECISION_AMBIGUOUS:
        raise SelectionNotRequiredError(
            f"这条结论是「{decision.verdict}」，不需要人工指定"
        )
    target: Optional[CandidateView] = None
    for item in decision.candidates:
        if item.order_no == selected_order_no:
            target = item
            break
    if target is None:
        listed = "、".join(decision.candidate_order_nos) or "（空）"
        raise SelectionNotAllowedError(
            f"指定的医嘱 {selected_order_no} 不在候选清单里（候选：{listed}）"
        )

    moment = at or datetime.now(tz=SHANGHAI_TZ)
    stamp = moment.isoformat(timespec="seconds")
    views = tuple(
        replace(item, selected=(item.order_no == selected_order_no)) for item in decision.candidates
    )

    if store is not None:
        store.record(
            admission_hash=decision.admission_hash,
            fee_line_id=decision.fee_line_id,
            candidate=target,
            resolved_by=actor,
            resolved_at=stamp,
        )
    if audit is not None:
        audit.record(
            action=ACTION_MANUAL_SELECTION,
            actor=actor,
            admission_hash=decision.admission_hash,
            result=DECISION_BOUND,
            detail_ref=target.order_ref or decision.fee_source_row_ref,
            at=stamp,
        )

    return replace(
        decision,
        verdict=DECISION_BOUND,
        candidates=views,
        basis=f"{target.basis}（人工指定：{target.order_no}）",
        judgement="依据可回溯（人工指定）",
        requires_manual_selection=False,
        selected_order_no=target.order_no,
        resolved_by=actor,
        resolved_at=stamp,
        notes=("人工指定的候选医嘱已落库并记审计",),
    )


def record_decision_audit(
    decision: AttributionDecision,
    audit: AuditLedger,
    *,
    actor: str = "",
) -> Optional[int]:
    """把一条拒判 / 歧义结论写进审计（被拒绝的访问也记）。

    已绑定的结论不在这里记 —— 成功路径的访问审计由任务 35/36 的访问层记。
    """
    if decision.verdict == DECISION_REJECTED:
        action = ACTION_ATTRIBUTION_REJECTED
    elif decision.verdict == DECISION_AMBIGUOUS:
        action = ACTION_ATTRIBUTION_AMBIGUOUS
    else:
        return None
    return audit.record(
        action=action,
        actor=actor,
        admission_hash=decision.admission_hash,
        result=decision.verdict,
        detail_ref=decision.fee_source_row_ref,
    )


__all__ = [
    "DECISION_AMBIGUOUS",
    "DECISION_BOUND",
    "DECISION_REJECTED",
    "JUDGEMENT_NO_BASIS",
    "JUDGEMENT_NO_BASIS_OTHER",
    "JUDGEMENT_ORDER_VOID",
    "MANUAL_SCHEMA",
    "NO_VIOLATION_NOTE",
    "REASON_LABELS",
    "AttributionDecision",
    "CandidateView",
    "ManualBindingStore",
    "ManualSelectionError",
    "RejectionReason",
    "SelectionNotAllowedError",
    "SelectionNotRequiredError",
    "basis_fingerprint",
    "decide",
    "decide_all",
    "record_decision_audit",
    "rejection_reasons",
    "resolve_manual_selection",
    "summarize",
]
