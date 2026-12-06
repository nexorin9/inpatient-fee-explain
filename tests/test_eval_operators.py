"""G2 算子金标准评估脚本的验收测试。

覆盖任务 29 的验收口径：

1. **脚本能跑**：落 ``reports/rules-matrix.json`` 与 ``reports/rules-matrix.md``，退出码 0；
2. **两个数达门槛**：precision ≥ 0.90、recall ≥ 0.85；
3. **逐条对得上**：37 条样例（冻结 20 + 补充 17）逐条结论一致、疑点性质一致、
   依据三件套对得上；
4. **反向对照（防「空跑全过」）**：把一条期望改错后重跑，指标必须掉、
   误判明细必须出现该条 —— 证明这套评估真的在比对，不是恒真；
5. **范围外不得误报**：分解住院等场景没有算子认领；
6. **报告不落明文住院号**；
7. **规则依据清单**：``docs/rule-basis.md`` 覆盖 R1–R11，每条含依据文件 / 文号 / 条款 /
   判定算子 / 可判定性，且由真源生成、与算子代码对得上。
"""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = PROJECT_ROOT / "scripts"
SRC = PROJECT_ROOT / "src"

for _path in (str(SRC), str(SCRIPTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import eval_operators  # noqa: E402
import export_rule_basis  # noqa: E402
from inpatient_fee_explain.binding.operators import RULE_BASIS  # noqa: E402
from inpatient_fee_explain.binding.rule_catalog import (  # noqa: E402
    RULE_CATALOG,
    RULE_IDS,
    scope_mentions,
)

GOLD_DIR = PROJECT_ROOT / "tests" / "gold" / "operators"
SUPPLEMENT_DIR = PROJECT_ROOT / "tests" / "gold" / "operators_supplement"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def cases():
    return eval_operators.load_cases(GOLD_DIR, SUPPLEMENT_DIR)


@pytest.fixture(scope="module")
def report(cases):
    return eval_operators.build_report(cases)


@pytest.fixture(scope="module")
def written(tmp_path_factory):
    """真跑一次脚本，落一套报告到临时目录。"""
    out_dir = tmp_path_factory.mktemp("reports")
    exit_code = eval_operators.main(["--out-dir", str(out_dir)])
    payload = json.loads((out_dir / "rules-matrix.json").read_text(encoding="utf-8"))
    markdown = (out_dir / "rules-matrix.md").read_text(encoding="utf-8")
    return {
        "exit_code": exit_code,
        "payload": payload,
        "markdown": markdown,
        "out_dir": out_dir,
    }


# ---------------------------------------------------------------------------
# 1. 脚本能跑
# ---------------------------------------------------------------------------


def test_script_runs_and_writes_both_reports(written):
    assert written["exit_code"] == 0
    assert (written["out_dir"] / "rules-matrix.json").exists()
    assert (written["out_dir"] / "rules-matrix.md").exists()
    assert written["payload"]["generated_by"] == "scripts/eval_operators.py"


def test_dry_run_does_not_write(tmp_path):
    out_dir = tmp_path / "reports"
    exit_code = eval_operators.main(["--out-dir", str(out_dir), "--dry-run"])
    assert exit_code == 0
    assert not out_dir.exists()


# ---------------------------------------------------------------------------
# 2. 门槛
# ---------------------------------------------------------------------------


def test_precision_and_recall_meet_thresholds(written):
    metrics = written["payload"]["metrics"]
    assert metrics["precision"] >= 0.90, metrics["precision"]
    assert metrics["recall"] >= 0.85, metrics["recall"]
    assert written["payload"]["gate"]["passed"] is True
    assert written["payload"]["gate"]["failures"] == []


def test_gate_blocks_when_threshold_impossible(tmp_path):
    exit_code = eval_operators.main(
        ["--out-dir", str(tmp_path / "r"), "--precision", "1.01", "--recall", "1.01", "--dry-run"]
    )
    assert exit_code != 0


# ---------------------------------------------------------------------------
# 3. 逐条对得上
# ---------------------------------------------------------------------------


def test_every_case_matches_verdict_and_kind(report):
    outcomes = report["outcomes"]
    assert len(outcomes) == 37, f"参与评估的样例数不对：{len(outcomes)}"
    mismatches = [
        item
        for item in outcomes
        if not item.verdict_match or not item.kind_match or not item.basis_ok
    ]
    assert not mismatches, [
        (item.case_id, item.expected, item.predicted, item.expected_kind, item.predicted_kind)
        for item in mismatches
    ]


def test_every_rule_has_at_least_two_cases(report):
    per_rule = report["metrics"].per_rule
    for rule_id in ("R1", "R2", "R3", "R4", "R5", "R6", "R8", "R9", "R10", "R11"):
        assert per_rule[rule_id].total >= 2, f"{rule_id} 样例太少：{per_rule[rule_id].total}"


def test_gold_set_covers_both_sources(cases):
    labels = {source for _case, source in cases}
    assert eval_operators.SOURCE_FROZEN in labels
    assert eval_operators.SOURCE_SUPPLEMENT in labels
    frozen = sum(1 for _c, s in cases if s == eval_operators.SOURCE_FROZEN)
    supplement = sum(1 for _c, s in cases if s == eval_operators.SOURCE_SUPPLEMENT)
    assert frozen == 33, frozen
    assert supplement == 17, supplement


def test_supplement_cases_are_structurally_valid(cases):
    """补充样例必须过金标准结构校验（否则它就不是合法的期望集）。"""
    problems = []
    for case, source in cases:
        if source != eval_operators.SOURCE_SUPPLEMENT:
            continue
        problems.extend(eval_operators.gold_loader.validate_g2_case(case))
    assert not problems, problems


def test_supplement_expectations_are_hand_written_not_generated():
    """补充样例不得由产品代码生成（防泄漏：生成器造样例等于自己给自己判卷）。"""
    import ast

    supplement_dir = SUPPLEMENT_DIR
    for path in sorted(supplement_dir.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                assert "inpatient_fee_explain" not in module, path
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert "inpatient_fee_explain" not in alias.name, path
    # 补充集是纯 JSON（没有可执行的生成器）
    assert all(path.suffix == ".json" for path in supplement_dir.iterdir() if path.is_file())


def test_frozen_gold_set_is_untouched_by_this_task():
    """冻结集不许被本任务改动 —— 补充样例另放目录。"""
    payload = json.loads(
        (GOLD_DIR / "g2-added-cases.json").read_text(encoding="utf-8")
    )
    assert payload["case_count"] == 15
    domain = json.loads(
        (GOLD_DIR / "g2-domain-cases.json").read_text(encoding="utf-8")
    )
    assert domain["case_count"] == 18


# ---------------------------------------------------------------------------
# 4. 反向对照：改错期望必须被抓出来（防空跑全过）
# ---------------------------------------------------------------------------


def test_wrong_expectation_is_detected_not_passed(cases):
    """把一条「判通过」的期望改成「应出疑点」，指标必须掉、误判明细必须列出它。"""
    mutated = []
    flipped_case_id = ""
    for case, source in cases:
        item = copy.deepcopy(case)
        if not flipped_case_id and item.get("rule_id") == "R1" and item.get("expected_verdict") == "pass":
            item["expected_verdict"] = "flag"
            item["flag_kind"] = "violation"
            item["is_negative"] = False
            flipped_case_id = str(item.get("case_id", ""))
        mutated.append((item, source))

    report = eval_operators.build_report(mutated)
    metrics = report["metrics"]
    assert metrics.recall < 1.0, "改错期望后 recall 必须掉"
    assert metrics.buckets[eval_operators.BUCKET_FN] >= 1
    assert flipped_case_id in {item.case_id for item in metrics.misjudged}


def test_wrong_flag_kind_is_detected(cases):
    """疑点性质错也要被抓出来（结论对、严重程度错同样会误导收费员）。"""
    mutated = []
    flipped_case_id = ""
    for case, source in cases:
        item = copy.deepcopy(case)
        if (
            not flipped_case_id
            and item.get("expected_verdict") == "flag"
            and item.get("flag_kind") == "violation"
        ):
            item["flag_kind"] = "evidence_missing"
            flipped_case_id = str(item.get("case_id", ""))
        mutated.append((item, source))

    report = eval_operators.build_report(mutated)
    metrics = report["metrics"]
    assert metrics.buckets[eval_operators.BUCKET_FP_KIND] >= 1
    assert flipped_case_id in {item.case_id for item in metrics.misjudged}


def test_outcome_buckets_are_exclusive(cases):
    """每个样例落且只落一个桶（不重不漏）。"""
    report = eval_operators.build_report(cases)
    total = sum(report["metrics"].buckets.values())
    assert total == len(report["outcomes"])


# ---------------------------------------------------------------------------
# 5. 范围外不得误报
# ---------------------------------------------------------------------------


def test_out_of_scope_traps_are_not_claimed_by_any_rule(report):
    traps = report["traps"]
    assert len(traps) == 13, len(traps)
    assert report["covered_traps"] == [], report["covered_traps"]
    for case in traps:
        scenario = str((case.get("input") or {}).get("out_of_scope_rule", ""))
        assert scope_mentions(scenario) == (), scenario
        assert case.get("expected_verdict") == "pass"


def test_scope_check_detects_a_claiming_rule():
    """反向对照：把场景名塞进某条规则的覆盖范围，认领检查必须报出来。"""
    from inpatient_fee_explain.binding import rule_catalog

    original = rule_catalog.RULE_CATALOG["R3"].scope
    try:
        rule_catalog.RULE_CATALOG["R3"] = rule_catalog.RuleEntry(
            rule_id="R3",
            title=rule_catalog.RULE_CATALOG["R3"].title,
            operator=rule_catalog.RULE_CATALOG["R3"].operator,
            decidability=rule_catalog.RULE_CATALOG["R3"].decidability,
            scope="已收主项又单独收取其内涵已包含的项目（含分解住院的稽核）",
            depends_on=rule_catalog.RULE_CATALOG["R3"].depends_on,
        )
        assert "R3" in scope_mentions("分解住院")
    finally:
        rule_catalog.RULE_CATALOG["R3"] = rule_catalog.RuleEntry(
            rule_id="R3",
            title=rule_catalog.RULE_CATALOG["R3"].title,
            operator=rule_catalog.RULE_CATALOG["R3"].operator,
            decidability=rule_catalog.RULE_CATALOG["R3"].decidability,
            scope=original,
            depends_on=rule_catalog.RULE_CATALOG["R3"].depends_on,
        )


# ---------------------------------------------------------------------------
# 6. 报告不落明文住院号
# ---------------------------------------------------------------------------


def test_report_has_no_plaintext_admission_number(written, cases):
    admissions = eval_operators.collect_admissions([case for case, _ in cases])
    assert admissions, "金标准里应该有住院号可供核对"
    blob = written["markdown"] + json.dumps(written["payload"], ensure_ascii=False)
    for number in admissions:
        assert number not in blob, number


# ---------------------------------------------------------------------------
# 7. 规则依据清单
# ---------------------------------------------------------------------------


def test_rule_basis_doc_covers_r1_to_r11(tmp_path):
    out_path = tmp_path / "rule-basis.md"
    exit_code = export_rule_basis.main(["--out", str(out_path)])
    assert exit_code == 0
    text = out_path.read_text(encoding="utf-8")

    for rule_id in RULE_IDS:
        assert f"**{rule_id}**" in text, f"清单缺 {rule_id}"
        entry = RULE_CATALOG[rule_id]
        assert entry.title in text, rule_id
        assert entry.operator in text, rule_id
        assert entry.decidability in text, rule_id
        basis = export_rule_basis.collect_basis(rule_id)
        assert basis["文件"] in text, rule_id
        assert basis["文号"] in text, rule_id
        assert basis["条款"] in text, rule_id


def test_rule_basis_check_passes_without_drift():
    assert export_rule_basis.check_drift() == []


def test_rule_catalog_covers_every_operator_rule():
    """清单里每条有算子的规则，代码里都得登记依据。"""
    for rule_id, entry in RULE_CATALOG.items():
        if not entry.has_operator:
            assert rule_id == "R7"
            continue
        assert rule_id in RULE_BASIS, rule_id


def test_rule_catalog_entries_are_complete():
    for rule_id, entry in RULE_CATALOG.items():
        assert entry.rule_id == rule_id
        assert entry.title.strip(), rule_id
        assert entry.operator.strip(), rule_id
        assert entry.decidability.strip(), rule_id
        assert entry.scope.strip(), rule_id
        assert entry.depends_on.strip(), rule_id


def test_check_drift_detects_a_changed_basis():
    """反向对照：改了算子代码里的依据，必须与金标准的人工标注依据对不上并报漂移。"""
    from inpatient_fee_explain.binding import operators

    original = operators.RULE_BASIS["R1"]
    try:
        operators.RULE_BASIS["R1"] = operators.RuleBasis(
            file=original.file,
            doc_number=original.doc_number,
            clause="（条款被改掉了）",
        )
        drift = export_rule_basis.check_drift()
        assert drift, "依据改了必须报漂移"
        assert any("R1" in item for item in drift)
    finally:
        operators.RULE_BASIS["R1"] = original
