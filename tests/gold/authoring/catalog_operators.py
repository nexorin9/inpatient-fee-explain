"""G2 算子金标准 · 人工标注案例目录。

**两份来源，一条格式**：

* ``domain/cases/fraud_review_cases.json``（10 条）与 ``domain/cases/settlement_qc_cases.json``（8 条）
  —— 官方口径案例集，**原样复用**，逐条手工映射到本系统的算子编号；
* 本文件追加的 15 条 —— 官方案例集未覆盖到的算子（R1 / R2 / R3 / R4 / R5 / R6 / R8 / R9 /
  R10 / R11）补足。

**映射是人工判的，不是自动推的**：每条案例的 ``rule_id`` / ``verdict`` / ``reason`` 都写在
下面这张表里，转换脚本只做格式转换与行号/字段补齐。特别地，官方案例集中**不在本产品
覆盖范围**的违规类型（分解住院、挂床住院、串换项目、超目录限定支付范围、结算清单结构类
校验）一律标 ``verdict=pass`` 并写明「本系统不产出疑点，且不得误报」——它们是**误报陷阱**，
不是漏报。

**判定算子的三种结论**：

* ``flag`` —— 算子应产出疑点（``flag_kind`` 区分「明确违规疑点」与「依据不足需人工核实」）；
* ``pass`` —— 算子应判定通过 / 不构成疑点；
* ``undecidable`` —— 依赖院内资产（项目内涵矩阵、知情同意表单、归集字典）而未接入，
  输出「不可判定 · 需人工核实」，**宁可不可判定，不猜**。

依据出处：``domain/rules/医保违规负面清单.md``（§3.3 / §3.6 / §4）、
``domain/dictionaries/医保结算清单字段规范.md``（《医疗保障基金结算清单填写规范》医疗收费
信息 98 项 / 14 类费用）、《医疗保障基金使用监督管理条例》第三十八条 / 第四十条、
国务院令第 735 号第十五条 / 第十六条 / 第十七条、国家医保局令第 2 号第十五条 / 第二十三条。
"""

from __future__ import annotations

from collections import namedtuple

#: 算子结论
FLAG = "flag"
PASS = "pass"
UNDECIDABLE = "undecidable"

#: flag 的两种性质
KIND_VIOLATION = "violation"          # 明确违规疑点
KIND_EVIDENCE = "evidence_missing"    # 依据不完整，需人工核实（**不判违规**）

OPCASE = namedtuple(
    "OPCASE",
    "cid rule_id category verdict is_negative flag_kind input basis reason annotation source_case_id",
)

_NEG_LIST = "domain/rules/医保违规负面清单.md"
_DICT_SPEC = "domain/dictionaries/医保结算清单字段规范.md"
_REGULATION = "《医疗保障基金使用监督管理条例》（国务院令第 735 号）"
_NHSA_2 = "《医疗机构医疗保障定点管理暂行办法》（国家医保局令第 2 号）"


def _basis(file_, doc, clause):
    return {"文件": file_, "文号": doc, "条款": clause}


OPERATOR_CASES = []


# ===========================================================================
# 一、复用官方案例集（domain/cases/）—— 逐条人工映射
# ===========================================================================

