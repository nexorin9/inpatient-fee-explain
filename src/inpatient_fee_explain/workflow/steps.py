"""五步归因：绑定 → 执行匹配 → 片段召回 → 勾稽内涵 → 退费建议。

参考产品的主路径是「事件驱动多步走完」，每一步调一个工具、状态挂在会话对象
上（见 ``spec.md`` → ``开源对照``）。本产品把那条骨架原样搬进医院语境：

============  ==========================================  ==========================
步骤          干什么                                     复用的既有能力
============  ==========================================  ==========================
绑定          费用行 ↔ 医嘱 ↔ 执行 的四要素收敛           ``binding.binder`` + ``binding.ambiguity``
执行匹配      核实护理执行记录，给出执行时间 / 执行人       ``binding.binder`` 的执行记录
片段召回      召回病历片段（多路召回 + 融合）               ``index.fanin`` + 三路召回通道
勾稽内涵      医保规则判定（R1/R2/R5/R3/R4）与 14 类归集    ``binding.operators``
退费建议      把判定翻成「建议退费 / 建议保留 / 需人工核实」  本模块（本轮新写）
============  ==========================================  ==========================

**这一步不出站**：退费建议只是建议，真正的退费申请要等收费员逐条勾选后
由出站层（幂等写回）推进 —— 建议与放行是两件事。

**每一步的返回都可 JSON 序列化**：会话状态要落 SQLite、跨重启还要能恢复，
存不下就等于没存。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Sequence

from ..binding.ambiguity import decide_all
from ..binding.binder import bind_fee_lines
from ..binding.matrix import load_category14_dictionary, load_connotation_matrix
from ..binding.operators import (
    OP_FLAG,
    OP_PASS,
    OP_UNDECIDABLE,
    evaluate_r1,
    evaluate_r2,
    evaluate_r3,
    evaluate_r4,
    evaluate_r5,
)
from ..binding.operators_documents import category_line
from ..index.fanin import fan_in
from ..models import (
    AdmissionRef,
    ExecutionRef,
    FeeLine,
    NoteSnippet,
    OrderRef,
)

# ---------------------------------------------------------------------------
# 五步的名字与工具名
# ---------------------------------------------------------------------------

STEP_BIND = "绑定"
STEP_EXECUTION = "执行匹配"
STEP_SNIPPET = "片段召回"
STEP_RECONCILE = "勾稽内涵"
STEP_REFUND = "退费建议"

#: 五步的固定顺序（会话状态机按这个顺序推进）
STEP_SEQUENCE: tuple = (STEP_BIND, STEP_EXECUTION, STEP_SNIPPET, STEP_RECONCILE, STEP_REFUND)

TOOL_BIND = "bind_fee_lines"
TOOL_EXECUTION = "match_executions"
TOOL_SNIPPET = "recall_snippets"
TOOL_RECONCILE = "reconcile_connotation"
TOOL_REFUND = "suggest_refund"

#: 工具名 → 步骤名
TOOL_STEP_MAP: Dict[str, str] = {
    TOOL_BIND: STEP_BIND,
    TOOL_EXECUTION: STEP_EXECUTION,
    TOOL_SNIPPET: STEP_SNIPPET,
    TOOL_RECONCILE: STEP_RECONCILE,
    TOOL_REFUND: STEP_REFUND,
}

#: 退费建议的三种结论
RECOMMEND_REFUND = "suggest_refund"
RECOMMEND_KEEP = "keep"
RECOMMEND_MANUAL = "manual_review"

#: 退费建议的中文标签
RECOMMEND_LABEL = {
    RECOMMEND_REFUND: "建议退费",
    RECOMMEND_KEEP: "建议保留",
    RECOMMEND_MANUAL: "需人工核实",
}

#: 片段召回默认取几条
SNIPPET_LIMIT = 5


@dataclass
class AttributionData:
    """一次归因需要的全部输入（HIS 行级记录）。

    明文住院号只活在内存里；落库的一律是加盐 HMAC（见 ``audit.hmac``）。
    """

    admission_no: str
    fee_lines: List[FeeLine] = field(default_factory=list)
    orders: List[OrderRef] = field(default_factory=list)
    executions: List[ExecutionRef] = field(default_factory=list)
    notes: List[NoteSnippet] = field(default_factory=list)
    admission: Optional[AdmissionRef] = None
    #: 三路召回通道（精确键 / 中文 BM25 / 内涵类别）；没接就明说「未接入」
    recall_channels: List[Any] = field(default_factory=list)
    #: 按日计费天数口径（``charge`` = 出院日−入院日；``calendar`` = 再 +1）
    stay_days_mode: str = "charge"


def _money(amount: Any) -> str:
    """金额统一成两位小数字符串。"""
    if amount is None:
        return ""
    if isinstance(amount, Decimal):
        return f"{amount:.2f}"
    try:
        return f"{Decimal(str(amount)):.2f}"
    except Exception:  # noqa: BLE001 - 金额格式异常不该炸掉整步
        return str(amount)


def _prior(state: Mapping[str, Any], step: str) -> Dict[str, Any]:
    """取上一步的结果（会话状态里按步骤名存）。"""
    payload = state.get(step)
    return dict(payload) if isinstance(payload, Mapping) else {}


# ---------------------------------------------------------------------------
# 第一步 · 绑定
# ---------------------------------------------------------------------------


def step_bind(data: AttributionData, state: Mapping[str, Any]) -> Dict[str, Any]:
    """费用行 ↔ 医嘱 ↔ 执行 的四要素绑定，并把结论定性。

    这一步只回答「这笔费用挂不挂得上医嘱」，**不判违规** —— 违规与否由
    第四步的医保算子给出，两件事混在一起说会把「讲不清」讲成「查到了违规」。
    """
    admissions: Optional[Dict[str, AdmissionRef]] = None
    if data.admission is not None:
        admissions = {data.admission.admission_no: data.admission}

    results = bind_fee_lines(
        data.fee_lines, data.orders, data.executions, admissions=admissions
    )
    decisions = decide_all(results)

    counts = {"bound": 0, "ambiguous": 0, "rejected": 0}
    items: List[Dict[str, Any]] = []
    fee_by_id = {fee.fee_line_id: fee for fee in data.fee_lines}

    for decision in decisions:
        counts[decision.verdict] = counts.get(decision.verdict, 0) + 1
        payload = decision.as_dict()
        fee = fee_by_id.get(decision.fee_line_id)
        payload["item_name"] = fee.item_name if fee else ""
        payload["item_code"] = fee.item_code if fee else ""
        payload["amount"] = _money(fee.amount) if fee else ""
        payload["occurred_at"] = fee.occurred_at_iso if fee else ""
        items.append(payload)

    summary = (
        f"绑定 {counts['bound']} 条 / 歧义待指定 {counts['ambiguous']} 条 / "
        f"拒判 {counts['rejected']} 条"
    )
    return {"summary": summary, "counts": counts, "items": items}


# ---------------------------------------------------------------------------
# 第二步 · 执行匹配
# ---------------------------------------------------------------------------

EXEC_MATCHED = "已匹配"
EXEC_MISSING = "未见执行记录"
EXEC_PENDING = "待人工指定"
EXEC_SKIPPED = "无需匹配"


def step_match_executions(
    data: AttributionData, state: Mapping[str, Any]
) -> Dict[str, Any]:
    """核实护理执行记录，给出依据卡上的「执行时间 / 执行人 / 执行科室」。

    绑定器第四层（执行人）只判「有没有执行记录」，这一步把执行记录本身
    取出来：执行时间、执行人、执行科室、执行记录号，每一项都带 HIS 行号。
    """
    bind_items = _prior(state, STEP_BIND).get("items", [])
    by_execution = {item.execution_no: item for item in data.executions}
    order_by_no = {item.order_no: item for item in data.orders}

    counts = {"matched": 0, "missing": 0, "pending": 0, "skipped": 0, "cross_day": 0}
    items: List[Dict[str, Any]] = []

    for entry in bind_items:
        verdict = entry.get("verdict", "")
        candidates = entry.get("candidates") or []
        selected = next((c for c in candidates if c.get("selected")), None)

        record: Dict[str, Any] = {
            "fee_line_id": entry.get("fee_line_id", ""),
            "fee_source_row_ref": entry.get("fee_source_row_ref", ""),
            "item_name": entry.get("item_name", ""),
            "verdict": verdict,
            "order_no": "",
            "order_source_row_ref": "",
            "execution_no": "",
            "execution_source_row_ref": "",
            "exec_time": "",
            "exec_nurse": "",
            "exec_dept": "",
            "cross_day": False,
            "status": EXEC_SKIPPED,
            "note": "",
        }

        if verdict == "rejected":
            record["status"] = EXEC_SKIPPED
            record["note"] = "本条已拒判（无依据可回溯），不核执行记录"
            counts["skipped"] += 1
            items.append(record)
            continue

        if selected is None:
            # 歧义：候选都摆出来，等人工指定后再核执行
            record["status"] = EXEC_PENDING
            record["note"] = "多条并列医嘱待人工指定，指定后再核执行记录"
            record["candidate_executions"] = [
                {
                    "order_no": candidate.get("order_no", ""),
                    "order_source_row_ref": (candidate.get("source_row_refs") or {}).get("order", ""),
                    "execution_no": candidate.get("execution_no", ""),
                    "execution_source_row_ref": (candidate.get("source_row_refs") or {}).get("execution", ""),
                    "cross_day": bool(candidate.get("cross_day")),
                }
                for candidate in candidates
            ]
            counts["pending"] += 1
            items.append(record)
            continue

        record["order_no"] = selected.get("order_no", "")
        record["order_source_row_ref"] = (selected.get("source_row_refs") or {}).get("order", "")
        execution_no = selected.get("execution_no", "")
        record["execution_no"] = execution_no
        record["execution_source_row_ref"] = (selected.get("source_row_refs") or {}).get(
            "execution", ""
        )
        record["cross_day"] = bool(selected.get("cross_day"))

        execution = by_execution.get(execution_no)
        if execution is None:
            record["status"] = EXEC_MISSING
            record["note"] = "本条医嘱在计费窗口内没有护理执行记录"
            counts["missing"] += 1
        else:
            record["status"] = EXEC_MATCHED
            record["exec_time"] = execution.exec_time.isoformat(timespec="minutes")
            record["exec_nurse"] = execution.exec_nurse
            record["exec_dept"] = execution.exec_dept
            record["note"] = (
                f"执行时间 {execution.exec_time:%Y-%m-%d %H:%M}，"
                f"执行人 {execution.exec_nurse or '未标注'}，"
                f"执行科室 {execution.exec_dept or '未标注'}"
            )
            counts["matched"] += 1
            if record["cross_day"]:
                counts["cross_day"] += 1

        order = order_by_no.get(record["order_no"])
        if order is not None:
            record["order_content"] = order.order_content
            record["order_doctor"] = order.order_doctor
            record["order_dept"] = order.order_dept

        items.append(record)

    summary = (
        f"执行记录核实 {len(items)} 条：命中 {counts['matched']} / "
        f"未见执行记录 {counts['missing']} / 待人工指定 {counts['pending']} / "
        f"跨自然日 {counts['cross_day']}"
    )
    return {"summary": summary, "counts": counts, "items": items}


# ---------------------------------------------------------------------------
# 第三步 · 片段召回
# ---------------------------------------------------------------------------

NO_RECALL_CHANNEL = "未接入召回通道"


def step_recall_snippets(
    data: AttributionData, state: Mapping[str, Any]
) -> Dict[str, Any]:
    """召回病历片段：多路召回 + fan-in 融合，每条片段带 HIS 行号。

    走的是既有的三路召回与 fan-in 栅栏（``index`` 包），**没有旁路**：
    通道没接就明说「未接入召回通道」，不拿别的东西凑数。
    """
    bind_items = _prior(state, STEP_BIND).get("items", [])
    exec_items = {
        entry.get("fee_line_id", ""): entry
        for entry in _prior(state, STEP_EXECUTION).get("items", [])
    }

    channels = list(data.recall_channels or [])
    items: List[Dict[str, Any]] = []
    labels: List[str] = []
    degraded = False

    for entry in bind_items:
        candidates = entry.get("candidates") or []
        selected = next((c for c in candidates if c.get("selected")), None)
        record: Dict[str, Any] = {
            "fee_line_id": entry.get("fee_line_id", ""),
            "fee_source_row_ref": entry.get("fee_source_row_ref", ""),
            "item_name": entry.get("item_name", ""),
            "snippets": [],
            "label": "",
            "notice": "",
        }

        if not channels:
            record["label"] = NO_RECALL_CHANNEL
            record["notice"] = "本次没有接入召回通道，出不了病历片段依据"
            record["snippets"] = []
            items.append(record)
            degraded = True
            continue

        if selected is None:
            record["label"] = "待人工指定"
            record["notice"] = "医嘱未指定，暂不召回病历片段"
            items.append(record)
            continue

        exec_record = exec_items.get(entry.get("fee_line_id", ""), {})
        query = " ".join(
            part
            for part in (
                entry.get("item_name", ""),
                exec_record.get("order_content", ""),
            )
            if part
        )
        result = fan_in(
            channels,
            search_kwargs={
                "admission_hash": entry.get("admission_hash", ""),
                "fee_line_id": entry.get("fee_line_id", ""),
                "order_no": selected.get("order_no", ""),
                "execution_no": selected.get("execution_no", ""),
                "item_code": entry.get("item_code", ""),
                "query": query,
                "limit": SNIPPET_LIMIT,
            },
            top_n=SNIPPET_LIMIT,
        )

        record["label"] = result.label
        record["notice"] = result.notice
        record["snippets"] = [
            {
                "text": hit.text,
                "source_row_ref": hit.source_row_ref,
                "entity": hit.entity,
                "channel": hit.primary_channel,
                "channels": list(hit.channels),
                "score": round(float(hit.score), 6),
            }
            for hit in result.hits
        ]
        labels.append(result.label)
        if result.degraded:
            degraded = True
        items.append(record)

    total_channels = len(channels)
    available = sorted({label for label in labels})
    summary = (
        f"病历片段召回 {sum(len(item['snippets']) for item in items)} 条"
        + (f"（{available[0]}）" if available else f"（{NO_RECALL_CHANNEL}）")
    )
    return {
        "summary": summary,
        "items": items,
        "label": available[0] if available else NO_RECALL_CHANNEL,
        "total_channels": total_channels,
        "degraded": degraded,
        "notes": [] if channels else [NO_RECALL_CHANNEL],
    }


# ---------------------------------------------------------------------------
# 第四步 · 勾稽内涵
# ---------------------------------------------------------------------------


def step_reconcile(
    data: AttributionData, state: Mapping[str, Any]
) -> Dict[str, Any]:
    """勾稽与内涵判定：R1 / R2 / R5 / R3 / R4 + 14 类归集。

    * **R1** 费用须落在住院期间；**R2** 按日计费天数不超住院天数；
    * **R5** 费用记录须与医嘱 / 执行相符（只标依据不足，**不判违规**）；
    * **R3 / R4** 重复收费与分解项目收费（矩阵未覆盖 → 不可判定，不猜）；
    * **14 类归集**给出归集口径行（字典未覆盖就明说未覆盖）。
    """
    bind_items = _prior(state, STEP_BIND).get("items", [])
    exec_items = {
        entry.get("fee_line_id", ""): entry
        for entry in _prior(state, STEP_EXECUTION).get("items", [])
    }
    fee_by_id = {fee.fee_line_id: fee for fee in data.fee_lines}

    matrix = load_connotation_matrix()
    category_dict = load_category14_dictionary()

    items: List[Dict[str, Any]] = []
    counts = {"flag": 0, "pass": 0, "undecidable": 0}
    flag_count = 0

    for entry in bind_items:
        fee = fee_by_id.get(entry.get("fee_line_id", ""))
        if fee is None:
            continue
        exec_record = exec_items.get(entry.get("fee_line_id", ""), {})
        order_hit = entry.get("verdict") == "bound"
        execution_present = exec_record.get("status") == EXEC_MATCHED

        results = [
            evaluate_r1(fee, data.admission),
            evaluate_r5(
                fee,
                order_hit=order_hit,
                execution_present=execution_present,
                order_ref=exec_record.get("order_source_row_ref", ""),
                execution_ref=exec_record.get("execution_source_row_ref", ""),
            ),
        ]
        for result in results:
            counts[result.verdict] = counts.get(result.verdict, 0) + 1
            if result.is_flag:
                flag_count += 1
            payload = result.as_dict()
            payload["item_name"] = fee.item_name
            payload["fee_source_row_ref"] = fee.source_row_ref
            items.append(payload)

    # R2 是一次住院一算，不逐条重复
    r2 = evaluate_r2(
        data.admission,
        data.fee_lines,
        stay_days_mode=data.stay_days_mode,
    )
    counts[r2.verdict] = counts.get(r2.verdict, 0) + 1
    if r2.is_flag:
        flag_count += 1
    r2_payload = r2.as_dict()
    r2_payload["scope"] = "本次住院整体"
    items.append(r2_payload)

    # R3 / R4 是住院整体口径，各一条
    for result in (evaluate_r3(data.admission, data.fee_lines, matrix),
                   evaluate_r4(data.admission, data.fee_lines, matrix)):
        counts[result.verdict] = counts.get(result.verdict, 0) + 1
        if result.is_flag:
            flag_count += 1
        payload = result.as_dict()
        payload["scope"] = "本次住院整体"
        items.append(payload)

    # 14 类归集口径行
    category_rows: List[Dict[str, Any]] = []
    for fee in data.fee_lines:
        row = category_line(fee, dictionary=category_dict)
        row["fee_line_id"] = fee.fee_line_id
        row["fee_source_row_ref"] = fee.source_row_ref
        category_rows.append(row)

    summary = (
        f"勾稽 {len(items)} 条判定：疑点 {flag_count} / 不可判定 "
        f"{counts.get('undecidable', 0)} / 通过 {counts.get('pass', 0)}"
    )
    return {
        "summary": summary,
        "items": items,
        "counts": counts,
        "flag_count": flag_count,
        "category_rows": category_rows,
    }


# ---------------------------------------------------------------------------
# 第五步 · 退费建议
# ---------------------------------------------------------------------------


def step_suggest_refund(
    data: AttributionData, state: Mapping[str, Any]
) -> Dict[str, Any]:
    """把判定翻成退费建议。

    **只给建议，不动资金**：真正的退费申请要等收费员逐条勾选后由出站层推进。
    建议的口径分三档：

    * ``suggest_refund`` —— 有明确违规疑点（``violation_suspected``）→ 建议退费；
    * ``manual_review`` —— 不可判定 / 依据不足 → 需人工核实；
    * ``keep`` —— 其余 → 建议保留。
    """
    reconcile_items = _prior(state, STEP_RECONCILE).get("items", [])
    bind_items = _prior(state, STEP_BIND).get("items", [])

    by_fee: Dict[str, List[Dict[str, Any]]] = {}
    for entry in reconcile_items:
        fee_line_id = entry.get("fee_line_id", "")
        if not fee_line_id:
            continue
        by_fee.setdefault(fee_line_id, []).append(entry)

    counts = {RECOMMEND_REFUND: 0, RECOMMEND_KEEP: 0, RECOMMEND_MANUAL: 0}
    items: List[Dict[str, Any]] = []
    total = Decimal("0")

    for entry in bind_items:
        fee_line_id = entry.get("fee_line_id", "")
        findings = by_fee.get(fee_line_id, [])
        rule_ids = [item.get("rule_id", "") for item in findings if item.get("rule_id")]
        reasons = [item.get("reason", "") for item in findings if item.get("reason")]

        violation = any(item.get("violation_suspected") for item in findings)
        undecidable = any(item.get("verdict") == OP_UNDECIDABLE for item in findings)
        evidence_missing = any(
            item.get("flag_kind") == "evidence_missing" for item in findings
        )

        if violation:
            recommendation = RECOMMEND_REFUND
        elif undecidable or evidence_missing:
            recommendation = RECOMMEND_MANUAL
        else:
            recommendation = RECOMMEND_KEEP

        counts[recommendation] = counts.get(recommendation, 0) + 1
        amount_text = entry.get("amount", "")
        if recommendation == RECOMMEND_REFUND and amount_text:
            try:
                total += Decimal(amount_text)
            except Exception:  # noqa: BLE001 - 金额异常不该炸掉整步
                pass

        items.append(
            {
                "fee_line_id": fee_line_id,
                "fee_source_row_ref": entry.get("fee_source_row_ref", ""),
                "item_name": entry.get("item_name", ""),
                "item_code": entry.get("item_code", ""),
                "amount": amount_text,
                "verdict": entry.get("verdict", ""),
                "recommendation": recommendation,
                "recommendation_label": RECOMMEND_LABEL[recommendation],
                "rule_ids": rule_ids,
                "reasons": reasons,
                "note": (
                    "建议退费，需收费员勾选确认后提交"
                    if recommendation == RECOMMEND_REFUND
                    else (
                        "证据不足，需人工核实后再定"
                        if recommendation == RECOMMEND_MANUAL
                        else "依据与口径均成立，建议保留"
                    )
                ),
            }
        )

    summary = (
        f"退费建议 {len(items)} 条：建议退费 {counts[RECOMMEND_REFUND]} / "
        f"建议保留 {counts[RECOMMEND_KEEP]} / 需人工核实 {counts[RECOMMEND_MANUAL]}"
    )
    return {
        "summary": summary,
        "items": items,
        "counts": counts,
        "total_suggested_amount": _money(total),
    }


# ---------------------------------------------------------------------------
# 工具目录装配
# ---------------------------------------------------------------------------

#: 步骤 → (工具名, 处理函数, 约定返回字段)
STEP_TOOL_SPECS: Dict[str, Any] = {
    STEP_BIND: (TOOL_BIND, step_bind, ("summary", "counts", "items")),
    STEP_EXECUTION: (TOOL_EXECUTION, step_match_executions, ("summary", "counts", "items")),
    STEP_SNIPPET: (TOOL_SNIPPET, step_recall_snippets, ("summary", "items", "label")),
    STEP_RECONCILE: (TOOL_RECONCILE, step_reconcile, ("summary", "items", "counts")),
    STEP_REFUND: (TOOL_REFUND, step_suggest_refund, ("summary", "items", "counts")),
}


def _handler_for(function: Any) -> Any:
    """把「(数据, 状态) → 结果」的步骤函数包成工具约定的「(载荷) → 结果」。"""

    def handler(payload: Mapping[str, Any]) -> Mapping[str, Any]:
        data = payload["data"]
        state = payload.get("state") or {}
        return function(data, state)

    return handler


def build_default_catalog(
    catalog: Any = None, overrides: Optional[Mapping[str, Any]] = None
) -> Any:
    """装配默认的五步工具目录。

    * 传入 ``catalog`` 就往里装（便于把目录挂到别的会话上），不传就新建一个；
    * ``overrides`` 按步骤名换掉某一步的处理函数（形如
      ``handler(payload) -> dict``）—— 用来验「单步失败不中断整条归因」。
    """
    from .tools import ToolCatalog  # 局部导入避免与 tools.py 形成循环

    target = catalog if catalog is not None else ToolCatalog()
    replacement = dict(overrides or {})
    for step in STEP_SEQUENCE:
        tool_name, function, required = STEP_TOOL_SPECS[step]
        handler = replacement.get(step) or _handler_for(function)
        target.register_tool(
            tool_name,
            step,
            handler,
            required_fields=required,
            description=f"五步归因的第 {STEP_SEQUENCE.index(step) + 1} 步 · {step}",
        )
    return target


__all__ = [
    "EXEC_MATCHED",
    "EXEC_MISSING",
    "EXEC_PENDING",
    "EXEC_SKIPPED",
    "NO_RECALL_CHANNEL",
    "RECOMMEND_KEEP",
    "RECOMMEND_LABEL",
    "RECOMMEND_MANUAL",
    "RECOMMEND_REFUND",
    "SNIPPET_LIMIT",
    "STEP_BIND",
    "STEP_EXECUTION",
    "STEP_RECONCILE",
    "STEP_REFUND",
    "STEP_SEQUENCE",
    "STEP_SNIPPET",
    "STEP_TOOL_SPECS",
    "TOOL_BIND",
    "TOOL_EXECUTION",
    "TOOL_RECONCILE",
    "TOOL_REFUND",
    "TOOL_SNIPPET",
    "TOOL_STEP_MAP",
    "AttributionData",
    "build_default_catalog",
    "step_bind",
    "step_match_executions",
    "step_reconcile",
    "step_recall_snippets",
    "step_suggest_refund",
]
