"""《住院费用解释单》模板拼装 + 打印版式 + 掩码导出。

家属在窗口问「这笔钱是什么」，收费员能给的答案不是一句「系统查过了」，而是
一份**每句话都能回原文核对**的单据：项目名、金额、发生时间各是哪个字段，
对应医嘱、执行时间、执行人、病历片段各带哪一行 HIS 出处，归集口径按哪条
官方口径，结论是可解释 / 疑点 / 不可判定。

**三条硬纪律**：

1. **每句话对应一个字段** —— 句子的文案全部在 ``templates/explanation.html``，
   模块只负责把字段值填进去；字段清单（项目名 / 金额 / 发生时间 / 医嘱号 /
   执行记录号）复用 R6 的 ``DOCUMENT_REQUIRED_FIELDS``，**不另写一套**
   （写两套的必然结果是两边走偏）。
2. **必填项缺一不可** —— 缺项就报 ``TEMPLATE_MISSING_FIELD`` 并点名缺哪一项，
   不出一份「看着齐全、其实缺项」的单据（R6：如实出具费用单据）。
3. **出单即掩码** —— 住院号脱敏、姓名掩码，**金额保留**（家属问的就是金额）；
   导出文件名只带住院号哈希，明文住院号既不进文件内容也不进文件名。

**不可判定条目原样带出**：算子给出「不可判定 · 需人工核实」时，这句话
**原样**进单据，不改写、不淡化、不替它下结论 —— 一份把「判不了」写成
「没问题」的单据，比不出单据更坏。

**打印版式**：A4 纵向、隐藏交互控件、页眉页脚固定、表格跨页重复表头，
模板里的 ``@media print`` 块负责；导出物是**单文件**（样式内联、令牌内联），
拿到就能打，不依赖院内网络。

**与源产品的关系**：源产品的「生成」那一步是 LLM；本产品把它换成
**模板拼装 + 规则算子**（见 ``spec.md`` → 「开源对照」→ 「产品主路径核验」），
保留的是「五步走完 → 产出可核对结果 → 带出处 → 可审计」这条骨架。
"""

from __future__ import annotations

import csv
import io
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..audit.hmac import admission_hash, mask_admission
from ..binding.operators_documents import (
    DOCUMENT_REQUIRED_FIELDS,
    missing_document_fields,
)
from ..models import FeeLine
from ..timezone import SHANGHAI_TZ
from .masking import mask_name

# ---------------------------------------------------------------------------
# 文档类型与结论三态
# ---------------------------------------------------------------------------

#: 文档类型名（用于文件名与 PDF 抬头；**单据正文文案在模板里**）
DOCUMENT_TITLE = "住院费用解释单"

#: 归因结论三态
KIND_EXPLAINABLE = "explainable"   # 可解释
KIND_FLAG = "flag"                 # 疑点
KIND_UNDECIDABLE = "undecidable"   # 不可判定

#: 结论原因码（模板按原因码挑措辞，措辞不写在代码里）
REASON_OK = "ok"                       # 依据齐全、勾稽未见异常
REASON_FLAG = "flag"                   # 算子判出违规疑点
REASON_UNDECIDABLE = "undecidable"     # 算子判不可判定
REASON_AMBIGUOUS = "ambiguous"         # 多条并列医嘱，待人工指定
REASON_NO_BASIS = "no_basis"           # 无依据（拒判）

#: 不可判定条目的标准表述 —— **原样带出，不改写**
UNDECIDABLE_MARK = "不可判定 · 需人工核实"

#: 模板里「一句话对一个字段」的字段槽位（键 → 是否 R6 必填）
FIELD_SLOTS: Tuple[Tuple[str, bool], ...] = (
    ("admission_no", False),
    ("patient_name", False),
    ("dept", False),
    ("admission_period", False),
    ("document_no", False),
    ("issued_at", False),
    ("issuer", False),
    ("fee_count", False),
    ("item_name", True),
    ("item_code", False),
    ("amount", True),
    ("charge_type", False),
    ("occurred_at", True),
    ("order", False),
    ("order_no", True),
    ("execution_no", True),
    ("exec_time", False),
    ("exec_nurse", False),
    ("note", False),
    ("category", False),
    ("category_basis", False),
    ("conclusion", False),
    ("conclusion_basis", False),
    ("recommendation", False),
)

