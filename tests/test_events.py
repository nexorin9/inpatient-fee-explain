"""步骤事件流 → SSE 的验收测试。

覆盖任务书要求的三组断言：

1. **五步事件顺序** —— 五步按「绑定 → 执行匹配 → 片段召回 → 勾稽内涵 →
   退费建议」的固定顺序推进，每步先 ``running`` 后 ``succeeded``，
   客户端从 SSE 端点收到的顺序与之一致；
2. **异常转 error 事件且流不断** —— 某一步抛异常时推一条 ``event: error``，
   **后续步骤照常推**，最后仍有会话终态事件（流没被掐断）；
3. **断线重连补发** —— 客户端带 ``Last-Event-ID`` 回来，只补发断线期间
   的事件（id 更大的那些），**不重跑归因**、不重复推。

另加端点行为：响应类型是 ``text/event-stream``、逐事件推送、客户端断连
不炸服务端（订阅者退订）、会话不存在明确 404、续传起点非法明确 400、
明文住院号不落盘。

**为什么用真的 uvicorn 服务而不是进程内测试客户端**：进程内测试客户端会
把整个响应缓冲到应用跑完才交给客户端 —— 而 SSE 的价值就在于「边跑边推」，
缓冲了就测不到实时推送，也测不到客户端中途走人。所以这里起一个真的
本地服务，用真连接验实时推送与断连。
"""

from __future__ import annotations

import contextlib
import json
import socket
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import httpx
import pytest
import uvicorn

from inpatient_fee_explain.adapters.dropfile import read_sample_workbook
from inpatient_fee_explain.web.sse import (
    RETRY_MS,
    SSE_MEDIA_TYPE,
    create_sse_app,
)
from inpatient_fee_explain.workflow.events import (
    EVENT_ERROR,
    EVENT_SESSION,
    EVENT_STEP,
    STATUS_FAILED,
    STATUS_RUNNING,
    STATUS_SUCCEEDED,
    EventBus,
)
from inpatient_fee_explain.workflow.session import (
    SESSION_COMPLETED,
    SESSION_PARTIAL,
    AttributionSession,
    WorkflowStore,
)
from inpatient_fee_explain.workflow.steps import (
    STEP_BIND,
    STEP_EXECUTION,
    STEP_SEQUENCE,
    TOOL_BIND,
    AttributionData,
    build_default_catalog,
)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "admission_A.xlsx"
ADMISSION_NO = "ZY20260312001"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture()
def bundle():
    """真实形态的投递文件（费用明细 / 医嘱 / 护理执行 / 病历文书四个 sheet）。"""
    return read_sample_workbook(FIXTURE)


@pytest.fixture()
def data(bundle):
    """一次归因需要的输入。"""
    return AttributionData(
        admission_no=ADMISSION_NO,
        fee_lines=list(bundle.fee_lines),
        orders=list(bundle.orders),
        executions=list(bundle.executions),
        notes=list(bundle.notes),
        admission=None,
    )


@pytest.fixture()
def bus(tmp_path):
    """事件总线（事件落文件库，方便查落盘内容）。"""
    instance = EventBus(db_path=str(tmp_path / "events.sqlite3"))
    yield instance
    instance.close()


@pytest.fixture()
def server(bus):
    """真的起一个本地服务（只挂 SSE 路由）。"""
    with _live_server(create_sse_app(bus)) as base_url:
        yield base_url


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextlib.contextmanager
def _live_server(app: Any) -> Iterator[str]:
    """起一个真的 uvicorn 服务，退出时收摊。"""
    port = _free_port()
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        lifespan="off",
        timeout_graceful_shutdown=3,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 20
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.02)
    if not server.started:
        server.should_exit = True
        raise RuntimeError("本地服务没能在 20 秒内起起来")

    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=20)


def _run_session(bus: EventBus, data: AttributionData, *, catalog: Any = None):
    """跑一次完整归因（五步），返回会话与结果。"""
    store = WorkflowStore(":memory:")
    session = AttributionSession.create(
        store,
        admission_no=data.admission_no,
        actor="收费员张三",
        catalog=catalog,
        bus=bus,
    )
    result = session.run(data)
    return session, result


