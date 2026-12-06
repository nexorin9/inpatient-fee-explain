# 金标准夹具（G1 绑定 / G2 算子）

> 这一目录是「凭什么说它判得对」的答案。判定内核、算子、评估脚本都以这里的期望结论为准；
> 这里的结论**不来自任何产品代码**。

---

## 1. 两套金标准

| 集合 | 位置 | 规模 | 负样本 | 测什么 |
|------|------|------|--------|--------|
| **G1 绑定金标准** | `binding/*.json`（按住院场景一个文件） | **129 条**（正 63 / 负 66，负样本占 **51.2%**） | 66 条 | 一笔费用行**能不能讲清楚、讲给谁听** |
| **G2 算子金标准** | `operators/*.json` | **33 条**（复用官方案例 18 + 手工补足 15） | 25 条 | 判定算子**该不该出疑点、出什么级别的疑点** |
| **G2 算子补充样例** | `operators_supplement/*.json` | **17 条**（任务 29 补足） | 13 条 | 每条算子缺失的**边界与降级路径**（缺登记 / 矩阵不可用 / 表单已接入查无记录 …） |

> **冻结集 vs 补充集**：`operators/` 是**冻结集**，从建立起一个字未改；
> `operators_supplement/` 是**补充集**，任务 29 为了让「逐算子 precision / recall」
> 算得出来而补的（冻结集里每条算子只有 1–4 条，单独算比率没有意义）。
> 两者分开存放、分开标注，**期望结论都是逐条手写**（同第 7 节的防泄漏纪律）。

跑法：

```bash
pytest tests/gold/ -q          # 机检：规模、格式自洽、覆盖度、防泄漏、冻结一致
python tests/gold/authoring/build_gold.py   # 重新编译冻结 JSON（标注目录改了才需要跑）
```

---

## 2. 来源声明（务必读，别误读成"真实医院数据"）

**本轮院内脱敏导出不可得**——项目未与任何院内系统对接，也没有拿到院内脱敏导出件。因此：

* **G1 不是院内真实导出**，而是**按院内导出字段形态手工构造的场景标注集**：
  每个场景是一次住院导出的实体池（费用行 / 医嘱 / 护理执行），每条 case 是收费员对其中
  **一笔费用行**的独立标注。
* **G2 有一半是真官方案例**：`domain/cases/fraud_review_cases.json`（10 条）与
  `domain/cases/settlement_qc_cases.json`（8 条）**原样复用**，逐条人工映射到本产品的
  算子编号；另一半是按同一依据手工补足的 15 条。
* 项目里的**合成语料只作压力集与演示输入，不作金标准**——见任务 19 的 `tests/stress/`。

**院内真实导出到位后**：按本目录同一 schema 替换 `binding/*.json` 与 `operators/*.json`
即可，评估脚本（任务 25 / 29）无需改动。替换时保留 `case_id / expected_verdict /
expected_basis / expected_binding / is_negative` 五个字段的语义即可。

---

## 3. 标注人角色与分歧仲裁

| 角色 | 职责 | 对应目录字段 |
|------|------|--------------|
| **住院收费处收费员** | 初标：逐条判断这笔费用能否回溯、依据是哪个医嘱与执行记录 | `annotation.annotator_role` |
| **住院收费处收费组长** | 复核与仲裁：初标与复核不一致时由组长定夺 | `annotation.reviewer_role` |

**仲裁规则**：初标与复核结论不一致时，由收费组长仲裁；**仲裁结论即本条期望，不得事后改写**。
若事后发现某条期望确有问题，应新增一条修正样例并在 `progress.txt` 记明依据，而不是静默改动
原期望（冻结 JSON 与标注目录不一致时，`test_gold_frozen_json_matches_catalog` 会直接失败）。

---

## 4. 判定口径

### G1：绑定结论三终态

| 结论 | 含义 | 什么时候用 |
|------|------|------------|
| `bound` | **唯一可辩护**：能指到一条医嘱（必要时一条执行记录），四层都过 | 收费员能一句话讲清楚 |
| `ambiguous` | **多解并列**：四层过后仍有并列候选，**须人工指定** | 系统列出候选交人挑，**绝不自动取第一条** |
| `rejected` | **无依据**：查无医嘱 / 医嘱已作废 / 越期 / 口径冲突 / 跨住院 | 系统只说"讲不清"，不给出处 |