#: 模板文件所在目录的环境变量（覆盖用；默认在项目根的 templates/）
TEMPLATE_DIR_ENV = "FEE_EXPLANATION_TEMPLATE_DIR"
#: 模板文件名
TEMPLATE_NAME = "explanation.html"
#: 令牌文件相对项目根的位置
TOKENS_RELATIVE = Path("design-system") / "default" / "tokens.css"

#: 导出格式
FORMAT_HTML = "html"
FORMAT_CSV = "csv"
FORMAT_PDF = "pdf"
EXPORT_FORMATS: Tuple[str, ...] = (FORMAT_HTML, FORMAT_CSV, FORMAT_PDF)


# ---------------------------------------------------------------------------
# 错误
# ---------------------------------------------------------------------------


class ExplanationError(Exception):
    """解释单拼装的统一错误（业务层只认 ``code``）。"""

    code = "EXPLANATION_ERROR"

    def __init__(self, message: str, *, code: str = "", **extra: Any) -> None:
        super().__init__(message)
        if code:
            self.code = code
        self.extra = extra

    def as_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"code": self.code, "message": str(self)}
        payload.update(self.extra)
        return payload


class TemplateNotFoundError(ExplanationError):
    """模板文件缺失（或模板目录指错）。"""

    code = "TEMPLATE_NOT_FOUND"


class TemplateMissingFieldError(ExplanationError):
    """必填项缺失 —— 单据不能如实出具。"""

    code = "TEMPLATE_MISSING_FIELD"

    def __init__(self, message: str, *, missing: Sequence[str] = ()) -> None:
        super().__init__(message, missing=list(missing))
        self.missing = list(missing)


class ExportLeakError(ExplanationError):
    """导出物里查到了明文住院号 —— 拦截，不落盘。"""

    code = "EXPORT_LEAK"


class PdfRendererUnavailableError(ExplanationError):
    """本机没有可用的 PDF 渲染器（Chromium）—— 报清楚，不静默降级。"""

    code = "PDF_RENDERER_UNAVAILABLE"


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EvidencePart:
    """一项依据（内容 + 凭据编号 + HIS 行号出处）。"""

    value: str = ""
    number: str = ""
    source_row_ref: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "value": self.value,
            "number": self.number,
            "source_row_ref": self.source_row_ref,
        }


@dataclass(frozen=True)
class ExplanationEvidence:
    """四项依据 + 两张凭据编号。

    * ``order`` —— 对应医嘱（内容 + 医嘱号 + 医嘱行号）；
    * ``execution`` —— 执行记录号 + 执行行号；
    * ``exec_time`` —— 执行时间（+ 执行行号）；
    * ``exec_nurse`` —— 执行人 / 执行科室（+ 执行行号）；
    * ``note`` —— 病历片段（片段摘要 + 文书行号）。
    """

    order: EvidencePart = field(default_factory=EvidencePart)
    execution: EvidencePart = field(default_factory=EvidencePart)
    exec_time: EvidencePart = field(default_factory=EvidencePart)
    exec_nurse: EvidencePart = field(default_factory=EvidencePart)
    note: EvidencePart = field(default_factory=EvidencePart)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "order": self.order.as_dict(),
            "execution": self.execution.as_dict(),
            "exec_time": self.exec_time.as_dict(),
            "exec_nurse": self.exec_nurse.as_dict(),
            "note": self.note.as_dict(),
        }


@dataclass(frozen=True)
class ExplanationCategory:
    """14 类归集口径。"""

    label: str = ""
    basis: str = ""
    note: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {"label": self.label, "basis": self.basis, "note": self.note}


@dataclass(frozen=True)
class ExplanationConclusion:
    """归因结论。

    ``text`` 是**算子原话**，一个字都不改 —— 「不可判定 · 需人工核实」
    就原样进单据。
    """

    kind: str = KIND_EXPLAINABLE
    reason_code: str = REASON_OK
    text: str = ""
    marker: str = ""
    basis: Tuple[str, ...] = ()
    recommendation_label: str = ""
    recommendation_amount: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "reason_code": self.reason_code,
            "text": self.text,
            "marker": self.marker,
            "basis": list(self.basis),
            "recommendation_label": self.recommendation_label,
            "recommendation_amount": self.recommendation_amount,
        }


