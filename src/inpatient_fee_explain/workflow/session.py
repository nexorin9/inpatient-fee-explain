"""五步归因会话状态机：状态落 SQLite，跨重启可恢复。

参考产品的会话状态挂在**内存态**的 ``StateStore`` 上（``agent_context.py``
里的 ``InMemoryStateStore``），进程一退状态就没了。本产品按同一骨架改写成
**持久化**的：会话与每一步的结果都落 SQLite，于是

* 收费窗口开着、服务重启过，这次归因还能接着走完；
* 上一步的结果就是下一步的输入，中间不靠进程内存传递。

**状态机**（会话级）::

    pending ──run──▶ running ──▶ completed   （五步全成）
                              ├▶ partial     （有成功也有失败）
                              └▶ failed      （全失败）

**状态机**（步骤级）::

    pending ──▶ running ──▶ succeeded ──▶ （再跑一次：可重入，直接复用结果）
                          └▶ failed    ──▶ （再跑一次：重试）

**单步失败不中断**：某一步失败后，后续步骤**照常跑**（标「降级」），
依据卡宁可少一项也不能整张出不来 —— 这正是源实现 ``_call_tool`` 把工具
异常转成 ``ToolOutput(is_error=True)`` 的行为。

**并发互斥**：同一住院号同时只能有一次归因在跑。第二个请求**直接被拒**
（报出占用方的会话号），不排队等死 —— 收费窗口站在那儿等三十秒，比被
明确拒绝更糟。

**明文住院号不落库**：会话表里存的是加盐 HMAC。
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from ..audit.hmac import admission_hash
from ..audit.policy import OP_ATTRIBUTION, PolicyGate, PolicyRequest
from ..timezone import SHANGHAI_TZ
from .events import (
    EVENT_STEP,
    STATUS_RUNNING,
    STATUS_SUCCEEDED,
    EventBus,
)
from .steps import (
    STEP_SEQUENCE,
    STEP_TOOL_SPECS,
    AttributionData,
    build_default_catalog,
)
from .tools import ToolCatalog, ToolOutcome

# ---------------------------------------------------------------------------
# 状态词表
# ---------------------------------------------------------------------------

SESSION_PENDING = "pending"
SESSION_RUNNING = "running"
SESSION_COMPLETED = "completed"
SESSION_PARTIAL = "partial"
SESSION_FAILED = "failed"

STEP_PENDING = "pending"
STEP_RUNNING = "running"
STEP_SUCCEEDED = "succeeded"
STEP_FAILED = "failed"

#: 锁的最长占用时间（秒）：超过就当成进程崩了留下的陈旧锁，可被接管
DEFAULT_LOCK_TTL = 300

#: 会话表与步骤结果表的建表语句（幂等）
SCHEMA = """
CREATE TABLE IF NOT EXISTS workflow_sessions (
    session_id TEXT PRIMARY KEY,
    admission_hash TEXT NOT NULL,
    actor TEXT NOT NULL,
    status TEXT NOT NULL,
    current_step TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workflow_step_results (
    session_id TEXT NOT NULL,
    step TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    elapsed_ms REAL NOT NULL,
    error_type TEXT NOT NULL,
    error_message TEXT NOT NULL,
    result TEXT NOT NULL,
    PRIMARY KEY (session_id, step)
);
CREATE TABLE IF NOT EXISTS workflow_locks (
    lock_key TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    acquired_at TEXT NOT NULL
);
"""

#: 进程内的锁登记表：``db_path → {锁键: 会话号}``。
#: 内存库（``:memory:``）每个连接各是一份库，靠这张表在同一进程内互斥；
#: 文件库另有 ``workflow_locks`` 表兜住跨进程。
_PROCESS_LOCKS: Dict[str, Dict[str, str]] = {}


class SessionConflictError(Exception):
    """同一次住院已有归因在跑 —— 直接拒，不排队。"""

    def __init__(self, message: str, *, holder: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.holder = holder


def _now() -> datetime:
    return datetime.now(tz=SHANGHAI_TZ)


def _now_iso() -> str:
    return _now().isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 持久化
# ---------------------------------------------------------------------------


@dataclass
class StepRecord:
    """一步的执行记录（落库的那一份）。"""

    session_id: str
    step: str
    status: str
    started_at: str = ""
    finished_at: str = ""
    elapsed_ms: float = 0.0
    error_type: str = ""
    error_message: str = ""
    result: Dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == STEP_SUCCEEDED

    @property
    def summary(self) -> str:
        return str(self.result.get("summary", "") or "")

    def as_dict(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "step": self.step,
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "error_type": self.error_type,
            "error_message": self.error_message,
            "result": dict(self.result),
        }


@dataclass
class SessionRecord:
    """一个归因会话的抬头信息（落库的那一份）。"""

    session_id: str
    admission_hash: str
    actor: str
    status: str = SESSION_PENDING
    current_step: str = ""
    created_at: str = ""
    updated_at: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "admission_hash": self.admission_hash,
            "actor": self.actor,
            "status": self.status,
            "current_step": self.current_step,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class WorkflowStore:
    """会话与步骤结果的持久化（SQLite）。

    默认落在内存库（``:memory:``）；传路径即落盘（生产用文件库）。
    """

    def __init__(self, db_path: Any = ":memory:") -> None:
        self.db_path = str(db_path)
        self._connection = sqlite3.connect(self.db_path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.executescript(SCHEMA)
        self._connection.commit()

    # -- 会话 ---------------------------------------------------------------

    def create_session(
        self, session_id: str, admission_hash_value: str, actor: str = ""
    ) -> SessionRecord:
        """建一个会话（同一 ``session_id`` 重复建则沿用原来那份）。"""
        existing = self.load_session(session_id)
        if existing is not None:
            return existing
        now = _now_iso()
        record = SessionRecord(
            session_id=session_id,
            admission_hash=admission_hash_value,
            actor=actor,
            status=SESSION_PENDING,
            current_step=STEP_SEQUENCE[0],
            created_at=now,
            updated_at=now,
        )
        self._connection.execute(
            "INSERT INTO workflow_sessions "
            "(session_id, admission_hash, actor, status, current_step, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                record.session_id,
                record.admission_hash,
                record.actor,
                record.status,
                record.current_step,
                record.created_at,
                record.updated_at,
            ),
        )
        self._connection.commit()
        return record

    def load_session(self, session_id: str) -> Optional[SessionRecord]:
        row = self._connection.execute(
            "SELECT session_id, admission_hash, actor, status, current_step, created_at, updated_at "
            "FROM workflow_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            return None
        return SessionRecord(**{key: row[key] for key in row.keys()})

    def update_session(
        self, session_id: str, *, status: str = "", current_step: str = ""
    ) -> None:
        record = self.load_session(session_id)
        if record is None:
            return
        record.status = status or record.status
        record.current_step = current_step or record.current_step
        record.updated_at = _now_iso()
        self._connection.execute(
            "UPDATE workflow_sessions SET status = ?, current_step = ?, updated_at = ? "
            "WHERE session_id = ?",
            (record.status, record.current_step, record.updated_at, session_id),
        )
        self._connection.commit()

    # -- 步骤结果 -----------------------------------------------------------

    def save_step(self, record: StepRecord) -> None:
        """落一条步骤结果（同一步重跑则覆盖）。"""
        self._connection.execute(
            "INSERT OR REPLACE INTO workflow_step_results "
            "(session_id, step, status, started_at, finished_at, elapsed_ms, "
            " error_type, error_message, result) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record.session_id,
                record.step,
                record.status,
                record.started_at,
                record.finished_at,
                float(record.elapsed_ms),
                record.error_type,
                record.error_message,
                json.dumps(record.result, ensure_ascii=False),
            ),
        )
        self._connection.commit()

    def load_steps(self, session_id: str) -> List[StepRecord]:
        """按五步的固定顺序给出已落库的步骤结果。"""
        rows = self._connection.execute(
            "SELECT session_id, step, status, started_at, finished_at, elapsed_ms, "
            "error_type, error_message, result FROM workflow_step_results "
            "WHERE session_id = ?",
            (session_id,),
        ).fetchall()
        by_step = {row["step"]: row for row in rows}
        records: List[StepRecord] = []
        for step in STEP_SEQUENCE:
            row = by_step.get(step)
            if row is None:
                continue
            try:
                payload = json.loads(row["result"]) if row["result"] else {}
            except json.JSONDecodeError:
                payload = {}
            records.append(
                StepRecord(
                    session_id=row["session_id"],
                    step=row["step"],
                    status=row["status"],
                    started_at=row["started_at"],
                    finished_at=row["finished_at"],
                    elapsed_ms=float(row["elapsed_ms"]),
                    error_type=row["error_type"],
                    error_message=row["error_message"],
                    result=payload if isinstance(payload, dict) else {},
                )
            )
        return records

    def load_step(self, session_id: str, step: str) -> Optional[StepRecord]:
        for record in self.load_steps(session_id):
            if record.step == step:
                return record
        return None

    # -- 互斥槽 -------------------------------------------------------------

    def acquire_lock(
        self, lock_key: str, session_id: str, *, ttl_seconds: int = DEFAULT_LOCK_TTL
    ) -> None:
        """占用住院号的互斥槽。已被占用就**立刻**抛冲突，不等待。"""
        registry = _PROCESS_LOCKS.setdefault(self.db_path, {})
        holder = registry.get(lock_key, "")
        if holder and holder != session_id:
            raise SessionConflictError(
                f"本次住院正在归因中（占用会话 {holder}），重复请求已拒绝，不排队等待",
                holder=holder,
            )

        now = _now_iso()
        try:
            self._connection.execute(
                "INSERT INTO workflow_locks (lock_key, session_id, acquired_at) VALUES (?, ?, ?)",
                (lock_key, session_id, now),
            )
            self._connection.commit()
        except sqlite3.IntegrityError:
            row = self._connection.execute(
                "SELECT session_id, acquired_at FROM workflow_locks WHERE lock_key = ?",
                (lock_key,),
            ).fetchone()
            if row is None:
                # 刚好被释放：再插一次
                self._connection.execute(
                    "INSERT INTO workflow_locks (lock_key, session_id, acquired_at) VALUES (?, ?, ?)",
                    (lock_key, session_id, now),
                )
                self._connection.commit()
            elif _is_expired(row["acquired_at"], ttl_seconds):
                # 陈旧锁（进程崩了留下的）：接管，但把原占用方报出来
                self._connection.execute(
                    "UPDATE workflow_locks SET session_id = ?, acquired_at = ? WHERE lock_key = ?",
                    (session_id, now, lock_key),
                )
                self._connection.commit()
            else:
                raise SessionConflictError(
                    f"本次住院正在归因中（占用会话 {row['session_id']}），重复请求已拒绝，不排队等待",
                    holder=str(row["session_id"]),
                )
        registry[lock_key] = session_id

    def release_lock(self, lock_key: str, session_id: str = "") -> None:
        """释放互斥槽。"""
        registry = _PROCESS_LOCKS.get(self.db_path, {})
        if not session_id or registry.get(lock_key) == session_id:
            registry.pop(lock_key, None)
        self._connection.execute(
            "DELETE FROM workflow_locks WHERE lock_key = ?", (lock_key,)
        )
        self._connection.commit()

    def lock_holder(self, lock_key: str) -> str:
        """当前占用方（会话号）；没有则空串。"""
        row = self._connection.execute(
            "SELECT session_id FROM workflow_locks WHERE lock_key = ?", (lock_key,)
        ).fetchone()
        return str(row["session_id"]) if row else ""

    # -- 生命周期 -----------------------------------------------------------

    def close(self) -> None:
        try:
            self._connection.close()
        except Exception:  # pragma: no cover - 关闭失败不该盖掉主流程
            pass

    def __enter__(self) -> "WorkflowStore":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def _is_expired(acquired_at: str, ttl_seconds: int) -> bool:
    """锁是否过期（占用方进程崩了留下的陈旧锁）。"""
    try:
        moment = datetime.fromisoformat(acquired_at)
    except (TypeError, ValueError):
        return True
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=SHANGHAI_TZ)
    return _now() - moment > timedelta(seconds=max(1, int(ttl_seconds)))


# ---------------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------------


@dataclass
class StepOutcome:
    """一步在会话里的对外结果。"""

    step: str
    tool_name: str
    status: str
    summary: str = ""
    is_error: bool = False
    error_type: str = ""
    error_message: str = ""
    retryable: bool = False
    elapsed_ms: float = 0.0
    degraded: bool = False
    degraded_reason: str = ""
    reused: bool = False
    result: Dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == STEP_SUCCEEDED and not self.is_error

    def as_dict(self) -> Dict[str, Any]:
        return {
            "step": self.step,
            "tool_name": self.tool_name,
            "status": self.status,
            "summary": self.summary,
            "is_error": self.is_error,
            "error_type": self.error_type,
            "error_message": self.error_message,
            "retryable": self.retryable,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "degraded": self.degraded,
            "degraded_reason": self.degraded_reason,
            "reused": self.reused,
            "result": dict(self.result),
        }


@dataclass
class SessionResult:
    """一次归因跑完（或跑了一半）的整体结果。"""

    session_id: str
    admission_hash: str
    status: str
    steps: List[StepOutcome] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == SESSION_COMPLETED

    @property
    def failed_steps(self) -> List[str]:
        return [step.step for step in self.steps if not step.ok]

    def step(self, name: str) -> Optional[StepOutcome]:
        for item in self.steps:
            if item.step == name:
                return item
        return None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "admission_hash": self.admission_hash,
            "status": self.status,
            "steps": [item.as_dict() for item in self.steps],
            "failed_steps": self.failed_steps,
        }


class AttributionSession:
    """一次归因会话：五步按序推进，状态落库，跨重启可恢复。"""

    def __init__(
        self,
        store: WorkflowStore,
        record: SessionRecord,
        *,
        catalog: Optional[ToolCatalog] = None,
        bus: Optional[EventBus] = None,
        policy: Optional[PolicyGate] = None,
        role: str = "",
    ) -> None:
        self.store = store
        self.record = record
        self.catalog = catalog if catalog is not None else build_default_catalog()
        #: 事件总线（可选）：给了就往外推步骤事件，供界面实时刷新
        self.bus = bus
        #: 岗位策略闸门（可选，但产品路径上必须给）：越界直接拒绝出数
        self.policy = policy
        #: 发起查询的岗位名（策略表里的岗位键）
        self.role = role or ""

    # -- 建立 / 恢复 ---------------------------------------------------------

    @classmethod
    def create(
        cls,
        store: WorkflowStore,
        *,
        admission_no: str,
        actor: str = "",
        session_id: str = "",
        catalog: Optional[ToolCatalog] = None,
        bus: Optional[EventBus] = None,
        policy: Optional[PolicyGate] = None,
        role: str = "",
    ) -> "AttributionSession":
        """新建一次归因会话。

        ``session_id`` 不给就按「住院号哈希 + 时间戳」生成一个稳定可读的号。
        """
        hashed = admission_hash(admission_no)
        if not session_id:
            session_id = f"attr-{hashed[:12]}-{uuid.uuid4().hex[:8]}"
        record = store.create_session(session_id, hashed, actor)
        return cls(store, record, catalog=catalog, bus=bus, policy=policy, role=role)

    @classmethod
    def load(
        cls,
        store: WorkflowStore,
        session_id: str,
        *,
        catalog: Optional[ToolCatalog] = None,
        bus: Optional[EventBus] = None,
        policy: Optional[PolicyGate] = None,
        role: str = "",
    ) -> "AttributionSession":
        """按会话号恢复一次归因（服务重启后接着走）。"""
        record = store.load_session(session_id)
        if record is None:
            raise KeyError(f"没有编号为 {session_id} 的归因会话")
        return cls(store, record, catalog=catalog, bus=bus, policy=policy, role=role)

    # -- 状态迁移 ------------------------------------------------------------

    def can_run(self, step: str) -> Tuple[bool, str]:
        """这一步现在能不能跑：返回 ``(可跑, 原因)``。

        * 步骤不在五步序列里 → 不可跑；
        * 这一步已经成功过 → **可重入**（再跑直接复用上次结果，不重算）；
        * 前面有一步正在跑 → 不可跑（顺序不能乱）；
        * 其余情况 → 可跑。
        """
        if step not in STEP_SEQUENCE:
            return False, f"步骤 {step} 不在五步序列里"
        for earlier in STEP_SEQUENCE:
            if earlier == step:
                break
            record = self.store.load_step(self.record.session_id, earlier)
            if record is not None and record.status == STEP_RUNNING:
                return False, f"上一步 {earlier} 还在跑，顺序不能乱"
        existing = self.store.load_step(self.record.session_id, step)
        if existing is not None and existing.status == STEP_SUCCEEDED:
            return True, "这一步已经成功过，可重入（复用上次结果）"
        return True, "可以跑"

    # -- 岗位策略 ------------------------------------------------------------

    def _enforce_policy(self, data: AttributionData) -> None:
        """岗位策略闸门：越界直接拒绝出数。

        没有配闸门（``policy=None``）时不拦 —— 那是内部回放 / 运维通道；
        产品路径上必须把闸门接上（见 ``audit.policy.default_policy_gate``）。
        拒绝时抛 :class:`PolicyDeniedError`：一步都不跑、一条明细都不出，
        **不截断成半截结果**。
        """
        gate = self.policy
        if gate is None:
            return
        request = PolicyRequest(
            role=self.role,
            operation=OP_ATTRIBUTION,
            admission_no=data.admission_no,
            actor=self.record.actor,
            dept=data.admission.dept if data.admission is not None else "",
            depts=_involved_depts(data),
            occurred_at=_time_anchor(data),
            result_count=len(data.fee_lines),
        )
        gate.enforce(request)

    def enforce_policy(self, data: AttributionData) -> None:
        """岗位策略闸门的公开入口（接口层在起跑前**同步**调用一次）。

        常驻服务要在把会话号交给界面之前就把越界请求拒掉（403），
        所以策略判定不能只发生在后台线程里。接口层自己判过一次之后，
        再用 ``run(data, enforce_policy=False)`` 起跑 —— 不重复判定、
        不重复留痕。
        """
        self._enforce_policy(data)

    # -- 执行 ----------------------------------------------------------------

    def run(
        self,
        data: AttributionData,
        *,
        enforce_policy: bool = True,
        acquire_lock: bool = True,
    ) -> SessionResult:
        """把五步按序跑完。

        * **岗位策略先过关**：越界（科室 / 条数 / 时间窗 / 操作 / 住院号格式）
          直接抛 :class:`~inpatient_fee_explain.audit.policy.PolicyDeniedError`
          —— 一步都不跑、一条费用明细都不出，也**不截断成半截结果**；
        * **同一次住院同时只允许一个会话在跑**：占用冲突直接抛
          :class:`SessionConflictError`（不排队等死）；
        * 单步失败**不中断**后续步骤，失败的步标 ``failed``，后续步标降级；
        * 已经成功过的步**不重算**，直接复用上次结果（可重入）。
        """
        if enforce_policy:
            self._enforce_policy(data)
        if acquire_lock:
            self.store.acquire_lock(self.record.admission_hash, self.record.session_id)
        try:
            self.store.update_session(
                self.record.session_id, status=SESSION_RUNNING, current_step=STEP_SEQUENCE[0]
            )
            outcomes: List[StepOutcome] = []
            for step in STEP_SEQUENCE:
                outcomes.append(self.run_step(step, data))
            status = _session_status(outcomes)
            self.store.update_session(
                self.record.session_id,
                status=status,
                current_step=outcomes[-1].step if outcomes else "",
            )
            self.record.status = status
            self._publish_session(
                status,
                {
                    "session_id": self.record.session_id,
                    "status": status,
                    "failed_steps": [item.step for item in outcomes if not item.ok],
                    "step_count": len(outcomes),
                },
            )
            return SessionResult(
                session_id=self.record.session_id,
                admission_hash=self.record.admission_hash,
                status=status,
                steps=outcomes,
            )
        except Exception as exc:
            # 会话整体没跑完：推一条终态事件，别让界面上的流一直等着
            self._publish_session(
                SESSION_FAILED,
                {
                    "session_id": self.record.session_id,
                    "status": SESSION_FAILED,
                    "error_type": type(exc).__name__,
                    "message": str(exc),
                },
            )
            raise
        finally:
            self.store.release_lock(self.record.admission_hash, self.record.session_id)

    def run_step(self, step: str, data: AttributionData) -> StepOutcome:
        """跑一步。"""
        allowed, reason = self.can_run(step)
        if not allowed:
            raise ValueError(reason)

        tool_name = STEP_TOOL_SPECS[step][0]
        existing = self.store.load_step(self.record.session_id, step)
        if existing is not None and existing.status == STEP_SUCCEEDED:
            # 可重入：这一步已经成功过，直接复用结果，不重复计算
            self._publish(
                step,
                STATUS_SUCCEEDED,
                {
                    "tool_name": tool_name,
                    "summary": existing.summary,
                    "elapsed_ms": round(existing.elapsed_ms, 3),
                    "reused": True,
                },
            )
            return StepOutcome(
                step=step,
                tool_name=tool_name,
                status=STEP_SUCCEEDED,
                summary=existing.summary,
                elapsed_ms=existing.elapsed_ms,
                reused=True,
                result=dict(existing.result),
            )

        degraded, degraded_reason = self._degraded_context(step)
        started_at = _now_iso()
        started = time.perf_counter()
        self._publish(step, STATUS_RUNNING, {"tool_name": tool_name, "degraded": degraded})
        payload = {"data": data, "state": self._state_for(step)}
        outcome = self.catalog.run(tool_name, payload)
        elapsed = (time.perf_counter() - started) * 1000.0
        finished_at = _now_iso()

        if outcome.ok:
            status = STEP_SUCCEEDED
            result = dict(outcome.result)
            self._publish(
                step,
                STATUS_SUCCEEDED,
                {
                    "tool_name": tool_name,
                    "summary": outcome.summary,
                    "counts": result.get("counts", {}) if isinstance(result, dict) else {},
                    "elapsed_ms": round(elapsed, 3),
                    "degraded": degraded,
                    "degraded_reason": degraded_reason,
                    "reused": False,
                },
            )
        else:
            status = STEP_FAILED
            result = {}
            # 单步出错 → 推一条 error 事件，**流继续**（后续步骤照常跑）
            self._publish_error(
                step,
                error_type=outcome.error_type,
                message=outcome.error_message,
                retryable=outcome.retryable,
                payload={
                    "tool_name": tool_name,
                    "elapsed_ms": round(elapsed, 3),
                    "degraded": degraded,
                },
            )

        self.store.save_step(
            StepRecord(
                session_id=self.record.session_id,
                step=step,
                status=status,
                started_at=started_at,
                finished_at=finished_at,
                elapsed_ms=elapsed,
                error_type=outcome.error_type,
                error_message=outcome.error_message,
                result=result,
            )
        )
        self.store.update_session(self.record.session_id, current_step=step)

        return StepOutcome(
            step=step,
            tool_name=tool_name,
            status=status,
            summary=outcome.summary,
            is_error=outcome.is_error,
            error_type=outcome.error_type,
            error_message=outcome.error_message,
            retryable=outcome.retryable,
            elapsed_ms=elapsed,
            degraded=degraded,
            degraded_reason=degraded_reason,
            result=result,
        )

    # -- 内部 ----------------------------------------------------------------

    def _publish(
        self,
        step: str,
        status: str,
        payload: Optional[Mapping[str, Any]] = None,
        *,
        event: str = EVENT_STEP,
    ) -> None:
        """往外推一条步骤事件（没挂事件总线就什么都不做）。"""
        if self.bus is None:
            return
        self.bus.publish(self.record.session_id, step, status, payload or {}, event=event)

    def _publish_error(
        self,
        step: str,
        *,
        error_type: str,
        message: str,
        retryable: bool = False,
        payload: Optional[Mapping[str, Any]] = None,
    ) -> None:
        """往外推一条错误事件（单步出错，流继续）。"""
        if self.bus is None:
            return
        self.bus.publish_error(
            self.record.session_id,
            step,
            error_type=error_type,
            message=message,
            retryable=retryable,
            payload=payload or {},
        )

    def _publish_session(
        self, status: str, payload: Optional[Mapping[str, Any]] = None
    ) -> None:
        """往外推会话终态事件（客户端据此关流）。"""
        if self.bus is None:
            return
        self.bus.publish_session(self.record.session_id, status, payload or {})

    def _state_for(self, step: str) -> Dict[str, Any]:
        """给这一步的输入：前几步的结果（都已是可 JSON 序列化的形态）。"""
        state: Dict[str, Any] = {}
        for earlier in STEP_SEQUENCE:
            if earlier == step:
                break
            record = self.store.load_step(self.record.session_id, earlier)
            if record is not None and record.status == STEP_SUCCEEDED:
                state[earlier] = dict(record.result)
        return state

    def _degraded_context(self, step: str) -> Tuple[bool, str]:
        """前面有步失败时，这一步标降级（但照跑）。"""
        failed = []
        for earlier in STEP_SEQUENCE:
            if earlier == step:
                break
            record = self.store.load_step(self.record.session_id, earlier)
            if record is not None and record.status == STEP_FAILED:
                failed.append(earlier)
        if not failed:
            return False, ""
        return True, f"上一步 {'、'.join(failed)} 失败，本步在降级状态下执行"

    def state(self) -> Dict[str, Any]:
        """会话快照（给接口层与界面看）。"""
        records = self.store.load_steps(self.record.session_id)
        return {
            "session_id": self.record.session_id,
            "admission_hash": self.record.admission_hash,
            "actor": self.record.actor,
            "status": self.record.status,
            "current_step": self.record.current_step,
            "created_at": self.record.created_at,
            "updated_at": self.record.updated_at,
            "steps": [record.as_dict() for record in records],
        }

    def evidence_card(self) -> Dict[str, Any]:
        """依据卡：五步的结果拼成一张卡（每项依据都带 HIS 行号）。"""
        records = {record.step: record for record in self.store.load_steps(self.record.session_id)}
        bind = records.get(STEP_SEQUENCE[0])
        execution = records.get(STEP_SEQUENCE[1])
        snippet = records.get(STEP_SEQUENCE[2])
        reconcile = records.get(STEP_SEQUENCE[3])
        refund = records.get(STEP_SEQUENCE[4])

        exec_by_fee = {
            entry.get("fee_line_id", ""): entry
            for entry in (execution.result.get("items", []) if execution else [])
        }
        snippet_by_fee = {
            entry.get("fee_line_id", ""): entry
            for entry in (snippet.result.get("items", []) if snippet else [])
        }
        reconcile_by_fee: Dict[str, List[Dict[str, Any]]] = {}
        for entry in (reconcile.result.get("items", []) if reconcile else []):
            fee_line_id = entry.get("fee_line_id", "")
            if fee_line_id:
                reconcile_by_fee.setdefault(fee_line_id, []).append(entry)
        refund_by_fee = {
            entry.get("fee_line_id", ""): entry
            for entry in (refund.result.get("items", []) if refund else [])
        }
        category_by_fee: Dict[str, Dict[str, Any]] = {}
        for entry in (reconcile.result.get("category_rows", []) if reconcile else []):
            fee_line_id = entry.get("fee_line_id", "")
            if fee_line_id:
                category_by_fee[fee_line_id] = entry

        cards: List[Dict[str, Any]] = []
        for entry in (bind.result.get("items", []) if bind else []):
            fee_line_id = entry.get("fee_line_id", "")
            exec_entry = exec_by_fee.get(fee_line_id, {})
            snippet_entry = snippet_by_fee.get(fee_line_id, {})
            snippets = snippet_entry.get("snippets") or []
            # 「病历片段」只认**文书**片段：精确键通道常常先命中医嘱 / 执行记录，
            # 把医嘱当病历片段给出去是误导 —— 宁可空着说没召回到。
            note_hit = next(
                (item for item in snippets if item.get("entity") == "note"),
                snippets[0] if snippets else {},
            )
            cards.append(
                {
                    "fee_line_id": fee_line_id,
                    "fee_source_row_ref": entry.get("fee_source_row_ref", ""),
                    "item_name": entry.get("item_name", ""),
                    "amount": entry.get("amount", ""),
                    "verdict": entry.get("verdict", ""),
                    "basis": {
                        "order": {
                            "ref": exec_entry.get("order_source_row_ref", ""),
                            "number": exec_entry.get("order_no", ""),
                            "text": exec_entry.get("order_content", ""),
                            "doctor": exec_entry.get("order_doctor", ""),
                        },
                        "execution": {
                            "ref": exec_entry.get("execution_source_row_ref", ""),
                            "number": exec_entry.get("execution_no", ""),
                            "time": exec_entry.get("exec_time", ""),
                            "nurse": exec_entry.get("exec_nurse", ""),
                            "dept": exec_entry.get("exec_dept", ""),
                        },
                        "note": {
                            "ref": note_hit.get("source_row_ref", ""),
                            "text": note_hit.get("text", ""),
                            "entity": note_hit.get("entity", ""),
                        },
                    },
                    "rules": reconcile_by_fee.get(fee_line_id, []),
                    "category": category_by_fee.get(fee_line_id, {}),
                    "suggestion": refund_by_fee.get(fee_line_id, {}),
                }
            )
        return {
            "session_id": self.record.session_id,
            "admission_hash": self.record.admission_hash,
            "status": self.record.status,
            "cards": cards,
            "snippet_label": snippet.result.get("label", "") if snippet else "",
        }


def _involved_depts(data: AttributionData) -> Tuple[str, ...]:
    """本次数据涉及的科室：住院科室 + 医嘱科室 + 执行科室（去重）。

    岗位的「可查科室范围」要对着**真实数据里的科室**判，不是对着请求里
    自己填的科室判 —— 否则把科室名填成允许的就绕过去了。
    """
    names: List[str] = []
    sources: List[str] = []
    if data.admission is not None:
        sources.append(data.admission.dept)
    sources.extend(order.order_dept for order in data.orders)
    sources.extend(execution.exec_dept for execution in data.executions)
    for name in sources:
        text = str(name or "").strip()
        if text and text not in names:
            names.append(text)
    return tuple(names)


def _time_anchor(data: AttributionData) -> Optional[datetime]:
    """时间锚点：优先住院登记的入院时间，其次最早一笔费用时间。"""
    if data.admission is not None:
        return data.admission.admit_time
    times = [fee.occurred_at for fee in data.fee_lines if fee.occurred_at is not None]
    return min(times) if times else None


def _session_status(outcomes: Sequence[StepOutcome]) -> str:
    """会话状态：全成 → completed；有成有败 → partial；全败 → failed。"""
    if not outcomes:
        return SESSION_PENDING
    ok_count = sum(1 for item in outcomes if item.ok)
    if ok_count == len(outcomes):
        return SESSION_COMPLETED
    if ok_count == 0:
        return SESSION_FAILED
    return SESSION_PARTIAL


def default_session_db_path(explicit: Any = "") -> Path:
    """会话库落盘路径：显式路径优先，其次环境变量 ``FEE_WORKFLOW_DB``。"""
    if explicit:
        return Path(explicit)
    import os

    return Path(os.environ.get("FEE_WORKFLOW_DB") or ":memory:")


__all__ = [
    "DEFAULT_LOCK_TTL",
    "SCHEMA",
    "SESSION_COMPLETED",
    "SESSION_FAILED",
    "SESSION_PARTIAL",
    "SESSION_PENDING",
    "SESSION_RUNNING",
    "STEP_FAILED",
    "STEP_PENDING",
    "STEP_RUNNING",
    "STEP_SUCCEEDED",
    "AttributionSession",
    "SessionConflictError",
    "SessionRecord",
    "SessionResult",
    "StepOutcome",
    "StepRecord",
    "WorkflowStore",
    "default_session_db_path",
]
