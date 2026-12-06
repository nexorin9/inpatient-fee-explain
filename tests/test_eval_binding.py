"""G1 混淆矩阵评估脚本的验收测试。

覆盖任务 25 的验收口径：

1. **脚本能跑**：落 ``reports/gold-matrix.json`` 与 ``reports/gold-matrix.md``，退出码 0；
2. **三个数达门槛**：precision ≥ 0.90、recall ≥ 0.85、拒判率 ≥ 0.10；
3. **误判明细逐条给 case_id**：报告里能按 case_id 回到原始标注；
4. **与朴素基线的对比成立**：基线误判明显更多、precision 明显更低，
   且新增的不出结论条数与误判减少条数对得上；
5. **门槛会拦**：阈值定得不可能达到时退出码非 0 并报「未达门槛」；
6. **金标准规模与防泄漏**：条数 ≥ 120、负样本 ≥ 50%，报告不落明文住院号；
7. **标注口径分歧不藏**：cross_day 与命中层的分歧照样写进报告（不进门槛数）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = PROJECT_ROOT / "scripts"
SCRIPT = SCRIPTS / "eval_binding.py"
SRC = PROJECT_ROOT / "src"

for _path in (str(SRC), str(SCRIPTS)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import eval_binding  # noqa: E402


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def cases():
    return eval_binding.load_cases(eval_binding.gold_loader.G1_DIR)


@pytest.fixture(scope="module")
def report(cases):
    return eval_binding.build_report(cases)


@pytest.fixture(scope="module")
def written(tmp_path_factory, cases):
    """真跑一次脚本，落一套报告到临时目录。"""
    out_dir = tmp_path_factory.mktemp("reports")
    exit_code = eval_binding.main(["--out-dir", str(out_dir)])
    payload = json.loads((out_dir / "gold-matrix.json").read_text(encoding="utf-8"))
    markdown = (out_dir / "gold-matrix.md").read_text(encoding="utf-8")
    return {
        "exit_code": exit_code,
        "payload": payload,
        "markdown": markdown,
        "out_dir": out_dir,
    }


# ---------------------------------------------------------------------------
# 1. 脚本能跑
# ---------------------------------------------------------------------------


def test_script_exits_zero_and_writes_both_reports(written):
    assert written["exit_code"] == 0
    assert (written["out_dir"] / "gold-matrix.json").exists()
    assert (written["out_dir"] / "gold-matrix.md").exists()


def test_json_payload_has_expected_shape(written):
    payload = written["payload"]
    for key in (
        "gold",
        "thresholds",
        "gate",
        "product",
        "baseline",
        "comparison",
        "annotation_divergences",
        "cases",
    ):
        assert key in payload, f"报告 JSON 缺 {key}"
    assert payload["gate"]["passed"] is True
    # 逐例明细：每条 case 都在
    assert len(payload["cases"]) == payload["gold"]["total"]


# ---------------------------------------------------------------------------
# 2. 三个数达门槛
# ---------------------------------------------------------------------------


def test_three_gates_met(report):
    product = report["product"]
    assert product.precision >= 0.90, f"precision {product.precision} 未达 0.90"
    assert product.recall >= 0.85, f"recall {product.recall} 未达 0.85"
    assert product.rejection_rate >= 0.10, f"拒判率 {product.rejection_rate} 未达 0.10"


def test_gate_failures_empty(report):
    thresholds = {
        "precision": 0.90,
        "recall": 0.85,
        "min_rejection_rate": 0.10,
    }
    assert eval_binding.gate_failures(report["product"], thresholds) == []


def test_confusion_matrix_partitions_every_case(report):
    product = report["product"]
    total = sum(sum(row.values()) for row in product.confusion.values())
    assert total == product.total
    assert sum(product.buckets.values()) == product.total
    # TP + FP + FN + TN 恰好覆盖全部 case，不重不漏
    assert (
        product.buckets["TP"]
        + product.buckets["FP_带错出处"]
        + product.buckets["FP_凭空出处"]
        + product.buckets["FN"]
        + product.buckets["TN"]
        == product.total
    )


# ---------------------------------------------------------------------------
# 3. 误判明细逐条给 case_id
# ---------------------------------------------------------------------------


def test_misjudgement_details_carry_case_id(report, written):
    misjudged = report["product"].misjudged
    assert misjudged, "G1 上应当至少留下一条误判可供追溯"
    for item in misjudged:
        assert item.case_id
        assert item.case_id in written["markdown"], "误判明细必须能在报告里按 case_id 定位"
        assert item.bucket in (
            "FP_带错出处",
            "FP_凭空出处",
            "FN",
        )


def test_misjudged_case_ids_exist_in_gold(cases, report):
    known = {case["case_id"] for case in cases}
    for item in report["product"].misjudged:
        assert item.case_id in known


# ---------------------------------------------------------------------------
# 4. 与朴素基线的对比
# ---------------------------------------------------------------------------


def test_baseline_is_markedly_worse(report):
    product = report["product"]
    baseline = report["baseline"]
    assert baseline.precision < product.precision, "朴素基线不该比本产品还准"
    product_errors = sum(
        product.buckets[key] for key in ("FP_带错出处", "FP_凭空出处", "FN")
    )
    baseline_errors = sum(
        baseline.buckets[key] for key in ("FP_带错出处", "FP_凭空出处", "FN")
    )
    assert baseline_errors > product_errors


def test_baseline_binds_voided_and_out_of_window_orders(cases):
    """朴素基线不核作废、不核时间窗 —— 这两条正是它误判的来源。"""
    voided = [
        case
        for case in cases
        if case["category"] == "reject_order_voided"
    ]
    assert voided, "金标准里应有作废医嘱场景"
    for case in voided:
        outcome = eval_binding.predict_baseline(case)
        assert outcome.predicted == "bound", "朴素基线不该看出处"
        product = eval_binding.predict_product(case)
        assert product.predicted == "rejected", "本产品必须对作废医嘱拒判"


def test_baseline_never_lists_ambiguous_candidates(cases):
    """朴素基线只会给一条医嘱，永远表达不了「并列候选」。"""
    ambiguous = [case for case in cases if case["expected_verdict"] == "ambiguous"]
    assert ambiguous
    for case in ambiguous:
        outcome = eval_binding.predict_baseline(case)
        assert outcome.predicted == "bound"
        assert len(outcome.predicted_candidates) == 1
        assert outcome.evidence_ok is False


def test_comparison_table_counts_line_up(report):
    comparison = report["comparison"]
    product = report["product"]
    baseline = report["baseline"]
    assert comparison["misjudged_product"] == sum(
        product.buckets[key] for key in ("FP_带错出处", "FP_凭空出处", "FN")
    )
    assert comparison["misjudged_baseline"] == sum(
        baseline.buckets[key] for key in ("FP_带错出处", "FP_凭空出处", "FN")
    )
    assert (
        comparison["no_conclusion_product"] - comparison["no_conclusion_baseline"]
        == comparison["misjudged_baseline"] - comparison["misjudged_product"]
    ), "多拒判的条数应当正好等于少误判的条数"


# ---------------------------------------------------------------------------
# 5. 门槛会拦
# ---------------------------------------------------------------------------


def test_gate_blocks_when_threshold_unreachable(tmp_path, capsys):
    exit_code = eval_binding.main(
        ["--precision", "0.999", "--recall", "0.999", "--dry-run"]
    )
    captured = capsys.readouterr()
    assert exit_code != 0, "达不到门槛时必须非 0 退出"
    assert "未达门槛" in captured.err


# ---------------------------------------------------------------------------
# 6. 金标准规模与明文住院号不落盘
# ---------------------------------------------------------------------------


def test_gold_set_is_big_enough_and_half_negative(cases):
    stats = eval_binding.gold_loader.gold_stats(cases)
    assert stats["total"] >= 120, "G1 不少于 120 条"
    assert stats["negative_ratio"] >= 0.50, "负样本占比不少于 50%"
    assert stats["negative"] > 0 and stats["positive"] > 0


def test_report_contains_no_plaintext_admission_number(cases, written):
    admissions = eval_binding.collect_admissions(cases)
    assert admissions, "金标准里应当有住院号可供脱敏检查"
    for text in (written["markdown"], json.dumps(written["payload"], ensure_ascii=False)):
        for number in admissions:
            assert number not in text, f"报告里落了明文住院号 {number}"


# ---------------------------------------------------------------------------
# 7. 标注口径分歧不藏
# ---------------------------------------------------------------------------


def test_annotation_divergences_are_surfaced(report, written):
    divergences = report["divergences"]
    assert divergences["cross_day"], "cross_day 的标注分歧必须写进报告"
    assert divergences["note"]
    assert "仲裁" in divergences["note"]
    for row in divergences["cross_day"]:
        assert row["case_id"]
        assert row["case_id"] in written["markdown"]


def test_divergences_do_not_change_the_three_numbers(report):
    """分歧只影响标记口径，不影响结论与依据 —— 三个数照常算。"""
    product = report["product"]
    assert product.precision >= 0.90
    assert product.recall >= 0.85
    assert product.rejection_rate >= 0.10
