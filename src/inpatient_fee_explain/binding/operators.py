"""判定算子 R1 / R2 / R5：住院期间、按日计费天数、与医嘱相符。

归因层（``binder.py`` / ``ambiguity.py``）回答的是「这笔费用**能不能回溯到依据**」，
本模块回答的是另一件事：「这笔费用**符不符合医保规则**」。两件事混在一起说，
会把「讲不清」讲成「查到了违规」——所以这里每条结果都带独立的
``verdict``（结论）、``flag_kind``（疑点性质）与 ``basis``（依据文件 + 文号 + 条款）。

三条算子（依据见 ``domain/rules/医保违规负面清单.md``）：

* **R1 费用须落在住院期间** —— 依据 §4 智能审核规则条目第 6 项
  「费用发生日期超出住院日期范围」（条例第 38 条第 1、3 项）。
  住院期间的口径：**入院按时刻、出院按自然日**（出院当日仍算在院）。
* **R2 按日计费数量 ≤ 实际住院天数** —— 依据 §3.3 超标准收费
  「按日计费项目收费数量大于实际住院天数」（条例第 38 条第 3 项）。
  **只管按日计费**；按次、按量不受住院天数约束。
* **R5 费用记录须与医嘱 / 实际使用相符** —— 依据 §3.6
  「费用清单记录与医嘱或实际使用不符」（条例第 38 条第 4 项）。
  **本产品只标「依据不足」，不判违规**：没有医嘱或没有执行记录时，
  真相可能是漏导出、漏录执行，也可能确实是虚构项目，但**判违规需要人工核实**，
  不是拿一条规则比对就能下的结论。所以 R5 的 ``flag_kind`` 恒为
  ``evidence_missing``，``violation_suspected`` 恒为 ``False``。

**宁可不可判定，不猜**：

* 缺住院登记 → ``undecidable``（没有住院起止日就核不了住院期间）；
* 计费方式未标注且目录未覆盖 → 该行**不纳入** R2 的按日计费核算，只留说明；
* 项目内涵矩阵未覆盖（R3/R4，见 ``matrix.py``）→ 同样是 ``undecidable``。

**关于住院登记（``AdmissionRef``）的取数**：住院起止日**不在费用明细里**，
必须由住院登记补上 —— 三条取数路目前只落地四类实体（费用行 / 医嘱 / 护理执行 /
病历文书），住院登记资源尚未接入。实体构造的接缝**已经留好**：适配层用
``models.build_entity(AdmissionRef, values, entity="admission")`` 即可，
与四类实体走同一套校验（金额 Decimal、时间带时区、缺字段判脏）。
在住院登记到位之前，R1 / R2 一律输出 ``undecidable`` 并写明缺什么 ——
**不会因为拿不到住院起止日就乱判越期或超标准收费**。

统一输出结构（每条算子结果形状一致，界面与导出直接吃）：

``rule_id`` / ``verdict`` / ``flag_kind`` / ``violation_suspected`` /
``evidence``（依据文件 + 文号 + 条款）/ ``source_row_ref`` / ``amount``（涉及金额）/
``days``（涉及天数）/ ``reason`` / ``detail`` / ``notes``。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..audit.hmac import admission_hash
from ..catalog import CHARGE_TYPE_PER_DAY
from ..models import SHANGHAI_TZ, AdmissionRef, FeeLine
from .ambiguity import DECISION_REJECTED, AttributionDecision
from .matrix import (
    NOTE_UNCOVERED,
    ConnotationMatrix,
)

# ---------------------------------------------------------------------------
# 结论词表（与金标准 G2 对齐）
# ---------------------------------------------------------------------------

#: 产出疑点 / 标记：需要人工核实
OP_FLAG = "flag"
#: 未发现该规则的问题
OP_PASS = "pass"
#: 依据不足，判不了（不猜）
OP_UNDECIDABLE = "undecidable"

#: 疑点性质 —— 规则意义上的违规疑点
FLAG_KIND_VIOLATION = "violation"
#: 疑点性质 —— 依据不足（**不判违规**，要人工核实）
FLAG_KIND_EVIDENCE_MISSING = "evidence_missing"

#: 算子编号
RULE_R1 = "R1"
RULE_R2 = "R2"
RULE_R3 = "R3"
RULE_R4 = "R4"
RULE_R5 = "R5"
RULE_R6 = "R6"
RULE_R8 = "R8"
RULE_R9 = "R9"
RULE_R10 = "R10"
RULE_R11 = "R11"

#: 住院天数的两种口径
#:
#: * ``charge_days``（默认）：**按日计费天数**口径 —— 出院当日不另计一天，
#:   即 ``出院日期 − 入院日期``。这是床位费一类按日计费项目的实际收费天数口径，
#:   与官方案例集「按日计费的监护项目收费 12 天，实际住院 9 天」
#:   （``domain/cases/fraud_review_cases.json`` fraud-004）一致。
#: * ``calendar_days``：**自然日**口径 —— 入院与出院当日都算，
#:   即 ``出院日期 − 入院日期 + 1``。
#:
#: 两者只差出院当日这 1 天，**院内口径以物价科 / 医保办确认为准**；
#: 切换口径时 ``FEE_STAY_DAYS_MODE`` 环境变量可覆盖，结果里会写明用的是哪种。
STAY_DAYS_MODE_CHARGE = "charge_days"
STAY_DAYS_MODE_CALENDAR = "calendar_days"

# ---------------------------------------------------------------------------
# 规则依据（文件 + 文号 + 条款）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RuleBasis:
    """一条规则的依据：文件 + 文号 + 条款。

    依据必须能点回去查：收费员拿着疑点去问医保办，能指着「§3.3 超标准收费」
    那一行问为什么，而不是只听到系统说「违规」。
    """

    file: str
    doc_number: str
    clause: str

    def as_dict(self) -> Dict[str, str]:
        """与金标准 ``expected_basis`` 同键（文件 / 文号 / 条款）。"""
        return {
            "文件": self.file,
            "文号": self.doc_number,
            "条款": self.clause,
        }


_BASIS_FILE = "domain/rules/医保违规负面清单.md"
_BASIS_DOC = "《医疗保障基金使用监督管理条例》（国务院令第 735 号）"

BASIS_R1 = RuleBasis(
    file=_BASIS_FILE,
    doc_number=_BASIS_DOC,
    clause="§4 智能审核规则条目第 6 项：费用发生日期超出住院日期范围（条例第 38 条第 1、3 项）",
)
BASIS_R2 = RuleBasis(
    file=_BASIS_FILE,
    doc_number=_BASIS_DOC,
    clause="§3.3 超标准收费：按日计费项目收费数量大于实际住院天数（条例第 38 条第 3 项）",
)
BASIS_R5 = RuleBasis(
    file=_BASIS_FILE,
    doc_number=_BASIS_DOC,
    clause="§3.6 虚构医药服务项目：费用清单记录与医嘱或实际使用不符（条例第 38 条第 4 项）",
)
BASIS_R3 = RuleBasis(
    file=_BASIS_FILE,
    doc_number=_BASIS_DOC,
    clause="§3.3 重复收费（条例第 38 条第 3 项）",
)
BASIS_R4 = RuleBasis(
    file=_BASIS_FILE,
    doc_number=_BASIS_DOC,
    clause="§3.3 分解项目收费（条例第 38 条第 3 项）",
)

# ---------------------------------------------------------------------------
# R6 / R8 / R9 / R10 / R11 的依据
# ---------------------------------------------------------------------------
#
# 这五条的依据**不在** ``domain/rules/医保违规负面清单.md`` 里（那是智能审核
# 规则清单，讲的是「费用本身合不合规」），而散在两部规章与一份填写规范里：
#
# * 《医疗保障基金使用监督管理条例》（国务院令第 735 号）
#   —— 第十五条「向参保人员如实出具费用单据和相关资料」、
#      第十六条「按照规定保管……费用明细……等资料」、第十七条「参保人员有权要求……」。
# * 《医疗机构医疗保障定点管理暂行办法》（国家医保局令第 2 号）
#   —— 第十五条「如实出具费用单据和相关资料」与「提供医疗保障基金支付范围以外的
#      医药服务的，应当经参保人员或者其近亲属、监护人同意」、
#      第二十三条「按规定进行医保费用直接结算，提供费用结算单据和相关资料」。
# * 《医疗保障基金结算清单填写规范》医疗收费信息 98 项 —— 14 类费用归集口径。
#
# 原文可在域语料里逐字核对：
# ``domain/corpus/regulation/regulation_735_医疗保障基金使用监督管理条例.html``
# 与 ``domain/corpus/regulation/hosp_fixed_mgmt_no2_…医保局2号令.html``。
#
# **依据文件的登记方式**：R10 的依据原文在 ``domain/`` 里有收录，按域语料路径登记；
# R6 / R8 / R9 / R11 的依据文件按**规章标题**登记（金标准 ``expected_basis``
# 就是这么冻结的，两边必须逐字对得上，否则评估脚本会误判「依据不符」）。

BASIS_R6 = RuleBasis(
    file="《医疗保障基金使用监督管理条例》（国务院令第 735 号）",
    doc_number="《医疗保障基金使用监督管理条例》（国务院令第 735 号）",
    clause="第十五条：应当如实出具费用结算清单",
)
BASIS_R8 = RuleBasis(
    file="《医疗机构医疗保障定点管理暂行办法》（国家医保局令第 2 号）",
    doc_number="《医疗机构医疗保障定点管理暂行办法》",
    clause="第二十三条：医保直接结算须提供结算单据",
)
BASIS_R9 = RuleBasis(
    file="《医疗机构医疗保障定点管理暂行办法》（国家医保局令第 2 号）",
    doc_number="《医疗机构医疗保障定点管理暂行办法》",
    clause="第十五条：自费项目须经参保人或近亲属同意",
)
BASIS_R10 = RuleBasis(
    file="domain/dictionaries/医保结算清单字段规范.md",
    doc_number="《医疗保障基金结算清单填写规范》",
    clause="医疗收费信息 98 项 / 14 类费用归集口径",
)
BASIS_R11 = RuleBasis(
    file="《医疗保障基金使用监督管理条例》（国务院令第 735 号）",
    doc_number="《医疗保障基金使用监督管理条例》（国务院令第 735 号）",
    clause="第十六条：费用明细不得违规外流",
)

#: 规则 → 依据
RULE_BASIS: Dict[str, RuleBasis] = {
    RULE_R1: BASIS_R1,
    RULE_R2: BASIS_R2,
    RULE_R3: BASIS_R3,
    RULE_R4: BASIS_R4,
    RULE_R5: BASIS_R5,
    RULE_R6: BASIS_R6,
    RULE_R8: BASIS_R8,
    RULE_R9: BASIS_R9,
    RULE_R10: BASIS_R10,
    RULE_R11: BASIS_R11,
}

#: 规则 → 条款锚点（比对依据时按锚点判定，条款原文措辞可有出入）
CLAUSE_ANCHORS: Dict[str, Tuple[str, ...]] = {
    RULE_R1: ("§4 智能审核规则条目第 6 项",),
    RULE_R2: ("§3.3", "超标准收费"),
    RULE_R3: ("§3.3", "重复收费"),
    RULE_R4: ("§3.3", "分解项目收费"),
    RULE_R5: ("§3.6",),
    RULE_R6: ("第十五条",),
    RULE_R8: ("第二十三条",),
    RULE_R9: ("第十五条",),
    RULE_R10: ("医疗收费信息 98 项", "14 类费用"),
    RULE_R11: ("第十六条",),
}


def basis_matches(rule_id: str, expected: Mapping[str, Any]) -> bool:
    """比对「本产品给出的依据」与「金标准要求的依据」。

    文件与文号**逐字**比对；条款按**锚点**比对（同一条款在不同案例集里
    措辞略有出入 —— §3.3 与 §4 第 6 项都写作「费用日期不在住院期间」，
    但只要锚点与规则对得上就算同一条依据）。

    **两侧都查**：金标准要求的条款要含锚点，**产品自己登记的条款也要含锚点**。
    只查一侧的话，把产品里的条款改错了也照样「匹配」—— 口径漂移就藏住了
    （任务 29 的依据漂移守卫靠这一条才拦得住）。
    """
    basis = RULE_BASIS.get(rule_id)
    if basis is None:
        return False
    if str(expected.get("文件", "")).strip() != basis.file:
        return False
    if str(expected.get("文号", "")).strip() != basis.doc_number:
        return False
    anchors = CLAUSE_ANCHORS.get(rule_id, ())
    if not all(anchor in basis.clause for anchor in anchors):
        return False
    clause = str(expected.get("条款", ""))
    return all(anchor in clause for anchor in anchors)


# ---------------------------------------------------------------------------
# 输出结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PerDayStat:
    """一个按日计费项目在本次核算里的口径明细。"""

    item_code: str
    item_name: str
    charge_days: int          # 去重后的计费天数（同一自然日多笔只计一天）
    charge_lines: int         # 原始笔数
    stay_days: int            # 本次核算采用的住院天数
    over_days: int            # 超计天数（≤0 表示没超）
    amount: Decimal           # 该项目按日计费的总金额
    source_row_refs: Tuple[str, ...] = ()
    out_of_stay_days: int = 0  # 其中落在住院期间外的天数（越期由 R1 逐条判）

    def as_dict(self) -> Dict[str, Any]:
        return {
            "item_code": self.item_code,
            "item_name": self.item_name,
            "charge_days": self.charge_days,
            "charge_lines": self.charge_lines,
            "stay_days": self.stay_days,
            "over_days": self.over_days,
            "amount": str(self.amount),
            "source_row_refs": list(self.source_row_refs),
            "out_of_stay_days": self.out_of_stay_days,
        }


@dataclass(frozen=True)
class OperatorResult:
    """一条算子结论：结论 + 疑点性质 + 依据 + 出处 + 涉及的金额与天数。"""

    rule_id: str
    verdict: str
    basis: RuleBasis
    flag_kind: str = ""
    violation_suspected: bool = False
    reason: str = ""
    detail: str = ""
    source_row_ref: str = ""
    fee_line_id: str = ""
    admission_hash: str = ""
    amount: Optional[Decimal] = None
    days: Optional[int] = None
    notes: Tuple[str, ...] = ()
    items: Tuple[PerDayStat, ...] = ()
    findings: Tuple["ConnotationFinding", ...] = ()

    @property
    def is_flag(self) -> bool:
        return self.verdict == OP_FLAG

    @property
    def is_pass(self) -> bool:
        return self.verdict == OP_PASS

    @property
    def is_undecidable(self) -> bool:
        return self.verdict == OP_UNDECIDABLE

    @property
    def evidence(self) -> Dict[str, str]:
        """依据（文件 + 文号 + 条款）。"""
        return self.basis.as_dict()

    def as_dict(self) -> Dict[str, Any]:
        """可 JSON 化的形态（给事件流、界面与导出用）。

        只带**元数据与出处**，不带患者明细文本；住院号只以加盐 HMAC 出现。
        """
        return {
            "rule_id": self.rule_id,
            "verdict": self.verdict,
            "flag_kind": self.flag_kind,
            "violation_suspected": self.violation_suspected,
            "evidence": self.evidence,
            "source_row_ref": self.source_row_ref,
            "fee_line_id": self.fee_line_id,
            "admission_hash": self.admission_hash,
            "amount": str(self.amount) if self.amount is not None else None,
            "days": self.days,
            "reason": self.reason,
            "detail": self.detail,
            "notes": list(self.notes),
            "items": [item.as_dict() for item in self.items],
            "findings": [finding.as_dict() for finding in self.findings],
        }


# ---------------------------------------------------------------------------
# R1 · 费用须落在住院期间
# ---------------------------------------------------------------------------


def _out_of_stay_days(moment: datetime, admission: AdmissionRef) -> int:
    """越了多少天（早于入院 / 晚于出院）。"""
    if moment.date() < admission.admit_time.date():
        return (admission.admit_time.date() - moment.date()).days
    if admission.discharge_time is not None and moment.date() > admission.discharge_time.date():
        return (moment.date() - admission.discharge_time.date()).days
    return 0


def evaluate_r1(
    fee_line: FeeLine,
    admission: Optional[AdmissionRef],
) -> OperatorResult:
    """R1：费用发生时间是否落在住院期间内。

    * 住院期间口径：**入院按时刻、出院按自然日** —— 出院当日仍算在院
      （HIS 的出院时间通常记 00:00，按时刻比较会把出院当天的费用全判成越期）；
    * 缺住院登记 → ``undecidable``（没有住院起止日就核不了，不猜）；
    * 住院登记与费用行不是同一次住院 → ``undecidable``（核错了对象等于没核）。
    """
    common = {
        "rule_id": RULE_R1,
        "basis": BASIS_R1,
        "fee_line_id": fee_line.fee_line_id,
        "admission_hash": admission_hash(fee_line.admission_no),
        "source_row_ref": fee_line.source_row_ref,
        "amount": fee_line.amount,
    }

    if admission is None:
        return OperatorResult(
            verdict=OP_UNDECIDABLE,
            reason="住院登记缺失，无法核对住院期间",
            detail="本次导出没有这笔费用对应的住院登记，住院起止日未知，不判越期。",
            notes=("缺住院登记 → 不可判定，需人工核实",),
            **common,
        )

    if admission.admission_no != fee_line.admission_no:
        return OperatorResult(
            verdict=OP_UNDECIDABLE,
            reason="住院登记与费用行不属于同一次住院",
            detail="拿到的住院登记与这笔费用对不上住院号，核对对象不对，不判越期。",
            notes=("住院登记与费用行住院号不一致 → 不可判定",),
            **common,
        )

    if admission.covers_fee(fee_line.occurred_at):
        return OperatorResult(
            verdict=OP_PASS,
            reason="费用发生时间落在住院期间内",
            detail=(
                f"住院期间 {admission.admit_time:%Y-%m-%d %H:%M} ~ "
                f"{admission.discharge_time:%Y-%m-%d %H:%M}"
                if admission.discharge_time is not None
                else f"住院期间 {admission.admit_time:%Y-%m-%d %H:%M} ~ 至今"
            )
            + f"，费用发生于 {fee_line.occurred_at:%Y-%m-%d %H:%M}，未越期。",
            days=0,
            **common,
        )

    days = _out_of_stay_days(fee_line.occurred_at, admission)
    if fee_line.occurred_at.date() < admission.admit_time.date():
        side = "早于入院时间"
    else:
        side = "晚于出院日期"
    return OperatorResult(
        verdict=OP_FLAG,
        flag_kind=FLAG_KIND_VIOLATION,
        violation_suspected=True,
        reason="费用日期不在住院期间",
        detail=(
            f"住院期间 {admission.admit_time:%Y-%m-%d %H:%M} ~ "
            + (
                f"{admission.discharge_time:%Y-%m-%d %H:%M}"
                if admission.discharge_time is not None
                else "至今"
            )
            + f"，费用发生于 {fee_line.occurred_at:%Y-%m-%d %H:%M}（{side}，越期 {days} 天）。"
        ),
        days=days,
        notes=(
            "越期费用行按 §4 智能审核规则条目第 6 项提示，违规定性由医保办人工确认。",
        ),
        **common,
    )


# ---------------------------------------------------------------------------
# R2 · 按日计费数量 ≤ 实际住院天数
# ---------------------------------------------------------------------------


def per_day_stay_days(
    admission: AdmissionRef,
    mode: str = STAY_DAYS_MODE_CHARGE,
) -> int:
    """按日计费口径下的实际住院天数。

    默认 ``charge_days``：``出院日期 − 入院日期``（出院当日不另计一天）。
    ``calendar_days``：``出院日期 − 入院日期 + 1``（入院与出院当日都算）。
    未出院按至今计。
    """
    end = admission.discharge_time
    if end is None:
        end = datetime.now(tz=SHANGHAI_TZ)
    span = (end.date() - admission.admit_time.date()).days
    if mode == STAY_DAYS_MODE_CALENDAR:
        return span + 1
    return max(span, 0)


def _resolve_stay_days(
    admission: AdmissionRef,
    stay_days: Optional[int],
    mode: str,
) -> Tuple[int, List[str]]:
    """定本次核算用的住院天数：显式传入优先，否则按口径推导。"""
    notes: List[str] = []
    derived = per_day_stay_days(admission, mode)
    if stay_days is None:
        notes.append(
            f"住院天数按「{'按日计费天数口径（出院当日不另计）' if mode == STAY_DAYS_MODE_CHARGE else '自然日口径（入院与出院当日都算）'}」"
            f"取 {derived} 天。"
        )
        return derived, notes
    if stay_days != derived:
        notes.append(
            f"住院天数采用传入口径 {stay_days} 天，与住院登记推导的 {derived} 天"
            f"（{mode}）不一致，按传入口径核算，请院内物价科确认口径。"
        )
    else:
        notes.append(f"住院天数 {stay_days} 天（与住院登记推导一致，{mode}）。")
    return stay_days, notes


def evaluate_r2(
    admission: Optional[AdmissionRef],
    fee_lines: Sequence[FeeLine],
    *,
    stay_days: Optional[int] = None,
    stay_days_mode: str = STAY_DAYS_MODE_CHARGE,
) -> OperatorResult:
    """R2：按日计费项目的计费天数是否超过实际住院天数。

    * **只管按日计费**（按次、按量不受住院天数约束）；
    * 计费天数按**自然日去重**（同一日多笔按日计费只计一天）—— 同日重复计费
      属于重复收费口径（R3/R4 内涵矩阵），不在本算子下判；
    * 计费方式未标注且目录未覆盖的行**不纳入**核算，只留说明，不猜；
    * 住院登记缺失 → ``undecidable``。
    """
    common: Dict[str, Any] = {
        "rule_id": RULE_R2,
        "basis": BASIS_R2,
    }

    if admission is None:
        return OperatorResult(
            verdict=OP_UNDECIDABLE,
            reason="住院登记缺失，无法核算按日计费天数",
            detail="没有住院登记就取不到实际住院天数，不判超标准收费。",
            notes=("缺住院登记 → 不可判定，需人工核实",),
            **common,
        )

    limit, notes = _resolve_stay_days(admission, stay_days, stay_days_mode)

    groups: Dict[str, Dict[str, Any]] = {}
    skipped_other_admission = 0
    unknown_charge_type = 0
    inferred_charge_type = 0
    for fee in fee_lines:
        if fee.admission_no != admission.admission_no:
            skipped_other_admission += 1
            continue
        if not fee.charge_type:
            unknown_charge_type += 1
            continue
        if fee.charge_type != CHARGE_TYPE_PER_DAY:
            continue
        if fee.charge_type_inferred:
            inferred_charge_type += 1
        bucket = groups.setdefault(
            fee.item_code,
            {
                "item_name": fee.item_name,
                "dates": set(),
                "lines": 0,
                "amount": Decimal("0"),
                "refs": [],
                "out_of_stay": set(),
            },
        )
        bucket["dates"].add(fee.occurred_at.date())
        bucket["lines"] += 1
        bucket["amount"] += fee.amount
        bucket["refs"].append(fee.source_row_ref)
        if not admission.covers_fee(fee.occurred_at):
            bucket["out_of_stay"].add(fee.occurred_at.date())

    if skipped_other_admission:
        notes.append(
            f"{skipped_other_admission} 条费用行不属于本次住院，未纳入核算。"
        )
    if unknown_charge_type:
        notes.append(
            f"{unknown_charge_type} 条费用行计费方式未标注且目录未覆盖，"
            "未纳入按日计费天数核算，需人工核实。"
        )
    if inferred_charge_type:
        notes.append(
            f"{inferred_charge_type} 条费用行的计费方式是按项目码目录推断的（标「推断」）。"
        )

    stats: List[PerDayStat] = []
    for item_code, bucket in sorted(groups.items()):
        charge_days = len(bucket["dates"])
        stats.append(
            PerDayStat(
                item_code=item_code,
                item_name=bucket["item_name"],
                charge_days=charge_days,
                charge_lines=bucket["lines"],
                stay_days=limit,
                over_days=charge_days - limit,
                amount=bucket["amount"],
                source_row_refs=tuple(bucket["refs"]),
                out_of_stay_days=len(bucket["out_of_stay"]),
            )
        )

    if not stats:
        return OperatorResult(
            verdict=OP_PASS,
            reason="本次导出中无按日计费项目",
            detail=(
                f"住院 {limit} 天，本次导出的费用行里没有按日计费项目，"
                "按日计费数量无从超过住院天数。"
            ),
            source_row_ref="",
            admission_hash=admission_hash(admission.admission_no),
            days=0,
            notes=tuple(notes),
            items=(),
            **common,
        )

    for stat in stats:
        if stat.charge_lines > stat.charge_days:
            notes.append(
                f"项目 {stat.item_code} {stat.item_name} 同日多笔按日计费"
                f"（{stat.charge_lines} 笔 / {stat.charge_days} 天），"
                "按日天数口径不重复计；重复计费请走 R3/R4 内涵矩阵判定。"
            )
        if stat.out_of_stay_days:
            notes.append(
                f"项目 {stat.item_code} {stat.item_name} 有 {stat.out_of_stay_days} 天"
                "落在住院期间外（逐条越期由 R1 判定）。"
            )

    offenders = [item for item in stats if item.over_days > 0]
    if not offenders:
        worst = max(stats, key=lambda item: item.charge_days)
        return OperatorResult(
            verdict=OP_PASS,
            reason="按日计费数量未超过实际住院天数",
            detail=(
                f"住院 {limit} 天；按日计费天数最多的项目 {worst.item_code} "
                f"{worst.item_name} 计费 {worst.charge_days} 天，未超过住院天数。"
            ),
            source_row_ref=worst.source_row_refs[0] if worst.source_row_refs else "",
            admission_hash=admission_hash(admission.admission_no),
            days=0,
            notes=tuple(notes),
            items=tuple(stats),
            **common,
        )

    worst = max(offenders, key=lambda item: item.over_days)
    detail_parts = [
        f"住院 {limit} 天；项目 {worst.item_code} {worst.item_name} 按日计费 "
        f"{worst.charge_days} 天，超计 {worst.over_days} 天"
        f"（按日计费总金额 {worst.amount} 元）。"
    ]
    if len(offenders) > 1:
        detail_parts.append(
            "同日超计的项目还有："
            + "、".join(
                f"{item.item_code} {item.item_name}（{item.charge_days} 天 / 超 {item.over_days} 天）"
                for item in offenders
                if item is not worst
            )
            + "。"
        )
    return OperatorResult(
        verdict=OP_FLAG,
        flag_kind=FLAG_KIND_VIOLATION,
        violation_suspected=True,
        reason="按日计费数量大于实际住院天数",
        detail="".join(detail_parts),
        source_row_ref=worst.source_row_refs[0] if worst.source_row_refs else "",
        admission_hash=admission_hash(admission.admission_no),
        amount=worst.amount,
        days=worst.over_days,
        notes=tuple(notes),
        items=tuple(stats),
        **common,
    )


# ---------------------------------------------------------------------------
# R5 · 费用记录须与医嘱 / 实际使用相符
# ---------------------------------------------------------------------------


def evaluate_r5(
    fee_line: Optional[FeeLine],
    *,
    order_hit: bool,
    execution_present: bool,
    order_ref: str = "",
    execution_ref: str = "",
    detail_hint: str = "",
) -> OperatorResult:
    """R5：费用记录能否与医嘱、执行记录对上。

    **只标依据不足，不判违规。** 没有医嘱或没有执行记录时，可能是漏导出、
    漏录执行，也可能确实是虚构项目 —— 但那要人工核实，不是规则比对能下的结论。
    所以这里的 ``flag_kind`` 恒为 ``evidence_missing``、``violation_suspected``
    恒为 ``False``，与 R1/R2 的 ``violation`` 明确区分开。

    * 无医嘱命中 → 标「无依据」；
    * 有医嘱但无执行记录 → 标「未见执行记录」。
    """
    common: Dict[str, Any] = {
        "rule_id": RULE_R5,
        "basis": BASIS_R5,
    }
    if fee_line is not None:
        common.update(
            {
                "fee_line_id": fee_line.fee_line_id,
                "admission_hash": admission_hash(fee_line.admission_no),
                "source_row_ref": fee_line.source_row_ref,
                "amount": fee_line.amount,
            }
        )

    if not order_hit:
        hint = f"（{detail_hint}）" if detail_hint else ""
        return OperatorResult(
            verdict=OP_FLAG,
            flag_kind=FLAG_KIND_EVIDENCE_MISSING,
            violation_suspected=False,
            reason="无依据",
            detail=(
                f"本次导出中查无对应医嘱{hint}，这笔费用回溯不到医嘱，"
                "依据不足，需人工核实（**不判违规**）。"
            ),
            notes=(
                "依据不足不等于违规：本产品只标记待核实，违规定性由医保办人工确认。",
            ),
            **common,
        )

    if not execution_present:
        hint = f"（{detail_hint}）" if detail_hint else ""
        return OperatorResult(
            verdict=OP_FLAG,
            flag_kind=FLAG_KIND_EVIDENCE_MISSING,
            violation_suspected=False,
            reason="未见执行记录",
            detail=(
                f"医嘱在{hint}，但计费窗口内没有护理执行记录，"
                "依据不完整，需人工核实（**不判违规**）。"
            ),
            notes=(
                "未见执行记录可能是漏录执行，不直接定性为虚构项目。",
            ),
            **common,
        )

    refs = "、".join(part for part in (order_ref, execution_ref) if part)
    return OperatorResult(
        verdict=OP_PASS,
        reason="费用记录与医嘱、执行记录相符",
        detail=(
            f"医嘱与执行记录均已回溯到（{refs}），费用记录与医嘱 / 实际使用相符。"
            if refs
            else "医嘱与执行记录均已回溯到，费用记录与医嘱 / 实际使用相符。"
        ),
        notes=(),
        **common,
    )


def evaluate_r5_from_decision(
    decision: AttributionDecision,
    fee_line: Optional[FeeLine] = None,
) -> OperatorResult:
    """从归因结论（``AttributionDecision``）推出 R5 的结论。

    * 已拒判 → 视作「查无对应医嘱」（带出拒判理由作为说明）；
    * 已绑定 / 歧义 → 医嘱在，看有没有回溯到执行记录。
    """
    if decision.verdict == DECISION_REJECTED:
        hint = "；".join(item.label for item in decision.rejection_reasons if item.label)
        return evaluate_r5(
            fee_line,
            order_hit=False,
            execution_present=False,
            detail_hint=hint,
        )

    has_execution = any(
        bool(candidate.execution_no) for candidate in decision.candidates
    )
    order_ref = ""
    execution_ref = ""
    if decision.candidates:
        first = decision.candidates[0]
        order_ref = first.source_row_refs.get("order", "")
        execution_ref = first.source_row_refs.get("execution", "")
    return evaluate_r5(
        fee_line,
        order_hit=True,
        execution_present=has_execution,
        order_ref=order_ref,
        execution_ref=execution_ref,
    )


# ---------------------------------------------------------------------------
# R3 / R4 · 重复收费与分解项目收费（依赖院内项目内涵矩阵 → 半判定）
# ---------------------------------------------------------------------------
#
# 官方口径（domain/rules/医保违规负面清单.md §3.3）：
#
# * **重复收费**：已收取某诊疗项目费用，再单独收取该项目内涵或步骤已包含的相关项目费用；
# * **分解项目收费**：将一个项目内涵、步骤分解为若干项目分别收费。
#
# 两条规则**都依赖院内项目内涵矩阵**——矩阵是院内资产（医疗服务价格项目内涵），
# 不是官方逐项对照表。矩阵没覆盖的 (项目, 项目) 对，本产品**判不了**：
# 既不能说「重复收费」（没依据），也不能说「没问题」（矩阵没这条）——
# 一律输出「不可判定 · 需人工核实」，**宁可不可判定，不猜**。
#
# **R3 与 R4 的形态判别**（同一组不会既报 R3 又报 R4，避免同一笔钱被重复计入退费建议）：
#
# * 同一主项下被单独收取的**项目种类数 = 1** → R3（重复收取了一项）；
# * 同一主项下被单独收取的**项目种类数 ≥ 2** → R4（主项被拆成若干项分别收费）。
#
# 依据口径见 :data:`BASIS_R3` / :data:`BASIS_R4`。

#: R4 的形态门槛：同一主项下被单独收取的项目种类数 ≥ 该值即判「分解项目收费」
SPLIT_MIN_FOR_R4 = 2

#: 待补矩阵条目建议的默认条数（界面一次显示不完，按需调）
PENDING_SUGGESTION_LIMIT = 20

#: 项目种类超过该数时，待补建议只在**同归集类别**内两两配对，避免建议量失控
PENDING_MAX_CODES = 80


@dataclass(frozen=True)
class MainItem:
    """被拆分 / 被包含的「主项目」。

    R3 的主项隐含在「本次住院已收取的项目」里（谁已收费谁就是主项）；
    R4 可显式给出被拆分的主项目（官方案例 fraud-005 就是「某检查项目 300 元
    含 A+B 两个步骤，机构拆开分别收费」）。
    """

    item_code: str
    item_name: str = ""
    amount: Optional[Decimal] = None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "item_code": self.item_code,
            "item_name": self.item_name,
            "amount": str(self.amount) if self.amount is not None else None,
        }


def main_item_from_mapping(payload: Mapping[str, Any]) -> MainItem:
    """从金标准 / 导出里的主项目字典构造 :class:`MainItem`（金额转 Decimal）。"""
    raw_amount = payload.get("amount")
    amount: Optional[Decimal] = None
    if raw_amount not in (None, ""):
        try:
            amount = Decimal(str(raw_amount))
        except (InvalidOperation, ValueError):
            amount = None
    return MainItem(
        item_code=str(payload.get("item_code") or "").strip(),
        item_name=str(payload.get("item_name") or "").strip(),
        amount=amount,
    )


@dataclass(frozen=True)
class PendingMatrixEntry:
    """一条待补的项目内涵矩阵条目建议。

    含义：同一次住院里**同时收取过**这两个项目，而院内矩阵没说清二者的内涵
    关系 —— 到底谁包含谁，需要物价科按本省项目内涵确认。
    """

    code_a: str
    name_a: str
    code_b: str
    name_b: str
    same_category: bool = False
    reason: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "code_a": self.code_a,
            "name_a": self.name_a,
            "code_b": self.code_b,
            "name_b": self.name_b,
            "same_category": self.same_category,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ConnotationFinding:
    """一组「主项 → 被单独收取的项目」的判定结果（R3 / R4 共用）。

    * ``parent_code`` —— 已收取的主项（内涵来源）；
    * ``children`` —— 被单独收取的费用行（每个 HIS 行号可点回原文）；
    * ``split_count`` —— 被单独收取的**项目种类数**（R3 判 1，R4 判 ≥2）；
    * ``path`` —— 传递包含时的证据链（如 ``0329002 → 0312004 → 0305008``）。
    """

    parent_code: str
    parent_name: str = ""
    parent_refs: Tuple[str, ...] = ()
    children: Tuple[FeeLine, ...] = ()
    child_relations: Tuple[str, ...] = ()
    child_paths: Tuple[Tuple[str, ...], ...] = ()
    relation: str = ""
    path: Tuple[str, ...] = ()
    basis: str = ""
    confirmed: bool = False
    note: str = ""

    @property
    def child_codes(self) -> Tuple[str, ...]:
        """被单独收取的**项目种类**（去重、保持首次出现顺序）。"""
        seen: Set[str] = set()
        out: List[str] = []
        for line in self.children:
            if line.item_code in seen:
                continue
            seen.add(line.item_code)
            out.append(line.item_code)
        return tuple(out)

    @property
    def split_count(self) -> int:
        return len(self.child_codes)

    @property
    def amount(self) -> Decimal:
        return sum((line.amount for line in self.children), Decimal("0"))

    @property
    def source_row_ref(self) -> str:
        return self.children[0].source_row_ref if self.children else ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "parent_code": self.parent_code,
            "parent_name": self.parent_name,
            "parent_refs": list(self.parent_refs),
            "child_codes": list(self.child_codes),
            "child_names": [line.item_name for line in self.children],
            "child_refs": [line.source_row_ref for line in self.children],
            "child_amounts": [str(line.amount) for line in self.children],
            "split_count": self.split_count,
            "amount": str(self.amount),
            "relation": self.relation,
            "path": list(self.path),
            "child_relations": list(self.child_relations),
            "basis": self.basis,
            "confirmed": self.confirmed,
            "note": self.note,
        }


@dataclass(frozen=True)
class ConnotationAnalysis:
    """R3 / R4 的共同底座：本次住院已收项目与内涵矩阵的对账结果。"""

    findings: Tuple[ConnotationFinding, ...] = ()
    matrix_available: bool = True
    matrix_note: str = ""
    comparable: bool = False
    covered_pairs: int = 0
    candidate_pairs: int = 0
    pending: Tuple[PendingMatrixEntry, ...] = ()
    pending_total: int = 0
    distinct_codes: int = 0
    skipped_other_admission: int = 0
    same_code_duplicates: Tuple[str, ...] = ()

    def findings_of_shape(self, rule_id: str) -> Tuple[ConnotationFinding, ...]:
        """按形态取子集：R3 取单项组，R4 取多项组（两者互斥）。"""
        if rule_id == RULE_R3:
            return tuple(f for f in self.findings if f.split_count == 1)
        if rule_id == RULE_R4:
            return tuple(
                f for f in self.findings if f.split_count >= SPLIT_MIN_FOR_R4
            )
        return ()


def _group_by_code(lines: Sequence[FeeLine]) -> Dict[str, List[FeeLine]]:
    grouped: Dict[str, List[FeeLine]] = {}
    for line in lines:
        grouped.setdefault(line.item_code, []).append(line)
    return grouped


def analyze_connotation(
    fee_lines: Sequence[FeeLine],
    matrix: ConnotationMatrix,
    *,
    admission_no: str = "",
    main_item: Optional[MainItem] = None,
    pending_limit: int = PENDING_SUGGESTION_LIMIT,
) -> ConnotationAnalysis:
    """把「本次住院已收取的项目」与项目内涵矩阵对一遍。

    这一步只回答**哪些组合的内涵关系被矩阵覆盖到了**，判成 R3 还是 R4
    由两个算子各自按形态取 —— 两边看到的永远是同一份事实。

    * 主项来源：本次住院**已收取**的项目（谁收过谁就是主项）；
      R4 另可显式给出一个**未收取**的主项目（被拆分的那一项）。
    * 覆盖判定用 ``matrix.ancestors()`` 反查（矩阵里能作为主项的码），
      复杂度 O(项目种类 × 平均祖先数)，不做 O(n²) 全量两两比对。
    """
    lines = list(fee_lines)
    skipped = 0
    if admission_no:
        kept = [line for line in lines if line.admission_no == admission_no]
        skipped = len(lines) - len(kept)
        lines = kept

    by_code = _group_by_code(lines)
    codes = list(by_code.keys())

    # 同一项目码多笔收取 —— 不在 R3 口径内（矩阵不表达同项重复计费），只留说明
    duplicates = tuple(
        code for code, group in by_code.items() if len(group) > 1
    )

    covered: Dict[str, Dict[str, Tuple[str, Tuple[str, ...], str, bool]]] = {}
    covered_pairs = 0

    if matrix.available:
        for child_code in codes:
            for parent_code in matrix.ancestors(child_code):
                if parent_code not in by_code:
                    # 主项本身没收费 → 不是「已收取主项又重复收取」（R3 口径）
                    continue
                verdict = matrix.verdict(parent_code, child_code)
                if not verdict.covered:
                    continue
                bucket = covered.setdefault(parent_code, {})
                if child_code in bucket:
                    continue
                bucket[child_code] = (
                    verdict.relation or "",
                    tuple(verdict.path),
                    verdict.basis,
                    verdict.confirmed,
                )
                covered_pairs += 1

        if main_item is not None and main_item.item_code:
            extra_children: Dict[str, Tuple[str, Tuple[str, ...], str, bool]] = {}
            for child_code in codes:
                if child_code == main_item.item_code:
                    continue
                verdict = matrix.verdict(main_item.item_code, child_code)
                if not verdict.covered:
                    continue
                extra_children[child_code] = (
                    verdict.relation or "",
                    tuple(verdict.path),
                    verdict.basis,
                    verdict.confirmed,
                )
                covered_pairs += 1
            if extra_children:
                bucket = covered.setdefault(main_item.item_code, {})
                for child_code, detail in extra_children.items():
                    bucket.setdefault(child_code, detail)

    findings: List[ConnotationFinding] = []
    for parent_code, child_map in covered.items():
        children: List[FeeLine] = []
        relations: List[str] = []
        paths: List[Tuple[str, ...]] = []
        basis_text = ""
        confirmed = True
        for child_code in sorted(child_map):
            relation, path, edge_basis, edge_confirmed = child_map[child_code]
            children.extend(by_code.get(child_code, []))
            relations.append(relation)
            paths.append(path)
            if not basis_text:
                basis_text = edge_basis
            confirmed = confirmed and edge_confirmed
        parent_group = by_code.get(parent_code, [])
        if parent_group:
            parent_name = parent_group[0].item_name
        elif (
            main_item is not None
            and parent_code == main_item.item_code
            and main_item.item_name
        ):
            # 显式给出的主项目未必单独收费，名称从主项目取
            parent_name = main_item.item_name
        else:
            parent_name = matrix.item_name(parent_code)
        relations_unique = list(dict.fromkeys(rel for rel in relations if rel))
        findings.append(
            ConnotationFinding(
                parent_code=parent_code,
                parent_name=parent_name,
                parent_refs=tuple(line.source_row_ref for line in parent_group),
                children=tuple(children),
                child_relations=tuple(relations),
                child_paths=tuple(paths),
                relation=(
                    "直接包含"
                    if "直接包含" in relations_unique
                    else (relations_unique[0] if relations_unique else "")
                ),
                path=paths[0] if paths else (),
                basis=basis_text,
                confirmed=confirmed,
            )
        )

    comparable = len(codes) >= 2 or bool(
        main_item is not None and main_item.item_code and codes
    )

    pending: Tuple[PendingMatrixEntry, ...] = ()
    pending_total = 0
    candidate_pairs = 0
    if matrix.available and not findings:
        pending, pending_total = suggest_matrix_entries(
            lines, matrix, limit=pending_limit, main_item=main_item
        )
        candidate_pairs = pending_total

    return ConnotationAnalysis(
        findings=tuple(findings),
        matrix_available=matrix.available,
        matrix_note=matrix.degraded_reason,
        comparable=comparable,
        covered_pairs=covered_pairs,
        candidate_pairs=candidate_pairs,
        pending=pending,
        pending_total=pending_total,
        distinct_codes=len(codes),
        skipped_other_admission=skipped,
        same_code_duplicates=duplicates,
    )


def suggest_matrix_entries(
    fee_lines: Sequence[FeeLine],
    matrix: ConnotationMatrix,
    *,
    limit: int = PENDING_SUGGESTION_LIMIT,
    max_codes: int = PENDING_MAX_CODES,
    main_item: Optional[MainItem] = None,
) -> Tuple[Tuple[PendingMatrixEntry, ...], int]:
    """给院内物价科的「待补矩阵条目」建议。

    只列**同一次住院里同时收取过**的项目两两组合 —— 同一住院里一起收过的项目，
    才可能是重复 / 分解收费的一对。矩阵已覆盖的组合不再列。
    ``main_item`` 显式给出时，主项目也参与两两配对（它未必单独收费）。

    返回 ``(建议条目, 建议总数)``；条目按「同归集类别优先」排序。
    """
    by_code = _group_by_code(fee_lines)
    # 主项目未必单独收费，但它与这些费用行仍是「可能互相包含」的一对
    extra: Dict[str, str] = {}
    extra_category: Dict[str, str] = {}
    if main_item is not None and main_item.item_code and main_item.item_code not in by_code:
        extra[main_item.item_code] = main_item.item_name
        extra_category[main_item.item_code] = ""
    codes = list(by_code.keys()) + list(extra.keys())

    def _name_of(code: str) -> str:
        if code in by_code:
            return by_code[code][0].item_name
        return extra.get(code, "")

    def _category_of(code: str) -> str:
        if code in by_code:
            return by_code[code][0].category_14
        return extra_category.get(code, "")

    pairs: List[Tuple[str, str, bool]] = []
    if len(codes) > max_codes:
        # 项目种类过多时只在同归集类别内两两配对，避免建议量失控
        by_category: Dict[str, List[str]] = {}
        for code in codes:
            by_category.setdefault(_category_of(code) or "", []).append(code)
        for cat_codes in by_category.values():
            for index, first in enumerate(cat_codes):
                for second in cat_codes[index + 1 :]:
                    pairs.append((first, second, True))
    else:
        for index, first in enumerate(codes):
            for second in codes[index + 1 :]:
                pairs.append((first, second, _category_of(first) == _category_of(second)))
        pairs.sort(key=lambda item: (not item[2], item[0], item[1]))

    entries: List[PendingMatrixEntry] = []
    total = 0
    for first, second, same_category in pairs:
        if (
            matrix.verdict(first, second).covered
            or matrix.verdict(second, first).covered
        ):
            continue
        total += 1
        if len(entries) >= limit:
            continue
        entries.append(
            PendingMatrixEntry(
                code_a=first,
                name_a=_name_of(first),
                code_b=second,
                name_b=_name_of(second),
                same_category=same_category,
                reason=(
                    "同一次住院里同时收取，需院内物价科按本省项目内涵确认二者是否互相包含"
                    + ("（同归集类别，建议优先补录）" if same_category else "")
                ),
            )
        )
    return tuple(entries), total


def _unique_amount(
    findings: Sequence[ConnotationFinding],
) -> Tuple[Decimal, List[str], List[str]]:
    """把各组的疑点费用行去重后累加金额（同一笔费用不被重复计入退费建议）。"""
    seen: Set[str] = set()
    total = Decimal("0")
    refs: List[str] = []
    ids: List[str] = []
    for finding in findings:
        for line in finding.children:
            if line.fee_line_id in seen:
                continue
            seen.add(line.fee_line_id)
            total += line.amount
            refs.append(line.source_row_ref)
            ids.append(line.fee_line_id)
    return total, refs, ids


def _finding_detail(finding: ConnotationFinding, rule_id: str) -> str:
    parent = f"{finding.parent_code} {finding.parent_name}".strip()
    children = "、".join(
        f"{line.item_code} {line.item_name}（{line.amount} 元）"
        for line in finding.children
    )
    if rule_id == RULE_R3:
        return (
            f"已收取主项「{parent}」，其内涵已包含「{children}」，"
            f"属重复收取（{finding.relation}），涉及金额 {finding.amount} 元。"
        )
    return (
        f"主项「{parent}」被拆成 {finding.split_count} 项分别收费：{children}，"
        f"属分解项目收费（{finding.relation}），涉及金额 {finding.amount} 元。"
    )


def _pending_note(analysis: ConnotationAnalysis) -> str:
    """待补矩阵条目建议的说明文案。"""
    if not analysis.pending:
        return (
            f"本次住院内可比对的项目组合共 {analysis.candidate_pairs} 组，"
            "矩阵均未覆盖，需人工核实。"
        )
    items = "；".join(
        f"{index + 1}) {entry.code_a} {entry.name_a} × {entry.code_b} {entry.name_b}"
        for index, entry in enumerate(analysis.pending)
    )
    extra = analysis.pending_total - len(analysis.pending)
    suffix = f"（另有 {extra} 组未列）" if extra > 0 else ""
    return f"待补矩阵条目建议共 {analysis.pending_total} 组{suffix}：{items}"


def _common_notes(analysis: ConnotationAnalysis) -> List[str]:
    notes: List[str] = []
    if analysis.skipped_other_admission:
        notes.append(
            f"{analysis.skipped_other_admission} 条费用行不属于本次住院，未纳入判定。"
        )
    if analysis.same_code_duplicates:
        notes.append(
            "同一项目码在本次住院内多笔收取："
            + "、".join(analysis.same_code_duplicates)
            + "（本算子只按内涵矩阵判定重复 / 分解收费，同项重复计费不在此口径内，需人工核实）。"
        )
    return notes


def evaluate_r3(
    admission: Optional[AdmissionRef],
    fee_lines: Sequence[FeeLine],
    matrix: ConnotationMatrix,
    *,
    main_item: Optional[MainItem] = None,
) -> OperatorResult:
    """R3 重复收费：已收取项目 A，再单独收取 A 内涵（或步骤）已包含的项目 B。

    * 矩阵覆盖到 (A, B) 且 A、B 都已收费 → 疑点（``violation``）；
    * 矩阵未覆盖 → **不可判定 · 需人工核实**，并给出待补矩阵条目建议；
    * 矩阵不可用 → 不可判定（矩阵不可用），不静默当空矩阵；
    * 同一主项下拆出多项（≥2）时属 R4 形态，本算子不重复报出。
    """
    analysis = analyze_connotation(
        fee_lines,
        matrix,
        admission_no=admission.admission_no if admission is not None else "",
        main_item=main_item,
    )
    notes = _common_notes(analysis)
    common: Dict[str, Any] = {
        "rule_id": RULE_R3,
        "basis": BASIS_R3,
        "admission_hash": (
            admission_hash(admission.admission_no) if admission is not None else ""
        ),
    }

    if not analysis.matrix_available:
        return OperatorResult(
            verdict=OP_UNDECIDABLE,
            reason="矩阵不可用",
            detail=(
                f"项目内涵矩阵{analysis.matrix_note or '不可用'}，"
                "无法核对是否重复收费，需人工核实。"
            ),
            notes=tuple(notes),
            **common,
        )

    r3_findings = analysis.findings_of_shape(RULE_R3)
    if r3_findings:
        amount, refs, ids = _unique_amount(r3_findings)
        detail = "".join(_finding_detail(item, RULE_R3) for item in r3_findings)
        for item in r3_findings:
            if not item.confirmed:
                notes.append(
                    f"主项 {item.parent_code} 的内涵关系为院内口径基线（尚未经物价科确认），"
                    "定性为疑点，退费建议请人工复核。"
                )
            if item.path and len(item.path) > 2:
                notes.append(
                    f"证据链：{' → '.join(item.path)}（传递包含）。"
                )
        return OperatorResult(
            verdict=OP_FLAG,
            flag_kind=FLAG_KIND_VIOLATION,
            violation_suspected=True,
            reason="已收取主项费用，又单独收取其内涵已包含的项目",
            detail=detail,
            source_row_ref=refs[0] if refs else "",
            fee_line_id=ids[0] if ids else "",
            amount=amount,
            notes=tuple(notes),
            findings=r3_findings,
            **common,
        )

    r4_findings = analysis.findings_of_shape(RULE_R4)
    if r4_findings:
        notes.append(
            f"本次查到的 {len(r4_findings)} 组组合均为「同一主项被拆成多项分别收费」形态，"
            "按 R4 分解项目收费口径判定，本算子不重复报出。"
        )
        return OperatorResult(
            verdict=OP_PASS,
            reason="未发现重复收费形态的组合",
            detail=(
                "本次住院内未查到「已收主项又单独收取其内涵已含项目」形态的组合。"
            ),
            notes=tuple(notes),
            **common,
        )

    if analysis.comparable:
        notes.append(_pending_note(analysis))
        return OperatorResult(
            verdict=OP_UNDECIDABLE,
            reason=NOTE_UNCOVERED,
            detail=(
                f"本次住院内同时收取的项目组合共 {analysis.candidate_pairs} 组，"
                "项目内涵矩阵均未覆盖，判不了重复收费 —— 需人工核实，不猜。"
            ),
            notes=tuple(notes),
            **common,
        )

    return OperatorResult(
        verdict=OP_PASS,
        reason="本次导出中无可比对的组合",
        detail="本次住院只涉及一种项目，没有可比对的项目组合，未发现重复收费。",
        notes=tuple(notes),
        **common,
    )


def evaluate_r4(
    admission: Optional[AdmissionRef],
    fee_lines: Sequence[FeeLine],
    matrix: ConnotationMatrix,
    *,
    main_item: Optional[MainItem] = None,
) -> OperatorResult:
    """R4 分解项目收费：把一个项目内涵、步骤拆成若干项目分别收费。

    * 主项的内涵覆盖了**≥2 项**已收费项目 → 疑点（``violation``）；
    * 只覆盖 1 项 → 属 R3 重复收费形态，本算子不重复报出；
    * 矩阵未覆盖 → **不可判定 · 需人工核实** + 待补矩阵条目建议；
    * 矩阵不可用 → 不可判定（矩阵不可用）。
    """
    analysis = analyze_connotation(
        fee_lines,
        matrix,
        admission_no=admission.admission_no if admission is not None else "",
        main_item=main_item,
    )
    notes = _common_notes(analysis)
    common: Dict[str, Any] = {
        "rule_id": RULE_R4,
        "basis": BASIS_R4,
        "admission_hash": (
            admission_hash(admission.admission_no) if admission is not None else ""
        ),
    }

    if not analysis.matrix_available:
        return OperatorResult(
            verdict=OP_UNDECIDABLE,
            reason="矩阵不可用",
            detail=(
                f"项目内涵矩阵{analysis.matrix_note or '不可用'}，"
                "无法核对是否分解项目收费，需人工核实。"
            ),
            notes=tuple(notes),
            **common,
        )

    r4_findings = analysis.findings_of_shape(RULE_R4)
    if r4_findings:
        amount, refs, ids = _unique_amount(r4_findings)
        detail = "".join(_finding_detail(item, RULE_R4) for item in r4_findings)
        for item in r4_findings:
            if not item.confirmed:
                notes.append(
                    f"主项 {item.parent_code} 的内涵关系为院内口径基线（尚未经物价科确认），"
                    "定性为疑点，退费建议请人工复核。"
                )
            if item.path and len(item.path) > 2:
                notes.append(f"证据链：{' → '.join(item.path)}（传递包含）。")
        return OperatorResult(
            verdict=OP_FLAG,
            flag_kind=FLAG_KIND_VIOLATION,
            violation_suspected=True,
            reason="同一诊疗被拆成多项分别收费",
            detail=detail,
            source_row_ref=refs[0] if refs else "",
            fee_line_id=ids[0] if ids else "",
            amount=amount,
            notes=tuple(notes),
            findings=r4_findings,
            **common,
        )

    r3_findings = analysis.findings_of_shape(RULE_R3)
    if r3_findings:
        notes.append(
            f"本次查到的 {len(r3_findings)} 组组合均为「单独收取一项」形态，"
            "按 R3 重复收费口径判定，本算子不重复报出。"
        )
        return OperatorResult(
            verdict=OP_PASS,
            reason="未发现分解项目收费形态的组合",
            detail="本次住院内未查到同一主项被拆成多项分别收费的组合。",
            notes=tuple(notes),
            **common,
        )

    if analysis.comparable:
        notes.append(_pending_note(analysis))
        return OperatorResult(
            verdict=OP_UNDECIDABLE,
            reason=NOTE_UNCOVERED,
            detail=(
                f"本次住院内同时收取的项目组合共 {analysis.candidate_pairs} 组，"
                "项目内涵矩阵均未覆盖，判不了分解项目收费 —— 需人工核实，不猜。"
            ),
            notes=tuple(notes),
            **common,
        )

    return OperatorResult(
        verdict=OP_PASS,
        reason="本次导出中无可比对的组合",
        detail="本次住院只涉及一种项目，没有可比对的项目组合，未发现分解项目收费。",
        notes=tuple(notes),
        **common,
    )


__all__ = [
    "BASIS_R1",
    "BASIS_R2",
    "BASIS_R3",
    "BASIS_R4",
    "BASIS_R5",
    "BASIS_R6",
    "BASIS_R8",
    "BASIS_R9",
    "BASIS_R10",
    "BASIS_R11",
    "CLAUSE_ANCHORS",
    "FLAG_KIND_EVIDENCE_MISSING",
    "FLAG_KIND_VIOLATION",
    "OP_FLAG",
    "OP_PASS",
    "OP_UNDECIDABLE",
    "RULE_BASIS",
    "RULE_R1",
    "RULE_R2",
    "RULE_R3",
    "RULE_R4",
    "RULE_R5",
    "RULE_R6",
    "RULE_R8",
    "RULE_R9",
    "RULE_R10",
    "RULE_R11",
    "SPLIT_MIN_FOR_R4",
    "STAY_DAYS_MODE_CALENDAR",
    "STAY_DAYS_MODE_CHARGE",
    "ConnotationAnalysis",
    "ConnotationFinding",
    "MainItem",
    "OperatorResult",
    "PendingMatrixEntry",
    "PerDayStat",
    "RuleBasis",
    "analyze_connotation",
    "basis_matches",
    "evaluate_r1",
    "evaluate_r2",
    "evaluate_r3",
    "evaluate_r4",
    "evaluate_r5",
    "evaluate_r5_from_decision",
    "main_item_from_mapping",
    "per_day_stay_days",
    "suggest_matrix_entries",
]
