"""金标准夹具的机检：规模、负样本占比、格式自洽、防泄漏。

跑法::

    pytest tests/gold/ -q

本文件是金标准本身的**验收**。它检查五件事：

1. **规模**：G1 ≥ 120 例（正 ≥ 60 / 负 ≥ 60，负样本占比 ≥ 50%），G2 ≥ 20 例；
2. **格式**：每条 case 的必填字段齐全、结论词合法、期望与输入自洽；
3. **覆盖**：负样本必须覆盖「无对应医嘱 / 跨日执行 / 按日天数不符 / 同项目多医嘱歧义 /
   医嘱已作废 / 费用日期越期」六类；
4. **防泄漏**：``authoring/`` 下的标注脚本**不得 import 任何产品模块**——
   金标准若由绑定器或算子生成，就是拿判定器给自己判卷；
5. **冻结一致**：磁盘上的 JSON 与标注目录重新编译的结果逐字一致。
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest

GOLD_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(GOLD_DIR))

from loader import (  # noqa: E402
    G1_DIR,
    G2_DIR,
    gold_stats,
    load_g1,
    load_g2,
    normalize_verdict,
    validate_g1_case,
    validate_g2_case,
)

AUTHORING_DIR = GOLD_DIR / "authoring"

#: 负样本必须覆盖的六类（对应 spec.md §4 G1 行）
REQUIRED_NEGATIVE_CATEGORIES = {
    "reject_no_matching_order": "无对应医嘱",
    "reject_per_day_over_stay": "按日天数不符",
    "reject_ambiguous_multi_order": "同项目多医嘱歧义",
    "reject_order_voided": "医嘱已作废",
    "reject_out_of_stay": "费用日期越期",
    "reject_out_of_window": "跨日执行后超出计费窗口",
}

#: 负样本里必须至少有一条「跨自然日执行」的样例（跨日本身不拒判，跨日 + 超窗才拒判）
CROSS_DAY_MARKERS = ("跨自然日", "跨日")


@pytest.fixture(scope="module")
def g1():
    return load_g1()


@pytest.fixture(scope="module")
def g2():
    return load_g2()


# ---------------------------------------------------------------------------
# 规模与占比
# ---------------------------------------------------------------------------


def test_g1_scale_and_negative_ratio(g1) -> None:
    stats = gold_stats(g1)
    assert stats["total"] >= 120, f"G1 只有 {stats['total']} 条，要求 ≥120"
    assert stats["positive"] >= 60, f"G1 正样本只有 {stats['positive']} 条，要求 ≥60"
    assert stats["negative"] >= 60, f"G1 负样本只有 {stats['negative']} 条，要求 ≥60"
    assert stats["negative_ratio"] >= 0.50, (
        f"G1 负样本占比 {stats['negative_ratio']:.1%}，要求 ≥50%"
    )


def test_g1_verdict_vocabulary(g1) -> None:
    counts = gold_stats(g1)["by_verdict"]
    assert counts.get("bound", 0) > 0
    assert counts.get("ambiguous", 0) > 0, "必须有多解歧义样本，否则测不出拒判能力"
    assert counts.get("rejected", 0) > 0


def test_g2_scale(g2) -> None:
    stats = gold_stats(g2)
    assert stats["total"] >= 20, f"G2 只有 {stats['total']} 条，要求 ≥20"
    assert stats["by_verdict"].get("flag", 0) > 0, "G2 必须有应产出疑点的样本"
    assert stats["by_verdict"].get("pass", 0) > 0, "G2 必须有不应产出疑点的样本"
    assert stats["by_verdict"].get("undecidable", 0) > 0, (
        "G2 必须覆盖「依赖院内资产、不可判定」的情形"
    )


# ---------------------------------------------------------------------------
# 格式自洽
# ---------------------------------------------------------------------------


def test_g1_cases_are_structurally_valid(g1) -> None:
    problems = []
    for case in g1:
        for issue in validate_g1_case(case):
            problems.append(f"{case.get('case_id')}: {issue}")
    assert not problems, "G1 格式问题：\n" + "\n".join(problems[:30])


def test_g2_cases_are_structurally_valid(g2) -> None:
    problems = []
    for case in g2:
        for issue in validate_g2_case(case):
            problems.append(f"{case.get('case_id')}: {issue}")
    assert not problems, "G2 格式问题：\n" + "\n".join(problems[:30])


def test_case_ids_are_unique(g1, g2) -> None:
    ids = [c["case_id"] for c in g1] + [c["case_id"] for c in g2]
    assert len(ids) == len(set(ids)), "存在重复 case_id"


def test_g1_inputs_are_not_duplicated(g1) -> None:
    """同一个输入不能标两次 —— 否则 129 条其实只是几十条在重复。"""
    signatures = {}
    for case in g1:
        payload = case["input"]
        key = json.dumps(
            {
                "admission": payload["admission"],
                "fee_line": {k: v for k, v in payload["fee_line"].items() if k != "source_row_ref"},
                "orders": [
                    {k: v for k, v in o.items() if k != "source_row_ref"} for o in payload["orders"]
                ],
                "executions": [
                    {k: v for k, v in e.items() if k != "source_row_ref"}
                    for e in payload["executions"]
                ],
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        assert key not in signatures, (
            f"{case['case_id']} 与 {signatures.get(key)} 的输入完全相同"
        )
        signatures[key] = case["case_id"]


def test_g1_binding_expectation_matches_input(g1) -> None:
    """期望绑定与输入必须自洽：bound 要有医嘱、有执行就必有执行人层，反之亦然。"""
    for case in g1:
        binding = case["expected_binding"]
        payload = case["input"]
        order_nos = {o["order_no"] for o in payload["orders"]}
        exec_nos = {e["execution_no"] for e in payload["executions"]}
        if case["expected_verdict"] == "bound":
            assert binding["order_no"] in order_nos, (
                f"{case['case_id']} 期望绑定到 {binding['order_no']}，但输入里没有这条医嘱"
            )
            if binding["execution_no"]:
                assert binding["execution_no"] in exec_nos
                assert "执行人" in binding["layers"]
            else:
                assert "执行人" not in binding["layers"]
                assert not payload["executions"], (
                    f"{case['case_id']} 期望无执行记录，输入却带了执行记录"
                )
        elif case["expected_verdict"] == "ambiguous":
            assert set(binding["candidates"]) <= order_nos
            assert len(binding["candidates"]) >= 2, "歧义样例至少两个并列候选"


def test_g1_cross_day_cases_exist(g1) -> None:
    """跨自然日执行的样例必须存在：跨日要打标记，但不因此拒判。"""
    cross_day = [c for c in g1 if c["expected_binding"].get("cross_day")]
    assert cross_day, "G1 缺少跨自然日执行样本"
    assert all(c["expected_verdict"] == "bound" for c in cross_day), (
        "跨自然日执行本身不构成拒判理由"
    )


def test_g1_negative_categories_cover_required_six(g1) -> None:
    by_category = gold_stats(g1)["by_category"]
    missing = [
        f"{key}（{label}）"
        for key, label in REQUIRED_NEGATIVE_CATEGORIES.items()
        if by_category.get(key, 0) < 1
    ]
    assert not missing, "负样本缺覆盖：" + "、".join(missing)


def test_g1_rejected_cases_cover_cross_day_in_window(g1) -> None:
    """跨日场景要有两种：仍在窗口内（放行）与超出窗口（拒判）。"""
    window = [
        c
        for c in g1
        if c["category"] == "reject_out_of_window"
        and any(m in c["expected_basis"] or m in c["annotation"]["note"] for m in CROSS_DAY_MARKERS)
    ]
    assert window, "「跨日 + 超窗」拒判样本缺失"


def test_g2_flag_cases_cite_basis(g2) -> None:
    for case in g2:
        if case["expected_verdict"] != "flag":
            continue
        basis = case["expected_basis"]
        assert basis["文件"].strip(), f"{case['case_id']} 依据须指向文件或法规"
        if basis["文件"].startswith("domain/"):
            # 指向院内语料目录的文件必须是 .md，且真实存在于语料库
            assert basis["文件"].endswith(".md"), f"{case['case_id']} 依据文件须指向官方语料"
            corpus = GOLD_DIR.parents[2] / "domain"
            if corpus.exists():
                assert (corpus / basis["文件"].removeprefix("domain/")).exists(), (
                    f"{case['case_id']} 依据文件在语料库中不存在：{basis['文件']}"
                )
        assert basis["文号"], f"{case['case_id']} 依据须带文号"
        assert basis["条款"], f"{case['case_id']} 依据须带条款"


def test_g2_out_of_scope_rules_are_not_claimed(g2) -> None:
    """声明「不在覆盖范围」的规则，不得同时被本产品列为已覆盖算子。"""
    claimed = {c["rule_id"] for c in g2 if c["rule_id"]}
    out_of_scope = {
        c["input"].get("out_of_scope_rule")
        for c in g2
        if c["input"].get("out_of_scope_rule")
    }
    assert out_of_scope, "G2 缺少覆盖范围边界样本"
    # 覆盖范围外的规则名不会与 R1..R11 的编号冲突（编号空间与规则名空间分开）
    for name in out_of_scope:
        assert name not in claimed


def test_g2_reuses_domain_case_set(g2) -> None:
    """G2 必须真的复用了 domain/cases 的官方案例集。"""
    reused = [c for c in g2 if c["annotation"].get("source_case_id")]
    assert len(reused) >= 18, f"只复用了 {len(reused)} 条官方案例，要求 ≥18"
    ids = {c["annotation"]["source_case_id"] for c in reused}
    assert {"fraud-003", "fraud-004", "fraud-005", "fraud-007", "qc-004"} <= ids, (
        "必须复用官方案例集里的重复收费 / 超标准收费 / 分解项目收费 / 虚构项目 / 费用越期五条"
    )


# ---------------------------------------------------------------------------
# 防泄漏：金标准不得由产品代码生成
# ---------------------------------------------------------------------------


def _imported_modules(path: Path) -> set:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                modules.add(node.module)
            for alias in node.names:
                modules.add(f"{node.module or ''}.{alias.name}")
    return modules


def test_gold_authoring_does_not_import_product_judgement() -> None:
    """标注脚本不得 import 任何产品模块（含绑定器、算子、模型）。"""
    offenders = []
    for path in sorted(AUTHORING_DIR.glob("*.py")):
        for module in _imported_modules(path):
            root = module.split(".")[0]
            if root == "inpatient_fee_explain":
                offenders.append(f"{path.name} → {module}")
    assert not offenders, "金标准标注脚本引入了产品模块（自证循环）：\n" + "\n".join(offenders)


def test_gold_loader_does_not_import_product_judgement() -> None:
    """加载器只做格式与统计，同样不得引入产品判定。"""
    for module in _imported_modules(GOLD_DIR / "loader.py"):
        assert module.split(".")[0] != "inpatient_fee_explain", f"loader 引入了 {module}"


def test_gold_frozen_json_matches_catalog() -> None:
    """磁盘上的冻结 JSON 与标注目录重新编译的结果逐字一致（防止手改金标准）。"""
    sys.path.insert(0, str(AUTHORING_DIR))
    import build_gold  # noqa: PLC0415

    from catalog_binding import SCENARIOS  # noqa: PLC0415

    for scenario in SCENARIOS:
        path = G1_DIR / f"{scenario.sid}.json"
        assert path.exists(), f"缺少 {path.name}"
        on_disk = json.loads(path.read_text(encoding="utf-8"))
        assert on_disk == build_gold._build_scenario(scenario), (
            f"{path.name} 与标注目录不一致——金标准被手改过，请改标注目录后重新编译"
        )


# ---------------------------------------------------------------------------
# 词表映射
# ---------------------------------------------------------------------------


def test_product_verdict_alias_maps_to_gold_vocabulary() -> None:
    assert normalize_verdict("unbound") == "rejected"
    assert normalize_verdict("bound") == "bound"
    assert normalize_verdict("ambiguous") == "ambiguous"
    assert normalize_verdict("undecidable") == "undecidable"