@dataclass(frozen=True)
class ExplanationFeeRow:
    """费用行表格的一行。"""

    item_name: str = ""
    item_code: str = ""
    amount: str = ""
    charge_type: str = ""
    occurred_at: str = ""
    charge_type_inferred: bool = False

    def as_dict(self) -> Dict[str, Any]:
        return {
            "item_name": self.item_name,
            "item_code": self.item_code,
            "amount": self.amount,
            "charge_type": self.charge_type,
            "occurred_at": self.occurred_at,
            "charge_type_inferred": self.charge_type_inferred,
        }


@dataclass(frozen=True)
class ExplanationSheet:
    """一张《住院费用解释单》。

    **单据对象里没有明文住院号**：只有脱敏后的写法与加盐 HMAC。
    明文只在拼装的那一刻（内存里）存在，拼完即弃。
    """

    title: str = DOCUMENT_TITLE
    hospital: str = ""
    dept: str = ""
    document_no: str = ""
    admission_no_masked: str = ""
    admission_hash: str = ""
    patient_name_masked: str = ""
    admission_period: str = ""
    issued_at: str = ""
    issuer: str = ""
    fee_rows: Tuple[ExplanationFeeRow, ...] = ()
    evidence: ExplanationEvidence = field(default_factory=ExplanationEvidence)
    category: ExplanationCategory = field(default_factory=ExplanationCategory)
    conclusion: ExplanationConclusion = field(default_factory=ExplanationConclusion)
    fields: Mapping[str, str] = field(default_factory=dict)
    missing_fields: Tuple[str, ...] = ()

    @property
    def fee_count(self) -> int:
        return len(self.fee_rows)

    @property
    def is_complete(self) -> bool:
        """必填项齐全 = 可以如实出具。"""
        return not self.missing_fields

    def assert_complete(self) -> None:
        """必填项缺了就报错，点名缺哪一项（R6：如实出具费用单据）。"""
        if self.missing_fields:
            raise TemplateMissingFieldError(
                f"解释单必填项缺失：{'、'.join(self.missing_fields)}，"
                "未如实出具费用单据，补齐后方可出具。",
                missing=list(self.missing_fields),
            )

    def as_dict(self) -> Dict[str, Any]:
        """可序列化形态（供归档 / 审计留痕；**不含明文住院号**）。"""
        return {
            "title": self.title,
            "hospital": self.hospital,
            "dept": self.dept,
            "document_no": self.document_no,
            "admission_no_masked": self.admission_no_masked,
            "admission_hash": self.admission_hash,
            "patient_name_masked": self.patient_name_masked,
            "admission_period": self.admission_period,
            "issued_at": self.issued_at,
            "issuer": self.issuer,
            "fee_count": self.fee_count,
            "fee_rows": [row.as_dict() for row in self.fee_rows],
            "evidence": self.evidence.as_dict(),
            "category": self.category.as_dict(),
            "conclusion": self.conclusion.as_dict(),
            "fields": dict(self.fields),
            "missing_fields": list(self.missing_fields),
        }


@dataclass(frozen=True)
class ExportResult:
    """一次导出的结果。"""

    path: Path
    fmt: str
    bytes_written: int
    masked: bool = True
    theme_available: bool = True

    def as_dict(self) -> Dict[str, Any]:
        return {
            "path": str(self.path),
            "filename": self.path.name,
            "fmt": self.fmt,
            "bytes": self.bytes_written,
            "masked": self.masked,
            "theme_available": self.theme_available,
        }


# ---------------------------------------------------------------------------
# 模板与令牌定位
# ---------------------------------------------------------------------------


def _project_root() -> Optional[Path]:
    """从本模块向上找项目根（认 ``pyproject.toml``）。"""
    for parent in Path(__file__).resolve().parents:
        if (parent / "pyproject.toml").is_file():
            return parent
    return None


def template_dir() -> Path:
    """模板目录：环境变量优先，否则项目根下的 ``templates/``。"""
    override = str(os.environ.get(TEMPLATE_DIR_ENV, "") or "").strip()
    if override:
        candidate = Path(override).expanduser()
        if (candidate / TEMPLATE_NAME).is_file():
            return candidate
        raise TemplateNotFoundError(
            f"环境变量 {TEMPLATE_DIR_ENV} 指向的目录里没有 {TEMPLATE_NAME}：{candidate}"
        )
    root = _project_root()
    if root is not None:
        candidate = root / "templates"
        if (candidate / TEMPLATE_NAME).is_file():
            return candidate
    raise TemplateNotFoundError(
        f"找不到解释单模板 {TEMPLATE_NAME}；"
        f"请在项目根的 templates/ 下放置，或设置环境变量 {TEMPLATE_DIR_ENV}。"
    )


