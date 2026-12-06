"""主屏视图模型：把一次归因会话拼成界面要的那一份数据。

接口层给的 ``/attribution/{id}/evidence`` 原本只有依据卡（``cards``）。
主屏要的东西比它多三样：

* **队列行**：每笔费用行的项目名 / 项目码 / 金额 / 发生时间 / 当前状态，
  收费员扫一眼就知道该先解释哪一笔；
* **能不能勾选**：退费写回的幂等键含「依据指纹」，而指纹来自**已选定的候选
  医嘱**。拒判与歧义（待人工指定）的行没有选定候选 → 没有指纹 → **不可勾选**，
  界面必须如实禁用并写清原因，而不是让收费员点下去再被接口层打回；
* **五步进度**：每步的状态与摘要，界面据此把「正在查医嘱 / 正在核执行记录」
  一步步显示出来。

**这一层不判定任何业务结论**：判定全在五步里，这里只做「字段搬运 + 中文标签 +
徽标档位」。界面拿到的每一项依据仍然带 HIS 行号出处（``source_row_ref``）。

**明文住院号不进视图模型**：队列与依据卡只出现住院号哈希与行号。
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from ..binding.ambiguity import CandidateView, basis_fingerprint
from ..workflow.steps import (
    EXEC_MATCHED,
    EXEC_MISSING,
    EXEC_PENDING,
    EXEC_SKIPPED,
    RECOMMEND_KEEP,
    RECOMMEND_LABEL,
    RECOMMEND_MANUAL,
    RECOMMEND_REFUND,
    STEP_BIND,
    STEP_EXECUTION,
    STEP_RECONCILE,
    STEP_REFUND,
)

#: 绑定结论 → 中文标签
VERDICT_LABEL: Dict[str, str] = {
    "bound": "可解释",
    "ambiguous": "待人工指定",
    "rejected": "拒判",
}

#: 执行记录核实状态 → 中文标签
EXEC_STATUS_LABEL: Dict[str, str] = {
    EXEC_MATCHED: "已匹配",
    EXEC_MISSING: "未见执行记录",
    EXEC_PENDING: "待人工指定",
    EXEC_SKIPPED: "无需匹配",
}

#: 徽标档位（对应 styles.css 的 badge--success / warning / danger / info）
BADGE_SUCCESS = "success"
BADGE_WARNING = "warning"
BADGE_DANGER = "danger"
BADGE_INFO = "info"

#: 不可勾选的原因（界面照抄，不自己编）
REASON_NO_CANDIDATE = "没有可回溯的医嘱依据，不能提交退费"
REASON_AMBIGUOUS = "多条并列医嘱待人工指定，指定后才能提交退费"


def _step_result(state: Mapping[str, Any], step: str) -> Dict[str, Any]:
    """取某一步的落库结果（没有就空字典）。"""
    for record in state.get("steps", []) or []:
        if isinstance(record, Mapping) and record.get("step") == step:
            result = record.get("result")
            return dict(result) if isinstance(result, Mapping) else {}
    return {}


def _items_by_fee(result: Mapping[str, Any], key: str = "items") -> Dict[str, Dict[str, Any]]:
    """把一步的 ``items`` 按费用行号建索引。"""
    indexed: Dict[str, Dict[str, Any]] = {}
    for entry in result.get(key, []) or []:
        if not isinstance(entry, Mapping):
            continue
        fee_line_id = str(entry.get("fee_line_id", "") or "")
        if fee_line_id:
            indexed[fee_line_id] = dict(entry)
    return indexed


def candidate_view(payload: Mapping[str, Any]) -> CandidateView:
    """把落库的候选字典还原成 :class:`CandidateView`。

    还原而不是自己另算指纹：退费幂等键里的「依据指纹」必须与人工指定落库时
    用的是**同一个**函数（``binding.ambiguity.basis_fingerprint``），
    否则界面提交的和库里记的会各说各话。
    """
    return CandidateView(
        order_no=str(payload.get("order_no", "") or ""),
        execution_no=str(payload.get("execution_no", "") or ""),
        matched_layers=tuple(str(item) for item in (payload.get("matched_layers") or ())),
        source_row_refs={
            str(name): str(value)
            for name, value in (payload.get("source_row_refs") or {}).items()
        },
        basis=str(payload.get("basis", "") or ""),
        cross_day=bool(payload.get("cross_day")),
        exact_key=str(payload.get("exact_key", "") or ""),
        selected=bool(payload.get("selected")),
    )


def selected_candidate(entry: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """一条绑定结论里被选定的候选（没有就 ``None`` —— 歧义与拒判都没有）。"""
    for candidate in entry.get("candidates", []) or []:
        if isinstance(candidate, Mapping) and candidate.get("selected"):
            return dict(candidate)
    return None


def fingerprint_of(entry: Mapping[str, Any]) -> str:
    """依据指纹：只有已选定候选的行才有；没有就是空串。"""
    candidate = selected_candidate(entry)
    if candidate is None:
        return ""
    return basis_fingerprint(candidate_view(candidate))


def _badge(verdict: str, recommendation: str) -> str:
    if verdict == "rejected":
        return BADGE_DANGER
    if verdict == "ambiguous":
        return BADGE_WARNING
    if recommendation == RECOMMEND_REFUND:
        return BADGE_WARNING
    if recommendation == RECOMMEND_MANUAL:
        return BADGE_INFO
    return BADGE_SUCCESS


def _status_label(verdict: str, recommendation: str) -> str:
    if verdict == "rejected":
        return "拒判"
    if verdict == "ambiguous":
        return "待人工指定"
    if recommendation and recommendation in RECOMMEND_LABEL:
        return RECOMMEND_LABEL[recommendation]
    return VERDICT_LABEL.get(verdict, verdict)


def _fee_meta(fee_lines: Iterable[Any]) -> Dict[str, Dict[str, Any]]:
    """从内存里的费用行取界面要但步骤结果里没有的字段（计费方式及其推断标记）。"""
    meta: Dict[str, Dict[str, Any]] = {}
    for fee in fee_lines or ():
        fee_line_id = str(getattr(fee, "fee_line_id", "") or "")
        if not fee_line_id:
            continue
        meta[fee_line_id] = {
            "charge_type": str(getattr(fee, "charge_type", "") or ""),
            "charge_type_inferred": bool(getattr(fee, "charge_type_inferred", False)),
            "charge_type_display": str(getattr(fee, "charge_type_display", "") or ""),
            "category_14": str(getattr(fee, "category_14", "") or ""),
        }
    return meta


def build_queue(
    state: Mapping[str, Any],
    *,
    fee_lines: Iterable[Any] = (),
) -> List[Dict[str, Any]]:
    """待解释费用队列：一次住院的每一笔费用行一行。"""
    bind_items = _step_result(state, STEP_BIND).get("items", []) or []
    exec_by_fee = _items_by_fee(_step_result(state, STEP_EXECUTION))
    refund_by_fee = _items_by_fee(_step_result(state, STEP_REFUND))
    meta = _fee_meta(fee_lines)

    rows: List[Dict[str, Any]] = []
    for entry in bind_items:
        if not isinstance(entry, Mapping):
            continue
        fee_line_id = str(entry.get("fee_line_id", "") or "")
        verdict = str(entry.get("verdict", "") or "")
        recommendation = str(refund_by_fee.get(fee_line_id, {}).get("recommendation", "") or "")
        exec_entry = exec_by_fee.get(fee_line_id, {})
        fingerprint = fingerprint_of(entry)
        selectable = verdict == "bound" and bool(fingerprint)
        rows.append(
            {
                "fee_line_id": fee_line_id,
                "item_name": str(entry.get("item_name", "") or ""),
                "item_code": str(entry.get("item_code", "") or ""),
                "amount": str(entry.get("amount", "") or ""),
                "occurred_at": str(entry.get("occurred_at", "") or ""),
                "source_row_ref": str(entry.get("fee_source_row_ref", "") or ""),
                "verdict": verdict,
                "verdict_label": VERDICT_LABEL.get(verdict, verdict),
                "recommendation": recommendation,
                "recommendation_label": RECOMMEND_LABEL.get(recommendation, ""),
                "status_label": _status_label(verdict, recommendation),
                "badge": _badge(verdict, recommendation),
                "cross_day": bool(exec_entry.get("cross_day")),
                "execution_status": str(exec_entry.get("status", "") or ""),
                "execution_status_label": EXEC_STATUS_LABEL.get(
                    str(exec_entry.get("status", "") or ""), ""
                ),
                "judgement": str(entry.get("judgement", "") or ""),
                "requires_manual_selection": bool(entry.get("requires_manual_selection")),
                "basis_fingerprint": fingerprint,
                "selectable": selectable,
                "not_selectable_reason": (
                    ""
                    if selectable
                    else (
                        REASON_AMBIGUOUS
                        if verdict == "ambiguous"
                        else REASON_NO_CANDIDATE
                    )
                ),
                **meta.get(fee_line_id, {}),
            }
        )
    return rows


def enrich_cards(
    card: Mapping[str, Any],
    state: Mapping[str, Any],
    *,
    fee_lines: Iterable[Any] = (),
) -> List[Dict[str, Any]]:
    """给依据卡补上界面要的字段（原有字段一个不动，只增不改）。"""
    bind_by_fee = _items_by_fee(_step_result(state, STEP_BIND))
    exec_by_fee = _items_by_fee(_step_result(state, STEP_EXECUTION))
    refund_by_fee = _items_by_fee(_step_result(state, STEP_REFUND))
    meta = _fee_meta(fee_lines)

    enriched: List[Dict[str, Any]] = []
    for item in card.get("cards", []) or []:
        if not isinstance(item, Mapping):
            continue
        fee_line_id = str(item.get("fee_line_id", "") or "")
        entry = bind_by_fee.get(fee_line_id, {})
        exec_entry = exec_by_fee.get(fee_line_id, {})
        refund_entry = refund_by_fee.get(fee_line_id, {})
        verdict = str(item.get("verdict", "") or entry.get("verdict", "") or "")
        recommendation = str(refund_entry.get("recommendation", "") or "")
        fingerprint = fingerprint_of(entry) if entry else ""
        selectable = verdict == "bound" and bool(fingerprint)

        payload = dict(item)
        payload.update(
            {
                "item_code": str(entry.get("item_code", "") or ""),
                "occurred_at": str(entry.get("occurred_at", "") or ""),
                "verdict_label": VERDICT_LABEL.get(verdict, verdict),
                "status_label": _status_label(verdict, recommendation),
                "badge": _badge(verdict, recommendation),
                "judgement": str(entry.get("judgement", "") or ""),
                "basis_text": str(entry.get("basis", "") or ""),
                "matched_layers": [
                    str(layer) for layer in (selected_candidate(entry) or {}).get("matched_layers", [])
                ],
                "requires_manual_selection": bool(entry.get("requires_manual_selection")),
                "rejection_reasons": [
                    dict(reason)
                    for reason in (entry.get("rejection_reasons") or [])
                    if isinstance(reason, Mapping)
                ],
                "candidates": [
                    {
                        "order_no": str(candidate.get("order_no", "") or ""),
                        "execution_no": str(candidate.get("execution_no", "") or ""),
                        "matched_layers": [
                            str(layer) for layer in (candidate.get("matched_layers") or [])
                        ],
                        "source_row_refs": dict(candidate.get("source_row_refs") or {}),
                        "cross_day": bool(candidate.get("cross_day")),
                        "basis": str(candidate.get("basis", "") or ""),
                    }
                    for candidate in (entry.get("candidates") or [])
                    if isinstance(candidate, Mapping)
                ],
                "cross_day": bool(exec_entry.get("cross_day")),
                "execution_status": str(exec_entry.get("status", "") or ""),
                "execution_status_label": EXEC_STATUS_LABEL.get(
                    str(exec_entry.get("status", "") or ""), ""
                ),
                "recommendation": recommendation,
                "recommendation_label": RECOMMEND_LABEL.get(recommendation, ""),
                "recommendation_note": str(refund_entry.get("note", "") or ""),
                "basis_fingerprint": fingerprint,
                "selectable": selectable,
                "not_selectable_reason": (
                    ""
                    if selectable
                    else (
                        REASON_AMBIGUOUS
                        if verdict == "ambiguous"
                        else REASON_NO_CANDIDATE
                    )
                ),
                **meta.get(fee_line_id, {}),
            }
        )
        enriched.append(payload)
    return enriched


def step_progress(state: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """五步进度：每步的状态、摘要与失败原因（界面进度条照抄）。"""
    steps: List[Dict[str, Any]] = []
    for record in state.get("steps", []) or []:
        if not isinstance(record, Mapping):
            continue
        result = record.get("result")
        steps.append(
            {
                "step": str(record.get("step", "") or ""),
                "status": str(record.get("status", "") or ""),
                "summary": str(
                    (result or {}).get("summary", "") if isinstance(result, Mapping) else ""
                ),
                "error_type": str(record.get("error_type", "") or ""),
                "error_message": str(record.get("error_message", "") or ""),
                "elapsed_ms": float(record.get("elapsed_ms", 0.0) or 0.0),
            }
        )
    return steps


def overall_rules(state: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """住院整体口径的判定（R2 按日计费天数 / R3 重复收费 / R4 分解项目收费）。

    这三条算子是一次住院算一条、**不挂到具体费用行**上（``fee_line_id`` 为空），
    依据卡里自然也就没有它们。但「重复收费」恰恰是家属最常问的那一句，
    所以单独拎出来给界面放在「本次住院整体判定」里。
    """
    rules: List[Dict[str, Any]] = []
    for entry in _step_result(state, STEP_RECONCILE).get("items", []) or []:
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("fee_line_id", "") or ""):
            continue
        payload = dict(entry)
        payload.setdefault("scope", "本次住院整体")
        rules.append(payload)
    return rules


def build_workbench(
    state: Mapping[str, Any],
    card: Mapping[str, Any],
    *,
    fee_lines: Iterable[Any] = (),
) -> Dict[str, Any]:
    """主屏视图模型：队列 + 依据卡 + 五步进度 + 计数。

    ``state`` 是 ``AttributionSession.state()``，``card`` 是
    ``AttributionSession.evidence_card()``；两者都只读。
    """
    queue = build_queue(state, fee_lines=fee_lines)
    cards = enrich_cards(card, state, fee_lines=fee_lines)
    counts = {"bound": 0, "ambiguous": 0, "rejected": 0}
    for row in queue:
        verdict = row.get("verdict", "")
        if verdict in counts:
            counts[verdict] += 1
    refund_total = _step_result(state, STEP_REFUND).get("total_suggested_amount", "")
    return {
        "queue": queue,
        "cards": cards,
        "steps": step_progress(state),
        "overall_rules": overall_rules(state),
        "counts": counts,
        "fee_line_count": len(queue),
        "suggested_refund_total": str(refund_total or ""),
        "snippet_label": str(card.get("snippet_label", "") or ""),
    }


__all__ = [
    "BADGE_DANGER",
    "BADGE_INFO",
    "BADGE_SUCCESS",
    "BADGE_WARNING",
    "EXEC_STATUS_LABEL",
    "REASON_AMBIGUOUS",
    "REASON_NO_CANDIDATE",
    "VERDICT_LABEL",
    "build_queue",
    "build_workbench",
    "candidate_view",
    "enrich_cards",
    "fingerprint_of",
    "overall_rules",
    "selected_candidate",
    "step_progress",
]