**负样本的定义**：`is_negative = (expected_verdict != "bound")`。歧义与拒判都是负样本——
「该拒判而没拒」比「绑错了」更危险。

**四层判据**（与产品侧 `binding/binder.py` 一一对应）：

1. **精确键** —— 费用行带医嘱号就直连；没带就退回"同住院 + 同项目码"取候选；
2. **时间窗** —— 费用发生时间须落在医嘱开立之后、7 天计费窗口内；
3. **计费方式** —— 按次 / 按日 / 按量，费用行与医嘱内容判出的口径须一致；
4. **执行人** —— 执行科室与开立科室一致（送检与手术类医嘱的开立科室即执行科室）。

**跨自然日执行不构成拒判理由**，只打 `cross_day` 标记——这是本产品与"一看到跨日就报错"的
关键差别，G1 里同时有「跨日 + 在窗口内 → 放行」与「跨日 + 超窗口 → 拒判」两类样例。

### G2：算子结论三终态

| 结论 | 含义 |
|------|------|
| `flag` | 算子**应产出疑点**（`flag_kind` 区分 `violation` 明确违规疑点 / `evidence_missing` 依据不足需人工核实） |
| `pass` | 算子**应判定通过 / 不构成疑点**（含"不在本产品覆盖范围"的场景） |
| `undecidable` | 依赖院内资产而未接入（内涵矩阵、知情同意表单、归集字典），输出**「不可判定 · 需人工核实」** |

**`evidence_missing` 不是违规**：有医嘱没执行记录、查无医嘱这类情况，本产品只标依据不足，
违规定性交给人做。这条口径差异在 G2 里显式标出来，不留给实现阶段临场决定。

---

## 5. 格式说明

### G1 case

```json
{
  "case_id": "G1-P-001",
  "dataset": "G1-binding",
  "scenario_id": "SC-01",
  "category": "bind_exact_order_with_execution",
  "expected_verdict": "bound",
  "expected_basis": "费用行直接带医嘱号；……",
  "expected_binding": {
    "order_no": "O20260312001",
    "execution_no": "E20260312001",
    "cross_day": false,
    "charge_type_inferred": false,
    "layers": ["精确键", "时间窗", "计费方式", "执行人"],
    "exact_key": "医嘱号",
    "candidates": []
  },
  "is_negative": false,
  "input": {
    "admission": {"admission_no": "...", "admit_time": "2026-03-12 00:00:00+08:00",
                   "discharge_time": "2026-03-20 00:00:00+08:00", "dept": "呼吸内科"},
    "fee_line": {"fee_line_id": "F001", "admission_no": "...", "item_code": "0301001",
                 "item_name": "静脉输液（含药物配置）", "amount": "12.50", "charge_type": "按次",
                 "occurred_at": "2026-03-12 09:20:00+08:00", "category_14": "11",
                 "order_no": "O20260312001", "source_row_ref": "费用明细!2"},
    "orders": [{"order_no": "...", "order_content": "...", "order_time": "...+08:00",
                "order_dept": "...", "order_doctor": "...", "order_status": "有效",
                "source_row_ref": "医嘱!2"}],
    "executions": [{"execution_no": "...", "order_no": "...", "exec_time": "...+08:00",
                    "exec_nurse": "...", "exec_dept": "...", "exec_result": "完成",
                    "source_row_ref": "护理执行!2"}]
  },
  "annotation": {"note": "...", "annotator_role": "住院收费处收费员",
                 "reviewer_role": "住院收费处收费组长", "arbitration": "...",
                 "source": "...", "scenario_title": "..."}
}
```

* `source_row_ref` 是**HIS 行号**（`费用明细!2` / `医嘱!2` / `护理执行!2`）——依据卡上每个出处
  都要能点回原文行，缺了就等于没有依据。
* 时间统一 `+08:00` 时区；金额用字符串（避免浮点误差）。
* `expected_basis` 写**业务口径**（「执行科室与开立科室一致」），不写行号——行号由编译脚本
  统一编号，避免人工标注里混进生成物。

### G2 case