def _failing_catalog(failing_step: str = STEP_EXECUTION):
    """把某一步换成「一跑就炸」的处理函数（验单步失败不中断）。"""

    def boom(payload):
        raise RuntimeError("护理执行记录取不到（模拟数据源故障）")

    return build_default_catalog(overrides={failing_step: boom})


# ---------------------------------------------------------------------------
# SSE 帧解析
# ---------------------------------------------------------------------------


def parse_sse(text: str) -> List[Dict[str, Any]]:
    """把 SSE 文本解析成事件列表（``id`` / ``event`` / ``data``）。"""
    events: List[Dict[str, Any]] = []
    for block in text.split("\n\n"):
        block = block.strip("\n")
        if not block or block.lstrip().startswith(":"):
            continue  # 心跳注释帧
        event_id: Optional[int] = None
        name = "message"
        data: Optional[Dict[str, Any]] = None
        for line in block.splitlines():
            if line.startswith("id:"):
                event_id = int(line[3:].strip())
            elif line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:"):
                data = json.loads(line[5:].strip())
        if data is None:
            continue  # retry 帧之类，没有 data
        events.append({"id": event_id, "event": name, "data": data})
    return events


def _read_all(
    client: httpx.Client, url: str, *, headers: Optional[Dict[str, str]] = None
):
    """读完整条 SSE 流，返回 (原始文本, 解析后的事件列表, 响应头)。"""
    with client.stream("GET", url, headers=headers or {}) as response:
        assert response.status_code == 200, f"期望 200，实际 {response.status_code}"
        body = "".join(response.iter_text())
        return body, parse_sse(body), dict(response.headers)


