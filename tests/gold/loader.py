"""金标准夹具的格式定义、加载与统计。

这个模块只做四件事：**定义格式**、**读 JSON**、**校验结构**、**算统计**。
它**不含任何判定逻辑**——不判断一条 case 该绑还是该拒，那些结论都写在 JSON 里。

两套金标准：

* **G1（绑定）**：`tests/gold/binding/*.json`，每条一个费用行的归因期望
  （`bound` / `ambiguous` / `rejected`）。
* **G2（算子）**：`tests/gold/operators/*.json`，每条一个判定算子的期望
  （`flag` / `pass` / `undecidable`）。

产品侧当前用 ``unbound`` 表示「没绑上」，金标准用 ``rejected``（拒判）表示同一件事。
:func:`normalize_verdict` 是两者之间**唯一**的映射点，评估脚本必须先过它再比较。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, Iterable, List

GOLD_ROOT = Path(__file__).resolve().parent
G1_DIR = GOLD_ROOT / "binding"
G2_DIR = GOLD_ROOT / "operators"

#: G1 绑定结论词表
BIND_VERDICTS = ("bound", "ambiguous", "rejected")

#: G2 算子结论词表
OP_VERDICTS = ("flag", "pass", "undecidable")

#: 产品侧结论 → 金标准结论
VERDICT_ALIASES = {
    "unbound": "rejected",
    "reject": "rejected",
    "rejected": "rejected",
    "bound": "bound",
    "ambiguous": "ambiguous",
    "flag": "flag",
    "pass": "pass",
    "undecidable": "undecidable",
}

#: G1 case 必填字段
G1_REQUIRED = (
    "case_id",
    "dataset",
    "scenario_id",
    "category",
    "expected_verdict",
    "expected_basis",
    "expected_binding",
    "is_negative",
    "input",
    "annotation",
)

#: G2 case 必填字段
G2_REQUIRED = (
    "case_id",
    "dataset",
    "rule_id",
    "category",
    "expected_verdict",
    "expected_basis",
    "is_negative",
    "input",
    "annotation",
)


def normalize_verdict(verdict: str) -> str:
    """把产品侧结论词归一到金标准词表。未知词原样返回（便于评估脚本暴露问题）。"""
    return VERDICT_ALIASES.get(verdict, verdict)


def _read_dir(directory: Path) -> List[dict]:
    cases: List[dict] = []
    for path in sorted(directory.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        cases.extend(payload.get("cases", []))
    return cases


def load_g1() -> List[dict]:
    """读入全部 G1 绑定金标准 case。"""
    return _read_dir(G1_DIR)


def load_g2() -> List[dict]:
    """读入全部 G2 算子金标准 case。"""
    return _read_dir(G2_DIR)


def gold_stats(cases: Iterable[dict]) -> Dict[str, object]:
    """统计一份金标准的规模、负样本占比与分布。"""
    cases = list(cases)
    total = len(cases)
    negative = sum(1 for c in cases if c.get("is_negative"))
    verdicts: Dict[str, int] = {}
    categories: Dict[str, int] = {}
    for case in cases:
        verdicts[case["expected_verdict"]] = verdicts.get(case["expected_verdict"], 0) + 1
        categories[case["category"]] = categories.get(case["category"], 0) + 1
    return {
        "total": total,
        "negative": negative,
        "positive": total - negative,
        "negative_ratio": (negative / total) if total else 0.0,
        "by_verdict": verdicts,
        "by_category": categories,
    }


def validate_g1_case(case: dict) -> List[str]:
    """校验一条 G1 case 的结构，返回问题列表（空列表 = 合法）。"""
    problems: List[str] = []
    for field in G1_REQUIRED:
        if field not in case:
            problems.append(f"缺字段 {field}")
    if problems:
        return problems

    if case["expected_verdict"] not in BIND_VERDICTS:
        problems.append(f"expected_verdict 非法：{case['expected_verdict']}")
    if not isinstance(case["is_negative"], bool):
        problems.append("is_negative 必须是布尔")
    # 负样本的定义：不是「绑定成功」就算负样本（歧义与拒判都是负样本）
    should_be_negative = case["expected_verdict"] != "bound"
    if case["is_negative"] != should_be_negative:
        problems.append(
            "is_negative 与 expected_verdict 不一致："
            f"{case['expected_verdict']} 应对应 is_negative={should_be_negative}"
        )
    if not case["expected_basis"].strip():
        problems.append("expected_basis 不能为空")

    payload = case["input"]
    for field in ("admission", "fee_line", "orders", "executions"):
        if field not in payload:
            problems.append(f"input 缺 {field}")
    if problems:
        return problems

    fee = payload["fee_line"]
    for field in ("fee_line_id", "item_code", "item_name", "amount", "occurred_at", "source_row_ref"):
        if not fee.get(field):
            problems.append(f"input.fee_line 缺 {field}")
    for order in payload["orders"]:
        for field in ("order_no", "item_code", "order_content", "order_time", "source_row_ref"):
            if not order.get(field):
                problems.append(f"input.orders 缺 {field}")
    for execution in payload["executions"]:
        for field in ("execution_no", "order_no", "exec_time", "source_row_ref"):
            if not execution.get(field):
                problems.append(f"input.executions 缺 {field}")

    binding = case["expected_binding"]
    if case["expected_verdict"] == "bound":
        if not binding.get("order_no"):
            problems.append("bound 样例必须给出期望医嘱号")
        if not binding.get("layers"):
            problems.append("bound 样例必须给出期望命中层")
    if case["expected_verdict"] == "ambiguous":
        if not binding.get("candidates"):
            problems.append("ambiguous 样例必须列出并列候选")
        if binding.get("order_no"):
            problems.append("ambiguous 样例不得指定唯一医嘱")
    if case["expected_verdict"] == "rejected" and binding.get("order_no"):
        problems.append("rejected 样例不得指定医嘱")
    return problems


def validate_g2_case(case: dict) -> List[str]:
    """校验一条 G2 case 的结构，返回问题列表（空列表 = 合法）。"""
    problems: List[str] = []
    for field in G2_REQUIRED:
        if field not in case:
            problems.append(f"缺字段 {field}")
    if problems:
        return problems

    if case["expected_verdict"] not in OP_VERDICTS:
        problems.append(f"expected_verdict 非法：{case['expected_verdict']}")
    if not isinstance(case["is_negative"], bool):
        problems.append("is_negative 必须是布尔")
    should_be_negative = case["expected_verdict"] != "flag"
    if case["is_negative"] != should_be_negative:
        problems.append(
            "is_negative 与 expected_verdict 不一致："
            f"{case['expected_verdict']} 应对应 is_negative={should_be_negative}"
        )
    basis = case["expected_basis"]
    for field in ("文件", "文号", "条款"):
        if not basis.get(field):
            problems.append(f"expected_basis 缺 {field}")
    if not case.get("reason", "").strip():
        problems.append("reason 不能为空")
    if case["expected_verdict"] == "flag" and not case.get("flag_kind"):
        problems.append("flag 样例必须给出 flag_kind")
    if not case["input"]:
        problems.append("input 不能为空")
    return problems


__all__ = [
    "BIND_VERDICTS",
    "G1_DIR",
    "G1_REQUIRED",
    "G2_DIR",
    "G2_REQUIRED",
    "GOLD_ROOT",
    "OP_VERDICTS",
    "gold_stats",
    "load_g1",
    "load_g2",
    "normalize_verdict",
    "validate_g1_case",
    "validate_g2_case",
]
