"""加盐 HMAC 关联键。

住院号（明文）只在单次请求内存活：索引层、审计层、导出物里出现的都是
HMAC-SHA256(住院号, 盐) 的十六进制串。盐从环境变量 ``FEE_INDEX_SALT`` 读，
**不得**硬编码进仓库；未配置时用开发态默认盐并由 doctor 报出来。

实体层的落盘形态由 :meth:`inpatient_fee_explain.models.HisEntity.persist_dict`
负责：任何 ``model_dump`` / ``model_dump_json`` / ``repr`` 里都看不到明文住院号。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
from typing import Any, Optional, Sequence, Tuple

#: 未配置 FEE_INDEX_SALT 时的开发态默认盐（仅供本地起服务，生产必须覆盖）
DEV_SALT = "inpatient-fee-explain-dev-salt"

SALT_ENV = "FEE_INDEX_SALT"

#: 住院号前缀的环境变量（逗号分隔）。不同 HIS 的住院号前缀不一样，
#: 「明文住院号不得落盘」这条红线的**识别**就靠这张前缀表 —— 不靠猜。
ADMISSION_PREFIX_ENV = "FEE_ADMISSION_PREFIXES"

#: 默认住院号前缀：本项目样例与多数三甲 HIS 的住院号形如 ``ZY20260312001``
DEFAULT_ADMISSION_PREFIXES: Tuple[str, ...] = ("ZY", "ZYH", "JZ", "BA")

#: 住院号明文形态：前缀 + 6~20 位数字（HMAC 十六进制串是 64 位小写，不会命中）
_PLAINTEXT_PATTERN = re.compile(r"(?<![0-9A-Za-z])[A-Z]{2,4}\d{6,20}(?![0-9A-Za-z])")


def admission_prefixes() -> Tuple[str, ...]:
    """当前生效的住院号前缀表（环境变量优先，否则用默认表）。"""
    raw = str(os.environ.get(ADMISSION_PREFIX_ENV, "") or "")
    parts = tuple(part.strip().upper() for part in raw.replace(";", ",").split(",") if part.strip())
    return parts or DEFAULT_ADMISSION_PREFIXES


def looks_like_plaintext_admission(value: Any) -> bool:
    """这个值**像不像明文住院号**（用于写入前拦截与导出前掩码）。

    只认「已知前缀 + 6~20 位数字」。HMAC 关联键是 64 位十六进制小写串，
    既不满足长度也不会以大写前缀开头，所以**不会把哈希误判成明文**。
    """
    text = str(value or "").strip()
    if not text or len(text) >= 32:
        return False
    prefixes = admission_prefixes()
    for token in _PLAINTEXT_PATTERN.findall(text):
        if token.upper().startswith(prefixes):
            return True
    return False


def find_plaintext_admissions(text: Any) -> Tuple[str, ...]:
    """从一段自由文本里挑出所有明文住院号（用于导出掩码与落盘前自检）。"""
    content = str(text or "")
    if not content:
        return ()
    prefixes = admission_prefixes()
    found = [
        token
        for token in _PLAINTEXT_PATTERN.findall(content)
        if token.upper().startswith(prefixes)
    ]
    return tuple(dict.fromkeys(found))


def mask_plaintext_admissions(text: Any) -> str:
    """把自由文本里的明文住院号就地掩码（前 2 后 2，其余 *）。"""
    content = str(text or "")
    for token in find_plaintext_admissions(content):
        content = content.replace(token, mask_admission(token))
    return content


def assert_no_plaintext_admission(value: Any, *, where: str = "") -> None:
    """值里带着明文住院号就抛错 —— 写入台账 / 落盘前的最后一道闸。"""
    hits = find_plaintext_admissions(value)
    if hits:
        location = f"（{where}）" if where else ""
        raise PlaintextAdmissionError(
            f"检测到明文住院号{location}：{mask_admission(hits[0])}；"
            "住院号明文不得落盘，请改传加盐 HMAC 关联键。"
        )


class PlaintextAdmissionError(ValueError):
    """明文住院号试图落盘（审计 / 索引 / 导出物）时抛出。"""

    code = "PLAINTEXT_ADMISSION"


def get_salt() -> str:
    """取当前盐值。优先环境变量，其次开发态默认盐。"""
    return os.environ.get(SALT_ENV) or DEV_SALT


def salt_source() -> str:
    """盐的来源：``env``（已配环境变量）或 ``dev-default``（用开发态默认盐）。"""
    return "env" if os.environ.get(SALT_ENV) else "dev-default"


def is_default_salt() -> bool:
    """是否仍在用开发态默认盐。doctor 靠这个报「生产必须覆盖」。"""
    return salt_source() == "dev-default"


def admission_hash(admission_no: Any, salt: Optional[str] = None) -> str:
    """住院号 → 加盐 HMAC 十六进制串。空值返回空串。"""
    if admission_no is None:
        return ""
    text = admission_no if isinstance(admission_no, str) else str(admission_no)
    if not text:
        return ""
    key = (salt if salt is not None else get_salt()).encode("utf-8")
    return hmac.new(key, text.encode("utf-8"), hashlib.sha256).hexdigest()


def mask_admission(admission_no: Any) -> str:
    """住院号掩码：保留前 2 后 2 位，中间以 * 代替（给人看的场景用）。"""
    if admission_no is None:
        return ""
    text = admission_no if isinstance(admission_no, str) else str(admission_no)
    if not text:
        return ""
    if len(text) <= 4:
        return "*" * len(text)
    return f"{text[:2]}{'*' * (len(text) - 4)}{text[-2:]}"


def correlation_key(admission_no: Any, salt: Optional[str] = None) -> str:
    """关联键的统一入口：住院号 → 加盐 HMAC。

    审计层、索引层、导出层**只认这个函数产出的键**，不各自实现一套哈希。
    """
    return admission_hash(admission_no, salt)


__all__ = [
    "ADMISSION_PREFIX_ENV",
    "DEFAULT_ADMISSION_PREFIXES",
    "DEV_SALT",
    "SALT_ENV",
    "PlaintextAdmissionError",
    "admission_hash",
    "admission_prefixes",
    "assert_no_plaintext_admission",
    "correlation_key",
    "find_plaintext_admissions",
    "get_salt",
    "is_default_salt",
    "looks_like_plaintext_admission",
    "mask_admission",
    "mask_plaintext_admissions",
    "salt_source",
]
