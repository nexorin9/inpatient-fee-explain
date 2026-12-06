"""判定算子 R6 / R8 / R9 / R10 / R11：单据必填项、结算单据、自费同意、14 类归集、导出脱敏。

R1–R5 判的是「**这笔费用本身合不合规**」；这一组判的是另一件事：
「**我们出具的凭据够不够、准不准、能不能出院**」。

家属当面拿着《住院费用解释单》问医保办时，「有没有据可依」本身就是一项要核的事：

* **R6 如实出具费用单据**（国务院令第 735 号第十五条）——
  解释单必填项是否齐全：项目名 / 金额 / 发生时间 / 医嘱号 / 执行记录号。
  **缺哪一项就报哪一项**，不写「格式不规范」这种没法改的话。
* **R8 医保直接结算须提供结算单据**（国家医保局令第 2 号第二十三条）——
  同一套结构校验扩到医保结算单据。
* **R9 自费项须经参保人或近亲属同意**（国家医保局令第 2 号第十五条）——
  自费类费用行要查知情同意记录。**院内表单未接入时输出「不可判定 · 需人工核实」**，
  绝不默认「已同意」——默认同意等于替家属签字。
* **R10 14 类费用归集口径**（《医疗保障基金结算清单填写规范》医疗收费信息 98 项）——
  费用行 → 14 类归集，结果写进依据卡的「归集口径行」；字典未覆盖即「字典未覆盖」，**不猜类别**。
* **R11 费用明细不得违规外流**（国务院令第 735 号第十六条）——
  导出物统一掩码（住院号脱敏、姓名掩码），未授权科室导出被拒。

**为什么必填项清单集中在这里**：R6 与 R8 用同一套字段校验，一旦字段清单散进
解释单模板与结算单模板，两边迟早会走偏 —— 所以清单只在本模块定义一次，
模板侧只引用。

**输出里不带患者明细文本**：结论只说「缺哪一项」「哪一列没脱敏」，
不把项目名、金额、医嘱内容抄进 detail —— 依据卡是给窗口看的，不是病历副本。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..audit.hmac import admission_hash
from ..outbound.masking import (
    classify_column,
    is_masked,
    mask_admission_no,
    mask_name,
)
from .matrix import (
    CATEGORY_14_ORDER,
    STATUS_COVERED,
    STATUS_MISS,
    STATUS_UNAVAILABLE,
    Category14Dictionary,
)
from .operators import (
    BASIS_R10,
    BASIS_R11,
    BASIS_R6,
    BASIS_R8,
    BASIS_R9,
    FLAG_KIND_EVIDENCE_MISSING,
    FLAG_KIND_VIOLATION,
    OP_FLAG,
    OP_PASS,
    OP_UNDECIDABLE,
    RULE_R10,
    RULE_R11,
    RULE_R6,
    RULE_R8,
    RULE_R9,
    OperatorResult,
)

# ---------------------------------------------------------------------------
# 单据必填项（R6 / R8 共用）
# ---------------------------------------------------------------------------

#: 单据必填项：``(字段名, 中文名)``。缺哪一项就报哪一项的中文名。
DOCUMENT_REQUIRED_FIELDS: Tuple[Tuple[str, str], ...] = (
    ("item_name", "项目名"),
    ("amount", "金额"),
    ("occurred_at", "发生时间"),
    ("order_no", "医嘱号"),
    ("execution_no", "执行记录号"),
)

#: 单据种类 → 中文名
DOCUMENT_KINDS: Dict[str, str] = {
    "explanation": "住院费用解释单",
    "settlement": "医保结算单据",
}


def _is_blank(value: Any) -> bool:
    """空值判定：None、空串、纯空白都算缺。"""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    return False


def _amount_ok(value: Any) -> bool:
    """金额是否是一个可解析的数（金额不能填「详见医嘱」）。"""
    if _is_blank(value):
        return False
    try:
        Decimal(str(value))
    except (InvalidOperation, ValueError, ArithmeticError):
        return False
    return True


def missing_document_fields(
    fields: Mapping[str, Any],
    required: Sequence[Tuple[str, str]] = DOCUMENT_REQUIRED_FIELDS,
) -> List[str]:
    """列出单据缺哪几个必填项（返回中文名清单，**缺一项报一项**）。

    金额额外做一次可解析性校验：填了但不是数，按缺项报（而不是另开一个
    「金额格式不对」的分类 —— 收费员改起来是同一件事）。
    """
    missing: List[str] = []
    for key, label in required:
        value = fields.get(key)
        if key == "amount":
            if not _amount_ok(value):
                missing.append(label)
            continue
        if _is_blank(value):
            missing.append(label)
    return missing


def _document_title(kind: str) -> str:
    return DOCUMENT_KINDS.get(kind, kind or "单据")


def evaluate_r6(document: Mapping[str, Any]) -> OperatorResult:
    """R6：如实出具费用单据 —— 《住院费用解释单》必填项结构校验。

    * 必填项齐全 → ``pass``；
    * 缺项 → ``flag``（``violation``），**逐项列出缺哪一项**。
    """
    fields = document.get("fields", {}) if isinstance(document, Mapping) else {}
    fields = fields if isinstance(fields, Mapping) else {}
    missing = missing_document_fields(fields)
    title = _document_title(str(document.get("kind", "") if isinstance(document, Mapping) else ""))

    common: Dict[str, Any] = {"rule_id": RULE_R6, "basis": BASIS_R6}

    if missing:
        return OperatorResult(
            verdict=OP_FLAG,
            flag_kind=FLAG_KIND_VIOLATION,
            violation_suspected=True,
            reason=f"{title}必填项缺失：{'、'.join(missing)}",
            detail=(
                f"{title}缺少必填项 {'、'.join(missing)}，"
                "未如实出具费用单据，相关资料，须补齐后再出具。"
            ),
            notes=(
                "缺项已逐项列明，补齐对应字段即可通过本项校验。",
                "解释单必填项依据《医疗保障基金使用监督管理条例》第十五条。",
            ),
            **common,
        )

    return OperatorResult(
        verdict=OP_PASS,
        reason=f"{title}必填项齐全",
        detail=(
            f"{title}必填项齐全（项目名 / 金额 / 发生时间 / 医嘱号 / 执行记录号），"
            "结构校验通过。"
        ),
        notes=(),
        **common,
    )


def evaluate_r8(document: Mapping[str, Any]) -> OperatorResult:
    """R8：医保直接结算须提供结算单据 —— 结算单据必填项结构校验。

    与 R6 同一套字段清单，但依据与单据种类不同（医保直接结算场景）。
    """
    fields = document.get("fields", {}) if isinstance(document, Mapping) else {}
    fields = fields if isinstance(fields, Mapping) else {}
    missing = missing_document_fields(fields)
    title = _document_title(str(document.get("kind", "") if isinstance(document, Mapping) else ""))

    common: Dict[str, Any] = {"rule_id": RULE_R8, "basis": BASIS_R8}

    if missing:
        return OperatorResult(
            verdict=OP_FLAG,
            flag_kind=FLAG_KIND_VIOLATION,
            violation_suspected=True,
            reason=f"{title}必填项缺失：{'、'.join(missing)}",
            detail=(
                f"{title}缺少必填项 {'、'.join(missing)}，"
                "未按规定提供费用结算单据和相关资料，须补齐后再提供。"
            ),
            notes=(
                "医保直接结算须提供结算单据，依据《医疗机构医疗保障定点管理暂行办法》第二十三条。",
            ),
            **common,
        )

    return OperatorResult(
        verdict=OP_PASS,
        reason=f"{title}必填项齐全",
        detail=(
            f"{title}必填项齐全（项目名 / 金额 / 发生时间 / 医嘱号 / 执行记录号），"
            "结构校验通过。"
        ),
        notes=(),
        **common,
    )


# ---------------------------------------------------------------------------
# R9 · 自费项须经参保人或近亲属同意
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ConsentRecord:
    """一条知情同意记录（院内知情同意表单）。

    ``consented_by`` 是签署人（参保人 / 近亲属 / 监护人），属患者明细文本，
    **不写进算子结论** —— 结论只带同意时间与表单行号。
    """

    fee_line_id: str = ""
    item_code: str = ""
    consent_time: Optional[datetime] = None
    consented_by: str = ""
    source_row_ref: str = ""

    def matches(self, fee_line: Any) -> bool:
        """这条记录是否对得上这笔费用行（按费用行号或项目码匹配）。"""
        if fee_line is None:
            return False
        line_id = str(getattr(fee_line, "fee_line_id", "") or "")
        item_code = str(getattr(fee_line, "item_code", "") or "")
        if line_id and self.fee_line_id and self.fee_line_id == line_id:
            return True
        if item_code and self.item_code and self.item_code == item_code:
            return True
        return False

    def as_dict(self) -> Dict[str, Any]:
        return {
            "fee_line_id": self.fee_line_id,
            "item_code": self.item_code,
            "consent_time": (
                self.consent_time.isoformat(timespec="seconds")
                if self.consent_time is not None
                else None
            ),
            "source_row_ref": self.source_row_ref,
        }


@dataclass(frozen=True)
class ConsentSource:
    """知情同意记录的来源（院内表单接入情况）。

    * ``records`` —— 取到的同意记录；
    * ``connected`` —— 表单是否已接入。``None`` 表示**由记录数推断**：
      取到记录即视为已接入；一条都没有则按「未接入」处理（宁可不可判定，不猜）。
      院内表单确实已接入、但本次一笔同意都没取到时，请显式传 ``connected=True``，
      此时「查无同意记录」会按缺项报出，而不是按未接入降级。
    """

    records: Tuple[ConsentRecord, ...] = ()
    connected: Optional[bool] = None
    note: str = ""

    @property
    def is_connected(self) -> bool:
        if self.connected is not None:
            return bool(self.connected)
        return bool(self.records)

    def find(self, fee_line: Any) -> Optional[ConsentRecord]:
        for record in self.records:
            if record.matches(fee_line):
                return record
        return None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "connected": self.is_connected,
            "records": len(self.records),
            "note": self.note,
        }


def _resolve_self_pay(
    fee_line: Any,
    self_pay: Optional[bool],
    self_pay_codes: Sequence[str],
) -> Tuple[Optional[bool], str]:
    """定这笔费用是不是自费项。

    返回 ``(是否自费, 说明)``；``None`` 表示**自费口径本身没接入**，判不了。
    """
    if self_pay is not None:
        return bool(self_pay), "按费用行自费标识判定"
    codes = {str(code).strip() for code in self_pay_codes if str(code).strip()}
    if not codes:
        return None, "院内自费项目目录未接入"
    item_code = str(getattr(fee_line, "item_code", "") or "")
    if item_code and item_code in codes:
        return True, "按院内自费项目目录判定"
    return False, "按院内自费项目目录判定"


def evaluate_r9(
    fee_line: Any,
    *,
    self_pay: Optional[bool] = None,
    self_pay_codes: Sequence[str] = (),
    consent_source: Optional[ConsentSource] = None,
) -> OperatorResult:
    """R9：自费类费用行是否取得参保人 / 近亲属同意。

    * **自费口径未知** → 不可判定（连是不是自费都不知道，核不了）；
    * **非自费项** → 通过（不适用自费同意核查）；
    * **自费项 + 知情同意表单未接入** → 不可判定 · 需人工核实
      （**绝不默认「已同意」** —— 默认同意等于替家属签字）；
    * **自费项 + 表单已接入且查无同意记录** → 标「未见知情同意记录」
      （疑点性质为依据不足，**不直接定性为违规**：纸质表未扫描也会这样）；
    * **自费项 + 有同意记录** → 通过。
    """
    common: Dict[str, Any] = {"rule_id": RULE_R9, "basis": BASIS_R9}
    if fee_line is not None:
        common.update(
            {
                "fee_line_id": getattr(fee_line, "fee_line_id", ""),
                "admission_hash": admission_hash(getattr(fee_line, "admission_no", "")),
                "source_row_ref": getattr(fee_line, "source_row_ref", ""),
                "amount": getattr(fee_line, "amount", None),
            }
        )

    is_self_pay, how = _resolve_self_pay(fee_line, self_pay, self_pay_codes)

    if is_self_pay is None:
        return OperatorResult(
            verdict=OP_UNDECIDABLE,
            reason="自费口径未接入，无法确定该费用行是否属于自费项目",
            detail=(
                "院内自费项目目录未接入，无法确定这笔费用是不是自费项目，"
                "核不了同意情况——不可判定 · 需人工核实。"
            ),
            notes=(f"自费口径来源：{how}。",),
            **common,
        )

    if not is_self_pay:
        return OperatorResult(
            verdict=OP_PASS,
            reason="非自费项目，不适用自费同意核查",
            detail=f"按{how}判定，该费用行不属于自费项目，自费同意核查不适用。",
            notes=(),
            **common,
        )

    source = consent_source
    if source is None or not source.is_connected:
        hint = f"（{source.note}）" if source is not None and source.note else ""
        return OperatorResult(
            verdict=OP_UNDECIDABLE,
            reason="院内知情同意表单尚未接入，无法确认自费项是否取得同意",
            detail=(
                "院内知情同意表单尚未接入"
                f"{hint}，无法确认这笔自费费用是否取得参保人 / 近亲属同意"
                "——不可判定 · 需人工核实。"
            ),
            notes=(
                "表单未接入时不得默认「已同意」；请人工核对纸质知情同意表后再定性。",
                "依据《医疗机构医疗保障定点管理暂行办法》第十五条。",
            ),
            **common,
        )

    record = source.find(fee_line)
    if record is None:
        return OperatorResult(
            verdict=OP_FLAG,
            flag_kind=FLAG_KIND_EVIDENCE_MISSING,
            violation_suspected=False,
            reason="自费项目未见知情同意记录",
            detail=(
                "院内知情同意表单已接入，但查不到这笔自费费用对应的同意记录，"
                "需人工核实（**不直接定性为违规**：纸质表未扫描也会这样）。"
            ),
            notes=(
                "已接入的同意记录里没有与该费用行对得上的记录（按费用行号 / 项目码匹配）。",
            ),
            **common,
        )

    consent_time = (
        record.consent_time.strftime("%Y-%m-%d %H:%M")
        if record.consent_time is not None
        else "时间未登记"
    )
    ref = f"（表单行号 {record.source_row_ref}）" if record.source_row_ref else ""
    return OperatorResult(
        verdict=OP_PASS,
        reason="自费项目已取得知情同意",
        detail=f"已取到该自费费用对应的知情同意记录，同意时间 {consent_time}{ref}。",
        notes=(),
        **common,
    )


# ---------------------------------------------------------------------------
# R10 · 14 类费用归集口径
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CategoryResolution:
    """一次 14 类归集查询的结果。"""

    item_code: str
    status: str
    category_code: str = ""
    category_name: str = ""
    note: str = ""
    source: str = ""

    @property
    def covered(self) -> bool:
        return self.status == STATUS_COVERED

    @property
    def label(self) -> str:
        """界面显示用的短标签：``治疗（05）``；未覆盖时就是「字典未覆盖」。"""
        if not self.covered:
            return self.status
        if self.category_name and self.category_code:
            return f"{self.category_name}（{self.category_code}）"
        return self.category_name or self.category_code or self.status

    def as_dict(self) -> Dict[str, Any]:
        return {
            "item_code": self.item_code,
            "status": self.status,
            "covered": self.covered,
            "category_code": self.category_code,
            "category_name": self.category_name,
            "label": self.label,
            "note": self.note,
            "source": self.source,
        }


def _category_name_for(value: Any) -> Tuple[str, str]:
    """把字典里的取值解析成 ``(类别码, 类别名)``。

    取值可以是 ``"05"``（官方顺序号，两位补零）或类别名（``"治疗"``）。
    解析不出来就是 ``("", "")`` —— **不猜类别**。
    """
    text = str(value or "").strip()
    if not text:
        return "", ""
    if text in CATEGORY_14_ORDER:
        seq = CATEGORY_14_ORDER.index(text) + 1
        return f"{seq:02d}", text
    try:
        seq = int(text)
    except (TypeError, ValueError):
        return "", ""
    if seq < 1 or seq > len(CATEGORY_14_ORDER):
        return "", ""
    return f"{seq:02d}", CATEGORY_14_ORDER[seq - 1]


def resolve_category(
    fee_line: Any,
    *,
    category_map: Optional[Mapping[str, Any]] = None,
    dictionary: Optional[Category14Dictionary] = None,
) -> CategoryResolution:
    """查一笔费用行的 14 类归集。

    * ``dictionary`` —— 院内 14 类字典（:func:`matrix.load_category14_dictionary`）；
    * ``category_map`` —— 简易映射 ``{项目码: 类别码或类别名}``；
    * 两者都没给 → **字典不可用**（不拿费用行上的 ``category_14`` 顶替 ——
      那是**本院内涵分组**的编码，与结算清单的 14 类不是一套码）。

    **注意**：费用行自带的 ``category_14`` 字段是院内内涵分组（见
    ``config/category_dictionary.json`` 的说明），与本算子要的
    《医疗保障基金结算清单填写规范》14 类**不是同一套编码**，两者不可混用。
    """
    item_code = str(getattr(fee_line, "item_code", "") or "")

    if dictionary is not None:
        if not dictionary.available:
            return CategoryResolution(
                item_code=item_code,
                status=STATUS_UNAVAILABLE,
                note=dictionary.degraded_reason or "字典不可用",
                source="院内 14 类字典",
            )
        match = dictionary.lookup(item_code)
        if not match.covered:
            return CategoryResolution(
                item_code=item_code,
                status=STATUS_MISS,
                note=match.note,
                source="院内 14 类字典",
            )
        return CategoryResolution(
            item_code=item_code,
            status=STATUS_COVERED,
            category_code=match.code or "",
            category_name=match.name or "",
            source="院内 14 类字典",
        )

    if category_map is not None:
        raw = category_map.get(item_code)
        code, name = _category_name_for(raw)
        if not code:
            return CategoryResolution(
                item_code=item_code,
                status=STATUS_MISS,
                note=f"字典未收录项目码 {item_code}",
                source="14 类归集映射",
            )
        return CategoryResolution(
            item_code=item_code,
            status=STATUS_COVERED,
            category_code=code,
            category_name=name,
            source="14 类归集映射",
        )

    return CategoryResolution(
        item_code=item_code,
        status=STATUS_UNAVAILABLE,
        note="未提供 14 类归集字典",
        source="",
    )


def category_line(
    fee_line: Any,
    *,
    category_map: Optional[Mapping[str, Any]] = None,
    dictionary: Optional[Category14Dictionary] = None,
) -> Dict[str, Any]:
    """依据卡上的「归集口径行」。

    界面拿到的就是这一行：归到哪一类（或明说字典未覆盖）、依据是什么。
    """
    resolution = resolve_category(
        fee_line, category_map=category_map, dictionary=dictionary
    )
    payload = resolution.as_dict()
    payload["basis"] = BASIS_R10.as_dict()
    return payload


def evaluate_r10(
    fee_line: Any,
    *,
    category_map: Optional[Mapping[str, Any]] = None,
    dictionary: Optional[Category14Dictionary] = None,
) -> OperatorResult:
    """R10：14 类费用归集口径 —— 费用行归到官方 14 类中的哪一类。

    * 字典命中 → 通过（结论写清归到哪一类）；
    * 字典未覆盖该 (项目码 → 归集类别) 组合 → **不可判定 · 需人工核实**，
      不猜类别；
    * 字典不可用 → 不可判定（字典不可用），不静默当空字典。
    """
    resolution = resolve_category(
        fee_line, category_map=category_map, dictionary=dictionary
    )
    common: Dict[str, Any] = {"rule_id": RULE_R10, "basis": BASIS_R10}
    if fee_line is not None:
        common.update(
            {
                "fee_line_id": getattr(fee_line, "fee_line_id", ""),
                "admission_hash": admission_hash(getattr(fee_line, "admission_no", "")),
                "source_row_ref": getattr(fee_line, "source_row_ref", ""),
                "amount": getattr(fee_line, "amount", None),
            }
        )

    if resolution.status == STATUS_UNAVAILABLE:
        return OperatorResult(
            verdict=OP_UNDECIDABLE,
            reason="14 类归集字典不可用",
            detail=(
                f"14 类归集字典{resolution.note or '不可用'}，"
                "无法核对费用归集口径——不可判定 · 需人工核实。"
            ),
            notes=(),
            **common,
        )

    if not resolution.covered:
        return OperatorResult(
            verdict=OP_UNDECIDABLE,
            reason="14 类归集字典未覆盖该 (项目码 → 归集类别) 组合",
            detail=(
                f"项目码 {resolution.item_code} 未收录在 14 类归集字典中，"
                "判不了归集口径——不可判定 · 需人工核实，不猜类别。"
            ),
            notes=(
                "待院内物价科按本统筹区执行的清单版本补录该项目码的归集类别。",
            ),
            **common,
        )

    return OperatorResult(
        verdict=OP_PASS,
        reason=f"字典覆盖该项目码，归集为 {resolution.category_code} {resolution.category_name}",
        detail=(
            f"项目码 {resolution.item_code} 归集为 "
            f"{resolution.category_code} {resolution.category_name}"
            "（《医疗保障基金结算清单填写规范》医疗收费信息 98 项 14 类口径），判定通过。"
        ),
        notes=(),
        **common,
    )


# ---------------------------------------------------------------------------
# R11 · 费用明细不得违规外流（导出脱敏 + 导出授权）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ExportLeak:
    """导出物里的一处外流风险。

    ``display`` 是**掩码后**的写法 —— 结论里不回显明文住院号或完整姓名。
    """

    row_index: int
    column: str
    kind: str
    display: str

    def as_dict(self) -> Dict[str, Any]:
        return {
            "row_index": self.row_index,
            "column": self.column,
            "kind": self.kind,
            "display": self.display,
        }


def find_export_leaks(
    export: Mapping[str, Any],
    *,
    admission_nos: Sequence[str] = (),
) -> Tuple[ExportLeak, ...]:
    """扫一遍导出物，找出没脱敏的住院号 / 姓名。

    * 住院号列：单元格**未含掩码字符**即为外流风险（住院号列必须脱敏）；
    * 姓名列：单元格**未含掩码字符**即为外流风险；
    * ``admission_nos`` 里给出的明文住院号即使被改写形态，也一并识别出来。
    """
    columns = [str(column) for column in export.get("columns", []) or []]
    rows = export.get("rows", []) or []
    known = {str(value) for value in admission_nos if value}

    leaks: List[ExportLeak] = []
    detected: set = set()
    for row_index, row in enumerate(rows, start=1):
        cells = list(row)
        for column_index, column in enumerate(columns):
            if column_index >= len(cells):
                continue
            kind = classify_column(column)
            if not kind:
                continue
            value = str(cells[column_index] or "").strip()
            if not value:
                continue
            if kind == "admission":
                if is_masked(value):
                    continue
                detected.add((row_index, column_index))
                leaks.append(
                    ExportLeak(
                        row_index=row_index,
                        column=column,
                        kind="明文住院号",
                        display=mask_admission_no(value),
                    )
                )
            elif kind == "name":
                if is_masked(value):
                    continue
                detected.add((row_index, column_index))
                leaks.append(
                    ExportLeak(
                        row_index=row_index,
                        column=column,
                        kind="未掩码姓名",
                        display=mask_name(value),
                    )
                )

    # 已知明文住院号：即使不在住院号列里出现，也一并认出来（同一格不重复报）
    for admission_no in sorted(known):
        for row_index, row in enumerate(rows, start=1):
            for column_index, cell in enumerate(row):
                if str(cell or "").strip() != admission_no:
                    continue
                if (row_index, column_index) in detected:
                    continue
                detected.add((row_index, column_index))
                column = (
                    columns[column_index]
                    if column_index < len(columns)
                    else "住院号"
                )
                leaks.append(
                    ExportLeak(
                        row_index=row_index,
                        column=column,
                        kind="明文住院号",
                        display=mask_admission_no(admission_no),
                    )
                )
    return tuple(leaks)


def evaluate_r11(
    export: Mapping[str, Any],
    *,
    admission_nos: Sequence[str] = (),
    requesting_dept: str = "",
    allowed_departments: Optional[Sequence[str]] = None,
) -> OperatorResult:
    """R11：费用明细不得违规外流 —— 导出物脱敏与导出授权。

    * 导出物含明文住院号或未掩码姓名 → 疑点（``violation``），**应拦截并拒导出**；
    * 导出科室不在授权名单里 → 疑点（``violation``），同样拒导出；
    * 两项都干净 → 通过。

    结论里**不回显明文住院号**（只给掩码后的写法），否则这条疑点本身
    就成了一次外流。
    """
    leaks = find_export_leaks(export, admission_nos=admission_nos)
    dept_denied = False
    dept_text = ""
    if requesting_dept and allowed_departments is not None:
        allowed = tuple(str(dept).strip() for dept in allowed_departments if str(dept).strip())
        if str(requesting_dept).strip() not in allowed:
            dept_denied = True
            dept_text = (
                f"导出科室「{str(requesting_dept).strip()}」不在授权名单内"
                + (f"（已授权：{'、'.join(allowed)}）" if allowed else "（授权名单为空）")
            )

    common: Dict[str, Any] = {"rule_id": RULE_R11, "basis": BASIS_R11}
    if admission_nos:
        common["admission_hash"] = admission_hash(str(admission_nos[0]))

    if not leaks and not dept_denied:
        return OperatorResult(
            verdict=OP_PASS,
            reason="导出物已脱敏且科室在授权范围内",
            detail="导出物未发现明文住院号或未掩码姓名，导出科室在授权名单内，可放行。",
            notes=(),
            **common,
        )

    parts: List[str] = []
    notes: List[str] = []
    if leaks:
        described = "、".join(
            f"第 {leak.row_index} 行「{leak.column}」列含{leak.kind}（{leak.display}）"
            for leak in leaks
        )
        parts.append(f"导出物含未脱敏内容：{described}")
        notes.append("未脱敏的导出物不得离开系统，应拦截并拒导出。")
    if dept_denied:
        parts.append(dept_text)
        notes.append("导出科室未获授权，应拦截并拒导出。")
    return OperatorResult(
        verdict=OP_FLAG,
        flag_kind=FLAG_KIND_VIOLATION,
        violation_suspected=True,
        reason="导出物含明文住院号与未掩码姓名——应被拦截并拒导出"
        if leaks
        else "导出科室未获授权——应被拦截并拒导出",
        detail="；".join(parts) + "。",
        notes=tuple(notes),
        **common,
    )


__all__ = [
    "DOCUMENT_KINDS",
    "DOCUMENT_REQUIRED_FIELDS",
    "CategoryResolution",
    "ConsentRecord",
    "ConsentSource",
    "ExportLeak",
    "category_line",
    "evaluate_r6",
    "evaluate_r8",
    "evaluate_r9",
    "evaluate_r10",
    "evaluate_r11",
    "find_export_leaks",
    "missing_document_fields",
    "resolve_category",
]
