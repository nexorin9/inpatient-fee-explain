"""步骤事件流：事件字典流 + 单步异常转 error 事件 + 断线续传。

**参考机制**（见 ``spec.md`` → ``开源对照`` → 「SSE 事件外壳」行）：
``llama-index-integrations/tools/llama-index-tools-aws-bedrock-agentcore/
llama_index/tools/aws_bedrock_agentcore/runtime/base.py`` 的
``_stream_events``(L123-166) —— 服务端把内部事件翻成**事件字典**往外推
（``{"event": "agent_stream"|"tool_call"|"tool_result"|"done", ...}``）；
中途抛异常时推一条 ``{"event": "error", "message": str(e)}``，
**而不是把流掐断**。

本产品按同一骨架改写成医院语境的三件事：

1. **事件字典流**：五步归因的每一步都往外推一条事件字典，字段是
   ``event`` / ``id`` / ``step`` / ``status`` / ``payload`` / ``ts``；
2. **异常转 error 事件**：某一步抛异常 → 推一条 ``{"event": "error", ...}``，
   **流继续**（后续步骤照常推）。
   源实现在错误事件后直接 ``return``（整条 agent 到此为止），本产品按
   任务 12 的「单步失败不中断整条归因」改写：依据卡宁可少一项，也不能
   整张出不来；
3. **断线续传**：事件同时落 SQLite，客户端拿 ``Last-Event-ID`` 回来就能补发
   断线期间的事件，**不用把归因重跑一遍** —— 收费窗口站在那儿等三十秒，
   比被明确拒绝更糟。

**事件 id 的语义**：全局自增（SQLite ``INTEGER PRIMARY KEY AUTOINCREMENT``），
在同一个会话内单调递增，客户端记住最后一个 id 即可续传。

**明文住院号不落库**：事件里带的是会话号与 ``admission_hash``（加盐 HMAC），
不带明文住院号。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional

from ..timezone import SHANGHAI_TZ

# ---------------------------------------------------------------------------
# 事件名与状态词表
# ---------------------------------------------------------------------------

#: 一步开始 / 一步成功
EVENT_STEP = "step"
#: 某一步出错（异常、返回结构不符、工具找不到）
EVENT_ERROR = "error"
#: 会话终态（completed / partial / failed）
EVENT_SESSION = "session"

#: 步骤状态
STATUS_RUNNING = "running"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"

#: 会话终态（与 ``session.py`` 的 ``SESSION_*`` 常量同值，
#: 这里不 import 是为了避开 ``session`` ↔ ``events`` 的循环依赖；
#: 一致性由 ``tests/test_events.py`` 断言守着）
TERMINAL_SESSION_STATUSES = frozenset({"completed", "partial", "failed"})

#: 事件表建表语句（幂等）
SCHEMA = """
CREATE TABLE IF NOT EXISTS workflow_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    event TEXT NOT NULL,
    step TEXT NOT NULL,
    status TEXT NOT NULL,
    payload TEXT NOT NULL,
    ts TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_workflow_events_session
    ON workflow_events (session_id, event_id);
