"""规则清单：每条规则的「依据 + 判定算子 + 可判定性 + 覆盖范围」。

**为什么要有这一份**：规则依据散在两处就会漂 —— 一处写在算子代码里（``RULE_BASIS``），
一处写在文档里（``docs/rule-basis.md``）。口径一变，文档还在说旧依据，收费员拿着
疑点去问医保办就露馅。本模块把**清单本身**作为产品数据落在一处：

* ``binding/operators.py`` 的 ``RULE_BASIS`` —— 依据三件套（文件 / 文号 / 条款）；
* 本模块的 ``RULE_CATALOG`` —— 规则含义（判定算子 / 可判定性 / 覆盖范围 / 依赖资产）。

两份数据由 ``tests/test_rule_catalog.py`` 的漂移守卫对着看：依据不一致直接失败。

``docs/rule-basis.md`` 由 ``scripts/export_rule_basis.py`` 从这里生成，
**不手写** —— 手写的清单迟早和代码对不上。

R7（参保人员有权要求如实出具）是**立法依据**，没有判定算子：
它确立的是「家属当面质疑」这件事的合法性，不是某条费用要不要出疑点。
清单里保留它，是因为依据链要完整 —— 收费员问「凭什么给我看这些」，
答案是「国务院令第 735 号第十七条」。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Tuple

__all__ = [
    "RULE_CATALOG",
    "RULE_IDS",
    "RuleEntry",
    "entry_for",
    "scope_mentions",
]


@dataclass(frozen=True)
class RuleEntry:
    """一条规则在清单里的样子。"""

    rule_id: str
    title: str
    #: 判定算子（人话写给业务看，不是函数名）
    operator: str
    #: 可判定性：可判定 / 半判定 / 不可判定（立法依据）
    decidability: str
    #: 覆盖范围（一句话）—— 同时是「不得误报」的边界声明
    scope: str
    #: 依赖的院内资产（缺了就判不了）
    depends_on: str
    #: 是否有判定算子（R7 是立法依据，没有）
    has_operator: bool = True

    def as_dict(self) -> Dict[str, str]:
        return {
            "rule_id": self.rule_id,
            "title": self.title,
            "operator": self.operator,
            "decidability": self.decidability,
            "scope": self.scope,
            "depends_on": self.depends_on,
            "has_operator": self.has_operator,
        }


#: 规则清单（R1–R11，含立法依据 R7）
RULE_CATALOG: Dict[str, RuleEntry] = {
    "R1": RuleEntry(
        rule_id="R1",
        title="费用须落在住院期间",
        operator="住院起止日区间包含费用发生时间（入院按时刻、出院按自然日）",
        decidability="可判定",
        scope="每一笔费用是否落在本次住院的住院期间内",
        depends_on="住院登记（HIS 住院域）",
    ),
    "R2": RuleEntry(
        rule_id="R2",
        title="按日计费数量 ≤ 实际住院天数",
        operator="按 (住院号, 项目码, 按日) 聚合计费天数（自然日去重）与住院天数比较",
        decidability="可判定",
        scope="按日计费项目是否超标准收费",
        depends_on="住院登记 + 费用行的计费方式",
    ),
    "R3": RuleEntry(
        rule_id="R3",
        title="不得重复收取已含内涵的费用",
        operator="项目内涵矩阵「已包含」闭包 + 已收费项目匹配（主项须已收费）",
        decidability="半判定",
        scope="已收主项又单独收取其内涵已包含的项目",
        depends_on="院内项目内涵矩阵（物价科口径）",
    ),
    "R4": RuleEntry(
        rule_id="R4",
        title="不得分解项目收费",
        operator="主项内涵覆盖 ≥ 2 项已收费项目（与 R3 形态互斥，不重复报出）",
        decidability="半判定",
        scope="同一诊疗被拆成多项分别收费",
        depends_on="院内项目内涵矩阵（物价科口径）",
    ),
    "R5": RuleEntry(
        rule_id="R5",
        title="费用记录须与医嘱 / 实际使用相符",
        operator="绑定链有无医嘱命中 + 有无执行记录（只标依据不足，不判违规）",
        decidability="可判定（仅标注）",
        scope="费用能否回溯到医嘱与护理执行记录",
        depends_on="医嘱域 + 护理执行记录",
    ),
    "R6": RuleEntry(
        rule_id="R6",
        title="如实出具费用单据和相关资料",
        operator="解释单必填项结构校验（项目名 / 金额 / 发生时间 / 医嘱号 / 执行记录号）",
        decidability="可判定",
        scope="《住院费用解释单》必填项是否齐全",
        depends_on="解释单字段",
    ),
    "R7": RuleEntry(
        rule_id="R7",
        title="参保人员有权要求如实出具费用单据",
        operator="无判定算子（立法依据：确立「家属当面质疑」为法定权利场景）",
        decidability="不可判定（立法依据）",
        scope="确立场景合法性，不产出判定",
        depends_on="—",
        has_operator=False,
    ),
    "R8": RuleEntry(
        rule_id="R8",
        title="医保直接结算须提供结算单据",
        operator="结算单据必填项结构校验（与 R6 同一套字段清单）",
        decidability="可判定",
        scope="医保直接结算场景的结算单据是否齐全",
        depends_on="结算单据字段",
    ),
    "R9": RuleEntry(
        rule_id="R9",
        title="自费项须经参保人 / 近亲属同意",
        operator="自费费用行 → 查知情同意记录（表单未接入即不可判定，绝不默认已同意）",
        decidability="半判定",
        scope="自费项目是否取得参保人或近亲属同意",
        depends_on="院内知情同意表单 + 自费项目目录",
    ),
    "R10": RuleEntry(
        rule_id="R10",
        title="14 类费用归集口径",
        operator="项目码 → 14 类映射（字典驱动；未覆盖不猜类别）",
        decidability="可判定（字典齐备时）",
        scope="每笔费用归到《医疗保障基金结算清单填写规范》14 类中的哪一类",
        depends_on="院内 14 类归集字典",
    ),
    "R11": RuleEntry(
        rule_id="R11",
        title="费用明细不得违规外流",
        operator="导出物脱敏扫描 + 导出科室授权校验",
        decidability="可判定",
        scope="导出物是否脱敏、导出科室是否获授权",
        depends_on="导出物 + 授权科室名单",
    ),
}

#: 清单里的规则编号顺序（R1–R11，R7 在位）
RULE_IDS: Tuple[str, ...] = tuple(RULE_CATALOG.keys())


def entry_for(rule_id: str) -> RuleEntry:
    """取一条规则；不认识的编号直接报错（清单与算子必须对得上）。"""
    try:
        return RULE_CATALOG[str(rule_id)]
    except KeyError:
        raise KeyError(f"规则清单里没有 {rule_id!r}") from None


def scope_mentions(scenario: str) -> Tuple[str, ...]:
    """有哪几条规则的覆盖范围里提到了某个场景名。

    用来核对「范围外误报陷阱」：分解住院、挂床住院这类场景**不在**任何规则的
    覆盖范围内，所以没有算子会认领它们；一旦有人给某条规则加了这类口径，
    这里就会报出来，评估脚本据此判「有算子认领了范围外场景」。
    """
    text = str(scenario or "").strip()
    if not text:
        return ()
    return tuple(
        rule_id
        for rule_id, entry in RULE_CATALOG.items()
        if text in entry.scope or text in entry.title or text in entry.operator
    )
