"""出站层：写回 HIS 与导出物。

本包只放**出站**的东西（写回接口、导出物、掩码），入站取数在
:mod:`inpatient_fee_explain.adapters`。

* ``client`` —— 出站 HTTP 客户端（httpx 异步）+ 回执解析 + 凭据位 + 请求日志；
* ``refund`` —— 退费幂等写回状态机（幂等键 + 指数退避 + ``pending_writeback`` 待办队列）；
* ``writeback`` —— 三处写回的编排 + **未经勾选/授权不得出站**的确认闸门；
* ``masking`` —— 导出掩码与导出授权（R11 的落地件）。

解释单拼装（``explanation``）也落在这里。
"""

from __future__ import annotations

from .client import (
    DEFAULT_TIMEOUT,
    ENV_ALLOW_LOOPBACK,
    ENV_TIMEOUT,
    FailedRow,
    OutboundBusinessError,
    OutboundClient,
    OutboundConfig,
    OutboundCredentialError,
    OutboundError,
    OutboundReceipt,
    OutboundRequestLog,
    PartialWritebackError,
    classify_status,
    classify_transport_error,
    payload_fingerprint,
)
from .masking import (
    ExportGuard,
    ExportNotAllowedError,
    mask_admission_no,
    mask_export_payload,
    mask_name,
)
from .refund import (
    DEFAULT_MAX_ATTEMPTS,
    STATUS_PARTIAL,
    STATUS_PENDING,
    STATUS_SUBMITTED,
    AdmissionMismatchError,
    RefundItem,
    RefundOutcome,
    RefundRequest,
    RefundRequestError,
    RefundService,
    RefundStore,
    backoff_delay,
    compute_idempotency_key,
)
from .writeback import (
    AUTHORIZED_DESTINATIONS,
    CONFIRM_AUTHORIZED,
    CONFIRM_SELECTED,
    CONFIRM_SUBMITTED,
    DESTINATIONS,
    PAYLOAD_SPECS,
    WRITEBACK_DESTINATIONS,
    ConfirmationMissingError,
    ConfirmationStore,
    DestinationRule,
    PayloadSpec,
    WritebackError,
    WritebackItem,
    WritebackNotAllowedError,
    WritebackOutcome,
    WritebackReceiptStore,
    WritebackService,
    compute_writeback_key,
)

__all__ = [
    "AUTHORIZED_DESTINATIONS",
    "CONFIRM_AUTHORIZED",
    "CONFIRM_SELECTED",
    "CONFIRM_SUBMITTED",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_TIMEOUT",
    "DESTINATIONS",
    "ENV_ALLOW_LOOPBACK",
    "ENV_TIMEOUT",
    "PAYLOAD_SPECS",
    "STATUS_PARTIAL",
    "STATUS_PENDING",
    "STATUS_SUBMITTED",
    "WRITEBACK_DESTINATIONS",
    "AdmissionMismatchError",
    "ConfirmationMissingError",
    "ConfirmationStore",
    "DestinationRule",
    "ExportGuard",
    "ExportNotAllowedError",
    "FailedRow",
    "OutboundBusinessError",
    "OutboundClient",
    "OutboundConfig",
    "OutboundCredentialError",
    "OutboundError",
    "OutboundReceipt",
    "OutboundRequestLog",
    "PartialWritebackError",
    "PayloadSpec",
    "RefundItem",
    "RefundOutcome",
    "RefundRequest",
    "RefundRequestError",
    "RefundService",
    "RefundStore",
    "WritebackError",
    "WritebackItem",
    "WritebackNotAllowedError",
    "WritebackOutcome",
    "WritebackReceiptStore",
    "WritebackService",
    "backoff_delay",
    "classify_status",
    "classify_transport_error",
    "compute_idempotency_key",
    "compute_writeback_key",
    "mask_admission_no",
    "mask_export_payload",
    "mask_name",
    "payload_fingerprint",
]
