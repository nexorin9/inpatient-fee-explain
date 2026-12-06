"""SSE 端点：把五步归因的步骤事件实时推给界面。

**参考机制**（见 ``spec.md`` → ``开源对照`` → 「SSE 事件外壳」行）：
``llama-index-integrations/tools/llama-index-tools-aws-bedrock-agentcore/
llama_index/tools/aws_bedrock_agentcore/runtime/base.py`` 的
``_stream_events``(L123-166) —— 服务端把内部事件翻成**事件字典**往外推
（``{"event": "agent_stream"|"tool_call"|"tool_result"|"done", ...}``），
中途抛异常时推一条 ``{"event": "error", "message": str(e)}``，
**而不是把流掐断**。

本产品按同一骨架改写成医院语境的三件事：

1. **事件字典流**：五步归因每一步往外推一条事件字典
   （``event`` / ``id`` / ``step`` / ``status`` / ``payload`` / ``ts``），
   界面据此把「正在查医嘱」「正在核执行记录」一步步显示出来；
2. **异常转 error 事件**：某一步抛异常 → 推一条 ``{"event": "error", ...}``，
   **流继续**（后续步骤照常推）。
   源实现在错误事件后直接 ``return``（整条 agent 到此为止），本产品按
   任务 12 的「单步失败不中断整条归因」改写：依据卡宁可少一项，
   也不能整张出不来；
3. **断线续传**：事件同时落 SQLite，客户端拿 ``Last-Event-ID`` 回来就能补发
   断线期间的事件，**不用把归因重跑一遍** —— 收费窗口站在那儿等三十秒，
   比被明确拒绝更糟。

**本端点只做三件事**：把事件翻成 SSE 帧、认续传起点、管客户端断连。
事件本身的生产与落库在 :mod:`inpatient_fee_explain.workflow.events`。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any, AsyncIterator, Callable, Optional

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from ..timezone import SHANGHAI_TZ
from ..workflow.events import EventBus, iter_sse_frames

#: SSE 媒体类型
SSE_MEDIA_TYPE = "text/event-stream"

#: 告诉浏览器断线后多久重连（毫秒）。浏览器自动带上 ``Last-Event-ID``。
RETRY_MS = 3000

#: 取事件的等待超时（秒）：超时看一眼有没有到心跳时间
DEFAULT_WAIT_TIMEOUT = 0.5

#: 心跳间隔（秒）：长时间没事件时发一行注释帧，防止中间设备掐连接
DEFAULT_HEARTBEAT_SECONDS = 15.0

#: 路由前缀（常驻服务挂到同一个 app 上）
API_PREFIX = "/api/v1"

router = APIRouter(prefix=API_PREFIX, tags=["attribution"])


# ---------------------------------------------------------------------------
# 依赖
# ---------------------------------------------------------------------------


def get_event_bus(request: Request) -> EventBus:
    """从应用状态里取事件总线。

    常驻服务（任务 13 的 ``serve`` 模块）把总线挂在 ``app.state.event_bus``；
    这里取不到就报 503 —— 让界面显示「服务还没准备好」，
    而不是让连接挂在半空里干等。
    """
    bus = getattr(request.app.state, "event_bus", None)
    if bus is None:
        raise HTTPException(status_code=503, detail="事件总线未就绪，请稍后再试")
    return bus


def _resolve_resume(header_value: str, query_value: int) -> int:
    """定续传起点。

    ``Last-Event-ID`` 头优先（浏览器自动重连时带的就是它），
    退而求其次用查询参数 ``last_event_id``。
    头里的值不是整数就**明确报错**，不猜 —— 猜错会静默漏事件或重复推。
    """
    raw = (header_value or "").strip()
    if raw:
        try:
            resume = int(raw)
        except ValueError:
            raise HTTPException(
                status_code=400, detail="Last-Event-ID 必须是整数（客户端记住的事件 id）"
            ) from None
        if resume < 0:
            raise HTTPException(status_code=400, detail="Last-Event-ID 不能为负数")
        return resume
    try:
        return max(0, int(query_value or 0))
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=400, detail="last_event_id 必须是整数"
        ) from None


def _error_frame(session_id: str, exc: BaseException) -> str:
    """服务端自己出岔子时推的 error 帧（事件字典形态，与步骤错误一致）。"""
    payload = {
        "id": 0,
        "event": "error",
        "session_id": session_id,
        "step": "",
        "status": "failed",
        "payload": {
            "step": "",
            "error_type": type(exc).__name__,
            "message": str(exc),
            "retryable": False,
        },
        "ts": datetime.now(tz=SHANGHAI_TZ).isoformat(timespec="seconds"),
    }
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"event: error\ndata: {data}\n\n"


# ---------------------------------------------------------------------------
# 端点
# ---------------------------------------------------------------------------


@router.get("/attribution/{session_id}/events")
async def stream_attribution_events(
    session_id: str,
    request: Request,
    last_event_id: int = Query(
        0, ge=0, description="续传起点：只补发 id 大于该值的事件"
    ),
    bus: EventBus = Depends(get_event_bus),
) -> StreamingResponse:
    """步骤事件流（Server-Sent Events）。

    * 响应类型 ``text/event-stream``，逐事件推送；
    * 断线重连：带 ``Last-Event-ID``（或 ``?last_event_id=``）回来，
      只补发断线期间的事件，**不重跑归因**；
    * 单步异常：推 ``event: error``，**流继续**；
    * 客户端断连：服务端安静收尾（退订），不炸、不刷错误日志。
    """
    resume = _resolve_resume(request.headers.get("last-event-id", ""), last_event_id)

    # 会话不存在就明确拒（不让人对着空流等）：查得到才放行。
    # 生产 app 可以挂 session_lookup；没挂就不拦（客户端常常是先连上再触发）。
    lookup = getattr(request.app.state, "session_lookup", None)
    if callable(lookup) and not lookup(session_id):
        raise HTTPException(
            status_code=404, detail=f"没有编号为 {session_id} 的归因会话"
        )

    async def frames() -> AsyncIterator[str]:
        # 先给浏览器一个重连间隔：断线后 3 秒自动重连，并带上 Last-Event-ID
        yield f"retry: {RETRY_MS}\n\n"
        try:
            async for frame in iter_sse_frames(
                bus,
                session_id,
                last_event_id=resume,
                wait_timeout=DEFAULT_WAIT_TIMEOUT,
                heartbeat_seconds=DEFAULT_HEARTBEAT_SECONDS,
            ):
                if await request.is_disconnected():
                    # 客户端已经走了：安静收尾（iter_sse_frames 的 finally 会退订）
                    return
                yield frame
        except asyncio.CancelledError:
            # 客户端断连触发的取消：正常收尾，往上抛让 ASGI 服务器处理
            raise
        except Exception as exc:  # noqa: BLE001 - 一条流挂掉不能带倒服务
            yield _error_frame(session_id, exc)

    return StreamingResponse(
        frames(),
        media_type=SSE_MEDIA_TYPE,
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            # 反向代理别缓冲，否则事件攒着一起到，界面就不是实时的了
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# 最小应用（测试与挂载用）
# ---------------------------------------------------------------------------


def create_sse_app(
    bus: EventBus,
    *,
    session_lookup: Optional[Callable[[str], bool]] = None,
) -> FastAPI:
    """只挂 SSE 路由的最小应用。

    常驻服务（任务 13）会把同一个路由连同 ``/healthcheck``、CORS 与静态页
    一起挂到一个 app 上；这里给的是**同一条路由**的最小可跑版本，
    供接口一致性测试与「先连上再触发」的场景验证。
    """
    app = FastAPI(title="住院费用解释系统 · 步骤事件流", version="0.1.0")
    app.state.event_bus = bus
    if session_lookup is not None:
        app.state.session_lookup = session_lookup
    app.include_router(router)
    return app


__all__ = [
    "API_PREFIX",
    "DEFAULT_HEARTBEAT_SECONDS",
    "DEFAULT_WAIT_TIMEOUT",
    "RETRY_MS",
    "SSE_MEDIA_TYPE",
    "create_sse_app",
    "get_event_bus",
    "router",
    "stream_attribution_events",
]
