"""退费幂等写回状态机：幂等键 + 本地单据表 + 指数退避 + ``pending_writeback`` 待办队列。

退费是本产品里**最靠近资金状态**的一步 —— 这一步的失败不能靠「再点一次」解决：

* 收费员在窗口点「提交退费」，网络抖了一下，界面没回执，他多半会再点一次；
  没有幂等键，就是**退两笔钱**；
* 反过来，HIS 写回超时了，没人知道钱到底退没退 —— 这笔钱既不能算成功，
  也不能就这么丢掉。

所以这一层守四条：

1. **幂等键** = ``sha256(住院号哈希 + 费用行号 + 依据指纹)``。多条目按费用行号
   排序后合并，**勾选顺序不同不影响键**（收费员从上往下勾还是从下往上勾，
   键必须一样，否则同一次退费会被当成两笔）。
2. **本地单据表**（``refund_documents``，唯一键 = 端点 + 幂等键）：重复提交命中
   已提交单据 → **直接返回原回执号，一次都不出站**。HIS 侧的 ``Idempotency-Key``
   是第二道保险，本地这道是**第一道**（HIS 不去重也不至于退两笔）。
3. **指数退避**：可重试错误（超时 / 连接失败 / 5xx / E2004 / E2006）退避重试，
   **总发送次数 ≤ 3**（退避重试 ≤ 2 次），间隔 ``base·2^(n-1)`` 并封顶；
   不可重试错误（401 / 4xx / 字段不合规）一次就停 —— 重试多少次都没用。
4. **``pending_writeback`` 待办队列**：最终没送出去的单子落待办表（唯一键防
   重复），**保留幂等键与出站载荷**，界面标红、收费员/组长可重投；重投**复用
   同一个幂等键**，所以 HIS 侧不会产生第二张单 —— **不丢不重**。

**明文住院号不落盘**：单据表与待办表只存加盐 HMAC 与掩码（``ZY****01``），
出站载荷里的 ``admissionNo`` **不写进 SQLite**。待办重投时由调用方给出当前
住院号，服务端先比对 HMAC —— 对不上就拒绝出站（防张冠李戴）。

**参考机制**：出站传输层（任务 31）按源实现的「HTTP 状态码分流 + 文案常量化」
骨架改写（见 ``spec.md`` → 「开源对照」→ 「正式接口错误按类型分类」行）；而
**幂等键、退避与待办队列在源仓库没有对应物**（源实现的 ``_generate_query_id``
只是计数器，不是去重键），本轮**新建**。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
)

from ..adapters.base import ErrorCode, FeeError, error_spec
from ..audit.hmac import admission_hash, mask_admission
from ..config.outbound import REFUND_APPLY, OutboundEndpoint
from ..timezone import SHANGHAI_TZ
from .client import OutboundClient, OutboundError, PartialWritebackError

# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

#: 总发送次数上限（环境变量）
ENV_MAX_ATTEMPTS = "FEE_REFUND_MAX_ATTEMPTS"
#: 退避基数秒（环境变量）
ENV_BACKOFF_BASE = "FEE_REFUND_BACKOFF_BASE"
#: 退避封顶秒（环境变量）
ENV_BACKOFF_CAP = "FEE_REFUND_BACKOFF_CAP"

#: 默认总发送次数上限：**3**（含首次发送，即退避重试 ≤ 2 次，满足「退避 ≤3 次」）
DEFAULT_MAX_ATTEMPTS = 3
#: 默认退避基数（秒）
DEFAULT_BACKOFF_BASE = 0.5
#: 默认退避封顶（秒）
DEFAULT_BACKOFF_CAP = 8.0

# ---------------------------------------------------------------------------
# 状态词表
# ---------------------------------------------------------------------------

#: 已提交：拿到回执号
STATUS_SUBMITTED = "submitted"
#: 部分成功：受理了一部分，失败条目逐条留档（不整包丢弃）
STATUS_PARTIAL = "partial"
#: 待办：最终没送出去，落在 pending_writeback 队列里等人重投
STATUS_PENDING = "pending"

#: 待办条目状态：等着人处理
PENDING_OPEN = "open"
#: 待办条目状态：重投成功，已销账
PENDING_RESOLVED = "resolved"

#: 待办严重度：需要先解决配置/权限问题（界面标红）
SEVERITY_ERROR = "error"
#: 待办严重度：等一会儿重投即可（界面标黄）
SEVERITY_WARNING = "warning"

#: 审计动作：退费申请已提交
ACTION_REFUND_SUBMITTED = "refund_submitted"
#: 审计动作：退费申请落待办队列
ACTION_REFUND_PENDING = "refund_pending"
#: 审计动作：待办重投成功
ACTION_REFUND_RESOLVED = "refund_resolved"

#: 单行金额上限（与实体层一致）
MAX_AMOUNT = Decimal("10000000")


# ---------------------------------------------------------------------------
# 错误
# ---------------------------------------------------------------------------


class RefundError(FeeError):
    """退费写回的统一错误（业务层只认 ``code``）。"""

    code: str = ErrorCode.SCHEMA_ERROR

    def __init__(
        self,
        message: str,
        *,
        code: Optional[str] = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message, code=code, retryable=retryable)


class RefundRequestError(RefundError):
    """请求本身不合格（缺条目 / 缺原因 / 缺幂等依据）—— 不出站。"""

    code: str = ErrorCode.SCHEMA_ERROR


class PendingNotFoundError(RefundError):
    """待办条目不存在。"""

    code: str = ErrorCode.NOT_FOUND


class AdmissionMismatchError(RefundError):
    """重投时给的住院号与待办条目对不上 —— 拒绝出站（防张冠李戴）。"""

    code: str = ErrorCode.SCHEMA_ERROR


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


def _to_decimal(value: Any) -> Optional[Decimal]:
    """金额归一：只接受可解析的十进制数，结果一律 ``Decimal``。

    float 入参先转十进制文本再入 ``Decimal``（0.1 → ``Decimal('0.1')``），
    与实体层 ``models._to_amount`` 同一口径 —— 金额绝不落二进制近似。
    """
    if value is None:
        return None
    if isinstance(value, Decimal):
        amount = value
    elif isinstance(value, bool):
        return None
    elif isinstance(value, float):
        amount = Decimal(str(value))
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            amount = Decimal(text)
        except InvalidOperation:
            return None
    if abs(amount) > MAX_AMOUNT:
        return None
    return amount


@dataclass(frozen=True)
class RefundItem:
    """一条待退费用行。

    * ``fee_line_id`` —— HIS 费用行号（幂等键的组成部分）；
    * ``basis_fingerprint`` —— 依据指纹（人工指定的候选依据内容的 sha256，
      见 ``binding.ambiguity.basis_fingerprint``）：**依据变了就是另一件事**，
      不能拿旧幂等键把新单子吞掉；
    * ``amount`` —— 退费金额（``Decimal``；留空表示按原金额退，字段不下发）。
    """

    fee_line_id: str
    basis_fingerprint: str
    item_code: str = ""
    item_name: str = ""
    amount: Optional[Decimal] = None
    source_row_ref: str = ""

    def as_payload(self) -> Dict[str, Any]:
        """出站载荷里的条目形态（金额按 HIS 接口惯例给两位小数字符串）。"""
        payload: Dict[str, Any] = {
            "feeLineId": self.fee_line_id,
            "itemCode": self.item_code,
            "itemName": self.item_name,
            "sourceRowRef": self.source_row_ref,
            "basisFingerprint": self.basis_fingerprint,
        }
        if self.amount is not None:
            payload["amount"] = f"{self.amount:.2f}"
        return payload

    @property
    def amount_text(self) -> str:
        """金额文本（两位小数）；没有金额给空串。"""
        if self.amount is None:
            return ""
        return f"{self.amount:.2f}"


@dataclass(frozen=True)
class RefundRequest:
    """一次退费申请（收费员勾选 + 组长授权之后才有）。"""

    admission_no: str
    items: Tuple[RefundItem, ...]
    reason: str
    operator: str = ""
    approver: str = ""
    explanation_no: str = ""
    remark: str = ""

    def validate(self) -> None:
        """请求不合格就抛 —— **不出站**（宁可不出站，也不发一个 HIS 接不住的包）。"""
        if not str(self.admission_no or "").strip():
            raise RefundRequestError("退费申请缺住院号，不出站。")
        if not self.items:
            raise RefundRequestError("退费申请没有任何条目，不出站。")
        if not str(self.reason or "").strip():
            raise RefundRequestError("退费申请缺退费原因，不出站。")
        for item in self.items:
            if not str(item.fee_line_id or "").strip():
                raise RefundRequestError("退费条目缺费用行号，不出站。")
            if not str(item.basis_fingerprint or "").strip():
                raise RefundRequestError(
                    f"退费条目 {item.fee_line_id} 缺依据指纹，不出站"
                    "（没有依据指纹就没有幂等键，重投可能重复退费）。"
                )

    def to_payload(self) -> Dict[str, Any]:
        """出站载荷（字段名沿用 HIS 接口惯例 ``camelCase``）。"""
        payload: Dict[str, Any] = {
            "admissionNo": self.admission_no,
            "items": [item.as_payload() for item in self.items],
            "reason": self.reason,
        }
        if self.operator:
            payload["operator"] = self.operator
        if self.approver:
            payload["approver"] = self.approver
        if self.explanation_no:
            payload["explanationNo"] = self.explanation_no
        if self.remark:
            payload["remark"] = self.remark
        return payload

    @property
    def amount_total(self) -> Decimal:
        """本次退费金额合计（无金额的条目按 0 计）。"""
        total = Decimal("0")
        for item in self.items:
            if item.amount is not None:
                total += item.amount
        return total

    @property
    def admission_hash(self) -> str:
        """住院号加盐 HMAC（幂等键与落盘都用它，不落明文）。"""
        return admission_hash(self.admission_no)


@dataclass(frozen=True)
class RefundOutcome:
    """一次退费提交的结果（给界面与事件流用）。"""

    status: str
    idempotency_key: str
    admission_hash: str = ""
    receipt_no: str = ""
    attempts: int = 0
    duplicate: bool = False
    pending_id: int = 0
    document_id: int = 0
    error_code: str = ""
    message: str = ""
    severity: str = SEVERITY_WARNING
    next_action: str = ""
    backoff_delays: Tuple[float, ...] = ()
    failed_rows: Tuple[Dict[str, Any], ...] = ()

    @property
    def submitted(self) -> bool:
        return self.status == STATUS_SUBMITTED

    @property
    def needs_todo(self) -> bool:
        """是否落在待办队列里等人处理（界面据此标红）。"""
        return self.status in (STATUS_PENDING, STATUS_PARTIAL)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "idempotency_key": self.idempotency_key,
            "admission_hash": self.admission_hash,
            "receipt_no": self.receipt_no,
            "attempts": self.attempts,
            "duplicate": self.duplicate,
            "pending_id": self.pending_id,
            "document_id": self.document_id,
            "error_code": self.error_code,
            "message": self.message,
            "severity": self.severity,
            "next_action": self.next_action,
            "backoff_delays": list(self.backoff_delays),
            "failed_rows": [dict(row) for row in self.failed_rows],
        }


# ---------------------------------------------------------------------------
# 幂等键
# ---------------------------------------------------------------------------


def item_idempotency_key(
    admission_hash_value: str, fee_line_id: str, basis_fingerprint: str
) -> str:
    """单条费用行的幂等键 = ``sha256(住院号哈希 | 费用行号 | 依据指纹)``。

    住院号进键的是**加盐 HMAC**，不是明文 —— 键会随请求头发到 HIS，
    明文住院号不该出现在键里。
    """
    payload = "|".join(
        [str(admission_hash_value or ""), str(fee_line_id or ""), str(basis_fingerprint or "")]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_idempotency_key(
    admission_hash_value: str, items: Sequence[RefundItem]
) -> str:
    """整笔申请的幂等键。

    条目**按费用行号排序后**再合并 —— 收费员勾选的顺序、手动指定的顺序都不
    影响键，否则同一次退费换个勾选顺序就会被当成两笔，HIS 侧也就真的会退两笔。
    """
    parts = sorted(
        item_idempotency_key(admission_hash_value, item.fee_line_id, item.basis_fingerprint)
        for item in items
    )
    payload = "|".join([str(admission_hash_value or "")] + parts)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def backoff_delay(attempt: int, base: float = DEFAULT_BACKOFF_BASE, cap: float = DEFAULT_BACKOFF_CAP) -> float:
    """第 ``attempt`` 次失败后到下一次发送之间的等待秒数（指数退避）。

    第 1 次失败等 ``base``，第 2 次等 ``base×2``，第 3 次等 ``base×4``……
    封顶在 ``cap`` —— 退避不是无限等，收费员还站在窗口前面。
    """
    if attempt < 1:
        attempt = 1
    delay = float(base) * (2 ** (attempt - 1))
    return min(delay, float(cap))


def _float_from_env(env: Mapping[str, str], key: str, default: float) -> float:
    raw = str(env.get(key) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if value <= 0:
        return default
    return value


def _int_from_env(env: Mapping[str, str], key: str, default: int) -> int:
    raw = str(env.get(key) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    if value < 1:
        return default
    return value


# ---------------------------------------------------------------------------
# 存储（本地单据表 + 待办队列）
# ---------------------------------------------------------------------------

#: 退费单据表：唯一键 = 端点 + 幂等键 → **重复提交不会叠出第二张单**
DOCUMENT_SCHEMA = """
CREATE TABLE IF NOT EXISTS refund_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    endpoint_key TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    admission_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    receipt_no TEXT NOT NULL DEFAULT '',
    item_count INTEGER NOT NULL DEFAULT 0,
    amount_total TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error_code TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    approver TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_refund_documents_key
    ON refund_documents (endpoint_key, idempotency_key);