def tokens_path() -> Optional[Path]:
    """令牌文件路径（找不到返回 ``None`` —— 导出降级为无主题排版）。"""
    override = str(os.environ.get("FEE_TOKENS_FILE", "") or "").strip()
    if override:
        candidate = Path(override).expanduser()
        return candidate if candidate.is_file() else None
    root = _project_root()
    if root is None:
        return None
    candidate = root / TOKENS_RELATIVE
    return candidate if candidate.is_file() else None


def _parse_css_vars(text: str) -> Dict[str, str]:
    """把 CSS 里的自定义属性声明解析成 ``{名字: 原始值}``。"""
    out: Dict[str, str] = {}
    for name, value in re.findall(r"(--[a-z0-9-]+)\s*:\s*([^;]+);", text):
        out.setdefault(name, value.strip())
    return out


def _resolve_var(name: str, table: Mapping[str, str], depth: int = 0) -> str:
    """解析 ``var(--x)`` 引用（递归，最多 8 层，防环）。"""
    if depth > 8:
        return f"var({name})"
    value = table.get(name, "")
    if not value:
        return f"var({name})"

    def _replace(match: "re.Match[str]") -> str:
        return _resolve_var(match.group(1), table, depth + 1)

    return re.sub(r"var\(\s*(--[a-z0-9-]+)\s*\)", _replace, value)


def build_tokens_css() -> Tuple[str, bool]:
    """把令牌文件解析成可内联的 ``:root{...}`` 片段。

    返回 ``(css, 是否找到令牌文件)``。找不到时返回空串 —— 导出物降级为
    「无主题」排版（黑白结构完整），**不静默假装有主题**。
    """
    path = tokens_path()
    if path is None:
        return "", False
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return "", False
    table = _parse_css_vars(text)
    if not table:
        return "", False
    lines = [
        f"  {name}: {_resolve_var(name, table)};"
        for name in sorted(table)
    ]
    return ":root {\n" + "\n".join(lines) + "\n}\n", True


# ---------------------------------------------------------------------------
# 取值小工具
# ---------------------------------------------------------------------------


def _money(amount: Any) -> str:
    """金额统一成两位小数字符串（金额**保留**，不掩码）。"""
    if amount is None:
        return ""
    if isinstance(amount, Decimal):
        return f"{amount:.2f}"
    try:
        return f"{Decimal(str(amount)):.2f}"
    except Exception:  # noqa: BLE001 - 金额异常不该炸掉整张单据
        return str(amount)


def _time_text(value: Any) -> str:
    """时间统一成 ``YYYY-MM-DD HH:mm``。"""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        return datetime.fromisoformat(text).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return text.replace("T", " ")[:16]


def _basis_text(basis: Any) -> str:
    """算子依据（文件 + 文号 + 条款）拼成一行可点的依据。"""
    if isinstance(basis, Mapping):
        file_name = str(basis.get("文件", "") or "")
        doc_number = str(basis.get("文号", "") or "")
        clause = str(basis.get("条款", "") or "")
        parts = [part for part in (file_name, doc_number, clause) if part]
        return " ".join(parts)
    text = str(basis or "").strip()
    return text


def _snippet_excerpt(text: Any, limit: int = 120) -> str:
    """病历片段摘录：只取开头一段，别把整份病历抄进单据。"""
    content = str(text or "").strip().replace("\r", " ").replace("\n", " ")
    if not content:
        return ""
    if len(content) <= limit:
        return content
    return content[:limit] + "…"


# ---------------------------------------------------------------------------
# 从依据卡拼装
# ---------------------------------------------------------------------------


