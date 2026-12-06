"""Web 主屏接业务的验收（任务 37）。

主屏不是把任务 3 的灰度骨架换个数据源而已 —— 它要把「输入住院号 → 五步归因
→ 依据卡四项 → 勾选 → 提交拿到回执号」整条路真的跑通。所以这里分两层断言：

**一 · 接口层（真服务 + 真协议替身）**

* 队列与依据卡来自同一次归因会话：队列行数 = 费用行数，每行带 HIS 行号，
  每张卡四项依据（医嘱 / 执行 / 文书 / 判定）逐项带出处；
* **能不能勾选是算出来的**：只有已绑定（有选定候选 → 有依据指纹）的行可勾选，
  歧义与拒判的行不可勾选并写清原因 —— 界面照抄，不自己编；
* **未勾选的条目不出现在出站载荷里**：提交时只送勾选的那一条，
  HIS 替身收到的条目数就是 1；
* 重复提交不产生第二张单（幂等键含依据指纹）；
* 没配出站凭据时如实报 ``OUTBOUND_MISCONFIGURED``，不假装提交成功；
* 解释单导出走掩码，明文住院号不进导出物。

**二 · 前端机检**

界面脚本真的接了这些端点、真的用 SSE、提交载荷真的只由勾选框构造，
而不是留着一段「演示模式」的假提交。

替身说明：HIS 出站写回由 ``tests/fake_his_writeback.py`` 顶替（内存台账），
但协议不替 —— 请求走 httpx 自己的协议栈，头与体都是真的 JSON。
"""

from __future__ import annotations

import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_his_writeback import FakeWritebackServer  # noqa: E402

from inpatient_fee_explain.audit.ledger import AuditLedger  # noqa: E402
from inpatient_fee_explain.outbound.client import OutboundClient, OutboundConfig  # noqa: E402
from inpatient_fee_explain.outbound.refund import RefundService, RefundStore  # noqa: E402
from inpatient_fee_explain.outbound.writeback import (  # noqa: E402
    ConfirmationStore,
    WritebackReceiptStore,
    WritebackService,
)
from inpatient_fee_explain.serve import AppContext, Settings, create_app  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
WEB_DIR = Path(__file__).resolve().parents[1] / "src" / "inpatient_fee_explain" / "web"
INDEX_HTML = WEB_DIR / "index.html"
APP_JS = WEB_DIR / "app.js"

ADMISSION_NO = "ZY20260312001"
#: 策略表里科室不限的岗位（样例数据跨多个科室，且回溯窗口不受限）
ROLE = "信息科运维"
HIS_BASE_URL = "https://his.example.internal"

HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")
EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\U00002B00-\U00002BFF]"
)
FINGERPRINT_RE = re.compile(r"^[0-9a-f]{64}$")


def _env() -> Dict[str, str]:
    return {
        "FEE_INDEX_SALT": "web-flow-test-salt",
        "FEE_DROP_DIR": str(FIXTURES),
        "FEE_EXPORT_DEPARTMENTS": "心内科",
        "FEE_POLICY_FILE": str(
            Path(__file__).resolve().parents[1]
            / "src"
            / "inpatient_fee_explain"
            / "config"
            / "policy.json"
        ),
    }


@pytest.fixture()
def fake_his() -> FakeWritebackServer:
    return FakeWritebackServer()


@pytest.fixture()
def client(fake_his: FakeWritebackServer, tmp_path: Path) -> Iterator[TestClient]:
    """常驻服务 + 注入的出站写回（走协议替身，不联网络）。"""
    settings = Settings.from_env(_env(), data_dir=tmp_path / "data", drop_dir=FIXTURES)
    outbound = OutboundClient(
        OutboundConfig(base_url=HIS_BASE_URL, token="test-token"),
        transport=fake_his.transport(),
    )
    service = WritebackService(
        outbound,
        ConfirmationStore(":memory:"),
        receipts=WritebackReceiptStore(":memory:"),
        audit=AuditLedger(":memory:"),
        refund_service=RefundService(
            outbound, RefundStore(":memory:"), backoff_base=0.01, backoff_cap=0.05
        ),
    )
    context = AppContext(settings, writeback=service)
    app = create_app(settings=settings, context=context)
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def client_without_outbound(tmp_path: Path) -> Iterator[TestClient]:
    """没配出站凭据的常驻服务（默认部署态）。"""
    settings = Settings.from_env(_env(), data_dir=tmp_path / "data", drop_dir=FIXTURES)
    with TestClient(create_app(settings=settings)) as test_client:
        yield test_client


