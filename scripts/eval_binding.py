#!/usr/bin/env python3
"""G1 绑定金标准评估：混淆矩阵 + 与朴素匹配基线的对比。

回答一个问题：**凭什么说它判得对？**

评估对象
--------
``tests/gold/binding/`` 下的人工标注金标准（G1）。金标准是**人工逐条撰写**的期望
（标注人角色、分歧仲裁规则见 ``tests/gold/README.md``），**不由绑定器或规则生成器
产出**；本脚本只**读**它，不改它 —— 改了再拿来评测就是拿答案对答案。

指标口径（定义在这里，别处只引用不重定义）
----------------------------------------
* **正类 = ``bound``**（产品给出「有依据可解释」这一结论）。
* **TP**：期望 bound、实际 bound，且**依据一致**（选中的医嘱号 == 期望医嘱号）。
* **FP**：实际 bound 但站不住 —— 期望本来就不是 bound（**凭空的出处**），
  或期望是 bound 却选错了医嘱（**带错出处**）。两类都算 FP。
* **FN**：期望 bound 却没进 TP —— 实际是歧义/拒判，或选了错的医嘱。
* ``precision = TP / (TP + FP)``，``recall = TP / (TP + FN)``。
* **拒判率** = (ambiguous + rejected) / 总条数 —— 依据卡给不出结论的比例。
  门槛 ≥ 0.10：歧义与无依据**必须拒判**，不许为了凑数硬凑一条医嘱。

为什么 precision 门槛高于 recall
--------------------------------
依据卡带错出处比没有出处更糟：错出处会让收费员拿着一条错的医嘱去跟家属解释，
事后没人说得清错在哪；没有出处只是「查不到」，还能继续查。

基线：朴素匹配
--------------
对照实现只做一件事 —— **按项目码（取不到就按项目名）取首条医嘱**：不做消歧、
不核时间窗、不核计费方式、不核执行人、不看医嘱是否作废、不看住院归属。
它代表「不做这一步会怎样」。

跑法::

    python scripts/eval_binding.py            # 写 reports/gold-matrix.{json,md}
    python scripts/eval_binding.py --dry-run  # 只判门槛，不落盘

退出码：0 = 三个数都达门槛；非 0 = 未达门槛（明细照样落盘，便于逐条定位）。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# --- 金标准契约（tests/gold/loader.py）：只读，不改 -----------------------------
_GOLD_LOADER_PATH = ROOT / "tests" / "gold" / "loader.py"
_spec = importlib.util.spec_from_file_location("gold_loader", _GOLD_LOADER_PATH)
if _spec is None or _spec.loader is None:  # pragma: no cover - 环境坏了
    raise RuntimeError(f"读不到金标准契约文件：{_GOLD_LOADER_PATH}")
gold_loader = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gold_loader)

from inpatient_fee_explain.audit.hmac import mask_admission  # noqa: E402
from inpatient_fee_explain.binding.ambiguity import decide  # noqa: E402
from inpatient_fee_explain.binding.binder import bind_fee_line  # noqa: E402
from inpatient_fee_explain.models import (  # noqa: E402
    AdmissionRef,
    ExecutionRef,
    FeeLine,
    OrderRef,
)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 正类：判为「有依据可解释」
POSITIVE = "bound"
#: 负类：判为「讲不清」（歧义 + 无依据）
NO_CONCLUSION_VERDICTS: Tuple[str, ...] = ("ambiguous", "rejected")
#: 金标准词表顺序（混淆矩阵的行列都用它）
VERDICT_ORDER: Tuple[str, ...] = ("bound", "ambiguous", "rejected")

#: 默认门槛（spec.md §「验收锚点」：precision 0.90 / recall 0.85 / 拒判率 ≥ 0.10）
DEFAULT_PRECISION = 0.90
DEFAULT_RECALL = 0.85
DEFAULT_MIN_REJECTION_RATE = 0.10

#: 混淆矩阵的五个桶（每个 case 落且只落一个）
BUCKET_TP = "TP"
BUCKET_FP_EVIDENCE = "FP_带错出处"
BUCKET_FP_VERDICT = "FP_凭空出处"
BUCKET_FN = "FN"
BUCKET_TN = "TN"

BUCKET_LABEL = OrderedDict(
    [
        (BUCKET_TP, "判对且依据对"),
        (BUCKET_FP_EVIDENCE, "判成有依据但依据错了"),
        (BUCKET_FP_VERDICT, "本不该判有依据却判了"),
        (BUCKET_FN, "本该判有依据却没判出来"),
        (BUCKET_TN, "本该拒判也拒了"),
    ]
)


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    """一条金标准 case 的评测结果（产品侧或基线侧各一份）。"""

    case_id: str
    category: str
    expected: str
    predicted: str
    evidence_ok: bool
    bucket: str
    expected_order_no: str = ""
    predicted_order_no: str = ""
    expected_candidates: Tuple[str, ...] = ()
    predicted_candidates: Tuple[str, ...] = ()
    cross_day_expected: bool = False
    cross_day_predicted: Optional[bool] = None
    layers_expected: Tuple[str, ...] = ()
    layers_predicted: Tuple[str, ...] = ()
    fee_ref: str = ""
    order_ref: str = ""
    execution_ref: str = ""
    basis: str = ""

    @property
    def verdict_match(self) -> bool:
        return self.expected == self.predicted

    def as_dict(self) -> Dict[str, Any]:
        return {
            "case_id": self.case_id,
            "category": self.category,
            "expected_verdict": self.expected,
            "predicted_verdict": self.predicted,
            "verdict_match": self.verdict_match,
            "evidence_ok": self.evidence_ok,
            "bucket": self.bucket,
            "expected_order_no": self.expected_order_no,
            "predicted_order_no": self.predicted_order_no,
            "expected_candidates": list(self.expected_candidates),
            "predicted_candidates": list(self.predicted_candidates),
            "cross_day_expected": self.cross_day_expected,
            "cross_day_predicted": self.cross_day_predicted,
            "layers_expected": list(self.layers_expected),
            "layers_predicted": list(self.layers_predicted),
            "source_row_refs": {
                "fee": self.fee_ref,
                "order": self.order_ref,
                "execution": self.execution_ref,
            },
            "basis": self.basis,
        }


@dataclass
class Metrics:
    """一批评测结果的指标。"""

    label: str
    total: int
    buckets: "OrderedDict[str, int]"
    confusion: "OrderedDict[str, OrderedDict[str, int]]"
    precision: float
    recall: float
    rejection_rate: float
    ambiguous_rate: float
    rejected_rate: float
    verdict_accuracy: float
    fully_correct_rate: float
    class_recall: "OrderedDict[str, float]"
    per_category: "OrderedDict[str, Dict[str, Any]]"
    misjudged: List[Outcome] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "label": self.label,
            "total": self.total,
            "buckets": dict(self.buckets),
            "confusion": {row: dict(cols) for row, cols in self.confusion.items()},
            "precision": round(self.precision, 4),
            "recall": round(self.recall, 4),
            "rejection_rate": round(self.rejection_rate, 4),
            "ambiguous_rate": round(self.ambiguous_rate, 4),
            "rejected_rate": round(self.rejected_rate, 4),
            "verdict_accuracy": round(self.verdict_accuracy, 4),
            "fully_correct_rate": round(self.fully_correct_rate, 4),
            "class_recall": {key: round(value, 4) for key, value in self.class_recall.items()},
            "per_category": self.per_category,
            "misjudged": [item.as_dict() for item in self.misjudged],
        }


# ---------------------------------------------------------------------------
# 取数：把一条金标准 case 变成产品侧实体
# ---------------------------------------------------------------------------


def _pick(model: Any, values: Dict[str, Any]) -> Dict[str, Any]:
    """只取模型认识的字段 —— 视图多一列不该判脏。"""
    return {key: value for key, value in values.items() if key in model.model_fields}


def build_entities(case: Dict[str, Any]) -> Tuple[FeeLine, List[OrderRef], List[ExecutionRef], Optional[AdmissionRef]]:
    """把一条金标准 case 的 ``input`` 变成产品侧实体。"""
    payload = case.get("input") or {}
    fee = FeeLine(**_pick(FeeLine, payload.get("fee_line") or {}))
    orders = [OrderRef(**_pick(OrderRef, item)) for item in payload.get("orders") or []]
    executions = [
        ExecutionRef(**_pick(ExecutionRef, item)) for item in payload.get("executions") or []
    ]
    raw_admission = payload.get("admission") or {}
    admission = (
        AdmissionRef(**_pick(AdmissionRef, raw_admission)) if raw_admission else None
    )
    return fee, orders, executions, admission


# ---------------------------------------------------------------------------
# 判定：产品侧与基线侧
# ---------------------------------------------------------------------------


def predict_product(case: Dict[str, Any]) -> Outcome:
    """跑产品侧归因（绑定器 + 决策层），出一条评测结果。"""
    fee, orders, executions, admission = build_entities(case)
    decision = decide(bind_fee_line(fee, orders, executions, admission=admission))

    expected_binding = case.get("expected_binding") or {}
    expected = gold_loader.normalize_verdict(case.get("expected_verdict", ""))
    expected_order = str(expected_binding.get("order_no") or "")
    expected_candidates = tuple(str(item) for item in (expected_binding.get("candidates") or []))

    predicted_order = decision.selected_order_no or ""
    predicted_candidates = tuple(decision.candidate_order_nos)
    selected = decision.selected

    if expected == POSITIVE:
        evidence_ok = bool(predicted_order) and predicted_order == expected_order
    elif expected == "ambiguous":
        evidence_ok = set(expected_candidates) <= set(predicted_candidates)
    else:
        # 期望拒判的，就**不该给出处** —— 硬凑一条医嘱也算依据站不住
        evidence_ok = decision.verdict != POSITIVE

    outcome = Outcome(
        case_id=str(case.get("case_id", "")),
        category=str(case.get("category", "")),
        expected=expected,
        predicted=decision.verdict,
        evidence_ok=evidence_ok,
        bucket="",
        expected_order_no=expected_order,
        predicted_order_no=predicted_order,
        expected_candidates=expected_candidates,
        predicted_candidates=predicted_candidates,
        cross_day_expected=bool(expected_binding.get("cross_day")),
        cross_day_predicted=(selected.cross_day if selected is not None else None),
        layers_expected=tuple(str(item) for item in (expected_binding.get("layers") or [])),
        layers_predicted=tuple(selected.matched_layers) if selected is not None else (),
        fee_ref=decision.fee_source_row_ref,
        order_ref=(selected.order_ref if selected is not None else ""),
        execution_ref=(selected.execution_ref if selected is not None else ""),
        basis=decision.basis,
    )
    return _with_bucket(outcome)


def naive_match(fee: FeeLine, orders: Sequence[OrderRef]) -> Optional[OrderRef]:
    """朴素匹配基线：按项目码取首条，取不到再按项目名在医嘱内容里找首条。

    **不**做消歧、不核时间窗、不核计费方式、不核执行人、不看医嘱是否作废、
    不看住院归属 —— 这正是「不做这一步会怎样」的对照实现。
    """
    for order in orders:
        if order.item_code and order.item_code == fee.item_code:
            return order
    for order in orders:
        if fee.item_name and fee.item_name in order.order_content:
            return order
    return None


def predict_baseline(case: Dict[str, Any]) -> Outcome:
    """跑朴素匹配基线，出一条同口径的评测结果。"""
    fee, orders, executions, admission = build_entities(case)
    picked = naive_match(fee, orders)

    expected_binding = case.get("expected_binding") or {}
    expected = gold_loader.normalize_verdict(case.get("expected_verdict", ""))
    expected_order = str(expected_binding.get("order_no") or "")
    expected_candidates = tuple(str(item) for item in (expected_binding.get("candidates") or []))

    predicted = POSITIVE if picked is not None else "rejected"
    predicted_order = picked.order_no if picked is not None else ""

    if expected == POSITIVE:
        evidence_ok = bool(predicted_order) and predicted_order == expected_order
    elif expected == "ambiguous":
        # 朴素匹配**只会**给一条，并不会列候选：永远覆盖不了「并列候选」这件事
        evidence_ok = False
    else:
        # 期望拒判的，就**不该给出处** —— 硬凑一条医嘱也算依据站不住
        evidence_ok = predicted != POSITIVE

    outcome = Outcome(
        case_id=str(case.get("case_id", "")),
        category=str(case.get("category", "")),
        expected=expected,
        predicted=predicted,
        evidence_ok=evidence_ok,
        bucket="",
        expected_order_no=expected_order,
        predicted_order_no=predicted_order,
        expected_candidates=expected_candidates,
        predicted_candidates=(predicted_order,) if picked is not None else (),
        fee_ref=str((case.get("input") or {}).get("fee_line", {}).get("source_row_ref", "")),
        order_ref=(picked.source_row_ref if picked is not None else ""),
        basis=(
            f"按项目码/项目名取首条医嘱：{predicted_order}"
            if picked is not None
            else "同住院内没有同项目医嘱"
        ),
    )
    return _with_bucket(outcome)


def _with_bucket(outcome: Outcome) -> Outcome:
    """给一条结果落桶（每个 case 落且只落一个桶）。"""
    if outcome.expected == POSITIVE and outcome.predicted == POSITIVE:
        bucket = BUCKET_TP if outcome.evidence_ok else BUCKET_FP_EVIDENCE
    elif outcome.expected == POSITIVE:
        bucket = BUCKET_FN
    elif outcome.predicted == POSITIVE:
        bucket = BUCKET_FP_VERDICT
    else:
        bucket = BUCKET_TN
    return Outcome(**{**outcome.__dict__, "bucket": bucket})


# ---------------------------------------------------------------------------
# 指标
# ---------------------------------------------------------------------------


def compute_metrics(label: str, outcomes: Sequence[Outcome]) -> Metrics:
    """把一批结果算成指标（口径见本文件顶部注释）。"""
    total = len(outcomes)
    buckets: "OrderedDict[str, int]" = OrderedDict(
        (key, 0) for key in BUCKET_LABEL
    )
    for item in outcomes:
        buckets[item.bucket] = buckets.get(item.bucket, 0) + 1

    tp = buckets[BUCKET_TP]
    fp = buckets[BUCKET_FP_EVIDENCE] + buckets[BUCKET_FP_VERDICT]
    fn = buckets[BUCKET_FN]
    predicted_positive = tp + fp
    expected_positive = tp + fn
    precision = tp / predicted_positive if predicted_positive else 0.0
    recall = tp / expected_positive if expected_positive else 0.0

    confusion: "OrderedDict[str, OrderedDict[str, int]]" = OrderedDict()
    for row in VERDICT_ORDER:
        columns: "OrderedDict[str, int]" = OrderedDict()
        for column in VERDICT_ORDER:
            columns[column] = 0
        confusion[row] = columns
    for item in outcomes:
        row = item.expected if item.expected in confusion else VERDICT_ORDER[-1]
        column = item.predicted if item.predicted in confusion else VERDICT_ORDER[-1]
        confusion[row][column] += 1

    ambiguous = sum(1 for item in outcomes if item.predicted == "ambiguous")
    rejected = sum(1 for item in outcomes if item.predicted == "rejected")
    verdict_match = sum(1 for item in outcomes if item.verdict_match)
    fully_correct = sum(
        1 for item in outcomes if item.verdict_match and item.evidence_ok
    )

    class_recall: "OrderedDict[str, float]" = OrderedDict()
    for verdict in VERDICT_ORDER:
        expected_count = sum(1 for item in outcomes if item.expected == verdict)
        hit = sum(
            1
            for item in outcomes
            if item.expected == verdict and item.predicted == verdict
        )
        class_recall[verdict] = (hit / expected_count) if expected_count else 0.0

    per_category: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
    for item in outcomes:
        bucket = per_category.setdefault(
            item.category,
            {
                "count": 0,
                "verdict_match": 0,
                "evidence_ok": 0,
                "expected": Counter(),
                "predicted": Counter(),
                "cases": [],
            },
        )
        bucket["count"] += 1
        bucket["verdict_match"] += 1 if item.verdict_match else 0
        bucket["evidence_ok"] += 1 if item.evidence_ok else 0
        bucket["expected"][item.expected] += 1
        bucket["predicted"][item.predicted] += 1
        bucket["cases"].append(item.case_id)
    for bucket in per_category.values():
        bucket["expected"] = dict(bucket["expected"])
        bucket["predicted"] = dict(bucket["predicted"])

    misjudged = [
        item
        for item in outcomes
        if item.bucket in (BUCKET_FP_EVIDENCE, BUCKET_FP_VERDICT, BUCKET_FN)
    ]

    return Metrics(
        label=label,
        total=total,
        buckets=buckets,
        confusion=confusion,
        precision=precision,
        recall=recall,
        rejection_rate=((ambiguous + rejected) / total) if total else 0.0,
        ambiguous_rate=(ambiguous / total) if total else 0.0,
        rejected_rate=(rejected / total) if total else 0.0,
        verdict_accuracy=(verdict_match / total) if total else 0.0,
        fully_correct_rate=(fully_correct / total) if total else 0.0,
        class_recall=class_recall,
        per_category=per_category,
        misjudged=misjudged,
    )


# ---------------------------------------------------------------------------
# 标注口径分歧（不进门檻，但必须写进报告）
# ---------------------------------------------------------------------------


def collect_divergences(outcomes: Sequence[Outcome]) -> Dict[str, Any]:
    """找出「标注本身自相矛盾 / 标注与实现口径不同」的条目。

    这些**不**进三个门槛数（门槛只管结论与依据对不对），但必须显式写出来：
    藏起来等于把标注噪声算成产品误差。
    """
    cross_day_rows: List[Dict[str, Any]] = []
    layer_rows: List[Dict[str, Any]] = []
    for item in outcomes:
        if item.expected != POSITIVE or item.predicted != POSITIVE:
            continue
        if item.cross_day_expected != bool(item.cross_day_predicted):
            cross_day_rows.append(
                {
                    "case_id": item.case_id,
                    "category": item.category,
                    "expected_cross_day": item.cross_day_expected,
                    "predicted_cross_day": bool(item.cross_day_predicted),
                    "order_ref": item.order_ref,
                }
            )
        if item.layers_expected and item.layers_expected != item.layers_predicted:
            layer_rows.append(
                {
                    "case_id": item.case_id,
                    "category": item.category,
                    "expected_layers": list(item.layers_expected),
                    "predicted_layers": list(item.layers_predicted),
                    "order_ref": item.order_ref,
                }
            )
    return {
        "cross_day": cross_day_rows,
        "layers": layer_rows,
        "note": (
            "cross_day 的标注在 G1 内部自相矛盾：G1-P-003（执行与开立跨自然日）期望 True，"
            "而结构同构的 G1-P-027（执行与开立同样跨自然日）期望 False —— 两条只有期望不同。"
            "产品侧按任务书口径取「执行时间晚于开立时间跨自然日」，故与其中 8 条标注不一致。"
            "该属性须由收费组长在下一轮标注仲裁中统一口径后才能进指标；"
            "它不影响结论（bound）与依据（医嘱号），因此不进本报告的三个门槛数。"
        ),
    }


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------


def _scrub(text: str, admissions: Sequence[str]) -> str:
    """报告里不落明文住院号（与产品红线一致：明文只活在单次请求内存里）。"""
    result = text
    for number in admissions:
        if number:
            result = result.replace(number, mask_admission(number))
    return result


def _fmt_pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def render_markdown(
    *,
    gold_stats: Dict[str, Any],
    product: Metrics,
    baseline: Metrics,
    divergences: Dict[str, Any],
    thresholds: Dict[str, float],
    gate_failures: List[str],
    admissions: Sequence[str],
) -> str:
    """把指标渲染成人能读懂的报告。"""
    lines: List[str] = []
    add = lines.append

    add("# G1 绑定金标准 · 混淆矩阵与基线对比")
    add("")
    add(
        f"> 本产品 precision **{product.precision:.3f}** / recall **{product.recall:.3f}** / "
        f"拒判率 **{product.rejection_rate:.3f}**；朴素匹配基线 precision "
        f"**{baseline.precision:.3f}** / recall **{baseline.recall:.3f}** / 拒判率 "
        f"**{baseline.rejection_rate:.3f}**。三个门槛"
        f"（precision ≥ {thresholds['precision']:.2f}、recall ≥ {thresholds['recall']:.2f}、"
        f"拒判率 ≥ {thresholds['min_rejection_rate']:.2f}）"
        + ("**全部达标**。" if not gate_failures else "**未全部达标**，见第 7 节。")
    )
    add("")
    add(
        "本报告回答「凭什么说它判得对」：判定 truth 是 **人工标注的金标准**"
        "（`tests/gold/binding/`），不是绑定器自己造的样本，也不是合成语料。"
    )
    add("")

    add("## 1. 金标准规模与来源")
    add("")
    add("| 项 | 值 |")
    add("|----|----|")
    add(f"| 数据集 | G1-binding（`tests/gold/binding/`） |")
    add(f"| 条数 | {gold_stats['total']} |")
    add(
        f"| 正样本（期望 bound） | {gold_stats['positive']} |"
    )
    add(
        f"| 负样本（期望 ambiguous / rejected） | {gold_stats['negative']} "
        f"（占 {_fmt_pct(gold_stats['negative_ratio'])}，门槛 ≥ 50%） |"
    )
    add(
        "| 标注方式 | 住院收费处收费员初标 + 收费组长复核，分歧由组长仲裁 |"
    )
    add(
        "| 防泄漏 | 金标准不由绑定器或规则生成器产出；"
        "`tests/gold/authoring/` 与 `tests/gold/loader.py` 不 import 任何产品模块（AST 扫描强制） |"
    )
    add(
        "| 期望分布 | "
        + "、".join(f"{key} {value}" for key, value in gold_stats["by_verdict"].items())
        + " |"
    )
    add("")

    add("## 2. 指标口径")
    add("")
    add("| 指标 | 定义 |")
    add("|------|------|")
    add("| 正类 | `bound`（产品给出「有依据可解释」） |")
    add("| TP | 期望 bound、实际 bound，且选中的医嘱号与期望一致 |")
    add("| FP | 实际 bound 但站不住：期望本非 bound（凭空出处），或期望是 bound 却选错医嘱（带错出处） |")
    add("| FN | 期望 bound 却没进 TP（实际是歧义/拒判，或依据选错） |")
    add("| precision | TP /（TP + FP）——门槛 0.90 |")
    add("| recall | TP /（TP + FN）——门槛 0.85 |")
    add("| 拒判率 | （ambiguous + rejected）/ 总条数——门槛 ≥ 0.10 |")
    add("")
    add(
        "precision 门槛高于 recall：**依据卡带错出处比没有出处更糟**。"
        "错出处会让收费员拿着一条错的医嘱去跟家属解释，事后没人说得清错在哪；"
        "没有出处只是「查不到」，还能继续查。"
    )
    add("")

    add("## 3. 混淆矩阵（期望 × 实际）")
    add("")
    add("### 3.1 本产品")
    add("")
    add("| 期望 ＼ 实际 | bound | ambiguous | rejected | 合计 |")
    add("|----------------|-------|-----------|----------|------|")
    for row in VERDICT_ORDER:
        cells = product.confusion[row]
        total_row = sum(cells.values())
        add(
            f"| **{row}** | {cells['bound']} | {cells['ambiguous']} | "
            f"{cells['rejected']} | {total_row} |"
        )
    add("")

    add("### 3.2 朴素匹配基线（按项目码取首条，不消歧 / 不核时间窗 / 不核执行人）")
    add("")
    add("| 期望 ＼ 实际 | bound | ambiguous | rejected | 合计 |")
    add("|----------------|-------|-----------|----------|------|")
    for row in VERDICT_ORDER:
        cells = baseline.confusion[row]
        total_row = sum(cells.values())
        add(
            f"| **{row}** | {cells['bound']} | {cells['ambiguous']} | "
            f"{cells['rejected']} | {total_row} |"
        )
    add("")

    add("## 4. 门槛")
    add("")
    add("| 指标 | 本产品 | 门槛 | 是否达标 | 朴素基线 |")
    add("|------|--------|------|----------|----------|")
    add(
        f"| precision | {product.precision:.3f} | ≥ {thresholds['precision']:.2f} | "
        f"{'达标' if product.precision >= thresholds['precision'] else '未达标'} | "
        f"{baseline.precision:.3f} |"
    )
    add(
        f"| recall | {product.recall:.3f} | ≥ {thresholds['recall']:.2f} | "
        f"{'达标' if product.recall >= thresholds['recall'] else '未达标'} | "
        f"{baseline.recall:.3f} |"
    )
    add(
        f"| 拒判率 | {product.rejection_rate:.3f} | ≥ {thresholds['min_rejection_rate']:.2f} | "
        f"{'达标' if product.rejection_rate >= thresholds['min_rejection_rate'] else '未达标'} | "
        f"{baseline.rejection_rate:.3f} |"
    )
    add("")
    add("补充指标（不设门槛，用于看清差距在哪）：")
    add("")
    add("| 指标 | 本产品 | 朴素基线 |")
    add("|------|--------|----------|")
    add(f"| 结论一致率 | {product.verdict_accuracy:.3f} | {baseline.verdict_accuracy:.3f} |")
    add(
        f"| 完全正确率（结论一致且依据站得住） | {product.fully_correct_rate:.3f} | "
        f"{baseline.fully_correct_rate:.3f} |"
    )
    add(
        f"| 歧义率 | {product.ambiguous_rate:.3f} | {baseline.ambiguous_rate:.3f} |"
    )
    add(
        f"| 无依据率 | {product.rejected_rate:.3f} | {baseline.rejected_rate:.3f} |"
    )
    for verdict in VERDICT_ORDER:
        add(
            f"| 逐类 recall（{verdict}） | {product.class_recall[verdict]:.3f} | "
            f"{baseline.class_recall[verdict]:.3f} |"
        )
    add("")

    add("## 5. 与朴素匹配基线对比")
    add("")
    product_errors = sum(
        product.buckets[key] for key in (BUCKET_FP_EVIDENCE, BUCKET_FP_VERDICT, BUCKET_FN)
    )
    baseline_errors = sum(
        baseline.buckets[key] for key in (BUCKET_FP_EVIDENCE, BUCKET_FP_VERDICT, BUCKET_FN)
    )
    product_no_conclusion = round(product.rejection_rate * product.total)
    baseline_no_conclusion = round(baseline.rejection_rate * baseline.total)
    add("| 对比项 | 本产品 | 朴素基线 | 差值 |")
    add("|--------|--------|----------|------|")
    add(
        f"| 误判条数（FP + FN） | {product_errors} | {baseline_errors} | "
        f"**减少 {baseline_errors - product_errors} 条** |"
    )
    add(
        f"| 不出结论条数（歧义 + 无依据） | {product_no_conclusion} | "
        f"{baseline_no_conclusion} | 新增 {product_no_conclusion - baseline_no_conclusion} 条 |"
    )
    add(f"| precision | {product.precision:.3f} | {baseline.precision:.3f} | +{product.precision - baseline.precision:.3f} |")
    add(f"| recall | {product.recall:.3f} | {baseline.recall:.3f} | {product.recall - baseline.recall:+.3f} |")
    add("")
    add(
        f"**怎么读这张表**：朴素基线对 {baseline.total} 条费用里的 "
        f"{baseline.total - baseline_no_conclusion} 条都硬凑了一条出处"
        f"（其中 {baseline_errors} 条本不该有出处），误判 {baseline_errors} 条；"
        f"本产品宁可拒判（{product_no_conclusion} 条不出结论，比基线多 "
        f"{product_no_conclusion - baseline_no_conclusion} 条），把误判压到 "
        f"{product_errors} 条。**这正是产品设计要的取舍** —— "
        f"依据卡带错出处比没有出处更糟。"
    )
    add("")

    add("## 5.1 逐场景表现（本产品）")
    add("")
    add("| 场景 | 条数 | 结论一致 | 依据站得住 | 期望结论 | 实际结论 |")
    add("|------|------|----------|------------|----------|----------|")
    for category, bucket in product.per_category.items():
        expected_mix = "、".join(
            f"{key} {value}" for key, value in sorted(bucket["expected"].items())
        )
        predicted_mix = "、".join(
            f"{key} {value}" for key, value in sorted(bucket["predicted"].items())
        )
        add(
            f"| {category} | {bucket['count']} | {bucket['verdict_match']} | "
            f"{bucket['evidence_ok']} | {expected_mix} | {predicted_mix} |"
        )
    add("")

    add("## 6. 误判明细")
    add("")
    if not product.misjudged:
        add("本产品在 G1 全量上无误判。")
    else:
        add("| case_id | 场景 | 期望 | 实际 | 落桶 | HIS 行号 | 说明 |")
        add("|---------|------|------|------|------|----------|------|")
        for item in product.misjudged:
            refs = " / ".join(
                part
                for part in (item.fee_ref, item.order_ref, item.execution_ref)
                if part
            )
            note = _divergence_note(item)
            add(
                f"| {item.case_id} | {item.category} | {item.expected} | "
                f"{item.predicted} | {item.bucket} | {refs or '—'} | {note} |"
            )
        add("")
        add(
            "**逐条归因**：上表每条都给出 case_id，可回到 `tests/gold/binding/` "
            "按场景文件定位原始标注。"
        )
    add("")

    add("## 7. 标注口径分歧（已知噪声，不进上面的三个数）")
    add("")
    add(divergences["note"])
    add("")
    if divergences["cross_day"]:
        add(
            f"`cross_day` 标记与标注不一致 **{len(divergences['cross_day'])} 条**"
            "（结论与依据均正确，仅标记口径不同）："
        )
        add("")
        add("| case_id | 场景 | 标注期望 | 产品标记 | HIS 行号 |")
        add("|---------|------|----------|----------|----------|")
        for row in divergences["cross_day"]:
            add(
                f"| {row['case_id']} | {row['category']} | {row['expected_cross_day']} | "
                f"{row['predicted_cross_day']} | {row['order_ref'] or '—'} |"
            )
        add("")
    if divergences["layers"]:
        add(f"命中层标注不一致 **{len(divergences['layers'])} 条**：")
        add("")
        add("| case_id | 场景 | 标注期望层 | 实际命中层 | HIS 行号 |")
        add("|---------|------|------------|------------|----------|")
        for row in divergences["layers"]:
            add(
                f"| {row['case_id']} | {row['category']} | "
                f"{'+'.join(row['expected_layers'])} | {'+'.join(row['predicted_layers'])} | "
                f"{row['order_ref'] or '—'} |"
            )
        add("")
    add(
        "**处置**：这两类不进门槛数，也不改金标准 —— 按 `tests/gold/README.md` 的仲裁规则，"
        "标注结论不得事后改写；须由住院收费处收费组长在下一轮标注仲裁中统一口径后再生效。"
        "产品侧行为保持任务书原文口径（「执行时间晚于开立时间跨自然日」）。"
    )
    add("")

    add("## 8. 怎么复核")
    add("")
    add("```bash")
    add("# 重跑本报告（写 reports/gold-matrix.json 与 reports/gold-matrix.md）")
    add("python scripts/eval_binding.py")
    add("")
    add("# 只判门槛、不落盘")
    add("python scripts/eval_binding.py --dry-run")
    add("")
    add("# 本脚本的回归测试")
    add("python3 -m pytest tests/test_eval_binding.py -q")
    add("```")
    add("")
    add(
        f"金标准本身有独立校验（结构、负样本占比、防泄漏 AST 扫描）："
        f"`python3 -m pytest tests/gold/ -q`。"
    )
    add("")

    text = "\n".join(lines) + "\n"
    return _scrub(text, admissions)


def _divergence_note(item: Outcome) -> str:
    """给一条误判配一句人话归因。"""
    if item.bucket == BUCKET_FP_VERDICT:
        if item.category == "reject_per_day_over_stay":
            return (
                "该期望由判定算子 R2（按日计费天数 > 实际住院天数）承担，属任务 26 的口径；"
                "绑定层只判「依据能否回溯」，跨行聚合判断不在本层"
            )
        return "本该讲不清却给出了出处"
    if item.bucket == BUCKET_FP_EVIDENCE:
        return f"给了出处但选错了医嘱（期望 {item.expected_order_no}，实际 {item.predicted_order_no}）"
    if item.bucket == BUCKET_FN:
        return f"本该绑上却判成了 {item.predicted}"
    return ""


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def load_cases(gold_dir: Path) -> List[Dict[str, Any]]:
    """读入 G1 金标准（只读）。"""
    if gold_dir.resolve() == Path(gold_loader.G1_DIR).resolve():
        return gold_loader.load_g1()
    cases: List[Dict[str, Any]] = []
    for path in sorted(gold_dir.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        cases.extend(payload.get("cases", []))
    return cases


def collect_admissions(cases: Sequence[Dict[str, Any]]) -> List[str]:
    """收集金标准里出现过的明文住院号（报告落盘前一律掩码）。"""
    found: List[str] = []
    for case in cases:
        payload = case.get("input") or {}
        raw_admission = payload.get("admission") or {}
        for number in (raw_admission.get("admission_no"), (payload.get("fee_line") or {}).get("admission_no")):
            if number and number not in found:
                found.append(str(number))
        for order in payload.get("orders") or []:
            number = order.get("admission_no")
            if number and str(number) not in found:
                found.append(str(number))
    return found


def build_report(cases: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """跑一遍评测，产出报告数据。"""
    product_outcomes = [predict_product(case) for case in cases]
    baseline_outcomes = [predict_baseline(case) for case in cases]
    stats = gold_loader.gold_stats(cases)
    product = compute_metrics("本产品（四要素绑定 + 歧义拒绝）", product_outcomes)
    baseline = compute_metrics("朴素匹配基线（按项目码取首条）", baseline_outcomes)
    divergences = collect_divergences(product_outcomes)
    error_buckets = (BUCKET_FP_EVIDENCE, BUCKET_FP_VERDICT, BUCKET_FN)
    comparison = {
        "misjudged_product": sum(product.buckets[key] for key in error_buckets),
        "misjudged_baseline": sum(baseline.buckets[key] for key in error_buckets),
        "no_conclusion_product": round(product.rejection_rate * product.total),
        "no_conclusion_baseline": round(baseline.rejection_rate * baseline.total),
        "precision_delta": round(product.precision - baseline.precision, 4),
        "recall_delta": round(product.recall - baseline.recall, 4),
    }
    return {
        "gold_stats": stats,
        "product": product,
        "baseline": baseline,
        "divergences": divergences,
        "comparison": comparison,
        "product_outcomes": product_outcomes,
        "baseline_outcomes": baseline_outcomes,
    }


def gate_failures(product: Metrics, thresholds: Dict[str, float]) -> List[str]:
    """三个门槛逐条判，返回未达标的说明。"""
    failures: List[str] = []
    if product.precision < thresholds["precision"]:
        failures.append(
            f"precision {product.precision:.3f} < {thresholds['precision']:.2f}"
        )
    if product.recall < thresholds["recall"]:
        failures.append(f"recall {product.recall:.3f} < {thresholds['recall']:.2f}")
    if product.rejection_rate < thresholds["min_rejection_rate"]:
        failures.append(
            f"拒判率 {product.rejection_rate:.3f} < {thresholds['min_rejection_rate']:.2f}"
        )
    return failures


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="G1 绑定金标准评估")
    parser.add_argument(
        "--gold-dir",
        default=str(ROOT / "tests" / "gold" / "binding"),
        help="金标准目录（默认 tests/gold/binding/）",
    )
    parser.add_argument(
        "--out-dir",
        default=str(ROOT / "reports"),
        help="报告输出目录（默认 reports/）",
    )
    parser.add_argument("--precision", type=float, default=DEFAULT_PRECISION, help="precision 门槛")
    parser.add_argument("--recall", type=float, default=DEFAULT_RECALL, help="recall 门槛")
    parser.add_argument(
        "--min-rejection-rate",
        type=float,
        default=DEFAULT_MIN_REJECTION_RATE,
        help="拒判率下限门槛",
    )
    parser.add_argument("--dry-run", action="store_true", help="只判门槛，不落盘")
    args = parser.parse_args(argv)

    cases = load_cases(Path(args.gold_dir))
    if not cases:
        print(f"[FAIL] 金标准目录里没有 case：{args.gold_dir}", file=sys.stderr)
        return 2

    problems: List[str] = []
    for case in cases:
        problems.extend(gold_loader.validate_g1_case(case))
    if problems:
        print(f"[FAIL] 金标准结构校验未通过（{len(problems)} 项）：", file=sys.stderr)
        for item in problems[:10]:
            print(f"  - {item}", file=sys.stderr)
        return 2

    report = build_report(cases)
    product: Metrics = report["product"]
    baseline: Metrics = report["baseline"]
    thresholds = {
        "precision": args.precision,
        "recall": args.recall,
        "min_rejection_rate": args.min_rejection_rate,
    }
    failures = gate_failures(product, thresholds)
    admissions = collect_admissions(cases)

    gold_path = Path(args.gold_dir).resolve()
    try:
        gold_dir_label = str(gold_path.relative_to(ROOT))
    except ValueError:
        gold_dir_label = str(gold_path)

    payload = {
        "generated_by": "scripts/eval_binding.py",
        "gold": {
            "dataset": "G1-binding",
            "dir": gold_dir_label,
            **report["gold_stats"],
        },
        "thresholds": thresholds,
        "gate": {"passed": not failures, "failures": failures},
        "product": product.as_dict(),
        "baseline": baseline.as_dict(),
        "comparison": report["comparison"],
        "annotation_divergences": report["divergences"],
        "cases": [
            {
                "case_id": item.case_id,
                "category": item.category,
                "product": item.as_dict(),
                "baseline": baseline_item.as_dict(),
            }
            for item, baseline_item in zip(
                report["product_outcomes"], report["baseline_outcomes"]
            )
        ],
    }

    markdown = render_markdown(
        gold_stats=report["gold_stats"],
        product=product,
        baseline=baseline,
        divergences=report["divergences"],
        thresholds=thresholds,
        gate_failures=failures,
        admissions=admissions,
    )

    if not args.dry_run:
        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "gold-matrix.json").write_text(
            _scrub(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", admissions),
            encoding="utf-8",
        )
        (out_dir / "gold-matrix.md").write_text(markdown, encoding="utf-8")
        print(f"[OK] 报告已写入 {out_dir / 'gold-matrix.json'} 与 {out_dir / 'gold-matrix.md'}")

    print(
        f"[指标] 本产品 precision={product.precision:.3f} recall={product.recall:.3f} "
        f"拒判率={product.rejection_rate:.3f} | "
        f"朴素基线 precision={baseline.precision:.3f} recall={baseline.recall:.3f} "
        f"拒判率={baseline.rejection_rate:.3f}"
    )
    if failures:
        print("[FAIL] 未达门槛：" + "；".join(failures), file=sys.stderr)
        return 1
    print(
        f"[OK] 三个门槛均达标（precision ≥ {thresholds['precision']:.2f}、"
        f"recall ≥ {thresholds['recall']:.2f}、拒判率 ≥ {thresholds['min_rejection_rate']:.2f}）"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