"""


def _now_iso() -> str:
    """事件时刻（Asia/Shanghai，带时区）。"""
    return datetime.now(tz=SHANGHAI_TZ).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# 事件
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StepEvent:
    """一条步骤事件。

    ``event_id`` 是续传用的凭据（客户端记住最后一个，断了带回来）。
    """

    event_id: int
    session_id: str
    event: str
    step: str
    status: str
    payload: Dict[str, Any] = field(default_factory=dict)
    ts: str = ""

    @property
    def is_terminal(self) -> bool:
        """是不是会话终态事件。"""
        return self.event == EVENT_SESSION and self.status in TERMINAL_SESSION_STATUSES

    @property
    def is_error(self) -> bool:
        """是不是错误事件。"""
        return self.event == EVENT_ERROR

    def as_dict(self) -> Dict[str, Any]:
        """事件字典（推给客户端的那一份）。"""
        return {
            "id": self.event_id,
            "event": self.event,
            "session_id": self.session_id,
            "step": self.step,
            "status": self.status,
            "payload": dict(self.payload),
            "ts": self.ts,
        }

    def to_sse(self) -> str:
        """翻成 SSE 帧：``id`` / ``event`` / ``data`` 三行 + 空行。

        ``data`` 必须是**单行** JSON —— ``json.dumps`` 会把字符串里的换行
        转义掉，所以这里不会把一帧拆成两帧。
        """
        data = json.dumps(self.as_dict(), ensure_ascii=False, separators=(",", ":"))
        return f"id: {self.event_id}\nevent: {self.event}\ndata: {data}\n\n"

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "StepEvent":
        """从数据库行还原事件。"""
        try:
            payload = json.loads(row["payload"]) if row["payload"] else {}
        except (json.JSONDecodeError, TypeError):
            payload = {}
        return cls(
            event_id=int(row["event_id"]),
            session_id=str(row["session_id"]),
            event=str(row["event"]),
            step=str(row["step"]),
            status=str(row["status"]),
            payload=payload if isinstance(payload, dict) else {},
            ts=str(row["ts"]),
        )


# ---------------------------------------------------------------------------
# 持久化
# ---------------------------------------------------------------------------


class EventStore:
    """事件落库（SQLite）。

    连接开了 ``check_same_thread=False`` 并用锁串行化：归因跑在后台线程里
    （写事件），SSE 端点在事件循环线程里读事件，两边共用一个库。
    """

    def __init__(self, db_path: Any = ":memory:") -> None:
        self.db_path = str(db_path)
        self._lock = threading.Lock()
        self._connection = sqlite3.connect(self.db_path, timeout=30, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        with self._lock:
            self._connection.executescript(SCHEMA)
            self._connection.commit()

    def append(
        self,
        *,
        session_id: str,
        event: str,
        step: str,
        status: str,
        payload: Optional[Mapping[str, Any]] = None,
        ts: str = "",
    ) -> StepEvent:
        """追加一条事件，返回带 id 的事件对象。"""
        body = json.dumps(dict(payload or {}), ensure_ascii=False, default=str)
        moment = ts or _now_iso()
        with self._lock:
            cursor = self._connection.execute(
                "INSERT INTO workflow_events "
                "(session_id, event, step, status, payload, ts) VALUES (?, ?, ?, ?, ?, ?)",
                (session_id, event, step, status, body, moment),
            )
            self._connection.commit()
            event_id = int(cursor.lastrowid)
        return StepEvent(
            event_id=event_id,
            session_id=session_id,
            event=event,
            step=step,
            status=status,
            payload=dict(payload or {}),
            ts=moment,
        )

    def since(
        self, session_id: str, last_event_id: int = 0, limit: int = 1000
    ) -> List[StepEvent]:
        """给出会话里 id 大于 ``last_event_id`` 的事件（断线补发用）。"""
        with self._lock:
            rows = self._connection.execute(
                "SELECT event_id, session_id, event, step, status, payload, ts "
                "FROM workflow_events WHERE session_id = ? AND event_id > ? "
                "ORDER BY event_id ASC LIMIT ?",
                (session_id, int(last_event_id), int(limit)),
            ).fetchall()
        return [StepEvent.from_row(row) for row in rows]

    def all_for(self, session_id: str) -> List[StepEvent]:
        """给出会话的全部事件（按 id 升序）。"""
        return self.since(session_id, 0, limit=10**9)

    def last_for(self, session_id: str) -> Optional[StepEvent]:
        """会话的最后一条事件；没有则 ``None``。"""
        events = self.all_for(session_id)
        return events[-1] if events else None

    def count(self, session_id: str) -> int:
        """会话已落库的事件条数。"""
        with self._lock:
            row = self._connection.execute(
                "SELECT COUNT(*) AS n FROM workflow_events WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        return int(row["n"]) if row else 0

    def close(self) -> None:
        try:
            with self._lock:
                self._connection.close()
        except Exception:  # pragma: no cover - 关闭失败不该盖掉主流程
            pass


# ---------------------------------------------------------------------------
# 订阅
# ---------------------------------------------------------------------------


class Subscription:
    """一个订阅者（一条 SSE 连接）。

    队列是 ``asyncio`` 的，但**发布方可能在另一个线程**（归因跑在后台线程里），
    所以推送走 ``loop.call_soon_threadsafe`` —— 跨线程投递事件循环是安全的。
    """

    def __init__(self, session_id: str, loop: asyncio.AbstractEventLoop) -> None:
        self.session_id = session_id
        self.loop = loop
        self.queue: "asyncio.Queue[StepEvent]" = asyncio.Queue()
        self.closed = False

    def push(self, event: StepEvent) -> None:
        """投递一条事件（任意线程可调）。"""
        if self.closed:
            return
        try:
            self.loop.call_soon_threadsafe(self.queue.put_nowait, event)
        except RuntimeError:
            # 事件循环已经关了（服务正在收尾）：静默丢弃，不炸发布方
            self.closed = True

    def close(self) -> None:
        """关掉订阅（后续事件不再投递）。"""
        self.closed = True


# ---------------------------------------------------------------------------
# 事件总线
# ---------------------------------------------------------------------------


class EventBus:
    """事件总线：发布（落库 + 通知订阅者）与订阅。

    * **落库**：事件先写 SQLite，再通知订阅者 —— 顺序不能反，
      否则「客户端断线后补发」会漏事件；
    * **通知**：进程内订阅者即时收到；跨进程的客户端靠落库补发。
    """

    def __init__(
        self, store: Optional[EventStore] = None, *, db_path: Any = ":memory:"
    ) -> None:
        self.store = store if store is not None else EventStore(db_path)
        self._subscribers: Dict[str, List[Subscription]] = {}
        self._lock = threading.Lock()

    # -- 发布 ---------------------------------------------------------------

    def publish(
        self,
        session_id: str,
        step: str,
        status: str,
        payload: Optional[Mapping[str, Any]] = None,
        *,
        event: str = EVENT_STEP,
    ) -> StepEvent:
        """发一条事件（落库 + 通知）。"""
        record = self.store.append(
            session_id=session_id,
            event=event,
            step=step,
            status=status,
            payload=payload or {},
        )
        self._fanout(record)
        return record

    def publish_error(
        self,
        session_id: str,
        step: str,
        *,
        error_type: str,
        message: str,
        retryable: bool = False,
        payload: Optional[Mapping[str, Any]] = None,
    ) -> StepEvent:
        """发一条错误事件（``{"event": "error", ...}``）。

        载荷里的 ``message`` 字段与参考实现的错误事件同名同义，
        其余字段（步骤、错误类型、是否可重试）是本产品加的 ——
        界面要据此提示「可重试」还是「要人工处理」。
        """
        body: Dict[str, Any] = {
            "step": step,
            "error_type": error_type,
            "message": message,
            "retryable": bool(retryable),
        }
        body.update(dict(payload or {}))
        return self.publish(session_id, step, STATUS_FAILED, body, event=EVENT_ERROR)

    def publish_session(
        self, session_id: str, status: str, payload: Optional[Mapping[str, Any]] = None
    ) -> StepEvent:
        """发会话终态事件（客户端据此关流）。"""
        return self.publish(session_id, "", status, payload or {}, event=EVENT_SESSION)

    def _fanout(self, event: StepEvent) -> None:
        with self._lock:
            subscribers = list(self._subscribers.get(event.session_id, ()))
        for subscriber in subscribers:
            subscriber.push(event)

    # -- 订阅 ---------------------------------------------------------------

    def subscribe(self, session_id: str) -> Subscription:
        """订阅一个会话的事件（须在事件循环线程里调用）。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover - 不在事件循环里订阅是调用方的问题
            loop = asyncio.get_event_loop()
        subscription = Subscription(session_id, loop)
        with self._lock:
            self._subscribers.setdefault(session_id, []).append(subscription)
        return subscription

    def unsubscribe(self, subscription: Subscription) -> None:
        """退订（客户端断连时必须调，否则订阅者越攒越多）。"""
        with self._lock:
            subscribers = self._subscribers.get(subscription.session_id)
            if subscribers and subscription in subscribers:
                subscribers.remove(subscription)
        subscription.close()

    def subscriber_count(self, session_id: str) -> int:
        """当前有多少条连接在听这个会话。"""
        with self._lock:
            return len(self._subscribers.get(session_id, ()))

    # -- 补发 ---------------------------------------------------------------

    def events_since(self, session_id: str, last_event_id: int = 0) -> List[StepEvent]:
        """补发：给出会话里 id 大于 ``last_event_id`` 的事件。"""
        return self.store.since(session_id, last_event_id)

    def close(self) -> None:
        """关掉总线（连带关掉事件库）。"""
        with self._lock:
            subscribers = [
                item for group in self._subscribers.values() for item in group
            ]
            self._subscribers.clear()
        for subscriber in subscribers:
            subscriber.close()
        self.store.close()


