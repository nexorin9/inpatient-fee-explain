"""把人工标注的场景目录编译成冻结的金标准 JSON。

跑法（项目根目录下）::

    python tests/gold/authoring/build_gold.py

**这个脚本只做三件事**，一件判定逻辑都不做：

1. 把人工逐条写下的场景与期望结论摆成 JSON；
2. 给费用行 / 医嘱 / 执行记录编号 HIS 行号（``费用明细!2``、``医嘱!2``、``护理执行!2``）；
3. 把时间统一成带 ``+08:00`` 时区的 ISO 串。

**它不 import 任何产品模块**——`tests/gold/test_gold_standard.py` 会用 AST 扫描强制
这一点。金标准若由判定器生成，就是拿判定器给自己判卷。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from catalog_binding import SCENARIOS  # noqa: E402
from catalog_operators import OPERATOR_CASES  # noqa: E402

GOLD_ROOT = HERE.parent
BINDING_DIR = GOLD_ROOT / "binding"
OPERATORS_DIR = GOLD_ROOT / "operators"

ANNOTATOR_ROLE = "住院收费处收费员"
REVIEWER_ROLE = "住院收费处收费组长"
ARBITRATION = "初标与复核结论不一致时，由住院收费处收费组长仲裁；仲裁结论即本条期望，不得事后改写"
PROVENANCE = "手工构造场景（按院内导出字段形态），非院内真实导出；期望判定由人工逐条撰写"


def _ts(value: str) -> str:
    """``2026-03-12 09:20`` → ``2026-03-12 09:20:00+08:00``。"""
    value = value.strip()
    if value.endswith("+08:00"):
        return value
    if len(value) == 16:
        value = value + ":00"
    return value + "+08:00"


def _build_scenario(scenario) -> dict:
    admission = scenario.admission
    fee_rows = {fee.fee_line_id: idx + 2 for idx, fee in enumerate(scenario.fees)}
    order_rows = {order.order_no: idx + 2 for idx, order in enumerate(scenario.orders)}
    exec_rows = {exe.execution_no: idx + 2 for idx, exe in enumerate(scenario.execs)}

    cases = []
    for case in scenario.cases:
        fee = next(f for f in scenario.fees if f.fee_line_id == case.fee)
        orders = [next(o for o in scenario.orders if o.order_no == no) for no in case.orders]
        execs = [next(e for e in scenario.execs if e.execution_no == en) for en in case.execs]

        binding = dict(case.binding)
        binding["layers"] = list(binding["layers"])
        binding["candidates"] = list(binding["candidates"])

        cases.append(
            {
                "case_id": case.cid,
                "dataset": "G1-binding",
                "scenario_id": scenario.sid,
                "category": scenario.category,
                "expected_verdict": case.verdict,
                "expected_basis": case.basis,
                "expected_binding": binding,
                "is_negative": case.is_negative,
                "input": {
                    "admission": {
                        "admission_no": admission.admission_no,
                        "admit_time": _ts(admission.admit_time),
                        "discharge_time": _ts(admission.discharge_time),
                        "dept": admission.dept,
                    },
                    "fee_line": {
                        "fee_line_id": fee.fee_line_id,
                        "admission_no": fee.admission_no,
                        "item_code": fee.item_code,
                        "item_name": fee.item_name,
                        "amount": fee.amount,
                        "charge_type": fee.charge_type,
                        "occurred_at": _ts(fee.occurred_at),
                        "category_14": fee.category_14,
                        "order_no": fee.order_no,
                        "source_row_ref": f"费用明细!{fee_rows[fee.fee_line_id]}",
                    },
                    "orders": [
                        {
                            "order_no": o.order_no,
                            "admission_no": o.admission_no,
                            "item_code": o.item_code,
                            "order_content": o.order_content,
                            "order_time": _ts(o.order_time),
                            "order_dept": o.order_dept,
                            "order_doctor": o.order_doctor,
                            "order_status": o.order_status,
                            "source_row_ref": f"医嘱!{order_rows[o.order_no]}",
                        }
                        for o in orders
                    ],
                    "executions": [
                        {
                            "execution_no": e.execution_no,
                            "order_no": e.order_no,
                            "exec_time": _ts(e.exec_time),
                            "exec_nurse": e.exec_nurse,
                            "exec_dept": e.exec_dept,
                            "exec_result": e.exec_result,
                            "source_row_ref": f"护理执行!{exec_rows[e.execution_no]}",
                        }
                        for e in execs
                    ],
                },
                "annotation": {
                    "note": case.note,
                    "annotator_role": ANNOTATOR_ROLE,
                    "reviewer_role": REVIEWER_ROLE,
                    "arbitration": ARBITRATION,
                    "source": PROVENANCE,
                    "scenario_title": scenario.title,
                },
            }
        )

    return {
        "dataset": "G1-binding",
        "scenario_id": scenario.sid,
        "title": scenario.title,
        "category": scenario.category,
        "case_count": len(cases),
        "cases": cases,
    }


def _build_operator_case(case) -> dict:
    return {
        "case_id": case.cid,
        "dataset": "G2-operators",
        "rule_id": case.rule_id,
        "category": case.category,
        "expected_verdict": case.verdict,
        "flag_kind": case.flag_kind,
        "expected_basis": dict(case.basis),
        "reason": case.reason,
        "is_negative": case.is_negative,
        "input": case.input,
        "annotation": {
            "note": case.annotation,
            "annotator_role": ANNOTATOR_ROLE,
            "reviewer_role": REVIEWER_ROLE,
            "arbitration": ARBITRATION,
            "source": (
                "复用 domain/cases 官方案例集并人工映射"
                if case.source_case_id
                else "依据官方口径手工补足（官方案例集未覆盖该算子）"
            ),
            "source_case_id": case.source_case_id,
        },
    }


def main() -> int:
    BINDING_DIR.mkdir(parents=True, exist_ok=True)
    OPERATORS_DIR.mkdir(parents=True, exist_ok=True)

    total_g1 = 0
    for scenario in SCENARIOS:
        payload = _build_scenario(scenario)
        total_g1 += payload["case_count"]
        out = BINDING_DIR / f"{scenario.sid}.json"
        out.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"写入 {out.name}：{payload['case_count']} 条（{scenario.title}）")

    from_domain = [_build_operator_case(c) for c in OPERATOR_CASES if c.source_case_id]
    added = [_build_operator_case(c) for c in OPERATOR_CASES if not c.source_case_id]

    for name, cases, note in (
        ("g2-domain-cases.json", from_domain, "复用 domain/cases 官方案例集，人工映射到本产品算子口径"),
        ("g2-added-cases.json", added, "依据官方口径手工补足的算子案例"),
    ):
        payload = {
            "dataset": "G2-operators",
            "title": note,
            "case_count": len(cases),
            "cases": cases,
        }
        out = OPERATORS_DIR / name
        out.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        print(f"写入 {out.name}：{len(cases)} 条（{note}）")

    print(f"合计：G1 {total_g1} 条，G2 {len(OPERATOR_CASES)} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
