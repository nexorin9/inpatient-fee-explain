#!/usr/bin/env python3
"""规则清单导出：把「每条规则的依据 + 判定算子 + 可判定性」写成 docs/rule-basis.md。

**这份文档是生成的，不是手写的** —— 依据三件套的真源在
``binding/operators.py`` 的 ``RULE_BASIS``，规则含义的真源在
``binding/rule_catalog.py`` 的 ``RULE_CATALOG``。口径改了就重跑本脚本，
文档跟着变；手写的清单迟早和代码对不上，收费员拿着疑点去问医保办就露馅。

导出内容（每条规则六项，缺一项就不算留痕完成）：

1. ``rule_id``；
2. **依据文件**；
3. **文号**；
4. **条款**；
5. **判定算子**；
6. **可判定性**。

另附：金标准覆盖条数与评估结果（从 ``reports/rules-matrix.json`` 读；
没有就写「未评估」）、范围外场景声明、变更留痕须知。

跑法::

    python scripts/export_rule_basis.py
    python scripts/export_rule_basis.py --check     # 只校验，不写文件

退出码：0 = 清单与产品数据一致（写盘成功）；非 0 = 依据漂移或校验失败。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from inpatient_fee_explain.binding.operators import (  # noqa: E402
    CLAUSE_ANCHORS,
    RULE_BASIS,
    basis_matches,
)
from inpatient_fee_explain.binding.rule_catalog import (  # noqa: E402
    RULE_CATALOG,
    RULE_IDS,
)

#: 默认输出路径
DEFAULT_OUT = ROOT / "docs" / "rule-basis.md"

#: 金标准目录（依据漂移的核对基准：产品依据必须与人工标注的依据对得上）
GOLD_DIRS = (
    ROOT / "tests" / "gold" / "operators",
    ROOT / "tests" / "gold" / "operators_supplement",
)

#: R7 的依据（立法依据，没有算子，因此不在 ``RULE_BASIS`` 里）
BASIS_R7 = {
    "文件": "《医疗保障基金使用监督管理条例》（国务院令第 735 号）",
    "文号": "《医疗保障基金使用监督管理条例》（国务院令第 735 号）",
    "条款": "第十七条：参保人员有权要求定点医药机构如实出具费用单据和相关资料",
}

#: 范围外场景声明（与 ``scripts/eval_operators.py`` 第 8 节同一份口径）
OUT_OF_SCOPE_NOTE = (
    "本产品**不判**下列场景：分解住院、挂床住院、串换项目、超目录限定支付范围、"
    "结算清单结构类校验（ICD-10 医保版结构、主诊断 / 主手术操作唯一性、"
    "清单分区互斥、离院方式联动、诊断与性别匹配、名称与代码同时填报）。"
    "这些属住院行为稽核与结算清单质控，**不是费用行归因问题**；"
    "本产品只标依据不足与疑点，不越界定性，医保办与病案室按各自流程处理。"
)


def collect_basis(rule_id: str) -> Dict[str, str]:
    """取一条规则的依据三件套（算子的从 ``RULE_BASIS``，R7 从常量取）。"""
    basis = RULE_BASIS.get(rule_id)
    if basis is not None:
        return basis.as_dict()
    if rule_id == "R7":
        return dict(BASIS_R7)
    return {"文件": "", "文号": "", "条款": ""}


def load_evaluation(path: Path) -> Optional[Dict[str, Any]]:
    """读 ``reports/rules-matrix.json``（没有就返回 None —— 清单不依赖它）。"""
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def render(
    *,
    evaluation: Optional[Dict[str, Any]] = None,
    basis_drift: Sequence[str] = (),
) -> str:
    """把规则清单渲染成 Markdown。"""
    lines: List[str] = []
    add = lines.append

    add("# 规则依据清单 · 住院费用解释系统")
    add("")
    add(
        "> 每条判定规则都能指着依据说话：**依据文件 + 文号 + 条款**三件套，"
        "外加**判定算子**与**可判定性**。收费员拿着疑点去问医保办，"
        "指着条款问为什么，而不是只听到系统说「违规」。"
    )
    add("")
    add(
        "本文件由 `python scripts/export_rule_basis.py` **生成**，"
        "真源在 `src/inpatient_fee_explain/binding/operators.py`（依据三件套）与 "
        "`src/inpatient_fee_explain/binding/rule_catalog.py`（规则含义）；"
        "**不要手改本文件** —— 口径变了改真源，然后重跑脚本。"
    )
    add("")

    add("## 1. 规则清单（R1–R11）")
    add("")
    add(
        "| 规则 | 依据文件 | 文号 | 条款 | 判定算子 | 可判定性 | 依赖的院内资产 |"
    )
    add("|------|----------|------|------|----------|----------|----------------|")
    for rule_id in RULE_IDS:
        entry = RULE_CATALOG[rule_id]
        basis = collect_basis(rule_id)
        add(
            f"| **{rule_id}** {entry.title} | `{basis['文件']}` | {basis['文号']} | "
            f"{basis['条款']} | {entry.operator} | {entry.decidability} | "
            f"{entry.depends_on} |"
        )
    add("")
    if basis_drift:
        add(
            f"**依据漂移告警**：{'、'.join(basis_drift)} —— "
            "产品给出的依据与金标准里人工标注的依据对不上，须先修真源再重新导出。"
        )
    else:
        add(
            "**依据一致性**：清单里的依据三件套与算子代码里的 `RULE_BASIS` 逐条对得上，"
            "且与金标准里人工标注的 `expected_basis` 逐条对得上"
            "（由 `python scripts/export_rule_basis.py --check` 把关）。"
        )
    add("")

    add("## 2. 条款锚点（比对口径）")
    add("")
    add(
        "同一条款在不同案例集里措辞略有出入（§3.3 与 §4 第 6 项都写作"
        "「费用日期不在住院期间」），因此比对依据时按**锚点**判定："
        "锚点对得上就算同一条依据。"
    )
    add("")
    add("| 规则 | 条款锚点 |")
    add("|------|----------|")
    for rule_id in RULE_IDS:
        anchors = CLAUSE_ANCHORS.get(rule_id)
        if not anchors:
            continue
        add(f"| {rule_id} | {' / '.join(anchors)} |")
    add("")

    add("## 3. 可判定性口径（哪些判得了、哪些判不了）")
    add("")
    add("| 可判定性 | 含义 | 落在哪些规则上 |")
    add("|----------|------|----------------|")
    decidable = [rid for rid in RULE_IDS if RULE_CATALOG[rid].decidability.startswith("可判定")]
    semi = [rid for rid in RULE_IDS if RULE_CATALOG[rid].decidability.startswith("半判定")]
    undecidable = [
        rid for rid in RULE_IDS if RULE_CATALOG[rid].decidability.startswith("不可判定")
    ]
    add(
        f"| 可判定 | 依据与数据都在手边，能直接下结论 | {'、'.join(decidable)} |"
    )
    add(
        f"| 半判定 | 依赖院内资产（内涵矩阵、知情同意表单、归集字典），"
        f"资产缺失即输出「不可判定 · 需人工核实」 | {'、'.join(semi)} |"
    )
    add(
        f"| 不可判定 | 立法依据，只确立场景合法性，不产出判定 | {'、'.join(undecidable)} |"
    )
    add("")
    add(
        "**判不了清单**：半判定规则依赖的院内资产尚未接入时，"
        "一律输出「不可判定 · 需人工核实」，**宁可不可判定，不猜**。"
        "矩阵未覆盖的 (项目, 项目) 对、字典未收录的项目码、自费同意表单未接入 —— "
        "这三种情况都不编结论。"
    )
    add("")

    add("## 4. 覆盖范围与「不得误报」")
    add("")
    add("| 规则 | 覆盖范围（只管这一段） |")
    add("|------|------------------------|")
    for rule_id in RULE_IDS:
        add(f"| {rule_id} | {RULE_CATALOG[rule_id].scope} |")
    add("")
    add(OUT_OF_SCOPE_NOTE)
    add("")

    add("## 5. 金标准覆盖与评估结果")
    add("")
    if not evaluation:
        add(
            "尚未产出 `reports/rules-matrix.json` —— 先跑 "
            "`python scripts/eval_operators.py` 再导出本清单。"
        )
        add("")
    else:
        metrics = (evaluation.get("metrics") or {})
        per_rule = metrics.get("per_rule") or {}
        gold = evaluation.get("gold") or {}
        gate = evaluation.get("gate") or {}
        add(
            f"评估集合：冻结集 {gold.get('frozen_count', '—')} 条 + "
            f"补充样例 {gold.get('supplement_count', '—')} 条，"
            f"参与评估 {gold.get('evaluated', '—')} 条；"
            f"范围外误报陷阱 {gold.get('out_of_scope_traps', '—')} 条。"
        )
        add("")
        add(
            f"汇总：precision **{metrics.get('precision', '—')}** / "
            f"recall **{metrics.get('recall', '—')}** / "
            f"依据匹配率 **{metrics.get('basis_rate', '—')}**；"
            f"门槛{'达标' if gate.get('passed') else '**未达标**'}"
            f"（{'；'.join(gate.get('failures') or []) or '无未达标项'}）。"
        )
        add("")
        add("| 规则 | 金标准样例 | 应报疑点 | 实报疑点 | TP | FP | FN | 依据匹配 |")
        add("|------|------------|----------|----------|----|----|----|----------|")
        for rule_id in RULE_IDS:
            bucket = per_rule.get(rule_id)
            if not bucket or not bucket.get("total"):
                add(
                    f"| {rule_id} | 0（立法依据，无算子） | — | — | — | — | — | — |"
                    if not RULE_CATALOG[rule_id].has_operator
                    else f"| {rule_id} | 0 | 0 | 0 | 0 | 0 | 0 | — |"
                )
                continue
            fp = bucket.get("fp_kind", 0) + bucket.get("fp_verdict", 0)
            add(
                f"| {rule_id} | {bucket.get('total', 0)} | "
                f"{bucket.get('expected_flags', 0)} | {bucket.get('predicted_flags', 0)} | "
                f"{bucket.get('tp', 0)} | {fp} | {bucket.get('fn', 0)} | "
                f"{bucket.get('basis_ok', 0)}/{bucket.get('total', 0)} |"
            )
        add("")
        add("逐条明细见 `reports/rules-matrix.md`。")
        add("")

    add("## 6. 变更留痕须知")
    add("")
    add(
        "规则依据变了（换了统筹区口径、物价科确认了内涵关系、清单版本更新），"
        "按下面三步走，**不许静默改** —— 静默改依据等于把「凭什么」丢了："
    )
    add("")
    add(
        "1. 改真源：`binding/operators.py` 的 `RULE_BASIS`（依据三件套）"
        "与 `binding/rule_catalog.py` 的 `RULE_CATALOG`（规则含义）；"
    )
    add(
        "2. 重跑 `python scripts/eval_operators.py` 与 "
        "`python scripts/export_rule_basis.py`（本文件随之更新）；"
    )
    add(
        "3. 在 `progress.txt` 记一行：**依据文件 + 文号 + 条款 + 改了什么 + 谁批的**。"
    )
    add("")

    return "\n".join(lines) + "\n"


def load_gold_cases() -> List[Dict[str, Any]]:
    """读入算子金标准（只读）—— 依据漂移的核对基准。"""
    cases: List[Dict[str, Any]] = []
    for directory in GOLD_DIRS:
        if not directory.exists():
            continue
        for path in sorted(directory.glob("*.json")):
            payload = json.loads(path.read_text(encoding="utf-8"))
            cases.extend(payload.get("cases", []))
    return cases


def check_drift(gold_dirs: Optional[Sequence[Path]] = None) -> List[str]:
    """核对「产品依据」与「金标准里人工标注的依据」是否还对得上。

    **漂移是什么样**：口径改了（换统筹区版本、物价科确认了内涵关系），
    算子代码里的 ``RULE_BASIS`` 跟着改了，但金标准里的 ``expected_basis``
    还是旧的 —— 这时依据卡写出去的条款，与人工标注时依据的条款不是同一条，
    疑点就说不清凭什么。这里逐条把两者对一遍，对不上就报漂移。

    另查两件事：清单里每条规则都得有依据；每条**有算子**的规则都必须在
    ``RULE_BASIS`` 里登记过（漏登记 = 算子没有依据 = 不许上线）。
    """
    drift: List[str] = []

    for rule_id in RULE_IDS:
        entry = RULE_CATALOG[rule_id]
        basis = collect_basis(rule_id)
        if not all(basis.get(key) for key in ("文件", "文号", "条款")):
            drift.append(f"{rule_id}（清单里缺依据三件套）")
        if entry.has_operator and rule_id not in RULE_BASIS:
            drift.append(f"{rule_id}（算子代码里没有登记依据）")

    directories = tuple(gold_dirs) if gold_dirs is not None else GOLD_DIRS
    for directory in directories:
        if not Path(directory).exists():
            continue
        for path in sorted(Path(directory).glob("*.json")):
            payload = json.loads(path.read_text(encoding="utf-8"))
            for case in payload.get("cases", []):
                rule_id = str(case.get("rule_id", ""))
                if not rule_id or rule_id not in RULE_BASIS:
                    continue
                if not basis_matches(rule_id, case.get("expected_basis") or {}):
                    drift.append(
                        f"{rule_id}（与金标准 {case.get('case_id', '?')} 的依据对不上）"
                    )
    return sorted(set(drift))


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="规则依据清单导出")
    parser.add_argument(
        "--out",
        default=str(DEFAULT_OUT),
        help="输出路径（默认 docs/rule-basis.md）",
    )
    parser.add_argument(
        "--evaluation",
        default=str(ROOT / "reports" / "rules-matrix.json"),
        help="算子评估结果路径（默认 reports/rules-matrix.json）",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="只校验依据一致性，不写文件",
    )
    args = parser.parse_args(argv)

    drift = check_drift()
    if drift:
        print(
            "[FAIL] 依据漂移：" + "；".join(drift) + "（先修真源，再重新导出）",
            file=sys.stderr,
        )
        return 1

    evaluation = load_evaluation(Path(args.evaluation))
    text = render(evaluation=evaluation)

    if args.check:
        print("[OK] 依据一致性校验通过（清单与算子代码对得上）")
        return 0

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(text, encoding="utf-8")
    print(f"[OK] 规则依据清单已写入 {out_path}")
    print(
        f"[信息] 覆盖规则 {len(RULE_IDS)} 条"
        f"（{sum(1 for rid in RULE_IDS if RULE_CATALOG[rid].has_operator)} 条有算子，"
        f"{sum(1 for rid in RULE_IDS if not RULE_CATALOG[rid].has_operator)} 条立法依据）"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