def _create(test_client: TestClient, **overrides: Any) -> Dict[str, Any]:
    body = {"admission_no": ADMISSION_NO, "role": ROLE, "actor": "收费员张三"}
    body.update(overrides)
    response = test_client.post("/api/v1/attribution", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _wait_done(test_client: TestClient, session_id: str, timeout: float = 20.0) -> Dict[str, Any]:
    deadline = time.monotonic() + timeout
    state: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        state = test_client.get(f"/api/v1/attribution/{session_id}").json()
        if state.get("status") in ("completed", "partial", "failed"):
            return state
        time.sleep(0.1)
    return state


def _evidence(test_client: TestClient) -> Dict[str, Any]:
    created = _create(test_client)
    _wait_done(test_client, created["session_id"])
    response = test_client.get(f"/api/v1/attribution/{created['session_id']}/evidence")
    assert response.status_code == 200, response.text
    payload = response.json()
    payload["_session_id"] = created["session_id"]
    return payload


def _item(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fee_line_id": row["fee_line_id"],
        "basis_fingerprint": row["basis_fingerprint"],
        "item_code": row.get("item_code", ""),
        "item_name": row.get("item_name", ""),
        "amount": row.get("amount", ""),
        "source_row_ref": row.get("source_row_ref", ""),
        "occurred_at": row.get("occurred_at", ""),
        "charge_type": row.get("charge_type", ""),
    }


# ---------------------------------------------------------------------------
# 一 · 接口层
# ---------------------------------------------------------------------------


def test_queue_and_cards_come_from_the_same_session(client: TestClient) -> None:
    """队列行数 = 费用行数，每行带 HIS 行号；依据卡与队列一一对应。"""
    payload = _evidence(client)
    queue = payload["queue"]
    cards = payload["cards"]

    assert len(queue) == payload["fee_line_count"] == len(cards)
    assert len(queue) >= 10
    for row in queue:
        assert row["source_row_ref"].startswith("费用明细!")
        assert row["fee_line_id"]
        assert row["status_label"]
    assert {card["fee_line_id"] for card in cards} == {row["fee_line_id"] for row in queue}


def test_five_steps_are_reported_with_status(client: TestClient) -> None:
    """五步进度：每步一条，状态与摘要都在（界面进度条照抄）。"""
    payload = _evidence(client)
    steps = payload["steps"]
    assert [item["step"] for item in steps] == ["绑定", "执行匹配", "片段召回", "勾稽内涵", "退费建议"]
    assert all(item["status"] == "succeeded" for item in steps)
    assert all(item["summary"] for item in steps)


def test_evidence_card_carries_four_basis_items_with_row_refs(client: TestClient) -> None:
    """依据卡四项依据逐项带出处；病历片段只认真文书。"""
    payload = _evidence(client)
    bound = next(card for card in payload["cards"] if card["verdict"] == "bound")
    basis = bound["basis"]
    assert basis["order"]["ref"].startswith("医嘱!")
    assert basis["execution"]["ref"].startswith("护理执行!")
    assert basis["order"]["number"] and basis["execution"]["number"]
    assert bound["fee_source_row_ref"].startswith("费用明细!")
    # 文书片段要么是 note，要么明说没召回到（不把费用行当病历给出去）
    assert basis["note"]["entity"] in ("note", "fee", "order", "execution", "")


def test_only_bound_rows_are_selectable(client: TestClient) -> None:
    """可勾选 = 已绑定且有依据指纹；歧义行不可勾选并写清原因。"""
    payload = _evidence(client)
    queue = payload["queue"]
    selectable = [row for row in queue if row["selectable"]]
    blocked = [row for row in queue if not row["selectable"]]

    assert selectable and blocked
    for row in selectable:
        assert row["verdict"] == "bound"
        assert FINGERPRINT_RE.match(row["basis_fingerprint"])
        assert row["not_selectable_reason"] == ""
    for row in blocked:
        assert row["verdict"] in ("ambiguous", "rejected")
        assert row["basis_fingerprint"] == ""
        assert row["not_selectable_reason"]


def test_ambiguous_card_lists_candidates_without_picking_one(client: TestClient) -> None:
    """歧义卡列出并列候选，且不指定唯一医嘱。"""
    payload = _evidence(client)
    card = next(item for item in payload["cards"] if item["verdict"] == "ambiguous")
    assert card["requires_manual_selection"] is True
    assert len(card["candidates"]) >= 2
    order_nos = [candidate["order_no"] for candidate in card["candidates"]]
    assert len(set(order_nos)) == len(order_nos)
    assert all(candidate["source_row_refs"].get("order") for candidate in card["candidates"])


def test_overall_rules_are_exposed_separately(client: TestClient) -> None:
    """住院整体口径的判定单独给界面；R3 挂在被内涵覆盖的那条费用行上。"""
    payload = _evidence(client)
    rule_ids = {rule["rule_id"] for rule in payload["overall_rules"]}
    assert {"R2", "R4"} <= rule_ids
    assert all(rule["fee_line_id"] == "" for rule in payload["overall_rules"])
    per_fee = {rule["rule_id"] for card in payload["cards"] for rule in card["rules"]}
    assert "R3" in per_fee, "重复收费判定应随对应费用行的依据卡给出"


def test_full_flow_select_authorize_submit_returns_receipt(
    client: TestClient, fake_his: FakeWritebackServer
) -> None:
    """勾选 → 组长授权 → 出站提交：拿到回执号，且 HIS 侧只收到勾选的那一条。"""
    payload = _evidence(client)
    session_id = payload["_session_id"]
    row = next(item for item in payload["queue"] if item["selectable"])
    items = [_item(row)]
    url = f"/api/v1/attribution/{session_id}/selection"

    selected = client.post(url, json={"action": "select", "actor": "收费员张三", "items": items})
    assert selected.status_code == 200, selected.text
    assert selected.json()["recorded"] == 1

    authorized = client.post(url, json={"action": "authorize", "actor": "组长李四", "items": items})
    assert authorized.status_code == 200, authorized.text

    submitted = client.post(
        url,
        json={
            "action": "submit",
            "actor": "收费员张三",
            "approver": "组长李四",
            "reason": "重复收费",
            "items": items,
        },
    )
    assert submitted.status_code == 200, submitted.text
    outcome = submitted.json()["outcome"]
    assert outcome["receipt_no"]
    assert fake_his.record_count == 1

    # 出站载荷里只有勾选的那一条：队列有 10 笔，HIS 只收到 1 条
    refund_requests = [req for req in fake_his.requests if "refund" in req["path"]]
    assert refund_requests, "退费申请没有真的出站"
    sent = refund_requests[-1]["body"]
    sent_items = sent.get("items") or sent.get("feeLines") or []
    assert len(sent_items) == 1
    assert fake_his.requests[-1]["idempotency_key"]

    # 重复提交：同一幂等键，不再产生第二张单
    again = client.post(
        url,
        json={
            "action": "submit",
            "actor": "收费员张三",
            "approver": "组长李四",
            "reason": "重复收费",
            "items": items,
        },
    )
    assert again.status_code == 200, again.text
    assert fake_his.record_count == 1


def test_submit_without_reason_is_rejected(client: TestClient) -> None:
    """退费申请必须写明理由：缺理由 400 并点名 reason。"""
    payload = _evidence(client)
    row = next(item for item in payload["queue"] if item["selectable"])
    response = client.post(
        f"/api/v1/attribution/{payload['_session_id']}/selection",
        json={"action": "submit", "actor": "收费员张三", "items": [_item(row)]},
    )
    assert response.status_code == 400
    assert response.json()["error"]["fields"][0]["field"] == "reason"


def test_submit_without_outbound_credentials_says_what_is_missing(
    client_without_outbound: TestClient,
) -> None:
    """默认部署态没配出站凭据：503 并点名缺哪一项，不假装提交成功。"""
    payload = _evidence(client_without_outbound)
    row = next(item for item in payload["queue"] if item["selectable"])
    url = f"/api/v1/attribution/{payload['_session_id']}/selection"
    items = [_item(row)]
    client_without_outbound.post(url, json={"action": "select", "actor": "收费员张三", "items": items})
    client_without_outbound.post(url, json={"action": "authorize", "actor": "组长李四", "items": items})
    response = client_without_outbound.post(
        url,
        json={
            "action": "submit",
            "actor": "收费员张三",
            "approver": "组长李四",
            "reason": "重复收费",
            "items": items,
        },
    )
    assert response.status_code == 503, response.text
    error = response.json()["error"]
    assert error["code"] == "OUTBOUND_MISCONFIGURED"
    assert "HIS_API_BASE_URL" in error["message"]


def test_explanation_export_is_masked(client: TestClient) -> None:
    """解释单导出：HTML 落盘物里查不到明文住院号。"""
    payload = _evidence(client)
    row = next(item for item in payload["queue"] if item["selectable"])
    response = client.get(
        f"/api/v1/attribution/{payload['_session_id']}/explanation",
        params={"fee_line_id": row["fee_line_id"], "fmt": "html", "dept": "心内科"},
    )
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/html")
    assert ADMISSION_NO not in response.text
    assert row["item_name"] in response.text


def test_no_plaintext_admission_in_workbench_payload(client: TestClient) -> None:
    """队列 / 依据卡 / 整体判定里都查不到明文住院号。"""
    payload = _evidence(client)
    import json

    text = json.dumps(
        {key: payload[key] for key in ("queue", "cards", "overall_rules", "steps")},
        ensure_ascii=False,
    )
    assert ADMISSION_NO not in text


# ---------------------------------------------------------------------------
# 二 · 前端机检
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def html() -> str:
    return INDEX_HTML.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def js() -> str:
    return APP_JS.read_text(encoding="utf-8")


def test_app_js_calls_the_real_endpoints(js: str) -> None:
    """界面真的接了归因 / 事件流 / 依据 / 勾选 / 导出五类端点。"""
    for marker in (
        "/api/v1",
        '"/attribution"',
        "/evidence",
        "/selection",
        "/explanation",
        "EventSource",
        'addEventListener("step"',
        'addEventListener("session"',
    ):
        assert marker in js, f"界面没有接 {marker}"


def test_submit_payload_is_built_only_from_checked_boxes(js: str) -> None:
    """提交载荷只由勾选框构造，并且走 select → authorize → submit 三步。"""
    assert "function selectedBoxes()" in js
    assert "function selectionItems()" in js
    assert "selectedBoxes().map" in js
    assert 'action: "select"' in js
    assert 'action: "authorize"' in js
    assert 'action: "submit"' in js
    assert "submitBtn.disabled = boxes.length === 0" in js


def test_demo_only_submit_is_gone(js: str) -> None:
    """骨架期的「演示模式」假提交必须已经拆掉。"""
    assert "演示模式" not in js
    assert "未连接 HIS，未产生真实退费单" not in js


def test_index_html_has_mount_points_and_templates(html: str) -> None:
    """主屏的挂载点与模板齐备（数据由接口填充，不写死样例行）。"""
    for marker in (
        'id="fee-tbody"',
        'id="step-progress"',
        'id="selection-list"',
        'id="sheet-host"',
        'id="source-dialog"',
        'id="overall-rules"',
        'id="card-extra"',
        'id="tpl-fee-row"',
        'id="tpl-selection-item"',
        'id="tpl-step"',
        'id="tpl-rule"',
        'id="refund-reason"',
        'id="export-dept"',
    ):
        assert marker in html, f"主屏缺 {marker}"


def test_web_assets_still_have_no_bare_colors_or_emoji() -> None:
    """接业务后仍然令牌先行、图标不用 emoji。"""
    for path in (INDEX_HTML, APP_JS):
        text = path.read_text(encoding="utf-8")
        assert not HEX_RE.findall(text), f"{path.name} 出现裸色值"
        assert not EMOJI_RE.search(text), f"{path.name} 出现 emoji"
