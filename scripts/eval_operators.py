#!/usr/bin/env python3
"""G2 算子金标准评估：逐算子 precision / recall / 触发条数 + 误判明细 + 依据核对。

回答的问题和 G1 绑定评估（``scripts/eval_binding.py``）一样，但对象不同：
**凭什么说这些算子判得对？**

评估对象
--------
两套人工标注的算子金标准（**只读，不改**）：

* **G2 冻结集** —— ``tests/gold/operators/``（复用官方案例 18 条 + 手工补足 15 条）；
* **G2 补充样例** —— ``tests/gold/operators_supplement/``（任务 29 补足：每条算子
  缺失的边界与降级路径，17 条，期望逐条手写）。

补充样例**不由算子或规则生成器产出**（同 ``tests/gold/README.md`` 第 7 节的
防泄漏纪律）；它们与冻结集分目录存放，冻结集一个字都没动。

指标口径（定义在这里，别处只引用不重定义）
----------------------------------------
* **正类 = ``flag``**（算子应产出疑点）。
* **TP**：期望 flag、实际 flag，且**疑点性质一致**（``violation`` / ``evidence_missing``）。
* **FP_疑点性质错**：期望 flag、实际 flag，但性质对不上 —— 结论对、严重程度错，
  收费员会按错的性质升级（把「依据不足」当成「明确违规」报上去）。
* **FP_误报**：期望不是 flag，实际 flag —— 本不该出疑点却出了。
* **FN_漏报**：期望 flag，实际不是 flag —— 该报的疑点没报出来。
* ``precision = TP / (TP + FP_疑点性质错 + FP_误报)``，``recall = TP / (TP + FN_漏报)``。
* **口径错配**：期望 pass 实际 undecidable（或反之）—— 都没出疑点，不进上面两个
  比率，但单列一节（过度保守 / 过度激进都要看得见）。

**范围外误报陷阱**：官方案例集里「分解住院、挂床住院、串换项目、结算清单结构类
校验」等**不在本产品算子覆盖范围**的违规类型，在金标准里显式标 ``rule_id=""``、
期望 ``pass``。它们不参与 precision / recall（没有算子可评），单列一节核对
「没有任何算子认领这类场景」——这正是「不得误报」的落点。

跑法::

    python scripts/eval_operators.py              # 写 reports/rules-matrix.{json,md}
    python scripts/eval_operators.py --dry-run    # 只判门槛，不落盘

退出码：0 = 两个门槛都达；非 0 = 未达门槛（明细照样落盘，便于逐条定位）。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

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
from inpatient_fee_explain.binding.matrix import (  # noqa: E402
    ConnotationEdge,
    ConnotationMatrix,
)
from inpatient_fee_explain.binding.operators import (  # noqa: E402
    CLAUSE_ANCHORS,
    FLAG_KIND_EVIDENCE_MISSING,
    FLAG_KIND_VIOLATION,
    OP_FLAG,
    OP_PASS,
    OP_UNDECIDABLE,
    RULE_BASIS,
    basis_matches,
    evaluate_r1,
    evaluate_r2,
    evaluate_r3,
    evaluate_r4,
    evaluate_r5,
    main_item_from_mapping,
)
from inpatient_fee_explain.binding.operators_documents import (  # noqa: E402
    ConsentRecord,
    ConsentSource,
    evaluate_r6,
    evaluate_r8,
    evaluate_r9,
    evaluate_r10,
    evaluate_r11,
)
from inpatient_fee_explain.binding.rule_catalog import (  # noqa: E402
    RULE_CATALOG,
    scope_mentions,
)
from inpatient_fee_explain.models import (  # noqa: E402
    AdmissionRef,
    FeeLine,
    build_entity,
)
from inpatient_fee_explain.timezone import SHANGHAI_TZ  # noqa: E402

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 正类：算子应产出疑点
POSITIVE = "flag"
#: 金标准词表顺序（混淆矩阵的行列都用它）
VERDICT_ORDER: Tuple[str, ...] = ("flag", "pass", "undecidable")

#: 默认门槛（spec.md §4：算子 precision ≥ 0.90 / recall ≥ 0.85）
DEFAULT_PRECISION = 0.90
DEFAULT_RECALL = 0.85

#: 混淆矩阵的六个桶（每个 case 落且只落一个）
BUCKET_TP = "TP"
BUCKET_FP_KIND = "FP_疑点性质错"
BUCKET_FP_VERDICT = "FP_误报"
BUCKET_FN = "FN_漏报"
BUCKET_TN = "TN_判对"
BUCKET_MISMATCH = "口径错配"

BUCKET_LABEL = OrderedDict(
    [
        (BUCKET_TP, "判对且疑点性质一致"),
        (BUCKET_FP_KIND, "判出疑点但性质错"),
        (BUCKET_FP_VERDICT, "本不该出疑点却出了"),
        (BUCKET_FN, "该出疑点却没出"),
        (BUCKET_TN, "判对（不该出也没出）"),
        (BUCKET_MISMATCH, "结论类型错配（都没出疑点）"),
    ]
)

#: 全部算子（R1–R11 里 R7 是立法依据，没有算子）
ALL_RULE_IDS: Tuple[str, ...] = (
    "R1",
    "R2",
    "R3",
    "R4",
    "R5",
    "R6",
    "R8",
    "R9",
    "R10",
    "R11",
)

#: 金标准里没有时区的写法（人工标注写法），落到实体前统一补 +08:00
TZ_SUFFIX = "+08:00"

#: 源目录标签
SOURCE_FROZEN = "G2 冻结集"
SOURCE_SUPPLEMENT = "G2 补充样例"


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Outcome:
    """一条金标准 case 的评测结果。"""

    case_id: str
    rule_id: str
    category: str
    source: str
    expected: str
    predicted: str
    expected_kind: str
    predicted_kind: str
    basis_ok: bool
    bucket: str
    reason: str = ""
    product_reason: str = ""
    product_detail: str = ""
    source_row_ref: str = ""
    admission_nos: Tuple[str, ...] = ()

    @property
    def verdict_match(self) -> bool:
        return self.expected == self.predicted

    @property
    def kind_match(self) -> bool:
        return self.expected_kind == self.predicted_kind

    def as_dict(self) -> Dict[str, Any]:
        return {
            "case_id": self.case_id,
            "rule_id": self.rule_id,
            "category": self.category,
            "source": self.source,
            "expected_verdict": self.expected,
            "predicted_verdict": self.predicted,
            "expected_flag_kind": self.expected_kind,
            "predicted_flag_kind": self.predicted_kind,
            "verdict_match": self.verdict_match,
            "kind_match": self.kind_match,
            "basis_ok": self.basis_ok,
            "bucket": self.bucket,
            "expected_reason": self.reason,
            "product_reason": self.product_reason,
            "product_detail": self.product_detail,
            "source_row_ref": self.source_row_ref,
        }


@dataclass
class RuleMetrics:
    """一条算子的指标。"""

    rule_id: str
    total: int = 0
    expected_flags: int = 0
    predicted_flags: int = 0
    tp: int = 0
    fp_kind: int = 0
    fp_verdict: int = 0
    fn: int = 0
    tn: int = 0
    mismatch: int = 0
    basis_ok: int = 0

    @property
    def precision(self) -> Optional[float]:
        denominator = self.tp + self.fp_kind + self.fp_verdict
        return (self.tp / denominator) if denominator else None

    @property
    def recall(self) -> Optional[float]:
        denominator = self.tp + self.fn
        return (self.tp / denominator) if denominator else None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "total": self.total,
            "expected_flags": self.expected_flags,
            "predicted_flags": self.predicted_flags,
            "tp": self.tp,
            "fp_kind": self.fp_kind,
            "fp_verdict": self.fp_verdict,
            "fn": self.fn,
            "tn": self.tn,
            "mismatch": self.mismatch,
            "basis_ok": self.basis_ok,
            "precision": None if self.precision is None else round(self.precision, 4),
            "recall": None if self.recall is None else round(self.recall, 4),
        }


@dataclass
class Metrics:
    """一批评测结果的指标（逐算子 + 汇总）。"""

    label: str
    total: int
    buckets: "OrderedDict[str, int]"
    confusion: "OrderedDict[str, OrderedDict[str, int]]"
    precision: float
    recall: float
    verdict_accuracy: float
    kind_accuracy: float
    basis_rate: float
    per_rule: "OrderedDict[str, RuleMetrics]"
    misjudged: List[Outcome] = field(default_factory=list)
    mismatched: List[Outcome] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "label": self.label,
            "total": self.total,
            "buckets": dict(self.buckets),
            "confusion": {row: dict(cols) for row, cols in self.confusion.items()},
            "precision": round(self.precision, 4),
            "recall": round(self.recall, 4),
            "verdict_accuracy": round(self.verdict_accuracy, 4),
            "kind_accuracy": round(self.kind_accuracy, 4),
            "basis_rate": round(self.basis_rate, 4),
            "per_rule": {key: value.as_dict() for key, value in self.per_rule.items()},
            "misjudged": [item.as_dict() for item in self.misjudged],
            "mismatched": [item.as_dict() for item in self.mismatched],
        }


# ---------------------------------------------------------------------------
# 取数：把一条金标准 case 变成产品侧实体
# ---------------------------------------------------------------------------


def _with_tz(text: str) -> str:
    """给「2026-03-15 00:00」这种不带时区的时间补上 Asia/Shanghai。"""
    if not text:
        return text
    if text.endswith("Z") or "+" in text[10:]:
        return text
    return f"{text}:00{TZ_SUFFIX}" if len(text) == 16 else f"{text}{TZ_SUFFIX}"


def _admission(payload: Optional[Mapping[str, Any]]) -> Optional[AdmissionRef]:
    """住院登记；``None`` 表示本次导出没有住院登记。"""
    if not payload:
        return None
    values = {
        "admission_no": payload.get("admission_no", ""),
        "admit_time": _with_tz(str(payload.get("admit_time", ""))),
        "discharge_time": _with_tz(str(payload.get("discharge_time", ""))),
        "dept": payload.get("dept", "住院收费处"),
        "source_row_ref": payload.get("source_row_ref", "住院登记!2"),
    }
    built, dirty = build_entity(AdmissionRef, values, entity="admission")
    if built is None:
        raise ValueError(f"住院登记构造失败：{dirty}")
    return built


def _fee(
    payload: Mapping[str, Any],
    *,
    admission_no: str,
    ref: str,
    index: int = 1,
) -> FeeLine:
    """一条费用行（来源行号缺失时按样例编号补一个可点回的标记）。"""
    values = {
        "fee_line_id": payload.get("fee_line_id", "F-EVAL-001"),
        "admission_no": admission_no,
        "item_code": payload.get("item_code", "0302005"),
        "item_name": payload.get("item_name", "血常规检查"),
        "amount": payload.get("amount", "25.00"),
        "charge_type": payload.get("charge_type", "按次"),
        "occurred_at": _with_tz(str(payload.get("occurred_at", "2026-03-20 09:00"))),
        "category_14": payload.get("category_14", ""),
        "order_no": payload.get("order_no", ""),
        "source_row_ref": ref,
    }
    built, dirty = build_entity(FeeLine, values, entity="fee")
    if built is None:
        raise ValueError(f"费用行构造失败：{dirty}")
    return built


def _per_day_lines(
    item: Mapping[str, Any],
    *,
    admission_no: str,
    case_id: str,
) -> List[FeeLine]:
    """把金标准里的「按日项目 + 日期清单」落成费用行。"""
    lines: List[FeeLine] = []
    for index, moment in enumerate(item.get("dates", []) or [], start=1):
        lines.append(
            _fee(
                {
                    "fee_line_id": f"F-{case_id}-{index:03d}",
                    "item_code": item.get("item_code", ""),
                    "item_name": item.get("item_name", ""),
                    "amount": item.get("amount", "10.00"),
                    "charge_type": item.get("charge_type", "按日"),
                    "occurred_at": moment,
                    "category_14": item.get("category_14", ""),
                },
                admission_no=admission_no,
                ref=f"费用明细!{index + 1}",
                index=index,
            )
        )
    return lines


def _matrix(payload: Optional[Mapping[str, Any]]) -> ConnotationMatrix:
    """项目内涵矩阵。

    * ``None`` —— 矩阵文件不可读（``available=False``），判不了；
    * ``{}`` —— 矩阵可读但没覆盖任何组合（覆盖得到但没覆盖，理由不同）。

    边一律标 ``confirmed=False``：院内物价科未确认口径，属基线口径，
    结论定性为疑点、退费建议交人工复核（与随包基线矩阵同口径）。
    """
    if payload is None:
        return ConnotationMatrix(
            available=False,
            degraded_reason="矩阵文件读不到（金标准样例：院内矩阵未接入）",
            source="金标准样例",
        )
    edges = [
        ConnotationEdge(
            parent=str(parent),
            child=str(child),
            basis_type="院内项目内涵口径",
            basis="金标准样例给出的院内内涵矩阵关系",
            confirmed=False,
        )
        for parent, children in payload.items()
        for child in (children or [])
    ]
    items = {
        str(parent): "" for parent in payload
    }
    for parent, children in payload.items():
        for child in children or []:
            items.setdefault(str(child), "")
    matrix = ConnotationMatrix(
        edges=edges,
        items=items,
        source="金标准样例",
        version="gold-sample",
    )
    matrix.check_integrity()
    return matrix


def _consent_source(payload: Mapping[str, Any]) -> ConsentSource:
    """知情同意记录来源（表单是否已接入由样例显式给出）。"""
    records = []
    for item in payload.get("consent_records", []) or []:
        consent_time = item.get("consent_time")
        records.append(
            ConsentRecord(
                fee_line_id=str(item.get("fee_line_id", "")),
                item_code=str(item.get("item_code", "")),
                consent_time=(
                    datetime.fromisoformat(_with_tz(str(consent_time)))
                    if consent_time
                    else None
                ),
                consented_by=str(item.get("consented_by", "")),
                source_row_ref=str(item.get("source_row_ref", "")),
            )
        )
    connected = payload.get("consent_connected")
    return ConsentSource(
        records=tuple(records),
        connected=(None if connected is None else bool(connected)),
        note=str(payload.get("consent_note", "")),
    )


# ---------------------------------------------------------------------------
# 判定：跑一条金标准 case
# ---------------------------------------------------------------------------


def run_case(case: Mapping[str, Any], *, source: str = SOURCE_FROZEN) -> Outcome:
    """把一条金标准 case 喂给对应算子，返回评测结果。"""
    payload = case.get("input") or {}
    rule_id = str(case.get("rule_id", ""))
    case_id = str(case.get("case_id", ""))
    admission_payload = payload.get("admission") or None
    admission = _admission(admission_payload)
    default_admission_no = (
        str(admission.admission_no) if admission is not None else f"ZY-{case_id}"
    )

    result = None
    if rule_id == "R1":
        fee_payload = payload.get("fee_line") or {}
        fee = _fee(
            fee_payload,
            admission_no=str(fee_payload.get("admission_no") or default_admission_no),
            ref=f"费用明细!{case_id}",
        )
        result = evaluate_r1(fee, admission)

    elif rule_id == "R2":
        lines: List[FeeLine] = []
        for item in payload.get("per_day_items", []) or []:
            lines.extend(
                _per_day_lines(item, admission_no=default_admission_no, case_id=case_id)
            )
        stay_days = None
        if admission_payload:
            stay_days = admission_payload.get("stay_days")
        result = evaluate_r2(admission, lines, stay_days=stay_days)

    elif rule_id in ("R3", "R4"):
        lines = []
        for index, item in enumerate(payload.get("fee_lines", []) or [], start=1):
            lines.append(
                _fee(
                    item,
                    admission_no=default_admission_no,
                    ref=f"费用明细!{index + 1}",
                    index=index,
                )
            )
        main_item = None
        if payload.get("main_item"):
            main_item = main_item_from_mapping(payload["main_item"])
        matrix = _matrix(payload.get("matrix"))
        if rule_id == "R3":
            result = evaluate_r3(admission, lines, matrix, main_item=main_item)
        else:
            result = evaluate_r4(admission, lines, matrix, main_item=main_item)

    elif rule_id == "R5":
        fee_payload = payload.get("fee_line") or {}
        fee = _fee(
            fee_payload,
            admission_no=str(fee_payload.get("admission_no") or default_admission_no),
            ref=f"费用明细!{case_id}",
        )
        result = evaluate_r5(
            fee,
            order_hit=bool(payload.get("order_hit")),
            execution_present=bool(payload.get("execution_present")),
        )

    elif rule_id in ("R6", "R8"):
        document = payload.get("document") or {}
        result = evaluate_r6(document) if rule_id == "R6" else evaluate_r8(document)

    elif rule_id == "R9":
        fee_payload = payload.get("fee_line") or {}
        fee = _fee(
            fee_payload,
            admission_no=str(fee_payload.get("admission_no") or default_admission_no),
            ref=f"费用明细!{case_id}",
        )
        self_pay = payload.get("self_pay")
        if self_pay is None:
            self_pay = fee_payload.get("self_pay")
        result = evaluate_r9(
            fee,
            self_pay=(None if self_pay is None else bool(self_pay)),
            consent_source=_consent_source(payload),
        )

    elif rule_id == "R10":
        fee_payload = payload.get("fee_line") or {}
        fee = _fee(
            fee_payload,
            admission_no=str(fee_payload.get("admission_no") or default_admission_no),
            ref=f"费用明细!{case_id}",
        )
        category_map = payload.get("category_map")
        result = evaluate_r10(
            fee,
            category_map=(None if category_map is None else dict(category_map)),
        )

    elif rule_id == "R11":
        result = evaluate_r11(
            payload.get("export") or {},
            admission_nos=tuple(payload.get("admission_nos", []) or []),
            requesting_dept=str(payload.get("requesting_dept", "")),
            allowed_departments=tuple(payload.get("allowed_departments", []) or []),
        )

    else:
        raise ValueError(f"未覆盖的规则：{rule_id!r}（case {case_id}）")

    expected = gold_loader.normalize_verdict(str(case.get("expected_verdict", "")))
    expected_kind = str(case.get("flag_kind", "") or "")
    basis_ok = basis_matches(rule_id, case.get("expected_basis") or {})

    outcome = Outcome(
        case_id=case_id,
        rule_id=rule_id,
        category=str(case.get("category", "")),
        source=source,
        expected=expected,
        predicted=result.verdict,
        expected_kind=expected_kind,
        predicted_kind=result.flag_kind,
        basis_ok=basis_ok,
        bucket="",
        reason=str(case.get("reason", "")),
        product_reason=result.reason,
        product_detail=result.detail,
        source_row_ref=result.source_row_ref,
        admission_nos=(default_admission_no,),
    )
    return _with_bucket(outcome)


def _with_bucket(outcome: Outcome) -> Outcome:
    """给一条结果落桶（每个 case 落且只落一个桶）。"""
    if outcome.expected == POSITIVE:
        if outcome.predicted != POSITIVE:
            bucket = BUCKET_FN
        elif outcome.kind_match:
            bucket = BUCKET_TP
        else:
            bucket = BUCKET_FP_KIND
    elif outcome.predicted == POSITIVE:
        bucket = BUCKET_FP_VERDICT
    elif outcome.predicted == outcome.expected:
        bucket = BUCKET_TN
    else:
        bucket = BUCKET_MISMATCH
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
    fp = buckets[BUCKET_FP_KIND] + buckets[BUCKET_FP_VERDICT]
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

    verdict_match = sum(1 for item in outcomes if item.verdict_match)
    kind_match = sum(1 for item in outcomes if item.kind_match)
    basis_ok = sum(1 for item in outcomes if item.basis_ok)

    per_rule: "OrderedDict[str, RuleMetrics]" = OrderedDict()
    for rule_id in ALL_RULE_IDS:
        per_rule[rule_id] = RuleMetrics(rule_id=rule_id)
    for item in outcomes:
        bucket = per_rule.get(item.rule_id)
        if bucket is None:
            bucket = RuleMetrics(rule_id=item.rule_id)
            per_rule[item.rule_id] = bucket
        bucket.total += 1
        bucket.basis_ok += 1 if item.basis_ok else 0
        if item.expected == POSITIVE:
            bucket.expected_flags += 1
        if item.predicted == POSITIVE:
            bucket.predicted_flags += 1
        if item.bucket == BUCKET_TP:
            bucket.tp += 1
        elif item.bucket == BUCKET_FP_KIND:
            bucket.fp_kind += 1
        elif item.bucket == BUCKET_FP_VERDICT:
            bucket.fp_verdict += 1
        elif item.bucket == BUCKET_FN:
            bucket.fn += 1
        elif item.bucket == BUCKET_TN:
            bucket.tn += 1
        else:
            bucket.mismatch += 1

    misjudged = [
        item
        for item in outcomes
        if item.bucket in (BUCKET_FP_KIND, BUCKET_FP_VERDICT, BUCKET_FN)
    ]
    mismatched = [item for item in outcomes if item.bucket == BUCKET_MISMATCH]

    return Metrics(
        label=label,
        total=total,
        buckets=buckets,
        confusion=confusion,
        precision=precision,
        recall=recall,
        verdict_accuracy=(verdict_match / total) if total else 0.0,
        kind_accuracy=(kind_match / total) if total else 0.0,
        basis_rate=(basis_ok / total) if total else 0.0,
        per_rule=per_rule,
        misjudged=misjudged,
        mismatched=mismatched,
    )


# ---------------------------------------------------------------------------
# 金标准加载
# ---------------------------------------------------------------------------


def load_cases(
    gold_dir: Path,
    supplement_dir: Optional[Path] = None,
) -> List[Tuple[Dict[str, Any], str]]:
    """读入算子金标准（只读），返回 ``(case, 来源标签)`` 列表。"""
    collected: List[Tuple[Dict[str, Any], str]] = []
    for directory, label in (
        (gold_dir, SOURCE_FROZEN),
        (supplement_dir, SOURCE_SUPPLEMENT),
    ):
        if directory is None or not Path(directory).exists():
            continue
        for path in sorted(Path(directory).glob("*.json")):
            payload = json.loads(path.read_text(encoding="utf-8"))
            for case in payload.get("cases", []):
                collected.append((case, label))
    return collected


def collect_admissions(cases: Sequence[Mapping[str, Any]]) -> List[str]:
    """收集金标准里出现过的明文住院号（报告落盘前一律掩码）。"""
    found: List[str] = []
    for case in cases:
        payload = case.get("input") or {}
        raw_admission = payload.get("admission") or {}
        for number in (
            raw_admission.get("admission_no"),
            (payload.get("fee_line") or {}).get("admission_no"),
        ):
            if number and str(number) not in found:
                found.append(str(number))
    return found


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


def _rate_text(value: Optional[float]) -> str:
    if value is None:
        return "—"
    return f"{value:.3f}"


def _bucket_note(item: Outcome) -> str:
    if item.bucket == BUCKET_FP_VERDICT:
        return f"本不该出疑点却出了（期望 {item.expected}，实际 {item.predicted}）"
    if item.bucket == BUCKET_FP_KIND:
        return (
            f"疑点性质错（期望 {item.expected_kind or '—'}，"
            f"实际 {item.predicted_kind or '—'}）"
        )
    if item.bucket == BUCKET_FN:
        return f"该出疑点却判成 {item.predicted}"
    if item.bucket == BUCKET_MISMATCH:
        return f"结论类型错配（期望 {item.expected}，实际 {item.predicted}）"
    return ""


def render_markdown(
    *,
    metrics: Metrics,
    thresholds: Dict[str, float],
    gate_failures: List[str],
    admissions: Sequence[str],
    frozen_count: int,
    supplement_count: int,
    trap_cases: Sequence[Mapping[str, Any]],
    covered_traps: List[str],
) -> str:
    """把指标渲染成人能读懂的报告。"""
    lines: List[str] = []
    add = lines.append

    add("# G2 算子金标准 · 逐算子指标与依据核对")
    add("")
    add(
        f"> 算子 precision **{metrics.precision:.3f}** / recall **{metrics.recall:.3f}** / "
        f"依据匹配率 **{metrics.basis_rate:.3f}**；门槛（precision ≥ "
        f"{thresholds['precision']:.2f}、recall ≥ {thresholds['recall']:.2f}）"
        + ("**全部达标**。" if not gate_failures else "**未全部达标**，见第 6 节。")
    )
    add("")
    add(
        "本报告回答「凭什么说这些算子判得对」：判定 truth 是**人工标注的算子金标准**"
        "（`tests/gold/operators/` 冻结集 + `tests/gold/operators_supplement/` 补充样例），"
        "不是算子自己造的样本，也不是合成语料。"
    )
    add("")

    add("## 1. 金标准规模与来源")
    add("")
    add("| 来源 | 位置 | 条数 | 说明 |")
    add("|------|------|------|------|")
    add(
        f"| G2 冻结集 | `tests/gold/operators/` | {frozen_count} | "
        "复用官方案例 18 条 + 按同一依据手工补足 15 条；**本任务一个字未改** |"
    )
    add(
        f"| G2 补充样例 | `tests/gold/operators_supplement/` | {supplement_count} | "
        "任务 29 补足：每条算子缺失的边界与降级路径，期望逐条手写 |"
    )
    add(
        f"| 范围外误报陷阱 | 同上（`rule_id=\"\"`） | {len(trap_cases)} | "
        "官方案例集里不在本产品覆盖范围的违规类型，**不得误报** |"
    )
    add("")
    add(
        "**防泄漏**：补充样例的期望结论逐条手写，不由算子或规则生成器产出；"
        "冻结集与补充集分目录存放，冻结集保持原样（`tests/gold/README.md` 第 7 节纪律）。"
    )
    add("")

    add("## 2. 指标口径")
    add("")
    add("| 指标 | 定义 |")
    add("|------|------|")
    add("| 正类 | `flag`（算子应产出疑点） |")
    add("| TP | 期望 flag、实际 flag，且疑点性质一致（`violation` / `evidence_missing`） |")
    add("| FP_疑点性质错 | 实际 flag 但性质对不上：结论对、严重程度错 |")
    add("| FP_误报 | 期望不是 flag，实际 flag —— 本不该出疑点却出了 |")
    add("| FN_漏报 | 期望 flag，实际不是 flag —— 该报的疑点没报出来 |")
    add("| 口径错配 | 期望 pass 实际 undecidable（或反之）：都没出疑点，不进两个比率 |")
    add("| precision | TP /（TP + FP_疑点性质错 + FP_误报）——门槛 0.90 |")
    add("| recall | TP /（TP + FN_漏报）——门槛 0.85 |")
    add("")
    add(
        "「疑点性质」单列一档，是因为本产品把**明确违规疑点**与**依据不足需人工核实**"
        "分成两种性质：性质报错会让收费员按错的严重程度升级处理。"
    )
    add("")

    add("## 3. 混淆矩阵（期望 × 实际）")
    add("")
    add("| 期望 ＼ 实际 | flag | pass | undecidable | 合计 |")
    add("|----------------|-----|------|-------------|------|")
    for row in VERDICT_ORDER:
        cells = metrics.confusion[row]
        total_row = sum(cells.values())
        add(
            f"| **{row}** | {cells['flag']} | {cells['pass']} | "
            f"{cells['undecidable']} | {total_row} |"
        )
    add("")
    add("| 桶 | 条数 | 含义 |")
    add("|----|------|------|")
    for key, label in BUCKET_LABEL.items():
        add(f"| {key} | {metrics.buckets[key]} | {label} |")
    add("")

    add("## 4. 逐算子指标")
    add("")
    add(
        "| 规则 | 样例数 | 应报疑点 | 实报疑点 | TP | FP | FN | precision | recall | 依据匹配 |"
    )
    add("|------|--------|----------|----------|----|----|----|-----------|--------|----------|")
    for rule_id, bucket in metrics.per_rule.items():
        if bucket.total == 0:
            continue
        basis = RULE_BASIS.get(rule_id)
        anchor = CLAUSE_ANCHORS.get(rule_id, ("",))
        anchor_text = " / ".join(anchor)
        fp = bucket.fp_kind + bucket.fp_verdict
        add(
            f"| **{rule_id}** {anchor_text} | {bucket.total} | {bucket.expected_flags} | "
            f"{bucket.predicted_flags} | {bucket.tp} | {fp} | {bucket.fn} | "
            f"{_rate_text(bucket.precision)} | {_rate_text(bucket.recall)} | "
            f"{bucket.basis_ok}/{bucket.total} |"
        )
    add("")
    add(
        "**怎么读这张表**：`—` 表示该算子在金标准里**没有应报疑点的样例**"
        "（或没有实报），该比率在本集合上算不出来，**不拿它充数**。"
        "逐算子的样例量本来就不大（每条算子 2–6 条），"
        "因此逐算子比率只作**定位用**——看哪条算子出了问题；"
        "**门槛只看下面第 5 节的汇总数**。"
    )
    add("")
    add(
        f"清单里另有 **R7**（{RULE_CATALOG['R7'].title}）："
        "它是**立法依据**，没有判定算子、不产出判定，因此不在上表的算子指标里，"
        "但依据链要留全（见 `docs/rule-basis.md`）。"
    )
    add("")
    basis_off = [
        rule_id
        for rule_id, bucket in metrics.per_rule.items()
        if bucket.total and bucket.basis_ok != bucket.total
    ]
    if basis_off:
        add(
            f"**依据不一致的算子**：{'、'.join(basis_off)} —— "
            "详见第 7 节（依据对不上时，疑点再准也说不清凭什么）。"
        )
        add("")

    add("## 5. 门槛")
    add("")
    add("| 指标 | 本产品 | 门槛 | 是否达标 |")
    add("|------|--------|------|----------|")
    add(
        f"| precision | {metrics.precision:.3f} | ≥ {thresholds['precision']:.2f} | "
        f"{'达标' if metrics.precision >= thresholds['precision'] else '未达标'} |"
    )
    add(
        f"| recall | {metrics.recall:.3f} | ≥ {thresholds['recall']:.2f} | "
        f"{'达标' if metrics.recall >= thresholds['recall'] else '未达标'} |"
    )
    add("")
    add("补充指标（不设门槛，用于看清差距在哪）：")
    add("")
    add("| 指标 | 值 |")
    add("|------|-----|")
    add(f"| 结论一致率 | {metrics.verdict_accuracy:.3f} |")
    add(f"| 疑点性质一致率 | {metrics.kind_accuracy:.3f} |")
    add(f"| 依据匹配率（文件 + 文号 + 条款锚点） | {metrics.basis_rate:.3f} |")
    add(f"| 口径错配条数 | {metrics.buckets[BUCKET_MISMATCH]} |")
    add(f"| 参与评估的样例数 | {metrics.total} |")
    add("")

    add("## 6. 误判明细")
    add("")
    if not metrics.misjudged:
        add("算子在 G2 全量上无误判。")
    else:
        add("| case_id | 规则 | 场景 | 期望 | 实际 | 落桶 | 依据 | 说明 |")
        add("|---------|------|------|------|------|------|------|------|")
        for item in metrics.misjudged:
            add(
                f"| {item.case_id} | {item.rule_id} | {item.category} | "
                f"{item.expected}{('/' + item.expected_kind) if item.expected_kind else ''} | "
                f"{item.predicted}{('/' + item.predicted_kind) if item.predicted_kind else ''} | "
                f"{item.bucket} | {'对得上' if item.basis_ok else '对不上'} | "
                f"{_bucket_note(item)} |"
            )
        add("")
        add(
            "**逐条归因**：上表每条都给出 case_id，可回到 `tests/gold/operators/` "
            "或 `tests/gold/operators_supplement/` 按场景定位原始标注。"
        )
    add("")

    if metrics.mismatched:
        add("## 6.1 结论类型错配（都没出疑点，但结论不同）")
        add("")
        add("| case_id | 规则 | 场景 | 期望 | 实际 | 产品给的理由 |")
        add("|---------|------|------|------|------|--------------|")
        for item in metrics.mismatched:
            add(
                f"| {item.case_id} | {item.rule_id} | {item.category} | "
                f"{item.expected} | {item.predicted} | {item.product_reason} |"
            )
        add("")

    add("## 7. 依据核对（凭什么）")
    add("")
    add(
        "每条算子的结论都必须能指着依据说话：**文件 + 文号 + 条款**三件套，"
        "少一件就说不清凭什么。下表逐条核对产品给出的依据与金标准要求的依据是否对得上。"
    )
    add("")
    add("| 规则 | 依据文件 | 文号 | 条款 | 依据锚点 |")
    add("|------|----------|------|------|----------|")
    for rule_id in ALL_RULE_IDS:
        basis = RULE_BASIS.get(rule_id)
        if basis is None:
            continue
        anchor = " / ".join(CLAUSE_ANCHORS.get(rule_id, ("",)))
        add(
            f"| {rule_id} | `{basis.file}` | {basis.doc_number} | {basis.clause} | {anchor} |"
        )
    add("")
    basis_bad = [item for item in metrics.misjudged if not item.basis_ok]
    basis_bad_all = [
        item
        for item in (metrics.misjudged + metrics.mismatched)
        if not item.basis_ok
    ]
    if basis_bad_all:
        add("**依据对不上的样例**：")
        add("")
        add("| case_id | 规则 | 期望依据（条款） |")
        add("|---------|------|------------------|")
        for item in basis_bad_all:
            add(f"| {item.case_id} | {item.rule_id} | 见金标准文件 |")
        add("")
    else:
        add(
            f"全部 {metrics.total} 条样例的依据三件套逐条对得上"
            f"（依据匹配率 {metrics.basis_rate:.3f}）。"
        )
    add("")

    add("## 8. 范围外误报陷阱（不得误报）")
    add("")
    if trap_cases:
        counts = Counter(
            str((case.get("input") or {}).get("out_of_scope_rule", ""))
            for case in trap_cases
        )
        add(
            f"官方案例集里有 **{len(trap_cases)} 条样例、{len(counts)} 类场景**"
            "（分解住院、挂床住院、串换项目、超目录限定支付范围、结算清单结构类校验等）"
            "**不在本产品算子覆盖范围**：本产品只做费用行归因与单据校验，"
            "不判住院行为、不判目录限定支付范围。这类场景若被误报，"
            "收费窗口会凭空多出一堆解释不清的「疑点」。"
        )
        add("")
        add("| 覆盖范围外的场景 | 金标准条数 | 认领它的规则 |")
        add("|------------------|------------|--------------|")
        for name, count in sorted(counts.items()):
            claimed = scope_mentions(name)
            cell = "、".join(claimed) if claimed else "无"
            add(f"| {name or '（未命名）'} | {count} | {cell} |")
        add("")
        if covered_traps:
            add(
                f"**有算子认领了范围外场景**：{'、'.join(covered_traps)} —— "
                "属于误报，须修。"
            )
        else:
            add(
                "**没有任何算子认领范围外场景** —— 不得误报这一条守住了"
                "（核对的是 `binding/rule_catalog.py` 里每条规则的覆盖范围声明）。"
            )
        add("")

    add("## 9. 怎么复核")
    add("")
    add("```bash")
    add("# 重跑本报告（写 reports/rules-matrix.json 与 reports/rules-matrix.md）")
    add("python scripts/eval_operators.py")
    add("")
    add("# 只判门槛、不落盘")
    add("python scripts/eval_operators.py --dry-run")
    add("")
    add("# 本脚本的回归测试")
    add("python3 -m pytest tests/test_eval_operators.py -q")
    add("")
    add("# 规则依据清单（每条规则的依据 + 可判定性）")
    add("python scripts/export_rule_basis.py")
    add("```")
    add("")
    add(
        "金标准本身有独立校验（结构、负样本占比、防泄漏 AST 扫描、冻结一致）："
        "`python3 -m pytest tests/gold/ -q`。"
    )
    add("")

    text = "\n".join(lines) + "\n"
    return _scrub(text, admissions)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def gate_failures(metrics: Metrics, thresholds: Dict[str, float]) -> List[str]:
    """两个门槛逐条判，返回未达标的说明。"""
    failures: List[str] = []
    if metrics.precision < thresholds["precision"]:
        failures.append(f"precision {metrics.precision:.3f} < {thresholds['precision']:.2f}")
    if metrics.recall < thresholds["recall"]:
        failures.append(f"recall {metrics.recall:.3f} < {thresholds['recall']:.2f}")
    return failures


def build_report(
    cases: Sequence[Tuple[Dict[str, Any], str]],
) -> Dict[str, Any]:
    """跑一遍评测，产出报告数据。"""
    outcomes: List[Outcome] = []
    for case, source in cases:
        if not str(case.get("rule_id", "")):
            continue  # 范围外场景没有算子可评，单列一节
        outcomes.append(run_case(case, source=source))
    metrics = compute_metrics("算子回归（R1–R11）", outcomes)

    traps = [
        case
        for case, _source in cases
        if not str(case.get("rule_id", ""))
    ]
    # 「有没有算子认领了范围外场景」——核对的是**规则的覆盖范围声明**
    # （`binding/rule_catalog.py`），不是拿场景名去比规则编号（那是空检查）。
    covered_traps = sorted(
        {
            f"{scenario}（{rule_id}）"
            for case, _source in cases
            if not str(case.get("rule_id", ""))
            for scenario in [
                str((case.get("input") or {}).get("out_of_scope_rule", ""))
            ]
            for rule_id in scope_mentions(scenario)
        }
    )
    return {
        "metrics": metrics,
        "outcomes": outcomes,
        "traps": traps,
        "covered_traps": covered_traps,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="G2 算子金标准评估")
    parser.add_argument(
        "--gold-dir",
        default=str(ROOT / "tests" / "gold" / "operators"),
        help="金标准冻结集目录（默认 tests/gold/operators/）",
    )
    parser.add_argument(
        "--supplement-dir",
        default=str(ROOT / "tests" / "gold" / "operators_supplement"),
        help="补充样例目录（默认 tests/gold/operators_supplement/）",
    )
    parser.add_argument(
        "--out-dir",
        default=str(ROOT / "reports"),
        help="报告输出目录（默认 reports/）",
    )
    parser.add_argument("--precision", type=float, default=DEFAULT_PRECISION, help="precision 门槛")
    parser.add_argument("--recall", type=float, default=DEFAULT_RECALL, help="recall 门槛")
    parser.add_argument("--dry-run", action="store_true", help="只判门槛，不落盘")
    args = parser.parse_args(argv)

    cases = load_cases(Path(args.gold_dir), Path(args.supplement_dir))
    if not cases:
        print(f"[FAIL] 金标准目录里没有 case：{args.gold_dir}", file=sys.stderr)
        return 2

    problems: List[str] = []
    for case, _source in cases:
        problems.extend(gold_loader.validate_g2_case(case))
    if problems:
        print(f"[FAIL] 金标准结构校验未通过（{len(problems)} 项）：", file=sys.stderr)
        for item in problems[:10]:
            print(f"  - {item}", file=sys.stderr)
        return 2

    report = build_report(cases)
    metrics: Metrics = report["metrics"]
    thresholds = {"precision": args.precision, "recall": args.recall}
    failures = gate_failures(metrics, thresholds)
    admissions = collect_admissions([case for case, _ in cases])

    frozen_count = sum(1 for _case, source in cases if source == SOURCE_FROZEN)
    supplement_count = sum(1 for _case, source in cases if source == SOURCE_SUPPLEMENT)

    payload = {
        "generated_by": "scripts/eval_operators.py",
        "gold": {
            "dataset": "G2-operators",
            "frozen_dir": "tests/gold/operators",
            "supplement_dir": "tests/gold/operators_supplement",
            "frozen_count": frozen_count,
            "supplement_count": supplement_count,
            "evaluated": metrics.total,
            "out_of_scope_traps": len(report["traps"]),
        },
        "thresholds": thresholds,
        "gate": {"passed": not failures, "failures": failures},
        "metrics": metrics.as_dict(),
        "out_of_scope": {
            "count": len(report["traps"]),
            "claimed_by_rules": report["covered_traps"],
            "cases": [
                {
                    "case_id": str(case.get("case_id", "")),
                    "out_of_scope_rule": str(
                        (case.get("input") or {}).get("out_of_scope_rule", "")
                    ),
                    "expected_verdict": str(case.get("expected_verdict", "")),
                }
                for case in report["traps"]
            ],
        },
        "cases": [item.as_dict() for item in report["outcomes"]],
    }

    markdown = render_markdown(
        metrics=metrics,
        thresholds=thresholds,
        gate_failures=failures,
        admissions=admissions,
        frozen_count=frozen_count,
        supplement_count=supplement_count,
        trap_cases=report["traps"],
        covered_traps=report["covered_traps"],
    )

    if not args.dry_run:
        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "rules-matrix.json").write_text(
            _scrub(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", admissions),
            encoding="utf-8",
        )
        (out_dir / "rules-matrix.md").write_text(markdown, encoding="utf-8")
        print(f"[OK] 报告已写入 {out_dir / 'rules-matrix.json'} 与 {out_dir / 'rules-matrix.md'}")

    print(
        f"[指标] 算子 precision={metrics.precision:.3f} recall={metrics.recall:.3f} "
        f"依据匹配率={metrics.basis_rate:.3f} | 参与评估 {metrics.total} 条"
        f"（冻结 {frozen_count} + 补充 {supplement_count}），"
        f"范围外陷阱 {len(report['traps'])} 条"
    )
    if failures:
        print("[FAIL] 未达门槛：" + "；".join(failures), file=sys.stderr)
        return 1
    print(
        f"[OK] 两个门槛均达标（precision ≥ {thresholds['precision']:.2f}、"
        f"recall ≥ {thresholds['recall']:.2f}）"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
