"""导出掩码与导出授权（R11 的落地件）。

《医疗保障基金使用监督管理条例》（国务院令第 735 号）第十六条要求
「按照规定保管财务账目……费用明细……等资料」，第十五条要求
「向参保人员如实出具费用单据和相关资料」。落到本产品上就是两件事：

1. **出院的东西必须先掩码** —— 住院号脱敏、姓名掩码，**金额保留**
   （家属当面问的就是金额，掩掉金额等于没回答）；
2. **不是谁都能导** —— 导出科室要在授权名单里，否则直接拒，
   不是「先导出去再说」。

掩码口径写在**一处**（本模块），解释单导出、结算单导出、退费回执附件
都从这里取，**不各写一套** —— 各写一套的结果一定是某天漏一个出口。

**授权名单缺省为「全部拒绝」**：环境变量没配时导出直接失败，
而不是「默认放行、等出事再补」。这与岗位策略（任务 35）的安全默认一致。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..audit.hmac import mask_admission

#: 掩码字符（姓名与住院号都用它；导出物里出现它即视为已脱敏）
MASK_CHAR = "*"

#: 住院号类敏感列（列名里出现任一关键词即按住院号处理）
ADMISSION_COLUMN_KEYWORDS: Tuple[str, ...] = (
    "住院号",
    "住院流水号",
    "住院标识",
    "病案号",
    "就诊号",
    "患者号",
)

#: 姓名类敏感列
NAME_COLUMN_KEYWORDS: Tuple[str, ...] = (
    "姓名",
    "病人姓名",
    "患者姓名",
)

#: 导出授权科室的环境变量（逗号分隔）
EXPORT_DEPARTMENTS_ENV = "FEE_EXPORT_DEPARTMENTS"

#: 导出被拒时的错误码
EXPORT_NOT_ALLOWED = "EXPORT_NOT_ALLOWED"


class ExportNotAllowedError(PermissionError):
    """导出未获授权（科室不在授权名单里）。"""

    code = EXPORT_NOT_ALLOWED

    def __init__(self, message: str, *, department: str = "", allowed: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.department = department
        self.allowed: Tuple[str, ...] = tuple(allowed)


def is_masked(value: Any) -> bool:
    """这个值是否已脱敏（含掩码字符即算已脱敏）。"""
    return MASK_CHAR in str(value or "")


def mask_name(name: Any) -> str:
    """姓名掩码：保留姓氏首字，其余以 * 代替。

    * ``张三`` → ``张*``；``欧阳明月`` → ``欧***``；单字姓名 → ``*``。
    * 空值原样返回空串（**不编一个名字出来**）。
    """
    text = str(name or "").strip()
    if not text:
        return ""
    if is_masked(text):
        return text
    return text[0] + MASK_CHAR * (len(text) - 1)


def mask_admission_no(admission_no: Any) -> str:
    """住院号脱敏：保留前 2 位与后 2 位，中间以 * 代替。

    实现复用 :func:`inpatient_fee_explain.audit.hmac.mask_admission`
    —— 审计层与导出层用**同一套**掩码口径，不各写一套。
    """
    return mask_admission(admission_no)


def classify_column(column: Any) -> str:
    """列名 → 敏感类型：``admission`` / ``name`` / ``""``（不敏感）。"""
    text = str(column or "").strip()
    if not text:
        return ""
    for keyword in ADMISSION_COLUMN_KEYWORDS:
        if keyword in text:
            return "admission"
    for keyword in NAME_COLUMN_KEYWORDS:
        if keyword in text:
            return "name"
    return ""


def sensitive_columns(columns: Iterable[Any]) -> Dict[int, str]:
    """列出敏感列：``{列序号: 类型}``。"""
    result: Dict[int, str] = {}
    for index, column in enumerate(columns):
        kind = classify_column(column)
        if kind:
            result[index] = kind
    return result


def mask_export_payload(export: Mapping[str, Any]) -> Dict[str, Any]:
    """把导出物里的敏感列统一掩码，返回**新的**载荷（原对象不动）。

    * 住院号列 → :func:`mask_admission_no`；
    * 姓名列 → :func:`mask_name`；
    * 其余列（项目名、金额、时间……）**原样保留** —— 家属要看的就是这些。
    """
    payload: Dict[str, Any] = dict(export)
    columns = [str(column) for column in payload.get("columns", []) or []]
    kinds = sensitive_columns(columns)
    rows: List[List[Any]] = []
    for row in payload.get("rows", []) or []:
        cells = list(row)
        for index, kind in kinds.items():
            if index >= len(cells):
                continue
            if kind == "admission":
                cells[index] = mask_admission_no(cells[index])
            elif kind == "name":
                cells[index] = mask_name(cells[index])
        rows.append(cells)
    payload["columns"] = columns
    payload["rows"] = rows
    return payload


@dataclass(frozen=True)
class ExportGuard:
    """导出授权：科室白名单。

    * 白名单为空 → **全部拒绝**（安全默认：没配授权名单就不许导）；
    * 白名单来自环境变量 ``FEE_EXPORT_DEPARTMENTS``（逗号分隔）。
    """

    allowed_departments: Tuple[str, ...] = ()
    source: str = "unset"

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "ExportGuard":
        environ = os.environ if env is None else env
        raw = str(environ.get(EXPORT_DEPARTMENTS_ENV, "") or "")
        departments = tuple(
            part.strip() for part in raw.replace(";", ",").split(",") if part.strip()
        )
        return cls(
            allowed_departments=departments,
            source="env" if departments else "unset",
        )

    def is_allowed(self, department: Any) -> bool:
        """该科室能否导出。"""
        name = str(department or "").strip()
        if not name or not self.allowed_departments:
            return False
        return name in self.allowed_departments

    def check(self, department: Any, *, kind: str = "住院费用明细导出") -> None:
        """不通过就抛 :class:`ExportNotAllowedError`（**先拒绝，再谈导出**）。"""
        name = str(department or "").strip()
        if self.is_allowed(name):
            return
        if not self.allowed_departments:
            hint = (
                f"未配置导出授权科室（环境变量 {EXPORT_DEPARTMENTS_ENV}），"
                "按安全默认拒绝全部导出。"
            )
        elif not name:
            hint = "请求未标明导出科室，无法确认授权范围。"
        else:
            hint = (
                f"科室「{name}」不在导出授权名单内，"
                f"已授权科室：{'、'.join(self.allowed_departments)}。"
            )
        raise ExportNotAllowedError(
            f"{kind}被拒绝：{hint}",
            department=name,
            allowed=self.allowed_departments,
        )


__all__ = [
    "ADMISSION_COLUMN_KEYWORDS",
    "EXPORT_DEPARTMENTS_ENV",
    "EXPORT_NOT_ALLOWED",
    "MASK_CHAR",
    "NAME_COLUMN_KEYWORDS",
    "ExportGuard",
    "ExportNotAllowedError",
    "classify_column",
    "is_masked",
    "mask_admission_no",
    "mask_export_payload",
    "mask_name",
    "sensitive_columns",
]
