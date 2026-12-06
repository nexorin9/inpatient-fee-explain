# G1 绑定金标准 · 混淆矩阵与基线对比

> 本产品 precision **0.955** / recall **1.000** / 拒判率 **0.488**；朴素匹配基线 precision **0.534** / recall **1.000** / 拒判率 **0.085**。三个门槛（precision ≥ 0.90、recall ≥ 0.85、拒判率 ≥ 0.10）**全部达标**。

本报告回答「凭什么说它判得对」：判定 truth 是 **人工标注的金标准**（`tests/gold/binding/`），不是绑定器自己造的样本，也不是合成语料。

## 1. 金标准规模与来源

| 项 | 值 |
|----|----|
| 数据集 | G1-binding（`tests/gold/binding/`） |
| 条数 | 129 |
| 正样本（期望 bound） | 63 |
| 负样本（期望 ambiguous / rejected） | 66 （占 51.2%，门槛 ≥ 50%） |
| 标注方式 | 住院收费处收费员初标 + 收费组长复核，分歧由组长仲裁 |
| 防泄漏 | 金标准不由绑定器或规则生成器产出；`tests/gold/authoring/` 与 `tests/gold/loader.py` 不 import 任何产品模块（AST 扫描强制） |
| 期望分布 | bound 63、rejected 58、ambiguous 8 |

## 2. 指标口径

| 指标 | 定义 |
|------|------|
| 正类 | `bound`（产品给出「有依据可解释」） |
| TP | 期望 bound、实际 bound，且选中的医嘱号与期望一致 |
| FP | 实际 bound 但站不住：期望本非 bound（凭空出处），或期望是 bound 却选错医嘱（带错出处） |
| FN | 期望 bound 却没进 TP（实际是歧义/拒判，或依据选错） |
| precision | TP /（TP + FP）——门槛 0.90 |
| recall | TP /（TP + FN）——门槛 0.85 |
| 拒判率 | （ambiguous + rejected）/ 总条数——门槛 ≥ 0.10 |

precision 门槛高于 recall：**依据卡带错出处比没有出处更糟**。错出处会让收费员拿着一条错的医嘱去跟家属解释，事后没人说得清错在哪；没有出处只是「查不到」，还能继续查。

## 3. 混淆矩阵（期望 × 实际）

### 3.1 本产品

| 期望 ＼ 实际 | bound | ambiguous | rejected | 合计 |
|----------------|-------|-----------|----------|------|
| **bound** | 63 | 0 | 0 | 63 |
| **ambiguous** | 0 | 8 | 0 | 8 |
| **rejected** | 3 | 0 | 55 | 58 |

### 3.2 朴素匹配基线（按项目码取首条，不消歧 / 不核时间窗 / 不核执行人）

| 期望 ＼ 实际 | bound | ambiguous | rejected | 合计 |
|----------------|-------|-----------|----------|------|
| **bound** | 63 | 0 | 0 | 63 |
| **ambiguous** | 8 | 0 | 0 | 8 |
| **rejected** | 47 | 0 | 11 | 58 |

## 4. 门槛

| 指标 | 本产品 | 门槛 | 是否达标 | 朴素基线 |
|------|--------|------|----------|----------|
| precision | 0.955 | ≥ 0.90 | 达标 | 0.534 |
| recall | 1.000 | ≥ 0.85 | 达标 | 1.000 |
| 拒判率 | 0.488 | ≥ 0.10 | 达标 | 0.085 |

补充指标（不设门槛，用于看清差距在哪）：

| 指标 | 本产品 | 朴素基线 |
|------|--------|----------|
| 结论一致率 | 0.977 | 0.574 |
| 完全正确率（结论一致且依据站得住） | 0.977 | 0.574 |
| 歧义率 | 0.062 | 0.000 |
| 无依据率 | 0.426 | 0.085 |
| 逐类 recall（bound） | 1.000 | 1.000 |
| 逐类 recall（ambiguous） | 1.000 | 0.000 |
| 逐类 recall（rejected） | 0.948 | 0.190 |

## 5. 与朴素匹配基线对比

| 对比项 | 本产品 | 朴素基线 | 差值 |
|--------|--------|----------|------|
| 误判条数（FP + FN） | 3 | 55 | **减少 52 条** |
| 不出结论条数（歧义 + 无依据） | 63 | 11 | 新增 52 条 |
| precision | 0.955 | 0.534 | +0.421 |
| recall | 1.000 | 1.000 | +0.000 |

**怎么读这张表**：朴素基线对 129 条费用里的 118 条都硬凑了一条出处（其中 55 条本不该有出处），误判 55 条；本产品宁可拒判（63 条不出结论，比基线多 52 条），把误判压到 3 条。**这正是产品设计要的取舍** —— 依据卡带错出处比没有出处更糟。

## 5.1 逐场景表现（本产品）