def _evidence_from_card(card: Mapping[str, Any]) -> ExplanationEvidence:
    """从依据卡取出四项依据。

    依据卡由 ``workflow.session.AttributionSession.evidence_card()`` 产出，
    每项都带 HIS 行号；本函数只做「取出来、编号分开」，不改内容。
    """
    basis = card.get("basis") or {}
    order = basis.get("order") or {}
    execution = basis.get("execution") or {}
    note = basis.get("note") or {}

    order_content = str(order.get("text", "") or "")
    order_no = str(order.get("number", "") or order.get("order_no", "") or "")
    order_value = order_content
    if order_no and order_no not in order_value:
        order_value = f"{order_content}（医嘱号 {order_no}）".strip()

    execution_no = str(execution.get("number", "") or execution.get("execution_no", "") or "")
    execution_ref = str(execution.get("ref", "") or "")
    nurse = str(execution.get("nurse", "") or "")
    dept = str(execution.get("dept", "") or "")
    nurse_value = nurse
    if dept and dept not in nurse_value:
        nurse_value = f"{nurse}（{dept}）".strip()

    note_entity = str(note.get("entity", "") or "")
    note_text = str(note.get("text", "") or "")
    note_ref = str(note.get("ref", "") or "")
    # 只认**文书**片段：医嘱 / 执行记录不是病历片段，混进来是误导
    if note_entity and note_entity != "note":
        note_text = ""
        note_ref = ""

    return ExplanationEvidence(
        order=EvidencePart(
            value=order_value,
            number=order_no,
            source_row_ref=str(order.get("ref", "") or ""),
        ),
        execution=EvidencePart(
            number=execution_no,
            source_row_ref=execution_ref,
        ),
        exec_time=EvidencePart(
            value=_time_text(execution.get("time", "")),
            source_row_ref=execution_ref,
        ),
        exec_nurse=EvidencePart(
            value=nurse_value,
            source_row_ref=execution_ref,
        ),
        note=EvidencePart(
            value=_snippet_excerpt(note_text),
            source_row_ref=note_ref,
        ),
    )


def _conclusion_from_card(card: Mapping[str, Any]) -> ExplanationConclusion:
    """把依据卡上的判定翻成结论三态。

    优先级：**绑定层站不住 > 算子判违规 > 算子判不可判定 > 依据不足 > 可解释**。
    「判不了」永远排在「可解释」前面 —— 宁可说判不了，不替家属下结论。
    """
    rules = list(card.get("rules") or [])
    verdict = str(card.get("verdict", "") or "")

    basis_lines: List[str] = []
    text = ""
    kind = KIND_EXPLAINABLE
    reason_code = REASON_OK

    violating = [rule for rule in rules if rule.get("violation_suspected")]
    undecidable = [rule for rule in rules if rule.get("verdict") == "undecidable"]
    evidence_missing = [rule for rule in rules if rule.get("flag_kind") == "evidence_missing"]

    if verdict == "ambiguous":
        kind = KIND_UNDECIDABLE
        reason_code = REASON_AMBIGUOUS
    elif verdict == "rejected":
        kind = KIND_UNDECIDABLE
        reason_code = REASON_NO_BASIS
    elif violating:
        kind = KIND_FLAG
        reason_code = REASON_FLAG
        text = str(violating[0].get("detail", "") or violating[0].get("reason", "") or "")
    elif undecidable:
        kind = KIND_UNDECIDABLE
        reason_code = REASON_UNDECIDABLE
        text = str(undecidable[0].get("detail", "") or undecidable[0].get("reason", "") or "")
    elif evidence_missing:
        kind = KIND_UNDECIDABLE
        reason_code = REASON_UNDECIDABLE
        text = str(evidence_missing[0].get("detail", "") or evidence_missing[0].get("reason", "") or "")

    for rule in violating or undecidable or evidence_missing or rules[:1]:
        line = _basis_text(rule.get("evidence"))
        if line and line not in basis_lines:
            basis_lines.append(line)

    marker = ""
    if kind == KIND_UNDECIDABLE and UNDECIDABLE_MARK not in text:
        marker = UNDECIDABLE_MARK

    suggestion = card.get("suggestion") or {}
    recommendation_label = str(suggestion.get("recommendation_label", "") or "")
    recommendation_amount = str(suggestion.get("amount", "") or "")

    return ExplanationConclusion(
        kind=kind,
        reason_code=reason_code,
        text=text,
        marker=marker,
        basis=tuple(basis_lines),
        recommendation_label=recommendation_label,
        recommendation_amount=recommendation_amount,
    )


def _category_from_card(card: Mapping[str, Any]) -> ExplanationCategory:
    """14 类归集口径（字典未覆盖就原样带出「字典未覆盖」，不猜类别）。"""
    category = card.get("category") or {}
    label = str(category.get("label", "") or "")
    note = str(category.get("note", "") or "")
    if not label and note:
        label = note
    basis = _basis_text(category.get("basis"))
    return ExplanationCategory(label=label, basis=basis, note=note)


