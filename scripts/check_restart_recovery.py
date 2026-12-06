#!/usr/bin/env python3
"""跨重启恢复核对：真停一次服务，再用同一个数据目录起回来（任务 43）。

为什么要单独核对
----------------
单测里的「跨重启」是换一个 ``WorkflowStore`` 实例连同一个库；这里是**真把
uvicorn 进程停掉再起一遍** —— 数据目录、SQLite 句柄、事件表、索引全走一遍
真实的启停路径，才能证明收费员关了浏览器、信息科重启了服务之后，
会话状态与依据卡还在。

跑法::

    python3 scripts/check_restart_recovery.py

退出码 0 = 重启前后会话状态与依据卡一致；非 0 = 打印差在哪。
"""

from __future__ import annotations

import json
import shutil
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from inpatient_fee_explain.serve import AppContext, Settings, create_app  # noqa: E402
from inpatient_fee_explain.web.sse import API_PREFIX  # noqa: E402

FIXTURES = PROJECT_ROOT / "tests" / "fixtures"
ADMISSION_NO = "ZY20260312001"
ROLE = "财务科"
DATA_DIR = PROJECT_ROOT / "out" / "restart-check"

TERMINAL = {"completed", "partial", "failed"}


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _start() -> Any:
    import uvicorn

    env = {
        "FEE_INDEX_SALT": "restart-check-salt",
        "FEE_DROP_DIR": str(FIXTURES),
        "FEE_POLICY_FILE": str(
            PROJECT_ROOT / "src" / "inpatient_fee_explain" / "config" / "policy.json"
        ),
    }
    settings = Settings.from_env(env, data_dir=DATA_DIR, drop_dir=FIXTURES)
    app = create_app(settings=settings, context=AppContext(settings))
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError("服务没有起来")
    return server, thread, f"http://127.0.0.1:{port}"


def _stop(server: Any, thread: Any) -> None:
    server.should_exit = True
    thread.join(timeout=10)


def _wait_complete(client: Any, session_id: str) -> Dict[str, Any]:
    deadline = time.monotonic() + 30
    state: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        state = client.get(f"{API_PREFIX}/attribution/{session_id}").json()
        if str(state.get("status", "")) in TERMINAL:
            return state
        time.sleep(0.02)
    raise RuntimeError(f"会话 {session_id} 没有跑完：{state.get('status')}")


def main() -> int:
    import httpx

    if DATA_DIR.exists():
        shutil.rmtree(DATA_DIR)
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    server, thread, base = _start()
    try:
        with httpx.Client(base_url=base, timeout=30.0) as client:
            created = client.post(
                f"{API_PREFIX}/attribution",
                json={"admission_no": ADMISSION_NO, "role": ROLE, "actor": "restart-check"},
            )
            created.raise_for_status()
            session_id = created.json()["session_id"]
            before_state = _wait_complete(client, session_id)
            before_evidence = client.get(
                f"{API_PREFIX}/attribution/{session_id}/evidence"
            ).json()
    finally:
        _stop(server, thread)

    # 进程停掉，再用同一个数据目录起回来
    server, thread, base = _start()
    try:
        with httpx.Client(base_url=base, timeout=30.0) as client:
            after_state = client.get(f"{API_PREFIX}/attribution/{session_id}").json()
            after_evidence = client.get(
                f"{API_PREFIX}/attribution/{session_id}/evidence"
            ).json()
            health = client.get("/healthcheck")
    finally:
        _stop(server, thread)

    before_cards = before_evidence.get("cards") or []
    after_cards = after_evidence.get("cards") or []
    before_steps = [step.get("step") for step in before_state.get("steps", [])]
    after_steps = [step.get("step") for step in after_state.get("steps", [])]

    checks = {
        "会话号一致": before_state.get("session_id") == after_state.get("session_id"),
        "五步顺序一致": before_steps == after_steps and len(after_steps) == 5,
        "会话状态一致": before_state.get("status") == after_state.get("status"),
        "依据卡条数一致": len(before_cards) == len(after_cards) and bool(after_cards),
        "依据卡出处一致": [
            card.get("fee_source_row_ref") for card in before_cards
        ] == [card.get("fee_source_row_ref") for card in after_cards],
        "健康检查可用": health.status_code == 200,
    }
    report = {
        "session_id": session_id,
        "status": after_state.get("status"),
        "cards": len(after_cards),
        "steps": after_steps,
        "checks": checks,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