```json
{
  "case_id": "G2-FRAUD-004",
  "dataset": "G2-operators",
  "rule_id": "R2",
  "category": "per_day_over_stay",
  "expected_verdict": "flag",
  "flag_kind": "violation",
  "expected_basis": {"文件": "domain/rules/医保违规负面清单.md",
                     "文号": "《医疗保障基金使用监督管理条例》（国务院令第 735 号）",
                     "条款": "§3.3 超标准收费……"},
  "reason": "按日计费 12 天，实际住院 9 天——超计 3 天",
  "is_negative": false,
  "input": {"admission": {...}, "per_day_items": [...]},
  "annotation": {"note": "...", "source_case_id": "fraud-004"}
}
```

**每条 G2 案例都必须带「文件 + 文号 + 条款」三件套**——没有依据的规则不进金标准，
也不进产品算子。

---

## 6. 负样本覆盖（六类，spec.md §4 要求）

| 类别 | 场景 | 条数 |
|------|------|------|
| `reject_no_matching_order` | 无对应医嘱 | 8 |
| `reject_order_voided` | 医嘱已作废 | 8 |
| `reject_out_of_stay` | 费用日期越出住院期间 | 8 |
| `reject_per_day_over_stay` | 按日计费天数超出住院天数 | 8 |
| `reject_ambiguous_multi_order` | 同项目多医嘱歧义 | 8 |
| `reject_out_of_window` | 跨日执行但费用超出计费窗口 | 7 |
| `reject_charge_type_conflict` | 费用与医嘱计费方式冲突 | 7 |
| `reject_dept_mismatch` | 执行科室与开立科室不一致 | 7 |
| `reject_cross_admission` | 跨住院串行 | 5 |

正样本覆盖：医嘱号直连、按项目码回退匹配、按日项目连续多日、跨自然日执行、计费方式按目录
推断、生僻字项目名、依据不完整（无执行记录）、手术与麻醉多笔各自绑定。

---

## 7. 防泄漏（本目录最重要的一条纪律）

**金标准不得由判定器或规则生成器产出**——用绑定器造样本、再拿绑定器去判自己造的样本，
必然全过，这种"金标准"证明不了任何事。

因此：

1. `authoring/` 下的标注脚本**只做三件事**：摆字段、编 HIS 行号、统一时间格式；
   **不含任何"根据输入特征推导期望结论"的代码**。
2. `authoring/` 与 `loader.py` **不得 import 任何 `inpatient_fee_explain.*` 模块**——
   由 `tests/gold/test_gold_standard.py::test_gold_authoring_does_not_import_product_judgement`
   用 AST 扫描强制，import 了就直接失败。
3. 期望结论（`expected_verdict` / `expected_basis` / `expected_binding`）**逐条手写**，
   编译器不做任何推断。
4. 冻结 JSON 与标注目录必须逐字一致，由
   `test_gold_frozen_json_matches_catalog` 把关——**手改金标准会被机检拦下**。
5. `operators_supplement/` 是**纯 JSON**（没有可执行的生成器），期望结论同样逐条手写；
   `tests/test_eval_operators.py` 的防泄漏用例会把这一条守住。

---

## 8. 评估门槛（下游任务用）

| 集合 | 指标 | 门槛 | 出处 |
|------|------|------|------|
| G1 绑定 | precision | ≥ 0.90 | spec.md §4 |
| G1 绑定 | recall | ≥ 0.85 | spec.md §4 |
| G1 绑定 | 拒判率 | ≥ 0.10 | spec.md §4（歧义必须拒判） |
| G2 算子 | precision | ≥ 0.90 | spec.md §4 |
| G2 算子 | recall | ≥ 0.85 | spec.md §4 |

precision 门槛高于 recall，因为**依据卡带错出处比没有出处更糟**。

评估脚本（任务 25 / 29）比较产品结论与本目录期望时，必须先过
`loader.normalize_verdict()`：产品侧 `unbound` 对应金标准 `rejected`，这是两者之间**唯一**
的映射点。

---

## 9. 已知偏差与后续工作

* **G1 非院内真实导出**：场景按院内口径构造，可能漏掉真实导出里更脏的形态。院内导出到位后
  优先替换 `SC-20`～`SC-28`（负样本）——真实数据里的脏行与口径冲突比构造场景更杂。
* **G2 只覆盖 R1～R11**：官方案例集里的分解住院、挂床住院、串换项目、超目录限定支付范围、
  结算清单结构类校验都**明确标为覆盖范围外**（`out_of_scope_rule`），并作为**误报陷阱**留在
  集合里——本产品不得对这些场景误报。
* **口径分界**：本产品只标依据不足，不下违规定性；违规定性仍属医保稽核职责。