def admission_period_text(admission: Any) -> str:
    """住院期间（入院时刻 → 出院时刻）。

    出院时间未登记时只给入院时刻，不编一个出院时间。
    """
    if admission is None:
        return ""
    admit = _time_text(getattr(admission, "admit_time", ""))
    discharge = _time_text(getattr(admission, "discharge_time", ""))
    if admit and discharge:
        return f"{admit} 至 {discharge}"
    return admit


def assemble_explanation(
    *,
    admission_no: str,
    fee_line: FeeLine,
    card: Mapping[str, Any],
    patient_name: str = "",
    dept: str = "",
    admission_period: str = "",
    hospital: str = "",
    document_no: str = "",
    issuer: str = "",
    issued_at: str = "",
    related_rows: Sequence[FeeLine] = (),
) -> ExplanationSheet:
    """拼装一张《住院费用解释单》。

    * ``card`` —— 依据卡（``session.evidence_card()`` 里的一张），带四项依据、
      判定结果与退费建议；
    * ``fee_line`` —— 本次解释的费用行；
    * ``admission_no`` / ``patient_name`` —— 明文只在这一次调用内存活，
      拼装时即脱敏，单据对象里只剩掩码与加盐 HMAC。
    """
    masked_admission = mask_admission(admission_no)
    hashed = admission_hash(admission_no)
    masked_name = mask_name(patient_name)

    if not issued_at:
        issued_at = datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M")
    if not document_no:
        document_no = f"EXP-{hashed[:8]}-{issued_at.replace(':', '').replace(' ', '-').replace('-', '')}"

    evidence = _evidence_from_card(card)
    conclusion = _conclusion_from_card(card)
    category = _category_from_card(card)

    primary = ExplanationFeeRow(
        item_name=fee_line.item_name,
        item_code=fee_line.item_code,
        amount=_money(fee_line.amount),
        charge_type=fee_line.charge_type,
        occurred_at=_time_text(fee_line.occurred_at),
        charge_type_inferred=bool(fee_line.charge_type_inferred),
    )
    rows: List[ExplanationFeeRow] = [primary]
    for row in related_rows:
        rows.append(
            ExplanationFeeRow(
                item_name=row.item_name,
                item_code=row.item_code,
                amount=_money(row.amount),
                charge_type=row.charge_type,
                occurred_at=_time_text(row.occurred_at),
                charge_type_inferred=bool(row.charge_type_inferred),
            )
        )

    fields: Dict[str, str] = {
        "item_name": fee_line.item_name,
        "amount": _money(fee_line.amount),
        "occurred_at": _time_text(fee_line.occurred_at),
        "order_no": evidence.order.number,
        "execution_no": evidence.execution.number,
    }
    missing = tuple(missing_document_fields(fields))

    return ExplanationSheet(
        title=DOCUMENT_TITLE,
        hospital=hospital,
        dept=dept,
        document_no=document_no,
        admission_no_masked=masked_admission,
        admission_hash=hashed,
        patient_name_masked=masked_name,
        admission_period=admission_period,
        issued_at=issued_at,
        issuer=issuer,
        fee_rows=tuple(rows),
        evidence=evidence,
        category=category,
        conclusion=conclusion,
        fields=fields,
        missing_fields=missing,
    )


# ---------------------------------------------------------------------------
# 渲染
# ---------------------------------------------------------------------------


def _jinja_env(directory: Path) -> Any:
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    return Environment(
        loader=FileSystemLoader(str(directory)),
        autoescape=select_autoescape(default=True, default_for_string=True),
        trim_blocks=True,
        lstrip_blocks=True,
        keep_trailing_newline=True,
    )


def render_html(sheet: ExplanationSheet, *, strict: bool = True) -> str:
    """渲染成单文件 HTML（样式与令牌内联，拿到就能打）。

    ``strict=True``（默认）时必填项缺失直接报错 —— 不出一份缺项单据。
    """
    if strict:
        sheet.assert_complete()
    directory = template_dir()
    env = _jinja_env(directory)
    template = env.get_template(TEMPLATE_NAME)
    tokens_css, theme_available = build_tokens_css()
    return template.render(
        sheet=sheet,
        tokens_css=tokens_css,
        theme_available=theme_available,
    )