OPERATOR_CASES += [
    OPCASE(
        "G2-FRAUD-001", "", "out_of_scope:分解住院", PASS, True, "",
        {"scenario": {"场景": "患者因同一疾病 2026-03-01 出院，2026-03-03 同院同病种再入院，两次住院均未达出院标准"},
         "out_of_scope_rule": "分解住院"},
        _basis(_NEG_LIST, _REGULATION, "§3.1 分解住院（条例第 38 条第 1 项）"),
        "属住院行为稽核（是否重复办理出入院），不是费用行归因问题；本系统不产出疑点，也不得误报",
        "官方案例原样复用；映射结论：不在本产品算子覆盖范围",
        "fraud-001",
    ),
    OPCASE(
        "G2-FRAUD-002", "", "out_of_scope:分解住院（不构成）", PASS, True, "",
        {"scenario": {"场景": "患者转科治疗，科室从普外科转骨科，未重新办理出入院"},
         "out_of_scope_rule": "分解住院"},
        _basis(_NEG_LIST, _REGULATION, "§3.1 第 1 项（以转科形式重新办理出入院手续的才视为分解住院）"),
        "官方口径明确：未重新办理出入院的转科不构成分解住院；本系统不产出疑点",
        "官方口径里的「不构成」样本，最容易被告警算法误伤，须显式纳入负样本",
        "fraud-002",
    ),
    OPCASE(
        "G2-FRAUD-003", "R3", "repeat_charge", FLAG, False, KIND_VIOLATION,
        {"fee_lines": [
            {"item_code": "0312004", "item_name": "手术费（腹腔镜阑尾切除）", "amount": "1800.00",
             "occurred_at": "2026-03-24 13:00", "category_14": "06"},
            {"item_code": "0316005", "item_name": "术中器械使用费", "amount": "120.00",
             "occurred_at": "2026-03-24 13:00", "category_14": "08"},
         ],
         "matrix": {"0312004": ["0316005"]}},
        _basis(_NEG_LIST, _REGULATION, "§3.3 重复收费（条例第 38 条第 3 项）"),
        "已收取手术费，其内涵已包含术中常规器械，又单独收取「术中器械使用费」——矩阵覆盖到该组合，应产出重复收费疑点",
        "官方重复收费样本；本产品只判定「矩阵覆盖且内涵包含」的组合，矩阵未覆盖一律不可判定",
        "fraud-003",
    ),
    OPCASE(
        "G2-FRAUD-004", "R2", "per_day_over_stay", FLAG, False, KIND_VIOLATION,
        {"admission": {"admission_no": "ZY20260312001", "admit_time": "2026-03-12 00:00",
                       "discharge_time": "2026-03-21 00:00", "stay_days": 9},
         "per_day_items": [
             {"item_code": "0307003", "item_name": "生命体征监测", "charge_type": "按日",
              "dates": ["2026-03-12 00:00", "2026-03-13 00:00", "2026-03-14 00:00",
                        "2026-03-15 00:00", "2026-03-16 00:00", "2026-03-17 00:00",
                        "2026-03-18 00:00", "2026-03-19 00:00", "2026-03-20 00:00",
                        "2026-03-21 00:00", "2026-03-22 00:00", "2026-03-23 00:00"]},
         ]},
        _basis(_NEG_LIST, _REGULATION, "§3.3 超标准收费：按日计费项目收费数量大于实际住院天数（条例第 38 条第 3 项）"),
        "按日计费的监护项目收了 12 天，实际住院 9 天——超计 3 天，应产出超标准收费疑点",
        "官方超标准收费样本；本产品的 R2 判定算子直接落这条口径",
        "fraud-004",
    ),
    OPCASE(
        "G2-FRAUD-005", "R4", "split_item_charge", FLAG, False, KIND_VIOLATION,
        {"main_item": {"item_code": "0315009", "item_name": "肺功能检查（含通气测定）", "amount": "300.00"},
         "fee_lines": [
             {"item_code": "0315010", "item_name": "肺功能通气测定", "amount": "220.00",
              "occurred_at": "2026-03-18 10:00", "category_14": "03"},
             {"item_code": "0315011", "item_name": "肺功能残气量测定", "amount": "200.00",
              "occurred_at": "2026-03-18 10:00", "category_14": "03"},
         ],
         "matrix": {"0315009": ["0315010", "0315011"]}},
        _basis(_NEG_LIST, _REGULATION, "§3.3 分解项目收费（条例第 38 条第 3 项）"),
        "一个 300 元的检查项目被拆成两项分别收费合计 420 元，且矩阵标明两项都含在主项目内涵里——应产出分解项目收费疑点",
        "官方分解项目收费样本",
        "fraud-005",
    ),
    OPCASE(
        "G2-FRAUD-006", "", "out_of_scope:串换项目", PASS, True, "",
        {"scenario": {"场景": "费用明细为「磁共振平扫（医保乙类）」，检查执行单实为不能报销的自费项目"},
         "out_of_scope_rule": "串换项目"},
        _basis(_NEG_LIST, _REGULATION, "§3.4 第 2 项（条例第 38 条第 4 项）"),
        "属医保目录与上传内容的串换稽核，需要物价与目录口径，不在费用行归因算子覆盖范围；本系统不产出疑点",
        "官方串换项目样本；映射为覆盖范围外的负样本",
        "fraud-006",
    ),
    OPCASE(
        "G2-FRAUD-007", "R5", "not_matching_order", FLAG, False, KIND_EVIDENCE,
        {"fee_line": {"fee_line_id": "F-G2-007", "item_code": "0312004", "item_name": "手术费（腹腔镜阑尾切除）",
                      "amount": "1800.00", "occurred_at": "2026-03-24 13:00", "category_14": "06"},
         "order_hit": False, "execution_present": False},
        _basis(_NEG_LIST, _REGULATION, "§3.6 虚构医药服务项目：费用清单记录与医嘱或实际使用不符（条例第 38 条第 4 项）"),
        "费用清单有这笔手术费，但本次导出中查无对应医嘱与执行记录——本系统标「无依据」并要求人工核实，**不直接判违规**",
        "官方虚构医药服务项目样本；本产品口径更窄：只标依据不足，违规定性由人工做",
        "fraud-007",
    ),
    OPCASE(
        "G2-FRAUD-008", "", "out_of_scope:超目录限定支付范围用药", PASS, True, "",
        {"scenario": {"场景": "违反限定适应症（条件）用药"}, "out_of_scope_rule": "超目录限定支付范围用药"},
        _basis(_NEG_LIST, _REGULATION, "§06 超目录限定支付范围 + 智能审核规则 §4-2（条例第 38 条第 6 项）"),
        "属医保目录限定适应症稽核，需要药品限定条件库，不在本产品覆盖范围；本系统不产出疑点",
        "官方目录稽核样本",
        "fraud-008",
    ),
    OPCASE(
        "G2-FRAUD-009", "", "out_of_scope:超目录限定支付范围（机构级别）", PASS, True, "",
        {"scenario": {"场景": "限定医院类型级别不符"}, "out_of_scope_rule": "超目录限定支付范围"},
        _basis(_NEG_LIST, _REGULATION, "智能审核规则 §4-3（条例第 38 条第 6 项）"),
        "属机构级别与目录限定比对，不在本产品覆盖范围；本系统不产出疑点",
        "官方目录稽核样本",
        "fraud-009",
    ),
    OPCASE(
        "G2-FRAUD-010", "", "out_of_scope:挂床住院", PASS, True, "",
        {"scenario": {"场景": "住院期间不在院接受治疗/回家休养"}, "out_of_scope_rule": "挂床住院"},
        _basis(_NEG_LIST, _REGULATION, "§3.2 挂床住院（条例第 38 条第 1 项）"),
        "属住院行为稽核，不在费用行归因算子覆盖范围；本系统不产出疑点",
        "官方挂床住院样本",
        "fraud-010",
    ),
    OPCASE(
        "G2-QC-001", "", "out_of_scope:结算清单主诊断唯一性", PASS, True, "",
        {"scenario": {"出院诊断数": 2, "主要诊断": "空"}, "out_of_scope_rule": "结算清单主诊断唯一性"},
        _basis(_DICT_SPEC, "《医疗保障基金结算清单填写规范》", "§3 填报硬规则第 4 项（主诊断唯一性）"),
        "属结算清单结构质控，不在费用行归因算子覆盖范围；本系统不产出疑点",
        "官方结算清单质控样本",
        "qc-001",
    ),
    OPCASE(
        "G2-QC-002", "", "out_of_scope:结算清单主手术操作唯一性", PASS, True, "",
        {"scenario": {"主要诊断": "急性阑尾炎", "手术操作数": 3, "主要手术操作": "空"},
         "out_of_scope_rule": "结算清单主手术操作唯一性"},
        _basis(_DICT_SPEC, "《医疗保障基金结算清单填写规范》", "§3 填报硬规则第 4 项（主手术操作唯一性）"),
        "属结算清单结构质控，不在本产品覆盖范围；本系统不产出疑点",
        "官方结算清单质控样本",
        "qc-002",
    ),
    OPCASE(
        "G2-QC-003", "", "out_of_scope:结算清单离院方式联动", PASS, True, "",
        {"scenario": {"主要诊断": "急性阑尾炎", "主要手术操作": "腹腔镜下阑尾切除术", "离院方式": "2"},
         "out_of_scope_rule": "结算清单离院方式联动"},
        _basis(_DICT_SPEC, "《医疗保障基金结算清单填写规范》", "§3 填报硬规则第 4 项（离院方式 2/3 须填拟接收机构）"),
        "属结算清单结构质控，不在本产品覆盖范围；本系统不产出疑点",
        "官方结算清单质控样本",
        "qc-003",
    ),
    OPCASE(
        "G2-QC-004", "R1", "fee_date_out_of_stay", FLAG, False, KIND_VIOLATION,
        {"admission": {"admission_no": "ZY20260312001", "admit_time": "2026-03-01 00:00",
                       "discharge_time": "2026-03-10 00:00", "stay_days": 9},
         "fee_line": {"fee_line_id": "F-G2-004", "item_code": "0302005", "item_name": "血常规检查",
                      "amount": "25.00", "occurred_at": "2026-03-15 00:00", "category_14": "04"}},
        _basis(_NEG_LIST, _REGULATION, "§4 智能审核规则条目第 6 项：费用日期不在住院期间（条例第 38 条第 1、3 项）"),
        "住院 03-01 ~ 03-10，这笔费用发生在 03-15，超出住院日期范围——应产出费用日期越期疑点",
        "官方越期样本；本产品 R1 判定算子直接落这条口径",
        "qc-004",
    ),
    OPCASE(
        "G2-QC-005", "", "out_of_scope:ICD-10 医保版结构", PASS, True, "",
        {"scenario": {"诊断代码": "A09.9"}, "out_of_scope_rule": "ICD-10 医保版结构"},
        _basis("domain/dictionaries/医保编码规则_ICD与药品.md", "医保发〔2019〕55 号", "§1 ICD-10 医保版结构"),
        "属诊断编码结构校验，不在本产品覆盖范围；本系统不产出疑点",
        "官方编码校验样本",
        "qc-005",
    ),
    OPCASE(
        "G2-QC-006", "", "out_of_scope:名称与代码同时填报", PASS, True, "",
        {"scenario": {"诊断代码": "J45", "填报要求": "仅填代码不填名称"},
         "out_of_scope_rule": "名称与代码同时填报"},
        _basis(_DICT_SPEC, "《医疗保障基金结算清单填写规范》", "§3 填报硬规则第 2 项（名称与代码同时填报）"),
        "属结算清单填报规则，不在本产品覆盖范围；本系统不产出疑点",
        "官方填报规则样本",
        "qc-006",
    ),
    OPCASE(
        "G2-QC-007", "", "out_of_scope:诊断与性别匹配", PASS, True, "",
        {"scenario": {"患者性别": "男", "诊断": "子宫肌瘤"}, "out_of_scope_rule": "诊断与性别匹配"},
        _basis(_DICT_SPEC, "《医疗保障基金结算清单填写规范》", "§3 填报硬规则（性别分流编码校验）"),
        "属诊断编码校验，不在本产品覆盖范围；本系统不产出疑点",
        "官方编码校验样本",
        "qc-007",
    ),
    OPCASE(
        "G2-QC-008", "", "out_of_scope:清单分区互斥", PASS, True, "",
        {"scenario": {"门诊慢特病患者": "无需填报住院诊疗信息"}, "out_of_scope_rule": "清单分区互斥"},
        _basis(_DICT_SPEC, "《医疗保障基金结算清单填写规范》", "§1 数据指标分区（门诊慢特病与住院分区互斥）"),
        "属清单分区校验，不在本产品覆盖范围；本系统不产出疑点",
        "官方分区校验样本",
        "qc-008",
    ),
]