def _step_events(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """挑出步骤事件（去掉会话终态事件与错误事件）。"""
    return [item for item in events if item["event"] == EVENT_STEP]


def _dedup_steps(events: List[Dict[str, Any]]) -> List[str]:
    """按出现顺序去重相邻重复的步骤名 —— 五步各推两条（running + succeeded）。

    同时吃两种形态：库里的事件字典（``step`` 在顶层）与 SSE 解析结果
    （``step`` 在 ``data`` 里）。
    """
    order: List[str] = []
    for item in events:
        body = item.get("data")
        if not isinstance(body, dict):
            body = item
        step = body.get("step", "")
        if not order or order[-1] != step:
            order.append(step)
    return order


# ---------------------------------------------------------------------------
# 一 · 五步事件顺序
# ---------------------------------------------------------------------------


def test_five_steps_publish_events_in_fixed_order(bus, data):
    """五步按固定顺序推进，每步先 running 后 succeeded，最后一条是会话终态。"""
    _session, result = _run_session(bus, data)
    assert result.status == SESSION_COMPLETED

    events = bus.store.all_for(result.session_id)
    assert events, "一次归因至少要留下事件"

    step_events = [event for event in events if event.event == EVENT_STEP]
    assert _dedup_steps([event.as_dict() for event in step_events]) == list(STEP_SEQUENCE)

    # 每一步都是先 running 再 succeeded
    for step in STEP_SEQUENCE:
        statuses = [event.status for event in step_events if event.step == step]
        assert statuses == [STATUS_RUNNING, STATUS_SUCCEEDED], (
            f"步骤 {step} 的事件状态不对：{statuses}"
        )

    # 最后一条是会话终态事件
    assert events[-1].event == EVENT_SESSION
    assert events[-1].status == SESSION_COMPLETED
    assert events[-1].is_terminal is True


def test_sse_client_receives_five_steps_in_order(bus, data, server):
    """SSE 客户端收到的顺序与五步顺序一致（这是界面刷新顺序的依据）。"""
    _session, result = _run_session(bus, data)
    with httpx.Client(base_url=server, timeout=30) as client:
        _body, events, headers = _read_all(
            client, f"/api/v1/attribution/{result.session_id}/events"
        )

    assert headers["content-type"].startswith(SSE_MEDIA_TYPE)
    step_events = _step_events(events)
    assert _dedup_steps(step_events) == list(STEP_SEQUENCE)
    assert step_events[0]["data"]["status"] == STATUS_RUNNING
    assert events[-1]["event"] == EVENT_SESSION


def test_sse_stream_pushes_events_live_while_workflow_runs(bus, data, server):
    """先连上再触发：归因跑起来的事件是**实时推**过来的，不是一次性补发。"""
    with httpx.Client(base_url=server, timeout=30) as client:
        with client.stream("GET", "/api/v1/attribution/live-session/events") as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith(SSE_MEDIA_TYPE)

            # 触发归因（同步跑，跑完事件就推过去了）
            store = WorkflowStore(":memory:")
            session = AttributionSession.create(
                store,
                admission_no=data.admission_no,
                actor="收费员张三",
                session_id="live-session",
                bus=bus,
            )
            session.run(data)

            body = "".join(response.iter_text())

    events = parse_sse(body)
    assert _dedup_steps(_step_events(events)) == list(STEP_SEQUENCE)
    assert events[-1]["event"] == EVENT_SESSION
    assert events[-1]["data"]["status"] == SESSION_COMPLETED


# ---------------------------------------------------------------------------
# 二 · 异常转 error 事件且流不断
# ---------------------------------------------------------------------------


def test_failed_step_emits_error_event_and_later_steps_still_run(bus, data):
    """某一步抛异常 → 推 error 事件；后续步骤照常跑，流不断。"""
    catalog = _failing_catalog(STEP_EXECUTION)
    _session, result = _run_session(bus, data, catalog=catalog)

    assert result.status == SESSION_PARTIAL
    assert STEP_EXECUTION in result.failed_steps

    events = bus.store.all_for(result.session_id)
    error_events = [event for event in events if event.event == EVENT_ERROR]
    assert len(error_events) == 1
    error = error_events[0]
    assert error.step == STEP_EXECUTION
    assert error.status == STATUS_FAILED
    assert "护理执行记录取不到" in error.payload["message"]
    assert error.payload["retryable"] is False

    # 关键：出错的那一步**之后**的事件照样有（流没被掐断）
    tail = [
        event
        for event in events
        if event.event == EVENT_STEP and event.step in STEP_SEQUENCE[2:]
    ]
    assert tail, "出错之后的步骤也要继续推事件"
    assert STEP_SEQUENCE[2] in {event.step for event in tail}
    assert STEP_SEQUENCE[-1] in {event.step for event in tail}

    # 会话仍有终态事件
    assert events[-1].event == EVENT_SESSION
    assert events[-1].status == SESSION_PARTIAL


def test_sse_client_gets_error_event_and_stream_keeps_going(bus, data, server):
    """SSE 客户端先收到 error 事件，随后仍收到后续步骤与终态事件。"""
    catalog = _failing_catalog(STEP_EXECUTION)
    _session, result = _run_session(bus, data, catalog=catalog)

    with httpx.Client(base_url=server, timeout=30) as client:
        _body, events, _headers = _read_all(
            client, f"/api/v1/attribution/{result.session_id}/events"
        )

    error_frames = [item for item in events if item["event"] == EVENT_ERROR]
    assert len(error_frames) == 1
    assert error_frames[0]["data"]["payload"]["step"] == STEP_EXECUTION
    assert "护理执行记录取不到" in error_frames[0]["data"]["payload"]["message"]

    # error 之后还有事件 —— 流没断
    index = events.index(error_frames[0])
    assert index < len(events) - 1, "error 之后还得有事件（流不能被掐断）"
    after = events[index + 1 :]
    assert any(item["event"] == EVENT_STEP for item in after)
    assert after[-1]["event"] == EVENT_SESSION


def test_error_event_payload_carries_step_and_message(bus):
    """错误事件字典的字段：event / step / status / payload。"""
    event = bus.publish_error(
        "sess-err",
        STEP_EXECUTION,
        error_type="DATA_SOURCE_UNAVAILABLE",
        message="护理执行记录取不到",
        retryable=True,
    )
    payload = event.as_dict()
    assert payload["event"] == EVENT_ERROR
    assert payload["step"] == STEP_EXECUTION
    assert payload["status"] == STATUS_FAILED
    assert payload["payload"]["error_type"] == "DATA_SOURCE_UNAVAILABLE"
    assert payload["payload"]["message"] == "护理执行记录取不到"
    assert payload["payload"]["retryable"] is True
    assert payload["id"] > 0


# ---------------------------------------------------------------------------
# 三 · 断线重连补发
# ---------------------------------------------------------------------------


def test_reconnect_with_last_event_id_only_replays_newer_events(bus, data, server):
    """带 Last-Event-ID 回来：只补发 id 更大的那些，不重复推、不重跑归因。"""
    _session, result = _run_session(bus, data)
    all_events = bus.store.all_for(result.session_id)
    assert len(all_events) >= 10

    cut = all_events[3].event_id
    with httpx.Client(base_url=server, timeout=30) as client:
        _body, events, _headers = _read_all(
            client,
            f"/api/v1/attribution/{result.session_id}/events",
            headers={"Last-Event-ID": str(cut)},
        )

    assert events, "重连后至少要补发剩下的事件"
    assert all(item["id"] > cut for item in events), "补发的必须是断线之后的事件"
    assert events[0]["id"] == cut + 1
    assert len(events) == len(all_events) - 4  # 前面 4 条已经在断线前收过了
    assert events[-1]["event"] == EVENT_SESSION


def test_resume_by_query_param_matches_header(bus, data, server):
    """查询参数 last_event_id 与 Last-Event-ID 头等价。"""
    _session, result = _run_session(bus, data)
    all_events = bus.store.all_for(result.session_id)
    cut = all_events[2].event_id

    with httpx.Client(base_url=server, timeout=30) as client:
        _b1, by_query, _h1 = _read_all(
            client, f"/api/v1/attribution/{result.session_id}/events?last_event_id={cut}"
        )
        _b2, by_header, _h2 = _read_all(
            client,
            f"/api/v1/attribution/{result.session_id}/events",
            headers={"Last-Event-ID": str(cut)},
        )

    assert [item["id"] for item in by_query] == [item["id"] for item in by_header]


def test_last_event_id_header_wins_over_query_param(bus, data, server):
    """头里的续传起点优先于查询参数（浏览器重连时带的是头）。"""
    _session, result = _run_session(bus, data)
    all_events = bus.store.all_for(result.session_id)
    cut = all_events[2].event_id

    with httpx.Client(base_url=server, timeout=30) as client:
        _body, events, _headers = _read_all(
            client,
            f"/api/v1/attribution/{result.session_id}/events?last_event_id=0",
            headers={"Last-Event-ID": str(cut)},
        )

    assert events[0]["id"] == cut + 1


def test_resume_from_zero_replays_everything(bus, data, server):
    """从头连（Last-Event-ID=0）：全部事件补发一遍，顺序不变。"""
    _session, result = _run_session(bus, data)
    stored = bus.store.all_for(result.session_id)

    with httpx.Client(base_url=server, timeout=30) as client:
        _body, events, _headers = _read_all(
            client,
            f"/api/v1/attribution/{result.session_id}/events",
            headers={"Last-Event-ID": "0"},
        )

    assert [item["id"] for item in events] == [event.event_id for event in stored]


def test_events_survive_bus_restart(bus, data, tmp_path):
    """事件落库：进程重启（换一条总线连同一个库）后仍能补发。"""
    db_path = str(tmp_path / "events.sqlite3")
    first = EventBus(db_path=db_path)
    try:
        _session, result = _run_session(first, data)
        stored = first.store.all_for(result.session_id)
    finally:
        first.close()

    second = EventBus(db_path=db_path)
    try:
        with _live_server(create_sse_app(second)) as base_url:
            with httpx.Client(base_url=base_url, timeout=30) as client:
                _body, events, _headers = _read_all(
                    client,
                    f"/api/v1/attribution/{result.session_id}/events",
                    headers={"Last-Event-ID": str(stored[1].event_id)},
                )
        assert [item["id"] for item in events] == [
            event.event_id for event in stored[2:]
        ]
    finally:
        second.close()


# ---------------------------------------------------------------------------
# 四 · 端点行为
# ---------------------------------------------------------------------------


def test_sse_response_is_event_stream_with_no_cache(bus, server):
    """响应类型是 text/event-stream，且明确不许缓存与代理缓冲。"""
    with httpx.Client(base_url=server, timeout=30) as client:
        with client.stream("GET", "/api/v1/attribution/none/events") as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith(SSE_MEDIA_TYPE)
            assert "no-cache" in response.headers["cache-control"]
            assert response.headers["x-accel-buffering"] == "no"


def test_stream_sends_retry_hint_for_auto_reconnect(bus, data, server):
    """流开头给一个 retry 值 —— 浏览器据此自动重连并带上 Last-Event-ID。"""
    _session, result = _run_session(bus, data)
    with httpx.Client(base_url=server, timeout=30) as client:
        body, _events, _headers = _read_all(
            client, f"/api/v1/attribution/{result.session_id}/events"
        )
    assert body.startswith(f"retry: {RETRY_MS}\n\n")


def test_client_disconnect_does_not_break_server(bus, server):
    """客户端中途断开：服务端安静收尾（退订），不炸、不留订阅者。"""
    # 一个只有事件、没有终态的会话：流会一直开着，客户端随时可能走人
    bus.publish("sess-open", STEP_BIND, STATUS_RUNNING, {"tool_name": TOOL_BIND})

    with httpx.Client(base_url=server, timeout=30) as client:
        with client.stream("GET", "/api/v1/attribution/sess-open/events") as response:
            assert response.status_code == 200
            for _line in response.iter_lines():
                break  # 读到第一帧就走人

    # 断开后订阅者应被清掉（否则订阅者越攒越多）
    deadline = time.monotonic() + 10.0
    while bus.subscriber_count("sess-open") and time.monotonic() < deadline:
        time.sleep(0.05)
    assert bus.subscriber_count("sess-open") == 0

    # 服务端还活着：再连一次照样能收到事件
    with httpx.Client(base_url=server, timeout=30) as client:
        with client.stream("GET", "/api/v1/attribution/sess-open/events") as response:
            assert response.status_code == 200
            lines = []
            for line in response.iter_lines():
                lines.append(line)
                if "event: step" in line or len(lines) >= 10:
                    break
    assert any("event: step" in line for line in lines)


def test_unknown_session_is_rejected_with_404(bus):
    """会话不存在：明确 404，不让人对着空流干等。"""
    known = {"sess-known"}

    def lookup(session_id: str) -> bool:
        return session_id in known

    with _live_server(create_sse_app(bus, session_lookup=lookup)) as base_url:
        with httpx.Client(base_url=base_url, timeout=30) as client:
            response = client.get("/api/v1/attribution/sess-unknown/events")
    assert response.status_code == 404
    assert "sess-unknown" in response.json()["detail"]


def test_invalid_last_event_id_is_rejected_with_400(bus, server):
    """续传起点不是整数：明确 400，不猜（猜错会静默漏事件或重复推）。"""
    with httpx.Client(base_url=server, timeout=30) as client:
        response = client.get(
            "/api/v1/attribution/sess-x/events", headers={"Last-Event-ID": "abc"}
        )
    assert response.status_code == 400
    assert "Last-Event-ID" in response.json()["detail"]


def test_plaintext_admission_no_never_reaches_the_event_store(bus, data):
    """明文住院号不落盘：事件里只有加盐 HMAC。"""
    _session, result = _run_session(bus, data)
    db_bytes = Path(bus.store.db_path).read_bytes()
    assert ADMISSION_NO.encode("utf-8") not in db_bytes
    assert ADMISSION_NO not in str(bus.store.all_for(result.session_id))


def test_event_ids_are_monotonic_within_session(bus, data):
    """事件 id 在会话内单调递增 —— 客户端记住最后一个就能续传。"""
    _session, result = _run_session(bus, data)
    ids = [event.event_id for event in bus.store.all_for(result.session_id)]
    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)