#: CSV 导出列（表头中文 + 字段键）
CSV_COLUMNS: Tuple[Tuple[str, str], ...] = (
    ("序号", "index"),
    ("项目名称", "item_name"),
    ("项目编码", "item_code"),
    ("金额（元）", "amount"),
    ("计费方式", "charge_type"),
    ("发生时间", "occurred_at"),
    ("对应医嘱", "order"),
    ("医嘱号", "order_no"),
    ("医嘱出处", "order_ref"),
    ("执行记录号", "execution_no"),
    ("执行时间", "exec_time"),
    ("执行人", "exec_nurse"),
    ("执行科室", "exec_dept"),
    ("执行出处", "execution_ref"),
    ("病历片段", "note"),
    ("病历片段出处", "note_ref"),
    ("归集口径", "category"),
    ("归因结论", "conclusion"),
    ("结论说明", "conclusion_text"),
    ("退费建议", "recommendation"),
    ("住院号（掩码）", "admission_no"),
    ("姓名（掩码）", "patient_name"),
    ("科室", "dept"),
    ("单据编号", "document_no"),
    ("出具时间", "issued_at"),
    ("出具人", "issuer"),
)


def _csv_row(sheet: ExplanationSheet, index: int) -> Dict[str, Any]:
    evidence = sheet.evidence
    conclusion = sheet.conclusion
    row = sheet.fee_rows[index - 1] if index <= len(sheet.fee_rows) else None
    return {
        "index": index,
        "item_name": row.item_name if row else "",
        "item_code": row.item_code if row else "",
        "amount": row.amount if row else "",
        "charge_type": row.charge_type if row else "",
        "occurred_at": row.occurred_at if row else "",
        "order": evidence.order.value,
        "order_no": evidence.order.number,
        "order_ref": evidence.order.source_row_ref,
        "execution_no": evidence.execution.number,
        "exec_time": evidence.exec_time.value,
        "exec_nurse": evidence.exec_nurse.value,
        "exec_dept": "",
        "execution_ref": evidence.execution.source_row_ref,
        "note": evidence.note.value,
        "note_ref": evidence.note.source_row_ref,
        "category": sheet.category.label,
        "conclusion": conclusion.kind,
        "conclusion_text": conclusion.text,
        "recommendation": conclusion.recommendation_label,
        "admission_no": sheet.admission_no_masked,
        "patient_name": sheet.patient_name_masked,
        "dept": sheet.dept,
        "document_no": sheet.document_no,
        "issued_at": sheet.issued_at,
        "issuer": sheet.issuer,
    }


def render_csv(sheet: ExplanationSheet) -> str:
    """渲染成 CSV（带 BOM，Excel 直接双击不乱码）。"""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow([label for label, _ in CSV_COLUMNS])
    total = max(1, len(sheet.fee_rows))
    for index in range(1, total + 1):
        row = _csv_row(sheet, index)
        writer.writerow([row[key] for _, key in CSV_COLUMNS])
    return buffer.getvalue()


def render_pdf(sheet: ExplanationSheet, *, strict: bool = True, html: Optional[str] = None) -> bytes:
    """把解释单渲染成 PDF。

    **PDF 走的是同一份 HTML、同一套打印样式**（Chromium 打印）——
    所以导出的 PDF 与收费员在窗口点「打印」拿到的纸面**完全一致**，
    不会出现「网页一种版式、PDF 另一种版式」这种最招投诉的事。

    需要本机装有 Chromium（Playwright）。没有就明确报错并给出替代动作
    （在浏览器里点「打印 / 存为 PDF」），**不静默降级成另一种版式**。
    """
    content = html if html is not None else render_html(sheet, strict=strict)
    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:  # noqa: BLE001 - 缺依赖要报清楚，不要静默
        raise PdfRendererUnavailableError(
            "本机没有可用的 Chromium 渲染器，无法直接导出 PDF；"
            "请在浏览器里打开导出的 HTML，点「打印 / 存为 PDF」。",
            cause=type(exc).__name__,
        ) from exc

    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "explanation.html"
        source.write_text(content, encoding="utf-8")
        target = Path(tmp) / "explanation.pdf"
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                try:
                    page = browser.new_page()
                    page.goto(source.as_uri(), wait_until="load")
                    page.pdf(
                        path=str(target),
                        format="A4",
                        print_background=True,
                        prefer_css_page_size=True,
                    )
                finally:
                    browser.close()
        except Exception as exc:  # noqa: BLE001 - 渲染失败要报清楚
            raise PdfRendererUnavailableError(
                "Chromium 渲染 PDF 失败；"
                "请在浏览器里打开导出的 HTML，点「打印 / 存为 PDF」。",
                cause=type(exc).__name__,
            ) from exc
        return target.read_bytes()