# ===========================================================================
# 二、追加案例：官方案例集未覆盖到的算子口径
# ===========================================================================

OPERATOR_CASES += [
    OPCASE(
        "G2-ADD-001", "R1", "fee_date_before_admission", FLAG, False, KIND_VIOLATION,
        {"admission": {"admission_no": "ZY20260315002", "admit_time": "2026-03-15 00:00",
                       "discharge_time": "2026-03-24 00:00", "stay_days": 9},
         "fee_line": {"fee_line_id": "F-G2-A01", "item_code": "0301001", "item_name": "静脉输液（含药物配置）",
                      "amount": "12.50", "occurred_at": "2026-03-14 09:00", "category_14": "09"}},
        _basis(_NEG_LIST, _REGULATION, "§4 智能审核规则条目第 6 项：费用发生日期超出住院日期范围"),
        "费用发生在入院登记之前，超出住院期间——应产出越期疑点",
        "越期的另一侧：早于入院日",
        "",
    ),
    OPCASE(
        "G2-ADD-002", "R1", "fee_date_on_discharge_day", PASS, True, "",
        {"admission": {"admission_no": "ZY20260315002", "admit_time": "2026-03-15 00:00",
                       "discharge_time": "2026-03-24 00:00", "stay_days": 9},
         "fee_line": {"fee_line_id": "F-G2-A02", "item_code": "0302005", "item_name": "血常规检查",
                      "amount": "25.00", "occurred_at": "2026-03-24 00:00", "category_14": "04"}},
        _basis(_NEG_LIST, _REGULATION, "§4 智能审核规则条目第 6 项（住院期间含出院当日）"),
        "费用发生在出院当日，仍在住院期间内，不构成越期",
        "边界样本：出院当日不算越期",
        "",
    ),
    OPCASE(
        "G2-ADD-003", "R1", "fee_date_on_admission_day", PASS, True, "",
        {"admission": {"admission_no": "ZY20260315002", "admit_time": "2026-03-15 00:00",
                       "discharge_time": "2026-03-24 00:00", "stay_days": 9},
         "fee_line": {"fee_line_id": "F-G2-A03", "item_code": "0302005", "item_name": "血常规检查",
                      "amount": "25.00", "occurred_at": "2026-03-15 00:00", "category_14": "04"}},
        _basis(_NEG_LIST, _REGULATION, "§4 智能审核规则条目第 6 项（住院期间含入院当日）"),
        "费用发生在入院当日，在住院期间内，不构成越期",
        "边界样本：入院当日不算越期",
        "",
    ),
    OPCASE(
        "G2-ADD-004", "R2", "per_day_less_than_stay", PASS, True, "",
        {"admission": {"admission_no": "ZY20260315002", "admit_time": "2026-03-15 00:00",
                       "discharge_time": "2026-03-24 00:00", "stay_days": 9},
         "per_day_items": [
             {"item_code": "0307003", "item_name": "生命体征监测", "charge_type": "按日",
              "dates": ["2026-03-15 00:00", "2026-03-16 00:00", "2026-03-17 00:00",
                        "2026-03-18 00:00", "2026-03-19 00:00", "2026-03-20 00:00",
                        "2026-03-21 00:00", "2026-03-22 00:00"]},
         ]},
        _basis(_NEG_LIST, _REGULATION, "§3.3 超标准收费：按日计费项目收费数量大于实际住院天数"),
        "按日计费 8 天，少于实际住院 9 天，不构成超标准收费",
        "负样本：少收不超标准",
        "",
    ),
    OPCASE(
        "G2-ADD-005", "R2", "per_day_equal_stay", PASS, True, "",
        {"admission": {"admission_no": "ZY20260315002", "admit_time": "2026-03-15 00:00",
                       "discharge_time": "2026-03-24 00:00", "stay_days": 9},
         "per_day_items": [
             {"item_code": "0304002", "item_name": "床位费（普通病房）", "charge_type": "按日",
              "dates": ["2026-03-15 00:00", "2026-03-16 00:00", "2026-03-17 00:00",
                        "2026-03-18 00:00", "2026-03-19 00:00", "2026-03-20 00:00",
                        "2026-03-21 00:00", "2026-03-22 00:00", "2026-03-23 00:00"]},
         ]},
        _basis(_NEG_LIST, _REGULATION, "§3.3 超标准收费（按日计费数量不得大于实际住院天数）"),
        "按日计费 9 天，等于实际住院 9 天，刚好不超——不得误报",
        "边界样本：等于住院天数不超",
        "",
    ),
    OPCASE(
        "G2-ADD-006", "R2", "per_quantity_not_per_day", PASS, True, "",
        {"admission": {"admission_no": "ZY20260315002", "admit_time": "2026-03-15 00:00",
                       "discharge_time": "2026-03-24 00:00", "stay_days": 9},
         "per_day_items": [
             {"item_code": "0303009", "item_name": "一次性注射器", "charge_type": "按量",
              "dates": ["2026-03-15 09:00", "2026-03-16 09:00", "2026-03-17 09:00",
                        "2026-03-18 09:00", "2026-03-19 09:00", "2026-03-20 09:00",
                        "2026-03-21 09:00", "2026-03-22 09:00", "2026-03-23 09:00",
                        "2026-03-24 09:00", "2026-03-25 09:00", "2026-03-26 09:00"]},
         ]},
        _basis(_NEG_LIST, _REGULATION, "§3.3 超标准收费（按日计费项目才受住院天数约束）"),
        "按量计费项目不受住院天数约束，出现次数多于住院天数不构成超标准收费",
        "负样本：口径限定——只管按日计费",
        "",
    ),
    OPCASE(
        "G2-ADD-007", "R3", "matrix_not_covered", UNDECIDABLE, True, "",
        {"fee_lines": [
            {"item_code": "0312004", "item_name": "手术费（腹腔镜阑尾切除）", "amount": "1800.00",
             "occurred_at": "2026-03-24 13:00", "category_14": "06"},
            {"item_code": "0399001", "item_name": "特需材料使用费", "amount": "150.00",
             "occurred_at": "2026-03-24 13:00", "category_14": "08"},
         ],
         "matrix": {}},
        _basis(_NEG_LIST, _REGULATION, "§3.3 重复收费（依赖院内项目内涵矩阵）"),
        "院内内涵矩阵未覆盖 (手术费, 特需材料使用费) 这一组合——**不可判定 · 需人工核实**，不猜",
        "半判定样本：矩阵缺项时宁可不可判定，也不输出猜出来的重复收费",
        "",
    ),
    OPCASE(
        "G2-ADD-008", "R4", "matrix_not_covered", UNDECIDABLE, True, "",
        {"main_item": {"item_code": "0315009", "item_name": "肺功能检查（含通气测定）", "amount": "300.00"},
         "fee_lines": [
             {"item_code": "0399002", "item_name": "肺功能报告解读费", "amount": "60.00",
              "occurred_at": "2026-03-18 10:00", "category_14": "03"},
         ],
         "matrix": {}},
        _basis(_NEG_LIST, _REGULATION, "§3.3 分解项目收费（依赖院内项目内涵矩阵）"),
        "矩阵未覆盖 (肺功能检查, 肺功能报告解读费) 组合——**不可判定 · 需人工核实**",
        "半判定样本：分解项目收费同样受矩阵约束",
        "",
    ),
    OPCASE(
        "G2-ADD-009", "R5", "order_but_no_execution", FLAG, False, KIND_EVIDENCE,
        {"fee_line": {"fee_line_id": "F-G2-A09", "item_code": "0311002", "item_name": "换药（中号）",
                      "amount": "20.00", "occurred_at": "2026-03-19 10:00", "category_14": "05"},
         "order_hit": True, "execution_present": False},
        _basis(_NEG_LIST, _REGULATION, "§3.6 虚构医药服务项目：费用清单记录与医嘱或实际使用不符"),
        "有医嘱但无执行记录——标「未见执行记录」并要求人工核实，**不判违规**",
        "依据不足 ≠ 违规；这是本产品与稽核系统的口径分界",
        "",
    ),
    OPCASE(
        "G2-ADD-010", "R9", "consent_form_not_connected", UNDECIDABLE, True, "",
        {"fee_line": {"fee_line_id": "F-G2-A10", "item_code": "0399100", "item_name": "自费药品（丙类）",
                      "amount": "860.00", "occurred_at": "2026-03-20 10:00", "category_14": "09",
                      "self_pay": True},
         "consent_records": []},
        _basis(_NHSA_2, "《医疗机构医疗保障定点管理暂行办法》", "第十五条：自费项目须经参保人或近亲属同意"),
        "院内知情同意表单尚未接入，无法确认自费项是否取得同意——**不可判定 · 需人工核实**",
        "半判定样本：表单未接入时不得默认「已同意」",
        "",
    ),
    OPCASE(
        "G2-ADD-011", "R6", "explanation_form_complete", PASS, True, "",
        {"document": {"kind": "住院费用解释单",
                      "fields": {"fee_line_id": "F-G2-A11", "item_name": "静脉输液（含药物配置）",
                                 "amount": "12.50", "occurred_at": "2026-03-20 09:00",
                                 "order_no": "O20260320001", "execution_no": "E20260320001"}}},
        _basis(_REGULATION, "《医疗保障基金使用监督管理条例》（国务院令第 735 号）", "第十五条：应当如实出具费用结算清单"),
        "解释单必填项齐全（项目名 / 金额 / 发生时间 / 医嘱号 / 执行记录号），结构校验通过",
        "正样本：必填项齐全不产疑点",
        "",
    ),
    OPCASE(
        "G2-ADD-012", "R11", "export_leaks_admission_no", FLAG, False, KIND_VIOLATION,
        {"export": {"kind": "住院费用明细导出",
                    "columns": ["住院号", "姓名", "项目名称", "金额"],
                    "rows": [["ZY20260320001", "张*", "静脉输液（含药物配置）", "12.50"]]}},
        _basis(_REGULATION, "《医疗保障基金使用监督管理条例》（国务院令第 735 号）", "第十六条：费用明细不得违规外流"),
        "导出物含明文住院号与未掩码姓名——应被拦截并拒导出",
        "本产品的出站硬约束：未经掩码的导出不得离开系统",
        "",
    ),
    OPCASE(
        "G2-ADD-013", "R10", "category_dictionary_missing", UNDECIDABLE, True, "",
        {"fee_line": {"fee_line_id": "F-G2-A13", "item_code": "0399900", "item_name": "其他诊疗费",
                      "amount": "30.00", "occurred_at": "2026-03-20 09:00", "category_14": ""},
         "category_map": {}},
        _basis(_DICT_SPEC, "《医疗保障基金结算清单填写规范》", "医疗收费信息 98 项 / 14 类费用归集口径"),
        "14 类归集字典未覆盖该 (项目码 → 归集类别) 组合——**不可判定 · 需人工核实**",
        "半判定样本：字典缺项不猜类别",
        "",
    ),
    OPCASE(
        "G2-ADD-014", "R10", "category_dictionary_hit", PASS, True, "",
        {"fee_line": {"fee_line_id": "F-G2-A14", "item_code": "0304002", "item_name": "床位费（普通病房）",
                      "amount": "45.00", "occurred_at": "2026-03-20 00:00", "category_14": ""},
         "category_map": {"0304002": "01"}},
        _basis(_DICT_SPEC, "《医疗保障基金结算清单填写规范》", "医疗收费信息 98 项 / 14 类费用（床位 / 诊察 / 检查 / 化验 / 治疗 / 手术 / 护理 / 卫生材料 / 西药 / 中药饮片 / 中成药 / 一般诊疗 / 挂号 / 其他）"),
        "字典覆盖该项目码，归集为 01 床位费，判定通过",
        "正样本：字典命中不产疑点",
        "",
    ),
    OPCASE(
        "G2-ADD-015", "R8", "settlement_form_complete", PASS, True, "",
        {"document": {"kind": "医保结算单据",
                      "fields": {"fee_line_id": "F-G2-A15", "item_name": "血常规检查",
                                 "amount": "25.00", "occurred_at": "2026-03-20 08:00",
                                 "order_no": "O20260320002", "execution_no": "E20260320002"}}},
        _basis(_NHSA_2, "《医疗机构医疗保障定点管理暂行办法》", "第二十三条：医保直接结算须提供结算单据"),
        "结算单据必填项齐全，结构校验通过",
        "正样本：结算单据齐全不产疑点",
        "",
    ),
]
