"""写回去向三处 + 「未经勾选不得出站」的确认回写闭环（任务 34）。

系统只产出**建议**；钱要退、单要归档，得有人在旁边点一下。本模块守的是
**确认回写闭环**：出站之前逐条核对「这条费用行收费员勾选过没有、组长授权
过没有」，**缺一即拒绝出站**，并把这次拒绝记进审计台账。

============================  ==========================  ==================
去向                          端点                        人工确认
============================  ==========================  ==================
退费申请（**动钱**）          ``/api/v1/fee/refund/apply``  勾选 **+ 组长授权**
解释单归档                    ``/api/v1/fee/explanation/archive``  勾选（复核）
收费备注回写                  ``/api/v1/fee/remark``        勾选（复核）
院内消息推送                  ``/api/v1/notify``            勾选（复核）
============================  ==========================  ==================

三条硬规则：

1. **未经勾选或未授权的条目不得出现在出站载荷里** —— 前置校验在**构造载荷
   之前**跑，缺确认就抛错，**出站客户端一次都不被调用**（不是「发出去再
   过滤」，那样 HIS 侧已经收到未经确认的条目了）；
2. **授权与依据绑定** —— 授权记的是**依据指纹**（sha256）；依据变了就是另一
   件事，旧授权当场作废，退回「仅勾选」，不拿旧授权去退新条目；
3. **一处失败不回滚另一处** —— 退费已进 HIS 审批流之后，收费备注回写失败，
   **不能反过来把退费撤掉**。失败的那一处被记成一条失败结果，其余照常走完。

**参考机制**（见 ``spec.md`` → 「开源对照」）：源实现的 ``_call_tool``
（``base_agent.py`` L357-391）把工具异常翻成 ``ToolOutput(is_error=True)``
而不是让整条流程炸掉 —— 本产品把这条骨架用在三处写回的编排上：一处写回
失败被记成**失败结果**，其余两处照常跑完（退费已生效，绝不因备注回写失败
而回滚）。源实现的 ``aggregate_tool_results``（L672）把多个工具结果**收齐
再聚合**；本产品用 ``writeback_receipts`` 回执台账把三处写回的回执收齐，
界面上逐处显示回执号，而不是只看到「提交成功」四个字。

**明文住院号不落盘**：出站载荷里带 ``admissionNo``（HIS 侧要凭它落单），
但回执台账只存**加盐 HMAC + 掩码 + 载荷指纹**，不留明文，也不留请求体。
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..adapters.base import ErrorCode, FeeError
from ..audit.hmac import admission_hash, mask_admission
from ..audit.ledger import (
    ACTION_WRITEBACK_AUTHORIZED,
    ACTION_WRITEBACK_PARTIAL,
    ACTION_WRITEBACK_REJECTED,
    ACTION_WRITEBACK_SELECTED,
    ACTION_WRITEBACK_SUBMITTED,
    AuditLedger,
)
from ..config.outbound import (
    CHARGE_REMARK,
    EXPLANATION_ARCHIVE,
    MESSAGE_NOTIFY,
    REFUND_APPLY,
    OutboundEndpoint,
)
from ..timezone import SHANGHAI_TZ
from .client import (
    OutboundClient,
    OutboundError,
    OutboundReceipt,
    PartialWritebackError,
    payload_fingerprint,
)
from .refund import RefundItem, RefundOutcome, RefundRequest, RefundService

# ---------------------------------------------------------------------------
# 确认状态
# ---------------------------------------------------------------------------

#: 收费员已勾选（尚未授权）
CONFIRM_SELECTED = "selected"
#: 组长已授权（可以提交退费）
CONFIRM_AUTHORIZED = "authorized"
#: 已提交（拿到回执号）
CONFIRM_SUBMITTED = "submitted"

#: 出站结果状态
STATUS_SUBMITTED = "submitted"
STATUS_PARTIAL = "partial"
STATUS_FAILED = "failed"
STATUS_PENDING = "pending"
STATUS_REJECTED = "rejected"

# ---------------------------------------------------------------------------
# 字段规范（三处写回各自的载荷字段）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PayloadSpec:
    """一个写回去向的字段规范。

    * ``required`` —— 缺一项就不出站（客户端还会再校验一次，双保险）；
    * ``optional`` —— 有就带、没有就不带；
    * ``item_fields`` —— ``items`` 列表里每一行的字段。
    """

    key: str
    label: str
    required: Tuple[str, ...]
    optional: Tuple[str, ...] = ()
    item_fields: Tuple[str, ...] = ()

    def as_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "required": list(self.required),
            "optional": list(self.optional),
            "item_fields": list(self.item_fields),
        }


#: 三处写回（+ 院内消息推送）的字段规范 —— 与 ``config/outbound.py`` 的端点
#: 必填字段一一对应（``tests/test_writeback.py`` 里有防漂移断言）。
PAYLOAD_SPECS: Dict[str, PayloadSpec] = {
    "refund_apply": PayloadSpec(
        key="refund_apply",
        label="退费申请",
        required=("admissionNo", "items", "reason"),
        optional=("operator", "approver", "explanationNo", "remark"),
        item_fields=(
            "feeLineId",
            "itemCode",
            "itemName",
            "sourceRowRef",
            "basisFingerprint",
            "amount",
        ),
    ),
    "explanation_archive": PayloadSpec(
        key="explanation_archive",
        label="解释单归档",
        required=("admissionNo", "explanationNo", "items"),
        optional=("operator", "archiveRemark", "generatedAt"),
        item_fields=(
            "feeLineId",
            "itemCode",
            "itemName",
            "amount",
            "occurredAt",
            "chargeType",
            "sourceRowRef",
        ),
    ),
    "charge_remark": PayloadSpec(
        key="charge_remark",
        label="收费备注回写",
        required=("admissionNo", "remark"),
        optional=("operator", "explanationNo", "refundReceiptNo", "feeLineIds"),
    ),
    "message_notify": PayloadSpec(
        key="message_notify",
        label="院内消息推送",
        required=("receiver", "title", "body"),
        optional=("bizType", "bizId", "level", "feeLineIds"),
    ),
}


@dataclass(frozen=True)
class DestinationRule:
    """一个写回去向的人工确认要求。

    ``require_authorization`` 只对**动钱**的退费申请为真：归档解释单与回写
    收费备注不改变资金状态，收费员复核（勾选）即可；退费必须组长授权。
    """

    key: str
    label: str
    endpoint: OutboundEndpoint
    require_authorization: bool = False
    moves_money: bool = False


#: 三处写回 + 院内消息推送的规则表
DESTINATIONS: Dict[str, DestinationRule] = {
    rule.key: rule
    for rule in (
        DestinationRule(
            key="refund_apply",
            label="退费申请",
            endpoint=REFUND_APPLY,
            require_authorization=True,
            moves_money=True,
        ),
        DestinationRule(
            key="explanation_archive",
            label="解释单归档",
            endpoint=EXPLANATION_ARCHIVE,
        ),
        DestinationRule(
            key="charge_remark",
            label="收费备注回写",
            endpoint=CHARGE_REMARK,
        ),
        DestinationRule(
            key="message_notify",
            label="院内消息推送",
            endpoint=MESSAGE_NOTIFY,
        ),
    )
}

#: 三处写回（产品输出闭环里的三处；消息推送是随备注带的一次提醒）
WRITEBACK_DESTINATIONS: Tuple[str, ...] = (
    "refund_apply",
    "explanation_archive",
    "charge_remark",
)

#: 需要组长授权的写回去向
AUTHORIZED_DESTINATIONS: Tuple[str, ...] = tuple(
    key for key, rule in DESTINATIONS.items() if rule.require_authorization
)


# ---------------------------------------------------------------------------
# 错误
# ---------------------------------------------------------------------------


class WritebackError(FeeError):
    """写回层统一错误（业务层只认 ``code``）。"""

    code: str = ErrorCode.SCHEMA_ERROR


class WritebackNotAllowedError(WritebackError):
    """前置校验未过 —— **不出站**。

    触发情形：条目未被收费员勾选、条目未被组长授权、依据指纹与勾选时不一致
    （依据变了就是另一件事，旧授权当场作废）。**不可重试**：补齐人工确认
    之后重试才有意义，原样重试还是被拒。
    """

    code: str = ErrorCode.WRITEBACK_NOT_ALLOWED

    def __init__(
        self,
        message: str,
        *,
        destination: str = "",
        rejected: Sequence[Mapping[str, Any]] = (),
        missing: Sequence[str] = (),
    ) -> None:
        super().__init__(message, code=ErrorCode.WRITEBACK_NOT_ALLOWED, retryable=False)
        self.destination = destination
        self.rejected = tuple(dict(item) for item in rejected)
        self.missing = tuple(missing)

    def as_dict(self) -> Dict[str, Any]:
        data = super().as_dict()
        data.update(
            {
                "destination": self.destination,
                "rejected": [dict(item) for item in self.rejected],
                "missing": list(self.missing),
            }
        )
        return data


class ConfirmationMissingError(WritebackNotAllowedError):
    """勾选 / 授权记录不存在（未勾选就授权、或给错住院号）。"""


# ---------------------------------------------------------------------------
# 条目
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WritebackItem:
    """一条待写回的费用行。

    * ``fee_line_id`` —— HIS 费用行号；
    * ``basis_fingerprint`` —— 依据指纹（``binding.ambiguity.basis_fingerprint``）：
      **勾选与授权都绑在它上面**，依据变了确认就作废；
    * ``amount`` —— 金额（``Decimal``；留空表示按原金额，字段不下发）。
    """

    fee_line_id: str
    basis_fingerprint: str
    item_code: str = ""
    item_name: str = ""
    amount: Optional[Decimal] = None
    source_row_ref: str = ""
    occurred_at: str = ""
    charge_type: str = ""

    def amount_text(self) -> str:
        """金额文本（两位小数）；没有金额给空串。"""
        if self.amount is None:
            return ""
        return f"{self.amount:.2f}"

    def as_refund_item(self) -> RefundItem:
        """退费申请用的条目形态（复用任务 32 的 ``RefundItem``）。"""
        return RefundItem(
            fee_line_id=self.fee_line_id,
            basis_fingerprint=self.basis_fingerprint,
            item_code=self.item_code,
            item_name=self.item_name,
            amount=self.amount,
            source_row_ref=self.source_row_ref,
        )

    def as_payload(self, fields: Sequence[str]) -> Dict[str, Any]:
        """按字段规范投影成出站条目（不认识的字段不出现）。"""
        available = {
            "feeLineId": self.fee_line_id,
            "itemCode": self.item_code,
            "itemName": self.item_name,
            "sourceRowRef": self.source_row_ref,
            "basisFingerprint": self.basis_fingerprint,
            "occurredAt": self.occurred_at,
            "chargeType": self.charge_type,
        }
        payload: Dict[str, Any] = {}
        for field_name in fields:
            if field_name == "amount":
                text = self.amount_text()
                if text:
                    payload["amount"] = text
                continue
            value = available.get(field_name)
            if value:
                payload[field_name] = value
        return payload


@dataclass(frozen=True)
class WritebackOutcome:
    """一次写回的结果（给界面、事件流与审计看）。"""

    destination: str
    endpoint_key: str
    status: str
    receipt_no: str = ""
    idempotency_key: str = ""
    admission_hash: str = ""
    item_count: int = 0
    amount_total: str = ""
    error_code: str = ""
    message: str = ""
    next_action: str = ""
    receipt_id: int = 0
    duplicate: bool = False
    failed_rows: Tuple[Dict[str, Any], ...] = ()
    #: 落进 pending_writeback 待办队列时的条目号 / 严重度 / 已尝试次数
    #: （界面据此标红；没有落待办时三者保持默认零值）
    pending_id: int = 0
    severity: str = ""
    attempts: int = 0

    @property
    def submitted(self) -> bool:
        return self.status == STATUS_SUBMITTED

    @property
    def partial(self) -> bool:
        return self.status == STATUS_PARTIAL

    @property
    def failed(self) -> bool:
        return self.status in (STATUS_FAILED, STATUS_PENDING, STATUS_REJECTED)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "destination": self.destination,
            "endpoint_key": self.endpoint_key,
            "status": self.status,
            "receipt_no": self.receipt_no,
            "idempotency_key": self.idempotency_key,
            "admission_hash": self.admission_hash,
            "item_count": self.item_count,
            "amount_total": self.amount_total,
            "error_code": self.error_code,
            "message": self.message,
            "next_action": self.next_action,
            "receipt_id": self.receipt_id,
            "duplicate": self.duplicate,
            "failed_rows": [dict(row) for row in self.failed_rows],
            "pending_id": self.pending_id,
            "severity": self.severity,
            "attempts": self.attempts,
        }


# ---------------------------------------------------------------------------
# 确认台账（勾选 + 授权）
# ---------------------------------------------------------------------------

#: 确认台账（勾选与授权都落这里）
CONFIRMATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS writeback_confirmations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    admission_hash TEXT NOT NULL,
    fee_line_id TEXT NOT NULL,
    basis_fingerprint TEXT NOT NULL,
    source_row_ref TEXT NOT NULL DEFAULT '',
    selected_by TEXT NOT NULL DEFAULT '',
    selected_at TEXT NOT NULL DEFAULT '',
    approver TEXT NOT NULL DEFAULT '',
    authorized_at TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'selected',
    submission_key TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_writeback_confirmations_fee
    ON writeback_confirmations (admission_hash, fee_line_id);
CREATE INDEX IF NOT EXISTS ix_writeback_confirmations_admission
    ON writeback_confirmations (admission_hash);
"""