CREATE INDEX IF NOT EXISTS ix_refund_documents_admission
    ON refund_documents (admission_hash);
"""

#: 待办队列表：唯一键 = 端点 + 幂等键 → 同一次退费不会叠出两条待办
PENDING_SCHEMA = """
CREATE TABLE IF NOT EXISTS pending_writeback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    endpoint_key TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    admission_hash TEXT NOT NULL,
    masked_admission TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    severity TEXT NOT NULL DEFAULT 'warning',
    retryable INTEGER NOT NULL DEFAULT 1,
    attempts INTEGER NOT NULL DEFAULT 0,
    reason_code TEXT NOT NULL DEFAULT '',
    reason_text TEXT NOT NULL DEFAULT '',
    next_action TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '',
    receipt_no TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_pending_writeback_key
    ON pending_writeback (endpoint_key, idempotency_key);
CREATE INDEX IF NOT EXISTS ix_pending_writeback_status ON pending_writeback (status);
"""


def _now_iso() -> str:
    return datetime.now(tz=SHANGHAI_TZ).isoformat(timespec="seconds")


def _persistable_payload(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """出站载荷 → 可落盘的形态：**去掉明文住院号**。

    落盘的是「除住院号外的全部字段」；住院号本身只以加盐 HMAC 与掩码出现在
    单据表 / 待办表里（见 ``spec.md`` → 「字段硬要求」）。
    """
    data = {key: value for key, value in payload.items() if key != "admissionNo"}
    return data


class RefundStore:
    """退费单据表 + 待办队列（SQLite）。

    默认落内存库（``:memory:``）；传路径即落盘。两张表都按
    ``(endpoint_key, idempotency_key)`` 唯一 —— 这正是「不产生第二张单」与
    「不叠出两条待办」的落点。
    """

    def __init__(self, db_path: Any = ":memory:") -> None:
        self.db_path = str(db_path)
        self._connection = sqlite3.connect(self.db_path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.executescript(DOCUMENT_SCHEMA)
        self._connection.executescript(PENDING_SCHEMA)
        self._connection.commit()

    # -- 单据表 -------------------------------------------------------------

    def find_document(self, endpoint_key: str, idempotency_key: str) -> Optional[Dict[str, Any]]:
        """按「端点 + 幂等键」取单据；没有返回 ``None``。"""
        cursor = self._connection.execute(
            "SELECT * FROM refund_documents WHERE endpoint_key = ? AND idempotency_key = ?",
            (endpoint_key, idempotency_key),
        )
        row = cursor.fetchone()
        return dict(row) if row else None

    def record_document(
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
        attempts: int = 0,
        last_error_code: str = "",
        actor: str = "",
        approver: str = "",
    ) -> Dict[str, Any]:
        """写入（或更新）一张退费单据 —— 按唯一键 upsert，不叠第二张。"""
        stamp = _now_iso()
        payload_json = (
            json.dumps(_persistable_payload(payload), ensure_ascii=False, sort_keys=True)
            if payload is not None
            else ""
        )
        self._connection.execute(
            "INSERT INTO refund_documents "
            "(endpoint_key, idempotency_key, admission_hash, status, receipt_no, "
            " item_count, amount_total, payload_json, attempts, last_error_code, "
            " actor, approver, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(endpoint_key, idempotency_key) DO UPDATE SET "
            " admission_hash = excluded.admission_hash, "
            " status = excluded.status, "
            " receipt_no = CASE WHEN excluded.receipt_no != '' THEN excluded.receipt_no "
            "                    ELSE refund_documents.receipt_no END, "
            " item_count = excluded.item_count, "
            " amount_total = excluded.amount_total, "
            " payload_json = CASE WHEN excluded.payload_json != '' THEN excluded.payload_json "
            "                      ELSE refund_documents.payload_json END, "
            " attempts = excluded.attempts, "
            " last_error_code = excluded.last_error_code, "
            " actor = excluded.actor, "
            " approver = excluded.approver, "
            " updated_at = excluded.updated_at",
            (
                endpoint_key,
                idempotency_key,
                admission_hash_value,
                status,
                receipt_no,
                int(item_count),
                amount_total,
                payload_json,
                int(attempts),
                last_error_code,
                actor,
                approver,
                stamp,
                stamp,
            ),
        )
        self._connection.commit()
        row = self.find_document(endpoint_key, idempotency_key)
        assert row is not None  # 刚写入，必有一行
        return row

    def count_documents(self, *, status: str = "") -> int:
        """单据数（按状态筛）。"""
        if status:
            cursor = self._connection.execute(
                "SELECT COUNT(*) FROM refund_documents WHERE status = ?", (status,)
            )
        else:
            cursor = self._connection.execute("SELECT COUNT(*) FROM refund_documents")
        return int(cursor.fetchone()[0])

    def list_documents(self, *, admission_hash_value: str = "") -> List[Dict[str, Any]]:
        """列单据（可按住院号哈希筛）。"""
        if admission_hash_value:
            cursor = self._connection.execute(
                "SELECT * FROM refund_documents WHERE admission_hash = ? ORDER BY id",
                (admission_hash_value,),
            )
        else:
            cursor = self._connection.execute(
                "SELECT * FROM refund_documents ORDER BY id"
            )
        return [dict(row) for row in cursor.fetchall()]

    # -- 待办队列 -----------------------------------------------------------

    def enqueue_pending(
        self,
        *,
        endpoint_key: str,
        idempotency_key: str,
        admission_hash_value: str,
        payload: Mapping[str, Any],
        reason_code: str,
        reason_text: str,
        severity: str = SEVERITY_WARNING,
        retryable: bool = True,
        attempts: int = 0,
        actor: str = "",
        masked_admission: str = "",
    ) -> Dict[str, Any]:
        """落一条待办（按唯一键 upsert：同一次退费不叠出第二条待办）。"""
        stamp = _now_iso()
        payload_json = json.dumps(
            _persistable_payload(payload), ensure_ascii=False, sort_keys=True
        )
        spec = error_spec(reason_code)
        self._connection.execute(
            "INSERT INTO pending_writeback "
            "(endpoint_key, idempotency_key, admission_hash, masked_admission, status, "
            " severity, retryable, attempts, reason_code, reason_text, next_action, "
            " payload_json, receipt_no, actor, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?) "
            "ON CONFLICT(endpoint_key, idempotency_key) DO UPDATE SET "
            " admission_hash = excluded.admission_hash, "
            " masked_admission = excluded.masked_admission, "
            " status = excluded.status, "
            " severity = excluded.severity, "
            " retryable = excluded.retryable, "
            " attempts = excluded.attempts, "
            " reason_code = excluded.reason_code, "
            " reason_text = excluded.reason_text, "
            " next_action = excluded.next_action, "
            " payload_json = excluded.payload_json, "
            " actor = excluded.actor, "
            " updated_at = excluded.updated_at",
            (
                endpoint_key,
                idempotency_key,
                admission_hash_value,
                masked_admission,
                PENDING_OPEN,
                severity,
                1 if retryable else 0,
                int(attempts),
                reason_code,
                reason_text,
                spec.remedy,
                payload_json,
                actor,
                stamp,
                stamp,
            ),
        )
        self._connection.commit()
        row = self.get_pending_by_key(endpoint_key, idempotency_key)
        assert row is not None  # 刚写入，必有一行
        return row

    def get_pending(self, pending_id: int) -> Optional[Dict[str, Any]]:
        cursor = self._connection.execute(
            "SELECT * FROM pending_writeback WHERE id = ?", (int(pending_id),)
        )
        row = cursor.fetchone()
        return dict(row) if row else None

    def get_pending_by_key(
        self, endpoint_key: str, idempotency_key: str
    ) -> Optional[Dict[str, Any]]:
        cursor = self._connection.execute(
            "SELECT * FROM pending_writeback WHERE endpoint_key = ? AND idempotency_key = ?",
            (endpoint_key, idempotency_key),
        )
        row = cursor.fetchone()
        return dict(row) if row else None

    def list_pending(self, *, status: str = PENDING_OPEN) -> List[Dict[str, Any]]:
        """列待办（默认只列未销账的）。"""
        if status:
            cursor = self._connection.execute(
                "SELECT * FROM pending_writeback WHERE status = ? ORDER BY id", (status,)
            )
        else:
            cursor = self._connection.execute(
                "SELECT * FROM pending_writeback ORDER BY id"
            )
        return [dict(row) for row in cursor.fetchall()]

    def count_pending(self, *, status: str = PENDING_OPEN) -> int:
        if status:
            cursor = self._connection.execute(
                "SELECT COUNT(*) FROM pending_writeback WHERE status = ?", (status,)
            )
        else:
            cursor = self._connection.execute("SELECT COUNT(*) FROM pending_writeback")
        return int(cursor.fetchone()[0])

    def resolve_pending(self, pending_id: int, receipt_no: str) -> None:
        """待办销账（重投成功后调用）。"""
        self._connection.execute(
            "UPDATE pending_writeback SET status = ?, receipt_no = ?, updated_at = ? WHERE id = ?",
            (PENDING_RESOLVED, receipt_no, _now_iso(), int(pending_id)),
        )
        self._connection.commit()

    def close(self) -> None:
        try:
            self._connection.close()
        except Exception:  # pragma: no cover - 关闭失败不该盖掉主流程
            pass

    def __enter__(self) -> "RefundStore":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


# ---------------------------------------------------------------------------
# 服务
# ---------------------------------------------------------------------------


async def _default_sleep(delay: float) -> None:
    """默认退避等待（异步，不阻塞事件循环）。"""
    await asyncio.sleep(delay)


class RefundService:
    """退费写回的状态机（幂等 + 退避 + 待办队列）。

    用法::

        store = RefundStore("data/refund.db")
        service = RefundService(OutboundClient.from_env(), store)
        outcome = await service.submit(request)
        if outcome.needs_todo:
            ...  # 界面标红，等人重投
    """

    def __init__(
        self,
        client: OutboundClient,
        store: RefundStore,
        *,
        endpoint: OutboundEndpoint = REFUND_APPLY,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        backoff_base: float = DEFAULT_BACKOFF_BASE,
        backoff_cap: float = DEFAULT_BACKOFF_CAP,
        sleep: Optional[Callable[[float], Awaitable[None]]] = None,
        audit: Optional[Any] = None,
    ) -> None:
        self.client = client
        self.store = store
        self.endpoint = endpoint
        self.max_attempts = max(1, int(max_attempts))
        self.backoff_base = float(backoff_base)
        self.backoff_cap = float(backoff_cap)
        self._sleep = sleep or _default_sleep
        self.audit = audit

    @classmethod
    def from_env(
        cls,
        client: OutboundClient,
        store: RefundStore,
        *,
        env: Optional[Mapping[str, str]] = None,
        **kwargs: Any,
    ) -> "RefundService":
        """按环境变量装配退避参数（非法值回退默认，不抛异常）。"""
        source = os.environ if env is None else env
        kwargs.setdefault(
            "max_attempts", _int_from_env(source, ENV_MAX_ATTEMPTS, DEFAULT_MAX_ATTEMPTS)
        )
        kwargs.setdefault(
            "backoff_base", _float_from_env(source, ENV_BACKOFF_BASE, DEFAULT_BACKOFF_BASE)
        )
        kwargs.setdefault(
            "backoff_cap", _float_from_env(source, ENV_BACKOFF_CAP, DEFAULT_BACKOFF_CAP)
        )
        return cls(client, store, **kwargs)

    # -- 主入口 -------------------------------------------------------------

    async def submit(self, request: RefundRequest) -> RefundOutcome:
        """提交一笔退费申请。

        * 请求不合格 → 直接抛（**不出站**）；
        * 本地已有同幂等键的**已提交**单据 → **返回原回执号，一次都不出站**；
        * 否则出站（可重试错误按指数退避重试），失败落待办队列。
        """
        request.validate()
        payload = request.to_payload()
        key = compute_idempotency_key(request.admission_hash, request.items)

        existing = self.store.find_document(self.endpoint.key, key)
        if (
            existing is not None
            and existing.get("status") == STATUS_SUBMITTED
            and existing.get("receipt_no")
        ):
            # 幂等命中：**不出站**，直接返回原回执号
            self._audit(
                action=ACTION_REFUND_SUBMITTED,
                actor=request.operator,
                admission_hash_value=request.admission_hash,
                result="duplicate",
                detail_ref=str(existing.get("receipt_no", "")),
            )
            return RefundOutcome(
                status=STATUS_SUBMITTED,
                idempotency_key=key,
                admission_hash=request.admission_hash,
                receipt_no=str(existing.get("receipt_no", "")),
                attempts=0,
                duplicate=True,
                document_id=int(existing.get("id", 0) or 0),
                message="同一笔退费已提交过，直接返回原回执号（本次未出站）。",
            )

        return await self._send(
            request=request,
            payload=payload,
            key=key,
            attempts_base=int(existing.get("attempts", 0) or 0) if existing else 0,
        )

    async def retry_pending(
        self,
        pending_id: int,
        admission_no: str,
        *,
        actor: str = "",
    ) -> RefundOutcome:
        """重投一条待办。

        * **复用同一个幂等键** → HIS 侧不会产生第二张单；
        * 重投时必须给出住院号，且其 HMAC 要与待办条目一致 —— 对不上就拒
          （明文住院号不落盘，重投时由人重新给出，服务端只认 HMAC）。
        """
        row = self.store.get_pending(pending_id)
        if row is None:
            raise PendingNotFoundError(f"待办条目 {pending_id} 不存在。")
        if row.get("status") == PENDING_RESOLVED:
            document = self.store.find_document(
                str(row.get("endpoint_key", "")), str(row.get("idempotency_key", ""))
            )
            return RefundOutcome(
                status=STATUS_SUBMITTED,
                idempotency_key=str(row.get("idempotency_key", "")),
                admission_hash=str(row.get("admission_hash", "")),
                receipt_no=str(row.get("receipt_no", "")),
                attempts=int(row.get("attempts", 0) or 0),
                duplicate=True,
                document_id=int(document.get("id", 0) or 0) if document else 0,
                message="该待办已销账，直接返回原回执号（本次未出站）。",
            )

        text = str(admission_no or "").strip()
        if not text:
            raise RefundRequestError("重投待办必须给出住院号，不出站。")
        if admission_hash(text) != str(row.get("admission_hash", "")):
            raise AdmissionMismatchError(
                "重投的住院号与该待办条目对不上，拒绝出站"
                "（待办按住院号哈希关联，住院号对不上就可能退错人）。"
            )

        try:
            stored = json.loads(str(row.get("payload_json", "{}")) or "{}")
        except (TypeError, ValueError) as exc:
            raise RefundRequestError(
                "待办条目里的出站载荷读不出来，请让信息科核对该条待办后重建。"
            ) from exc
        if not isinstance(stored, dict):
            raise RefundRequestError("待办条目里的出站载荷格式不对，无法重投。")
        payload = dict(stored)
        payload["admissionNo"] = text

        outcome = await self._send(
            request=None,
            payload=payload,
            key=str(row.get("idempotency_key", "")),
            attempts_base=int(row.get("attempts", 0) or 0),
            actor=actor or str(row.get("actor", "")),
            admission_hash_value=str(row.get("admission_hash", "")),
            item_count=_payload_item_count(payload),
            amount_total=_payload_amount_total(payload),
        )
        if outcome.status == STATUS_SUBMITTED:
            # 重投成功 → 待办销账（回执号写回待办行，供界面显示「已处理」）
            self.store.resolve_pending(pending_id, outcome.receipt_no)
            self._audit(
                action=ACTION_REFUND_RESOLVED,
                actor=actor or str(row.get("actor", "")),
                admission_hash_value=str(row.get("admission_hash", "")),
                result=STATUS_SUBMITTED,
                detail_ref=outcome.receipt_no,
            )
        return outcome

    # -- 出站 + 退避 --------------------------------------------------------

    async def _send(
        self,
        *,
        payload: Mapping[str, Any],
        key: str,
        request: Optional[RefundRequest],
        attempts_base: int = 0,
        actor: str = "",
        admission_hash_value: str = "",
        item_count: int = 0,
        amount_total: str = "",
    ) -> RefundOutcome:
        """出站 + 指数退避 + 失败落待办。"""
        if request is not None:
            admission_hash_value = request.admission_hash
            actor = request.operator
            item_count = len(request.items)
            amount_total = f"{request.amount_total:.2f}"
        admission_no = str(payload.get("admissionNo", "") or "")

        delays: List[float] = []
        last_error: Optional[OutboundError] = None
        attempts = 0

        for attempt in range(1, self.max_attempts + 1):
            attempts = attempt
            try:
                receipt = await self.client.post(
                    self.endpoint,
                    payload,
                    idempotency_key=key,
                    secrets=[admission_no] if admission_no else (),
                )
                receipt.raise_if_partial()
            except PartialWritebackError as exc:
                # 部分成功：受理了一部分，失败条目逐条带回来 —— 落待办等人处理，
                # **不整包丢弃**（丢掉的行就是家属没退成的钱）
                pending = self.store.enqueue_pending(
                    endpoint_key=self.endpoint.key,
                    idempotency_key=key,
                    admission_hash_value=admission_hash_value,
                    payload=payload,
                    reason_code=exc.code,
                    reason_text=str(exc),
                    severity=SEVERITY_ERROR,
                    retryable=False,
                    attempts=attempts_base + attempts,
                    actor=actor,
                    masked_admission=mask_admission(admission_no),
                )
                document = self.store.record_document(
                    endpoint_key=self.endpoint.key,
                    idempotency_key=key,
                    admission_hash_value=admission_hash_value,
                    status=STATUS_PARTIAL,
                    receipt_no=exc.receipt_no,
                    item_count=item_count,
                    amount_total=amount_total,
                    payload=payload,
                    attempts=attempts_base + attempts,
                    last_error_code=exc.code,
                    actor=actor,
                )
                self._audit(
                    action=ACTION_REFUND_PENDING,
                    actor=actor,
                    admission_hash_value=admission_hash_value,
                    result=STATUS_PARTIAL,
                    detail_ref=str(pending.get("idempotency_key", "")),
                )
                return RefundOutcome(
                    status=STATUS_PARTIAL,
                    idempotency_key=key,
                    admission_hash=admission_hash_value,
                    receipt_no=exc.receipt_no,
                    attempts=attempts,
                    pending_id=int(pending.get("id", 0) or 0),
                    document_id=int(document.get("id", 0) or 0),
                    error_code=exc.code,
                    message=str(exc),
                    severity=SEVERITY_ERROR,
                    next_action=exc.remedy,
                    backoff_delays=tuple(delays),
                    failed_rows=tuple(row.as_dict() for row in exc.failed_rows),
                )
            except OutboundError as exc:
                last_error = exc
                if exc.retryable and attempt < self.max_attempts:
                    delay = backoff_delay(attempt, self.backoff_base, self.backoff_cap)
                    delays.append(delay)
                    await self._sleep(delay)
                    continue
                break
            else:
                # 成功：回执号拿到了 —— 落单据表（唯一键 upsert）
                document = self.store.record_document(
                    endpoint_key=self.endpoint.key,
                    idempotency_key=key,
                    admission_hash_value=admission_hash_value,
                    status=STATUS_SUBMITTED,
                    receipt_no=receipt.receipt_no,
                    item_count=item_count,
                    amount_total=amount_total,
                    payload=payload,
                    attempts=attempts_base + attempts,
                    actor=actor,
                )
                self._audit(
                    action=ACTION_REFUND_SUBMITTED,
                    actor=actor,
                    admission_hash_value=admission_hash_value,
                    result=STATUS_SUBMITTED,
                    detail_ref=receipt.receipt_no,
                )
                return RefundOutcome(
                    status=STATUS_SUBMITTED,
                    idempotency_key=key,
                    admission_hash=admission_hash_value,
                    receipt_no=receipt.receipt_no,
                    attempts=attempts,
                    document_id=int(document.get("id", 0) or 0),
                    message=receipt.message,
                    backoff_delays=tuple(delays),
                )

        # 走到这里 = 最终没送出去（不可重试，或退避用尽）→ 落待办队列，**不丢**
        assert last_error is not None
        severity = SEVERITY_WARNING if last_error.retryable else SEVERITY_ERROR
        pending = self.store.enqueue_pending(
            endpoint_key=self.endpoint.key,
            idempotency_key=key,
            admission_hash_value=admission_hash_value,
            payload=payload,
            reason_code=last_error.code,
            reason_text=str(last_error),
            severity=severity,
            retryable=bool(last_error.retryable),
            attempts=attempts_base + attempts,
            actor=actor,
            masked_admission=mask_admission(admission_no),
        )
        document = self.store.record_document(
            endpoint_key=self.endpoint.key,
            idempotency_key=key,
            admission_hash_value=admission_hash_value,
            status=STATUS_PENDING,
            item_count=item_count,
            amount_total=amount_total,
            payload=payload,
            attempts=attempts_base + attempts,
            last_error_code=last_error.code,
            actor=actor,
        )
        self._audit(
            action=ACTION_REFUND_PENDING,
            actor=actor,
            admission_hash_value=admission_hash_value,
            result=STATUS_PENDING,
            detail_ref=str(pending.get("idempotency_key", "")),
        )
        return RefundOutcome(
            status=STATUS_PENDING,
            idempotency_key=key,
            admission_hash=admission_hash_value,
            attempts=attempts,
            pending_id=int(pending.get("id", 0) or 0),
            document_id=int(document.get("id", 0) or 0),
            error_code=last_error.code,
            message=str(last_error),
            severity=severity,
            next_action=last_error.remedy,
            backoff_delays=tuple(delays),
        )

    # -- 待办视图（给界面） --------------------------------------------------

    def pending_queue(self, *, admission_hash_value: str = "") -> List[Dict[str, Any]]:
        """待办队列（界面标红的那份数据）。

        每条给：待办 id、掩码住院号、条目数、金额合计、失败原因、处置提示、
        严重度（``error`` → 标红，``warning`` → 标黄）、已尝试次数与幂等键。
        """
        rows = self.store.list_pending(status=PENDING_OPEN)
        if admission_hash_value:
            rows = [row for row in rows if row.get("admission_hash") == admission_hash_value]
        views: List[Dict[str, Any]] = []
        for row in rows:
            payload = _safe_json(str(row.get("payload_json", "{}")))
            views.append(
                {
                    "pending_id": int(row.get("id", 0) or 0),
                    "endpoint_key": str(row.get("endpoint_key", "")),
                    "idempotency_key": str(row.get("idempotency_key", "")),
                    "admission_hash": str(row.get("admission_hash", "")),
                    "masked_admission": str(row.get("masked_admission", "")),
                    "status": str(row.get("status", "")),
                    "severity": str(row.get("severity", SEVERITY_WARNING)),
                    "highlight": "danger" if row.get("severity") == SEVERITY_ERROR else "warning",
                    "retryable": bool(row.get("retryable", 1)),
                    "attempts": int(row.get("attempts", 0) or 0),
                    "reason_code": str(row.get("reason_code", "")),
                    "reason_text": str(row.get("reason_text", "")),
                    "next_action": str(row.get("next_action", "")),
                    "item_count": _payload_item_count(payload),
                    "amount_total": _payload_amount_total(payload),
                    "items": payload.get("items", []) if isinstance(payload, dict) else [],
                    "created_at": str(row.get("created_at", "")),
                    "updated_at": str(row.get("updated_at", "")),
                }
            )
        return views

    # -- 审计 ---------------------------------------------------------------

    def _audit(
        self,
        *,
        action: str,
        actor: str,
        admission_hash_value: str,
        result: str,
        detail_ref: str,
    ) -> None:
        """写审计（可选注入；审计台账在任务 36 扩展查询与导出）。

        **审计写不进去就是审计断了** —— 这里不静默吞掉异常。
        """
        if self.audit is None:
            return
        self.audit.record(
            action=action,
            actor=actor,
            admission_hash=admission_hash_value,
            result=result,
            detail_ref=detail_ref,
        )


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _safe_json(text: str) -> Dict[str, Any]:
    """读 JSON；读不出来给空字典（不炸界面）。"""
    try:
        data = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _payload_item_count(payload: Mapping[str, Any]) -> int:
    """载荷里的条目数。"""
    items = payload.get("items")
    if isinstance(items, (list, tuple)):
        return len(items)
    return 0


def _payload_amount_total(payload: Mapping[str, Any]) -> str:
    """载荷里的金额合计（两位小数字符串）。"""
    total = Decimal("0")
    items = payload.get("items")
    if isinstance(items, (list, tuple)):
        for item in items:
            if not isinstance(item, Mapping):
                continue
            amount = _to_decimal(item.get("amount"))
            if amount is not None:
                total += amount
    return f"{total:.2f}"


__all__ = [
    "ACTION_REFUND_PENDING",
    "ACTION_REFUND_RESOLVED",
    "ACTION_REFUND_SUBMITTED",
    "DEFAULT_BACKOFF_BASE",
    "DEFAULT_BACKOFF_CAP",
    "DEFAULT_MAX_ATTEMPTS",
    "DOCUMENT_SCHEMA",
    "ENV_BACKOFF_BASE",
    "ENV_BACKOFF_CAP",
    "ENV_MAX_ATTEMPTS",
    "PENDING_OPEN",
    "PENDING_RESOLVED",
    "PENDING_SCHEMA",
    "SEVERITY_ERROR",
    "SEVERITY_WARNING",
    "STATUS_PARTIAL",
    "STATUS_PENDING",
    "STATUS_SUBMITTED",
    "AdmissionMismatchError",
    "PendingNotFoundError",
    "RefundError",
    "RefundItem",
    "RefundOutcome",
    "RefundRequest",
    "RefundRequestError",
    "RefundService",
    "RefundStore",
    "backoff_delay",
    "compute_idempotency_key",
    "item_idempotency_key",
]
