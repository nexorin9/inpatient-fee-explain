"""审计与脱敏。

住院号明文只在单次请求内存活，落到盘上的关联键一律是加盐 HMAC。
审计台账（``audit.ledger``）连**被拒绝的访问也记**：越界查询、未授权导出、
写回前置校验未过都先留痕再拒绝。

**岗位策略闸门**在同包的 ``audit.policy`` 里（``from inpatient_fee_explain.audit.policy import PolicyGate``）。
它**不在这里 import** —— 策略闸门要复用 ``adapters.base`` 的统一错误码，
而 ``adapters.base`` 又依赖 ``models`` → ``audit.hmac``；在这里再拉一次策略模块
就成环了。
"""

from .hmac import (
    admission_hash,
    admission_prefixes,
    assert_no_plaintext_admission,
    correlation_key,
    find_plaintext_admissions,
    get_salt,
    is_default_salt,
    looks_like_plaintext_admission,
    mask_admission,
    mask_plaintext_admissions,
    salt_source,
)
from .ledger import (
    ACTION_ACCESS_DENIED,
    ACTION_ACCESS_GRANTED,
    ACTION_ATTRIBUTION_AMBIGUOUS,
    ACTION_ATTRIBUTION_REJECTED,
    ACTION_EXPORT_DENIED,
    ACTION_EXPORT_GRANTED,
    ACTION_MANUAL_SELECTION,
    ACTION_POLICY_DENIED,
    RESULT_DENIED,
    RESULT_OK,
    AuditLedger,
    AuditWriteError,
)

__all__ = [
    "ACTION_ACCESS_DENIED",
    "ACTION_ACCESS_GRANTED",
    "ACTION_ATTRIBUTION_AMBIGUOUS",
    "ACTION_ATTRIBUTION_REJECTED",
    "ACTION_EXPORT_DENIED",
    "ACTION_EXPORT_GRANTED",
    "ACTION_MANUAL_SELECTION",
    "ACTION_POLICY_DENIED",
    "RESULT_DENIED",
    "RESULT_OK",
    "AuditLedger",
    "AuditWriteError",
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