def _now_iso() -> str:
    return datetime.now(tz=SHANGHAI_TZ).isoformat(timespec="seconds")


class ConfirmationStore:
    """人工确认台账（SQLite ``writeback_confirmations`` 表）。

    一行 = 一条费用行的人工确认状态：``selected`` → ``authorized`` →
    ``submitted``。**授权记的是依据指纹**：依据一变，授权当场作废。
    """

    def __init__(self, db_path: Any = ":memory:") -> None:
        self.db_path = str(db_path)
        self._connection = sqlite3.connect(self.db_path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.executescript(CONFIRMATION_SCHEMA)
        self._connection.commit()

    # -- 写入 ---------------------------------------------------------------

    def record_selection(
        self,
        *,
        admission_hash_value: str,
        fee_line_id: str,
        basis_fingerprint: str,
        selected_by: str,
        source_row_ref: str = "",
        at: Optional[str] = None,
    ) -> Dict[str, Any]:
        """记录收费员的勾选。

        * 同一依据重复勾选 → **幂等**，已有授权不受影响；
        * 依据变了 → 旧授权**当场作废**（退回 ``selected``）—— 拿旧授权去退
          新条目，等于没授权过。
        """
        stamp = at or _now_iso()
        row = self.get(admission_hash=admission_hash_value, fee_line_id=fee_line_id)
        if row is None:
            self._connection.execute(
                "INSERT INTO writeback_confirmations "
                "(admission_hash, fee_line_id, basis_fingerprint, source_row_ref, "
                " selected_by, selected_at, status, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    admission_hash_value,
                    fee_line_id,
                    basis_fingerprint,
                    source_row_ref,
                    selected_by,
                    stamp,
                    CONFIRM_SELECTED,
                    stamp,
                ),
            )
        elif row["basis_fingerprint"] != basis_fingerprint:
            self._connection.execute(
                "UPDATE writeback_confirmations SET basis_fingerprint = ?, "
                "source_row_ref = ?, selected_by = ?, selected_at = ?, "
                "approver = '', authorized_at = '', status = ?, updated_at = ? "
                "WHERE admission_hash = ? AND fee_line_id = ?",
                (
                    basis_fingerprint,
                    source_row_ref,
                    selected_by,
                    stamp,
                    CONFIRM_SELECTED,
                    stamp,
                    admission_hash_value,
                    fee_line_id,
                ),
            )
        else:
            self._connection.execute(
                "UPDATE writeback_confirmations SET source_row_ref = ?, "
                "selected_by = ?, selected_at = ?, updated_at = ? "
                "WHERE admission_hash = ? AND fee_line_id = ?",
                (
                    source_row_ref,
                    selected_by,
                    stamp,
                    stamp,
                    admission_hash_value,
                    fee_line_id,
                ),
            )
        self._connection.commit()
        result = self.get(admission_hash=admission_hash_value, fee_line_id=fee_line_id)
        assert result is not None  # 刚写入，必有一行
        return result

    def record_authorization(
        self,
        *,
        admission_hash_value: str,
        fee_line_id: str,
        basis_fingerprint: str,
        approver: str,
        at: Optional[str] = None,
    ) -> Dict[str, Any]:
        """记录组长的授权。

        * 没有勾选记录 → 拒绝（**没勾选就授权**这一步本身就不该发生）；
        * 勾选时的依据指纹与当前不一致 → 拒绝（依据已变，授权要重新走）。
        """
        stamp = at or _now_iso()
        row = self.get(admission_hash=admission_hash_value, fee_line_id=fee_line_id)
        if row is None:
            raise ConfirmationMissingError(
                f"费用行 {fee_line_id} 还没有勾选记录，不能授权"
                "（先由收费员勾选，再由组长授权）。",
                missing=(fee_line_id,),
            )
        if row["basis_fingerprint"] != basis_fingerprint:
            raise WritebackNotAllowedError(
                f"费用行 {fee_line_id} 的依据已经变了，本次授权不予受理"
                "（依据变了就是另一件事，请让收费员重新勾选后再授权）。",
                missing=(fee_line_id,),
            )
        self._connection.execute(
            "UPDATE writeback_confirmations SET approver = ?, authorized_at = ?, "
            "status = ?, updated_at = ? WHERE admission_hash = ? AND fee_line_id = ?",
            (
                approver,
                stamp,
                CONFIRM_AUTHORIZED,
                stamp,
                admission_hash_value,
                fee_line_id,
            ),
        )
        self._connection.commit()
        result = self.get(admission_hash=admission_hash_value, fee_line_id=fee_line_id)
        assert result is not None
        return result

    def mark_submitted(
        self,
        *,
        admission_hash_value: str,
        fee_line_id: str,
        submission_key: str,
        at: Optional[str] = None,
    ) -> None:
        """标记条目已提交（拿到回执号）。"""
        self._connection.execute(
            "UPDATE writeback_confirmations SET status = ?, submission_key = ?, "
            "updated_at = ? WHERE admission_hash = ? AND fee_line_id = ?",
            (
                CONFIRM_SUBMITTED,
                submission_key,
                at or _now_iso(),
                admission_hash_value,
                fee_line_id,
            ),
        )
        self._connection.commit()

    # -- 查询 ---------------------------------------------------------------

    def get(self, *, admission_hash: str, fee_line_id: str) -> Optional[Dict[str, Any]]:
        """取一条确认记录（没有则 ``None``）。"""
        cursor = self._connection.execute(
            "SELECT admission_hash, fee_line_id, basis_fingerprint, source_row_ref, "
            "selected_by, selected_at, approver, authorized_at, status, submission_key "
            "FROM writeback_confirmations WHERE admission_hash = ? AND fee_line_id = ?",
            (admission_hash, fee_line_id),
        )
        row = cursor.fetchone()
        return dict(row) if row else None

    def list_for_admission(self, admission_hash: str) -> List[Dict[str, Any]]:
        """列一次住院的全部确认记录（界面给「勾选区」用）。"""
        cursor = self._connection.execute(
            "SELECT admission_hash, fee_line_id, basis_fingerprint, source_row_ref, "
            "selected_by, selected_at, approver, authorized_at, status, submission_key "
            "FROM writeback_confirmations WHERE admission_hash = ? ORDER BY id",
            (admission_hash,),
        )
        return [dict(row) for row in cursor.fetchall()]

    def count(self) -> int:
        return int(
            self._connection.execute("SELECT COUNT(*) FROM writeback_confirmations").fetchone()[0]
        )

    def close(self) -> None:
        try:
            self._connection.close()
        except Exception:  # pragma: no cover - 关闭失败不该盖掉主流程
            pass

    def __enter__(self) -> "ConfirmationStore":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