# ---------------------------------------------------------------------------
# SSE 帧流
# ---------------------------------------------------------------------------


async def iter_sse_frames(
    bus: EventBus,
    session_id: str,
    *,
    last_event_id: int = 0,
    wait_timeout: float = 0.5,
    heartbeat_seconds: float = 15.0,
) -> Any:
    """逐帧产出 SSE 文本（一个会话的事件流）。

    * **先补发再实时**：先按 ``last_event_id`` 把落库的事件补齐，
      再接实时推送；补发与实时之间可能撞上同一条事件，按 id 去重
      （``event_id <= 已发最大 id`` 的直接跳过），不重复也不漏；
    * **异常不断流**：某一步出错推的是 ``error`` 事件，流继续；
    * **客户端断连**：生成器被关闭时走 ``finally`` 退订，不抛异常。
    """
    subscription = bus.subscribe(session_id)
    last_id = int(last_event_id)
    last_beat = time.monotonic()
    try:
        for event in bus.events_since(session_id, last_id):
            last_id = max(last_id, event.event_id)
            yield event.to_sse()
            if event.is_terminal:
                return
        while True:
            try:
                event = await asyncio.wait_for(
                    subscription.queue.get(), timeout=wait_timeout
                )
            except asyncio.TimeoutError:
                now = time.monotonic()
                if now - last_beat >= heartbeat_seconds:
                    last_beat = now
                    yield f": keep-alive\n\n"
                continue
            if event.event_id <= last_id:
                # 补发阶段已经给过了（并发撞车），跳过，不重复推
                continue
            last_id = event.event_id
            yield event.to_sse()
            if event.is_terminal:
                return
    except asyncio.CancelledError:
        # 客户端断连：正常收尾
        raise
    finally:
        bus.unsubscribe(subscription)


__all__ = [
    "EVENT_ERROR",
    "EVENT_SESSION",
    "EVENT_STEP",
    "SCHEMA",
    "STATUS_FAILED",
    "STATUS_RUNNING",
    "STATUS_SUCCEEDED",
    "TERMINAL_SESSION_STATUSES",
    "EventBus",
    "EventStore",
    "StepEvent",
    "Subscription",
    "iter_sse_frames",
]