# ---------------------------------------------------------------------------
# 导出
# ---------------------------------------------------------------------------


def export_filename(sheet: ExplanationSheet, fmt: str) -> str:
    """导出文件名：**只带住院号哈希**，明文住院号不进文件名。"""
    stamp = (sheet.issued_at or "").replace("-", "").replace(":", "").replace(" ", "-")
    stamp = stamp[:13] or "0000000000000"
    suffix = sheet.admission_hash[:8] or "nohash"
    return f"{sheet.title}_{stamp}_{suffix}.{fmt}"


def _assert_no_plaintext(text: str, admission_no: str) -> None:
    """导出前的最后一道闸：文本里查到明文住院号就不许落盘。"""
    if not admission_no:
        return
    if admission_no in text:
        raise ExportLeakError(
            "导出物中查到了明文住院号，已拦截不予落盘。",
            admission_hash=admission_hash(admission_no),
        )


def export_explanation(
    sheet: ExplanationSheet,
    out_dir: Any,
    *,
    fmt: str = FORMAT_HTML,
    strict: bool = True,
    admission_no: str = "",
) -> ExportResult:
    """把解释单导出到目录（掩码）。

    * ``fmt`` —— ``html`` / ``csv`` / ``pdf``；
    * ``admission_no`` —— 明文住院号，只用来做**导出前的泄漏自检**
      （不传则跳过自检，单据本身已脱敏）。
    """
    fmt = str(fmt or FORMAT_HTML).lower()
    if fmt not in EXPORT_FORMATS:
        raise ExplanationError(
            f"不支持的导出格式：{fmt}（可选 {'、'.join(EXPORT_FORMATS)}）"
        )
    if strict:
        sheet.assert_complete()

    directory = Path(out_dir)
    directory.mkdir(parents=True, exist_ok=True)

    if fmt == FORMAT_HTML:
        content = render_html(sheet, strict=strict)
        _assert_no_plaintext(content, admission_no)
        payload = content.encode("utf-8")
    elif fmt == FORMAT_CSV:
        content = render_csv(sheet)
        _assert_no_plaintext(content, admission_no)
        payload = content.encode("utf-8-sig")
    else:
        # PDF 由同一份 HTML 渲染而来：先查 HTML，再查 PDF 字节，两道闸
        content = render_html(sheet, strict=strict)
        _assert_no_plaintext(content, admission_no)
        payload = render_pdf(sheet, strict=strict, html=content)
        if admission_no:
            for encoding in ("utf-8", "utf-16-be"):
                if admission_no.encode(encoding) in payload:
                    raise ExportLeakError(
                        "导出物中查到了明文住院号，已拦截不予落盘。",
                        admission_hash=admission_hash(admission_no),
                    )

    path = directory / export_filename(sheet, fmt)
    path.write_bytes(payload)
    _, theme_available = build_tokens_css()
    return ExportResult(
        path=path,
        fmt=fmt,
        bytes_written=len(payload),
        masked=True,
        theme_available=theme_available,
    )


__all__ = [
    "CSV_COLUMNS",
    "DOCUMENT_REQUIRED_FIELDS",
    "DOCUMENT_TITLE",
    "EXPORT_FORMATS",
    "FIELD_SLOTS",
    "FORMAT_CSV",
    "FORMAT_HTML",
    "FORMAT_PDF",
    "KIND_EXPLAINABLE",
    "KIND_FLAG",
    "KIND_UNDECIDABLE",
    "REASON_AMBIGUOUS",
    "REASON_FLAG",
    "REASON_NO_BASIS",
    "REASON_OK",
    "REASON_UNDECIDABLE",
    "TEMPLATE_DIR_ENV",
    "TEMPLATE_NAME",
    "UNDECIDABLE_MARK",
    "EvidencePart",
    "ExplanationCategory",
    "ExplanationConclusion",
    "ExplanationError",
    "ExplanationEvidence",
    "ExplanationFeeRow",
    "ExplanationSheet",
    "ExportLeakError",
    "ExportResult",
    "TemplateMissingFieldError",
    "PdfRendererUnavailableError",
    "TemplateNotFoundError",
    "assemble_explanation",
    "build_tokens_css",
    "export_explanation",
    "export_filename",
    "render_csv",
    "render_html",
    "render_pdf",
    "template_dir",
    "tokens_path",
]