# ---------------------------------------------------------------------------
# 回执台账（三处写回各一条）
# ---------------------------------------------------------------------------

#: 写回回执台账：唯一键 = 端点 + 幂等键（同一笔写回不叠两条回执）
RECEIPT_SCHEMA = """
CREATE TABLE IF NOT EXISTS writeback_receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    endpoint_key TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    admission_hash TEXT NOT NULL,
    masked_admission TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    receipt_no TEXT NOT NULL DEFAULT '',
    item_count INTEGER NOT NULL DEFAULT 0,
    amount_total TEXT NOT NULL DEFAULT '',
    payload_fingerprint TEXT NOT NULL DEFAULT '',
    error_code TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_writeback_receipts_key
    ON writeback_receipts (endpoint_key, idempotency_key);
CREATE INDEX IF NOT EXISTS ix_writeback_receipts_admission
    ON writeback_receipts (admission_hash);
"""


class WritebackReceiptStore:
    """写回回执台账（SQLite ``writeback_receipts`` 表）。

    **只记元数据**：回执号、幂等键、载荷指纹、条数、金额合计、住院号 HMAC 与
    掩码。**不记请求体、不记住院号明文、不记项目名** —— 台账要能证明「发的是
    哪一笔」，但不能变成第二份病历。
    """

    def __init__(self, db_path: Any = ":memory:") -> None:
        self.db_path = str(db_path)
        self._connection = sqlite3.connect(self.db_path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.executescript(RECEIPT_SCHEMA)
        self._connection.commit()

    def record(
        self,
        *,
        endpoint_key: str,
        idempotency_key: str,
        admission_hash_value: str,
        status: str,
        receipt_no: str = "",
        item_count: int = 0,
        amount_total: str = "",
        payload: Optional[Mapping[str, Any]] = None,
        error_code: str = "",
        actor: str = "",
        masked_admission: str = "",
        at: Optional[str] = None,
    ) -> int:
        """落一条回执（唯一键 upsert），返回回执 id。"""
        stamp = at or _now_iso()
        fingerprint = payload_fingerprint(payload) if payload is not None else ""
        self._connection.execute(
            "INSERT INTO writeback_receipts "
            "(endpoint_key, idempotency_key, admission_hash, masked_admission, status, "
            " receipt_no, item_count, amount_total, payload_fingerprint, error_code, "
            " actor, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(endpoint_key, idempotency_key) DO UPDATE SET "
            " status = excluded.status, receipt_no = excluded.receipt_no, "
            " item_count = excluded.item_count, amount_total = excluded.amount_total, "
            " payload_fingerprint = excluded.payload_fingerprint, "
            " error_code = excluded.error_code, actor = excluded.actor, "
            " updated_at = excluded.updated_at",
            (
                endpoint_key,
                idempotency_key,
                admission_hash_value,
                masked_admission,
                status,
                receipt_no,
                int(item_count),
                amount_total,
                fingerprint,
                error_code,
                actor,
                stamp,
                stamp,
            ),
        )
        self._connection.commit()
        row = self._connection.execute(
            "SELECT id FROM writeback_receipts WHERE endpoint_key = ? AND idempotency_key = ?",
            (endpoint_key, idempotency_key),
        ).fetchone()
        return int(row["id"]) if row else 0

    def find(self, *, endpoint_key: str, idempotency_key: str) -> Optional[Dict[str, Any]]:
        """按「端点 + 幂等键」取一条回执。"""
        cursor = self._connection.execute(
            "SELECT * FROM writeback_receipts WHERE endpoint_key = ? AND idempotency_key = ?",
            (endpoint_key, idempotency_key),
        )
        row = cursor.fetchone()
        return dict(row) if row else None

    def list_for_admission(self, admission_hash_value: str) -> List[Dict[str, Any]]:
        """列一次住院的全部回执（三处写回逐处可见）。"""
        cursor = self._connection.execute(
            "SELECT * FROM writeback_receipts WHERE admission_hash = ? ORDER BY id",
            (admission_hash_value,),
        )
        return [dict(row) for row in cursor.fetchall()]

    def count(self, *, endpoint_key: str = "") -> int:
        if endpoint_key:
            cursor = self._connection.execute(
                "SELECT COUNT(*) FROM writeback_receipts WHERE endpoint_key = ?",
                (endpoint_key,),
            )
        else:
            cursor = self._connection.execute("SELECT COUNT(*) FROM writeback_receipts")
        return int(cursor.fetchone()[0])

    def close(self) -> None:
        try:
            self._connection.close()
        except Exception:  # pragma: no cover - 关闭失败不该盖掉主流程
            pass

    def __enter__(self) -> "WritebackReceiptStore":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


# ---------------------------------------------------------------------------
# 幂等键
# ---------------------------------------------------------------------------


def compute_writeback_key(admission_hash_value: str, destination: str, *parts: Any) -> str:
    """非退费去向的幂等键 = ``sha256(住院号哈希 | 去向 | 各段)``。

    段按内容排序后合并 —— 收费员的勾选顺序不该影响键，否则同一件事换个顺序
    就成了两笔。
    """
    payload = "|".join(
        [str(admission_hash_value or ""), str(destination or "")]
        + sorted(str(part) for part in parts)
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _item_parts(items: Sequence[WritebackItem]) -> List[str]:
    """条目集合 → 幂等键用的段（按费用行号排序）。"""
    return [f"{item.fee_line_id}:{item.basis_fingerprint}" for item in items]


# ---------------------------------------------------------------------------
# 服务
# ---------------------------------------------------------------------------


class WritebackService:
    """三处写回 + 院内消息推送的编排（**确认在前，出站在后**）。

    用法::

        service = WritebackService(
            client=OutboundClient.from_env(),
            confirmations=ConfirmationStore(),
            receipts=WritebackReceiptStore(),
            audit=AuditLedger(),
        )
        service.select(admission_no=..., item=..., actor="收费员张三")
        service.authorize(admission_no=..., item=..., actor="组长李四")
        outcome = await service.submit_refund(admission_no=..., items=[...], reason="...")
    """

    def __init__(
        self,
        client: OutboundClient,
        confirmations: ConfirmationStore,
        *,
        receipts: Optional[WritebackReceiptStore] = None,
        audit: Optional[AuditLedger] = None,
        refund_service: Optional[RefundService] = None,
        message_client: Optional[OutboundClient] = None,
    ) -> None:
        self.client = client
        self.confirmations = confirmations
        self.receipts = receipts if receipts is not None else WritebackReceiptStore()
        self.audit = audit
        self.refund_service = refund_service
        self.message_client = message_client

    # -- 人工确认 -----------------------------------------------------------

    def select(
        self,
        *,
        admission_no: str,
        item: WritebackItem,
        actor: str,
        at: Optional[str] = None,
    ) -> Dict[str, Any]:
        """收费员勾选一条费用行（落确认台账 + 记审计）。"""
        stamp = at or _now_iso()
        admission_hash_value = admission_hash(admission_no)
        row = self.confirmations.record_selection(
            admission_hash_value=admission_hash_value,
            fee_line_id=item.fee_line_id,
            basis_fingerprint=item.basis_fingerprint,
            selected_by=actor,
            source_row_ref=item.source_row_ref,
            at=stamp,
        )
        self._audit(
            action=ACTION_WRITEBACK_SELECTED,
            actor=actor,
            admission_hash_value=admission_hash_value,
            result=CONFIRM_SELECTED,
            detail_ref=item.source_row_ref or item.fee_line_id,
            at=stamp,
        )
        return row

    def authorize(
        self,
        *,
        admission_no: str,
        item: WritebackItem,
        actor: str,
        at: Optional[str] = None,
    ) -> Dict[str, Any]:
        """组长授权一条费用行（落确认台账 + 记审计）。"""
        stamp = at or _now_iso()
        admission_hash_value = admission_hash(admission_no)
        row = self.confirmations.record_authorization(
            admission_hash_value=admission_hash_value,
            fee_line_id=item.fee_line_id,
            basis_fingerprint=item.basis_fingerprint,
            approver=actor,
            at=stamp,
        )
        self._audit(
            action=ACTION_WRITEBACK_AUTHORIZED,
            actor=actor,
            admission_hash_value=admission_hash_value,
            result=CONFIRM_AUTHORIZED,
            detail_ref=item.source_row_ref or item.fee_line_id,
            at=stamp,
        )
        return row

    # -- 前置校验 -----------------------------------------------------------

    def verify(
        self,
        *,
        admission_no: str,
        items: Sequence[WritebackItem],
        destination: str,
    ) -> Tuple[str, List[WritebackItem]]:
        """前置校验：**逐条**核对勾选与授权，缺一即拒绝（不出站）。

        返回 ``(住院号哈希, 已确认条目)``；抛 ``WritebackNotAllowedError``
        时**出站客户端一次都不会被调用** —— 未经确认的条目不可能进载荷。
        """
        rule = DESTINATIONS.get(destination)
        if rule is None:
            raise WritebackError(
                f"未知的写回去向：{destination or '（空）'}"
                f"（可用去向：{'、'.join(sorted(DESTINATIONS))}）"
            )
        admission_hash_value = admission_hash(admission_no)
        verified: List[WritebackItem] = []
        rejected: List[Dict[str, Any]] = []
        missing: List[str] = []

        for item in items:
            row = self.confirmations.get(
                admission_hash=admission_hash_value, fee_line_id=item.fee_line_id
            )
            if row is None:
                rejected.append(
                    {
                        "fee_line_id": item.fee_line_id,
                        "source_row_ref": item.source_row_ref,
                        "reason": "未勾选",
                    }
                )
                missing.append(item.fee_line_id)
                continue
            if row["basis_fingerprint"] != item.basis_fingerprint:
                rejected.append(
                    {
                        "fee_line_id": item.fee_line_id,
                        "source_row_ref": item.source_row_ref,
                        "reason": "依据已变，确认作废",
                    }
                )
                missing.append(item.fee_line_id)
                continue
            if rule.require_authorization and row["status"] not in (
                CONFIRM_AUTHORIZED,
                CONFIRM_SUBMITTED,
            ):
                rejected.append(
                    {
                        "fee_line_id": item.fee_line_id,
                        "source_row_ref": item.source_row_ref,
                        "reason": "未授权",
                    }
                )
                missing.append(item.fee_line_id)
                continue
            verified.append(item)

        if rejected:
            detail = "；".join(
                f"{entry['fee_line_id']}（{entry['reason']}）" for entry in rejected
            )
            self._audit(
                action=ACTION_WRITEBACK_REJECTED,
                actor="",
                admission_hash_value=admission_hash_value,
                result="rejected",
                detail_ref=",".join(
                    entry["source_row_ref"] or entry["fee_line_id"] for entry in rejected
                ),
            )
            raise WritebackNotAllowedError(
                f"{rule.label}被拒：{len(rejected)} 条未通过人工确认（{detail}）"
                "—— 未经勾选或未经授权的条目不出站，请先完成确认再提交。",
                destination=destination,
                rejected=rejected,
                missing=tuple(missing),
            )
        return admission_hash_value, verified

    # -- 三个写回去向 -------------------------------------------------------

    async def submit_refund(
        self,
        *,
        admission_no: str,
        items: Sequence[WritebackItem],
        reason: str,
        operator: str,
        approver: str = "",
        explanation_no: str = "",
        remark: str = "",
    ) -> WritebackOutcome:
        """退费申请（**动钱**）：勾选 **+ 组长授权** 缺一不出站。

        幂等键、退避与 ``pending_writeback`` 待办队列复用任务 32 的
        ``RefundService``，本任务只加前面那道**人工确认闸门**。
        """
        admission_hash_value, verified = self.verify(
            admission_no=admission_no, items=items, destination="refund_apply"
        )
        refund_items = [item.as_refund_item() for item in verified]
        request = RefundRequest(
            admission_no=admission_no,
            items=tuple(refund_items),
            reason=reason,
            operator=operator,
            approver=approver,
            explanation_no=explanation_no,
            remark=remark,
        )
        payload = request.to_payload()
        key = _refund_key(admission_hash_value, refund_items)
        amount_total = f"{request.amount_total:.2f}"

        service = self.refund_service
        if service is None:
            service = RefundService(self.client, refund_service_store())
            self.refund_service = service

        outcome: RefundOutcome = await service.submit(request)
        receipt_id = self.receipts.record(
            endpoint_key=REFUND_APPLY.key,
            idempotency_key=outcome.idempotency_key or key,
            admission_hash_value=admission_hash_value,
            masked_admission=mask_admission(admission_no),
            status=outcome.status,
            receipt_no=outcome.receipt_no,
            item_count=len(verified),
            amount_total=amount_total,
            payload=payload,
            error_code=outcome.error_code,
            actor=operator,
        )
        if outcome.submitted:
            for item in verified:
                self.confirmations.mark_submitted(
                    admission_hash_value=admission_hash_value,
                    fee_line_id=item.fee_line_id,
                    submission_key=outcome.idempotency_key or key,
                )
            self._audit(
                action=ACTION_WRITEBACK_SUBMITTED,
                actor=operator,
                admission_hash_value=admission_hash_value,
                result=STATUS_SUBMITTED,
                detail_ref=outcome.receipt_no,
            )
        elif outcome.status == STATUS_PARTIAL:
            self._audit(
                action=ACTION_WRITEBACK_PARTIAL,
                actor=operator,
                admission_hash_value=admission_hash_value,
                result=STATUS_PARTIAL,
                detail_ref=outcome.receipt_no,
            )
        return WritebackOutcome(
            destination="refund_apply",
            endpoint_key=REFUND_APPLY.key,
            status=outcome.status,
            receipt_no=outcome.receipt_no,
            idempotency_key=outcome.idempotency_key or key,
            admission_hash=admission_hash_value,
            item_count=len(verified),
            amount_total=amount_total,
            error_code=outcome.error_code,
            message=outcome.message,
            next_action=outcome.next_action,
            receipt_id=receipt_id,
            duplicate=outcome.duplicate,
            failed_rows=tuple(outcome.failed_rows),
            pending_id=outcome.pending_id,
            severity=outcome.severity,
            attempts=outcome.attempts,
        )

    async def archive_explanation(
        self,
        *,
        admission_no: str,
        explanation_no: str,
        items: Sequence[WritebackItem],
        operator: str,
        archive_remark: str = "",
        generated_at: str = "",
    ) -> WritebackOutcome:
        """解释单归档：把《住院费用解释单》回写 HIS 收费域。"""
        admission_hash_value, verified = self.verify(
            admission_no=admission_no, items=items, destination="explanation_archive"
        )
        spec = PAYLOAD_SPECS["explanation_archive"]
        payload: Dict[str, Any] = {
            "admissionNo": admission_no,
            "explanationNo": explanation_no,
            "items": [item.as_payload(spec.item_fields) for item in verified],
        }
        if operator:
            payload["operator"] = operator
        if archive_remark:
            payload["archiveRemark"] = archive_remark
        if generated_at:
            payload["generatedAt"] = generated_at
        key = compute_writeback_key(
            admission_hash_value, "explanation_archive", explanation_no, *_item_parts(verified)
        )
        return await self._post(
            destination="explanation_archive",
            payload=payload,
            idempotency_key=key,
            admission_no=admission_no,
            admission_hash_value=admission_hash_value,
            items=verified,
            actor=operator,
        )

    async def write_charge_remark(
        self,
        *,
        admission_no: str,
        items: Sequence[WritebackItem],
        remark: str,
        operator: str,
        explanation_no: str = "",
        refund_receipt_no: str = "",
    ) -> WritebackOutcome:
        """收费备注回写：把解释结论写进住院收费备注。"""
        admission_hash_value, verified = self.verify(
            admission_no=admission_no, items=items, destination="charge_remark"
        )
        spec = PAYLOAD_SPECS["charge_remark"]
        payload: Dict[str, Any] = {
            "admissionNo": admission_no,
            "remark": remark,
        }
        if operator:
            payload["operator"] = operator
        if explanation_no:
            payload["explanationNo"] = explanation_no
        if refund_receipt_no:
            payload["refundReceiptNo"] = refund_receipt_no
        fee_line_ids = [item.fee_line_id for item in verified]
        if fee_line_ids:
            payload["feeLineIds"] = fee_line_ids
        key = compute_writeback_key(
            admission_hash_value,
            "charge_remark",
            explanation_no,
            refund_receipt_no,
            hashlib.sha256(remark.encode("utf-8")).hexdigest(),
            *_item_parts(verified),
        )
        return await self._post(
            destination="charge_remark",
            payload=payload,
            idempotency_key=key,
            admission_no=admission_no,
            admission_hash_value=admission_hash_value,
            items=verified,
            actor=operator,
        )

    async def notify_message(
        self,
        *,
        receiver: str,
        title: str,
        body: str,
        admission_no: str,
        items: Sequence[WritebackItem],
        biz_type: str = "",
        biz_id: str = "",
        level: str = "",
    ) -> WritebackOutcome:
        """院内消息推送：给收费员 / 组长推一条待办提醒。

        走**院内消息中心**通道（凭据位与 HIS 不同），所以用独立的客户端。
        """
        client = self.message_client
        if client is None:
            raise WritebackError(
                "未配置院内消息中心客户端：推送需要 MESSAGE_CENTER_BASE_URL 与 "
                "MESSAGE_CENTER_TOKEN 两个凭据位（本产品不提供默认地址）。",
                code=ErrorCode.OUTBOUND_MISCONFIGURED,
                retryable=False,
            )
        admission_hash_value, verified = self.verify(
            admission_no=admission_no, items=items, destination="message_notify"
        )
        spec = PAYLOAD_SPECS["message_notify"]
        payload: Dict[str, Any] = {
            "receiver": receiver,
            "title": title,
            "body": body,
        }
        if biz_type:
            payload["bizType"] = biz_type
        if biz_id:
            payload["bizId"] = biz_id
        if level:
            payload["level"] = level
        fee_line_ids = [item.fee_line_id for item in verified]
        if fee_line_ids:
            payload["feeLineIds"] = fee_line_ids
        key = compute_writeback_key(
            admission_hash_value,
            "message_notify",
            receiver,
            biz_id,
            hashlib.sha256(body.encode("utf-8")).hexdigest(),
            *_item_parts(verified),
        )
        return await self._post(
            destination="message_notify",
            payload=payload,
            idempotency_key=key,
            admission_no=admission_no,
            admission_hash_value=admission_hash_value,
            items=verified,
            actor=receiver,
            client=client,
        )

    async def submit_bundle(
        self,
        *,
        admission_no: str,
        items: Sequence[WritebackItem],
        reason: str,
        operator: str,
        approver: str = "",
        explanation_no: str = "",
        remark: str = "",
        explanation_items: Sequence[WritebackItem] = (),
        notify: Optional[Mapping[str, Any]] = None,
    ) -> List[WritebackOutcome]:
        """三处写回一次跑完：**一处失败不回滚另一处**。

        退费已进 HIS 审批流之后，收费备注回写失败，**不能反过来把退费撤掉**
        —— 所以失败的那一处被记成一条失败结果（``status=failed``），其余
        照常跑完（源实现 ``_call_tool`` 把工具异常翻成 ``is_error=True``
        结果而不是让整条流程炸掉，见 ``spec.md`` → 「开源对照」）。
        """
        outcomes: List[WritebackOutcome] = []
        plan: List[Tuple[str, Any]] = [
            ("refund_apply", self.submit_refund(
                admission_no=admission_no,
                items=items,
                reason=reason,
                operator=operator,
                approver=approver,
                explanation_no=explanation_no,
                remark=remark,
            )),
            ("explanation_archive", self.archive_explanation(
                admission_no=admission_no,
                explanation_no=explanation_no,
                items=explanation_items or items,
                operator=operator,
            )),
            ("charge_remark", self.write_charge_remark(
                admission_no=admission_no,
                items=items,
                remark=remark,
                operator=operator,
                explanation_no=explanation_no,
            )),
        ]
        for destination, coroutine in plan:
            try:
                outcomes.append(await coroutine)
            except (WritebackError, OutboundError) as exc:
                outcomes.append(
                    WritebackOutcome(
                        destination=destination,
                        endpoint_key=DESTINATIONS[destination].endpoint.key,
                        status=STATUS_FAILED,
                        error_code=getattr(exc, "code", ErrorCode.SCHEMA_ERROR),
                        message=str(exc),
                        next_action=getattr(exc, "remedy", ""),
                    )
                )
        if notify:
            try:
                outcomes.append(
                    await self.notify_message(
                        admission_no=admission_no,
                        items=items,
                        receiver=str(notify.get("receiver", "")),
                        title=str(notify.get("title", "")),
                        body=str(notify.get("body", "")),
                        biz_type=str(notify.get("biz_type", "")),
                        biz_id=str(notify.get("biz_id", "")),
                        level=str(notify.get("level", "")),
                    )
                )
            except (WritebackError, OutboundError) as exc:
                outcomes.append(
                    WritebackOutcome(
                        destination="message_notify",
                        endpoint_key="message_notify",
                        status=STATUS_FAILED,
                        error_code=getattr(exc, "code", ErrorCode.SCHEMA_ERROR),
                        message=str(exc),
                        next_action=getattr(exc, "remedy", ""),
                    )
                )
        return outcomes

    # -- 内部 ---------------------------------------------------------------

    async def _post(
        self,
        *,
        destination: str,
        payload: Mapping[str, Any],
        idempotency_key: str,
        admission_no: str,
        admission_hash_value: str,
        items: Sequence[WritebackItem],
        actor: str,
        client: Optional[OutboundClient] = None,
    ) -> WritebackOutcome:
        """出站 + 回执处理（成功 / 部分成功 / 失败都落回执台账）。"""
        rule = DESTINATIONS[destination]
        endpoint = rule.endpoint
        target_client = client or self.client
        amount_total = f"{sum((item.amount or Decimal('0') for item in items), Decimal('0')):.2f}"
        try:
            receipt: OutboundReceipt = await target_client.post(
                endpoint,
                payload,
                idempotency_key=idempotency_key,
                secrets=[admission_no] if admission_no else (),
            )
        except PartialWritebackError as exc:
            receipt_id = self.receipts.record(
                endpoint_key=endpoint.key,
                idempotency_key=idempotency_key,
                admission_hash_value=admission_hash_value,
                masked_admission=mask_admission(admission_no),
                status=STATUS_PARTIAL,
                receipt_no=exc.receipt_no,
                item_count=len(items),
                amount_total=amount_total,
                payload=payload,
                error_code=exc.code,
                actor=actor,
            )
            self._audit(
                action=ACTION_WRITEBACK_PARTIAL,
                actor=actor,
                admission_hash_value=admission_hash_value,
                result=STATUS_PARTIAL,
                detail_ref=exc.receipt_no,
            )
            raise
        except OutboundError as exc:
            receipt_id = self.receipts.record(
                endpoint_key=endpoint.key,
                idempotency_key=idempotency_key,
                admission_hash_value=admission_hash_value,
                masked_admission=mask_admission(admission_no),
                status=STATUS_FAILED,
                item_count=len(items),
                amount_total=amount_total,
                payload=payload,
                error_code=exc.code,
                actor=actor,
            )
            self._audit(
                action=ACTION_WRITEBACK_REJECTED,
                actor=actor,
                admission_hash_value=admission_hash_value,
                result=STATUS_FAILED,
                detail_ref=exc.code,
            )
            raise

        status = STATUS_PARTIAL if receipt.partial else STATUS_SUBMITTED
        receipt_id = self.receipts.record(
            endpoint_key=endpoint.key,
            idempotency_key=idempotency_key,
            admission_hash_value=admission_hash_value,
            masked_admission=mask_admission(admission_no),
            status=status,
            receipt_no=receipt.receipt_no,
            item_count=len(items),
            amount_total=amount_total,
            payload=payload,
            actor=actor,
        )
        self._audit(
            action=ACTION_WRITEBACK_SUBMITTED if status == STATUS_SUBMITTED else ACTION_WRITEBACK_PARTIAL,
            actor=actor,
            admission_hash_value=admission_hash_value,
            result=status,
            detail_ref=receipt.receipt_no,
        )
        if status == STATUS_SUBMITTED and not rule.moves_money:
            for item in items:
                self.confirmations.mark_submitted(
                    admission_hash_value=admission_hash_value,
                    fee_line_id=item.fee_line_id,
                    submission_key=idempotency_key,
                )
        return WritebackOutcome(
            destination=destination,
            endpoint_key=endpoint.key,
            status=status,
            receipt_no=receipt.receipt_no,
            idempotency_key=idempotency_key,
            admission_hash=admission_hash_value,
            item_count=len(items),
            amount_total=amount_total,
            error_code=receipt.code if receipt.partial else "",
            message=receipt.message,
            receipt_id=receipt_id,
            failed_rows=tuple(row.as_dict() for row in receipt.failed_rows),
        )

    def _audit(
        self,
        *,
        action: str,
        actor: str,
        admission_hash_value: str,
        result: str,
        detail_ref: str,
        at: Optional[str] = None,
    ) -> None:
        """记一条审计（审计写不进去就抛，不假装记上了）。"""
        if self.audit is None:
            return
        self.audit.record(
            action=action,
            actor=actor,
            admission_hash=admission_hash_value,
            result=result,
            detail_ref=detail_ref,
            at=at,
        )


def refund_service_store() -> Any:
    """退费服务默认用的本地单据表（内存库；生产由调用方传落盘路径）。"""
    from .refund import RefundStore

    return RefundStore(":memory:")


def _refund_key(admission_hash_value: str, items: Sequence[RefundItem]) -> str:
    """退费幂等键（复用任务 32 的算法，键与本地单据表对得上）。"""
    from .refund import compute_idempotency_key

    return compute_idempotency_key(admission_hash_value, items)


__all__ = [
    "AUTHORIZED_DESTINATIONS",
    "CONFIRMATION_SCHEMA",
    "CONFIRM_AUTHORIZED",
    "CONFIRM_SELECTED",
    "CONFIRM_SUBMITTED",
    "DESTINATIONS",
    "PAYLOAD_SPECS",
    "RECEIPT_SCHEMA",
    "STATUS_FAILED",
    "STATUS_PARTIAL",
    "STATUS_PENDING",
    "STATUS_REJECTED",
    "STATUS_SUBMITTED",
    "WRITEBACK_DESTINATIONS",
    "ConfirmationMissingError",
    "ConfirmationStore",
    "DestinationRule",
    "PayloadSpec",
    "WritebackError",
    "WritebackItem",
    "WritebackNotAllowedError",
    "WritebackOutcome",
    "WritebackReceiptStore",
    "WritebackService",
    "compute_writeback_key",
]