| 场景 | 条数 | 结论一致 | 依据站得住 | 期望结论 | 实际结论 |
|------|------|----------|------------|----------|----------|
| bind_exact_order_with_execution | 37 | 37 | 37 | bound 37 | bound 37 |
| bind_per_day_by_item_code | 16 | 16 | 16 | bound 16 | bound 16 |
| bind_charge_type_inferred | 5 | 5 | 5 | bound 5 | bound 5 |
| bind_without_execution | 5 | 5 | 5 | bound 5 | bound 5 |
| reject_no_matching_order | 8 | 8 | 8 | rejected 8 | rejected 8 |
| reject_order_voided | 8 | 8 | 8 | rejected 8 | rejected 8 |
| reject_out_of_stay | 8 | 8 | 8 | rejected 8 | rejected 8 |
| reject_per_day_over_stay | 8 | 5 | 5 | rejected 8 | bound 3、rejected 5 |
| reject_ambiguous_multi_order | 8 | 8 | 8 | ambiguous 8 | ambiguous 8 |
| reject_out_of_window | 7 | 7 | 7 | rejected 7 | rejected 7 |
| reject_charge_type_conflict | 7 | 7 | 7 | rejected 7 | rejected 7 |
| reject_dept_mismatch | 7 | 7 | 7 | rejected 7 | rejected 7 |
| reject_cross_admission | 5 | 5 | 5 | rejected 5 | rejected 5 |

## 6. 误判明细

| case_id | 场景 | 期望 | 实际 | 落桶 | HIS 行号 | 说明 |
|---------|------|------|------|------|----------|------|
| G1-N-025 | reject_per_day_over_stay | rejected | bound | FP_凭空出处 | 费用明细!2 / 医嘱!2 / 护理执行!2 | 该期望由判定算子 R2（按日计费天数 > 实际住院天数）承担，属任务 26 的口径；绑定层只判「依据能否回溯」，跨行聚合判断不在本层 |
| G1-N-026 | reject_per_day_over_stay | rejected | bound | FP_凭空出处 | 费用明细!3 / 医嘱!3 / 护理执行!3 | 该期望由判定算子 R2（按日计费天数 > 实际住院天数）承担，属任务 26 的口径；绑定层只判「依据能否回溯」，跨行聚合判断不在本层 |
| G1-N-030 | reject_per_day_over_stay | rejected | bound | FP_凭空出处 | 费用明细!7 / 医嘱!5 / 护理执行!5 | 该期望由判定算子 R2（按日计费天数 > 实际住院天数）承担，属任务 26 的口径；绑定层只判「依据能否回溯」，跨行聚合判断不在本层 |

**逐条归因**：上表每条都给出 case_id，可回到 `tests/gold/binding/` 按场景文件定位原始标注。

## 7. 标注口径分歧（已知噪声，不进上面的三个数）

cross_day 的标注在 G1 内部自相矛盾：G1-P-003（执行与开立跨自然日）期望 True，而结构同构的 G1-P-027（执行与开立同样跨自然日）期望 False —— 两条只有期望不同。产品侧按任务书口径取「执行时间晚于开立时间跨自然日」，故与其中 8 条标注不一致。该属性须由收费组长在下一轮标注仲裁中统一口径后才能进指标；它不影响结论（bound）与依据（医嘱号），因此不进本报告的三个门槛数。

`cross_day` 标记与标注不一致 **8 条**（结论与依据均正确，仅标记口径不同）：

| case_id | 场景 | 标注期望 | 产品标记 | HIS 行号 |
|---------|------|----------|----------|----------|
| G1-P-005 | bind_exact_order_with_execution | False | True | 医嘱!3 |
| G1-P-016 | bind_exact_order_with_execution | False | True | 医嘱!2 |
| G1-P-027 | bind_charge_type_inferred | False | True | 医嘱!2 |
| G1-P-028 | bind_charge_type_inferred | False | True | 医嘱!2 |
| G1-P-030 | bind_charge_type_inferred | False | True | 医嘱!2 |
| G1-P-044 | bind_exact_order_with_execution | False | True | 医嘱!3 |
| G1-P-046 | bind_exact_order_with_execution | False | True | 医嘱!2 |
| G1-P-048 | bind_exact_order_with_execution | False | True | 医嘱!2 |

命中层标注不一致 **1 条**：

| case_id | 场景 | 标注期望层 | 实际命中层 | HIS 行号 |
|---------|------|------------|------------|----------|
| G1-P-013 | bind_exact_order_with_execution | 精确键+时间窗+计费方式+执行人 | 精确键+时间窗+计费方式 | 医嘱!4 |

**处置**：这两类不进门槛数，也不改金标准 —— 按 `tests/gold/README.md` 的仲裁规则，标注结论不得事后改写；须由住院收费处收费组长在下一轮标注仲裁中统一口径后再生效。产品侧行为保持任务书原文口径（「执行时间晚于开立时间跨自然日」）。

## 8. 怎么复核

```bash
# 重跑本报告（写 reports/gold-matrix.json 与 reports/gold-matrix.md）
python scripts/eval_binding.py

# 只判门槛、不落盘
python scripts/eval_binding.py --dry-run

# 本脚本的回归测试
python3 -m pytest tests/test_eval_binding.py -q
```

金标准本身有独立校验（结构、负样本占比、防泄漏 AST 扫描）：`python3 -m pytest tests/gold/ -q`。

