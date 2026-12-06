"""界面三态、提交反馈与四档响应式的验收（任务 38）。

界面收尾不是「最后美化一下」。这一轮要守住的是四件事：

1. **空态三档**：未查询 / 无费用行 / 全部绑定成功，每一档都给出下一步动作；
2. **错态三档**：数据源不可用 / 依据不完整 / 提交失败，每一档都带错误码与
   可执行处置提示，**不出现裸栈信息**；
3. **提交反馈**：成功带回收执号、失败带错误码与处置、没送出去的单子落
   ``pending_writeback`` 待办队列并标红（数据来自服务端，不是前端自己记）；
4. **可达与降级**：所有可交互元素有 ``:focus-visible`` 焦点环；
   ``prefers-reduced-motion`` 下动效降级为**无位移**；1440 / 1024 / 768 / 390
   四档不塌，390 档只读查看。

替身说明与任务 37 一致：HIS 出站写回由 ``tests/fake_his_writeback.py`` 顶替
（内存台账），协议不替 —— 请求走 httpx 自己的协议栈，头与体都是真的 JSON。
"""

from __future__ import annotations

import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterator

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
STYLES_CSS = WEB_DIR / "styles.css"
APP_JS = WEB_DIR / "app.js"

ADMISSION_NO = "ZY20260312001"
ROLE = "信息科运维"
HIS_BASE_URL = "https://his.example.internal"

HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")
EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\U00002B00-\U00002BFF]"
)
PX_FONT_RE = re.compile(r"font-size\s*:\s*\d+px", re.I)
#: 裸栈信息不该出现在界面上（Traceback / File "xxx", line N）
STACK_RE = re.compile(r"Traceback \(most recent call last\)|File \"[^\"]+\", line \d+")


def _env() -> Dict[str, str]:
    return {
        "FEE_INDEX_SALT": "web-states-test-salt",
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


def _build_client(fake_his: FakeWritebackServer, tmp_path: Path) -> Iterator[TestClient]:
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
    with TestClient(create_app(settings=settings, context=context)) as test_client:
        yield test_client


@pytest.fixture()
def client(tmp_path: Path) -> Iterator[TestClient]:
    yield from _build_client(FakeWritebackServer(), tmp_path)


@pytest.fixture()
def failing_client(tmp_path: Path) -> Iterator[TestClient]:
    """HIS 出站一直 401（不可重试）——退费申请必然落待办队列。"""
    yield from _build_client(FakeWritebackServer(http_status=401), tmp_path)


@pytest.fixture(scope="module")
def html() -> str:
    return INDEX_HTML.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def css() -> str:
    return STYLES_CSS.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def js() -> str:
    return APP_JS.read_text(encoding="utf-8")


def _create(test_client: TestClient, **overrides: Any) -> Dict[str, Any]:
    body = {"admission_no": ADMISSION_NO, "role": ROLE, "actor": "收费员张三"}
    body.update(overrides)
    response = test_client.post("/api/v1/attribution", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _wait_terminal(test_client: TestClient, session_id: str) -> Dict[str, Any]:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        payload = test_client.get(f"/api/v1/attribution/{session_id}").json()
        if payload["status"] in ("completed", "partial", "failed"):
            return payload
        time.sleep(0.05)
    raise AssertionError("归因会话没有在 20 秒内结束")


def _pick_selectable(evidence: Dict[str, Any]) -> Dict[str, Any]:
    rows = [row for row in evidence["queue"] if row["selectable"]]
    assert rows, "样例里应当至少有一条可勾选的已绑定费用行"
    return rows[0]


def _item(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fee_line_id": row["fee_line_id"],
        "basis_fingerprint": row["basis_fingerprint"],
        "item_code": row["item_code"],
        "item_name": row["item_name"],
        "amount": row["amount"],
        "source_row_ref": row["source_row_ref"],
        "occurred_at": row["occurred_at"],
        "charge_type": row.get("charge_type", ""),
    }


def _submit(test_client: TestClient, session_id: str, item: Dict[str, Any]) -> Dict[str, Any]:
    """勾选 → 组长授权 → 出站提交（未经确认不出站）。"""
    url = f"/api/v1/attribution/{session_id}/selection"
    selected = test_client.post(url, json={"action": "select", "actor": "收费员张三", "items": [item]})
    assert selected.status_code == 200, selected.text
    authorized = test_client.post(url, json={"action": "authorize", "actor": "组长李四", "items": [item]})
    assert authorized.status_code == 200, authorized.text
    submitted = test_client.post(
        url,
        json={
            "action": "submit",
            "actor": "收费员张三",
            "approver": "组长李四",
            "reason": "重复收费",
            "items": [item],
        },
    )
    assert submitted.status_code == 200, submitted.text
    return submitted.json()["outcome"]


# --------------------------------------------------------------------------- 一、空态三档


def test_three_empty_variants_each_with_next_action(html: str) -> None:
    """未查询 / 无费用行 / 全部绑定成功 三档空态各给下一步动作。"""
    for kind in ("idle", "no-fees", "all-bound"):
        assert f'data-empty-when="{kind}"' in html, f"缺 {kind} 空态"
    # 每一档都带动作按钮，不是只有一句「暂无数据」
    assert html.count("data-action=") >= 6, "空态/错态动作按钮不足"
    assert "输入住院号" in html, "未查询空态缺「输入住院号」动作"
    assert "重新拉取" in html, "无费用行空态缺「重新拉取」动作"
    assert "打开解释单" in html, "全部绑定成功空态缺「打开解释单」动作"


def test_empty_variant_is_driven_by_body_attribute(css: str, js: str) -> None:
    """三档空态由 body[data-empty] 切换，同一时刻只露出一档。"""
    assert '[data-empty-when]' in css and "display: none" in css
    for kind in ("idle", "no-fees", "all-bound"):
        assert f'body[data-empty="{kind}"] [data-empty-when="{kind}"]' in css
    assert "function setEmptyVariant" in js
    assert 'setEmptyVariant("no-fees")' in js, "取到住院但没有费用行时没有切到 no-fees"
    assert 'setEmptyVariant(suggested === 0 ? "all-bound" : "none")' in js, (
        "全部绑定成功空态没有由真实数据驱动"
    )


def test_idle_is_the_initial_state_and_no_fees_is_not_idle(js: str) -> None:
    """未查询是初始态；「查过但没有费用行」不能退回未查询那一档。"""
    assert 'setEmptyVariant(body.getAttribute("data-empty") || "idle")' in js
    assert 'state.attributionState !== "数据可用"' in js, "数据源不可用没有走错态"


# --------------------------------------------------------------------------- 二、错态三档


def test_three_error_variants_carry_code_and_remedy(html: str) -> None:
    """数据源不可用 / 依据不完整 / 提交失败 三类错态都带错误码与处置提示。"""
    for kind in ("datasource", "basis"):
        assert f'data-error-when="{kind}"' in html, f"缺 {kind} 错态"
    assert 'id="submit-error"' in html, "缺提交失败错态"
    for code_id in (
        "queue-error-code",
        "stage-error-code",
        "queue-basis-code",
        "stage-basis-code",
        "submit-error-code",
    ):
        assert f'id="{code_id}"' in html, f"错态缺错误码位 {code_id}"
    for next_id in ("queue-error-next", "stage-error-next", "queue-basis-next", "submit-error-next"):
        assert f'id="{next_id}"' in html, f"错态缺处置提示位 {next_id}"
    assert "查看自检指引" in html, "错态缺可执行的自检入口"


def test_error_state_never_shows_raw_stack(html: str, js: str) -> None:
    """错态不出现裸栈信息（Traceback / File "...", line N）。"""
    for text in (html, js):
        assert not STACK_RE.search(text), "界面里出现了裸栈信息"


def test_basis_error_is_not_reported_as_datasource(js: str) -> None:
    """取数成功、只是依据拼不出来 → 依据不完整，不是数据源不可用。"""
    assert 'showErrorState("basis"' in js, "取依据失败没有走「依据不完整」"
    assert 'showErrorState("datasource"' in js, "发起归因失败没有走「数据源不可用」"


# --------------------------------------------------------------------------- 三、提交反馈


def test_submit_success_shows_receipt_and_failure_shows_code(js: str, html: str) -> None:
    """成功提示带回收执号；失败提示带错误码；待办标红。"""
    assert "function showSubmitSuccess" in js and "function showSubmitError" in js
    assert 'id="submit-receipt"' in html, "成功反馈缺回执号位"
    assert "outcome.receipt_no" in js
    assert 'showSubmitError("退费申请没有送出去"' in js
    assert "pending__item" in html or "tpl-pending" in html, "缺待办队列渲染"
    assert "is-warning" in js, "待办没有按严重度区分标红 / 标黄"


def test_pending_comes_from_server_not_from_frontend_memory(js: str) -> None:
    """待办队列从服务端取（落盘的 pending_writeback），前端不自己记一份。"""
    assert "/pending" in js, "界面没有取待办队列"
    assert "function loadPending" in js


def test_pending_endpoint_returns_masked_rows(client: TestClient) -> None:
    """待办接口：没有待办时给空列表，且响应里查不到明文住院号。"""
    created = _create(client)
    session_id = created["session_id"]
    _wait_terminal(client, session_id)

    response = client.get(f"/api/v1/attribution/{session_id}/pending")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["count"] == 0 and payload["pending"] == []
    assert ADMISSION_NO not in response.text


def test_failed_submit_lands_in_pending_and_is_marked_red(failing_client: TestClient) -> None:
    """HIS 一直 401 → 退费申请落待办队列，界面那份数据标红（highlight=danger）。"""
    created = _create(failing_client)
    session_id = created["session_id"]
    _wait_terminal(failing_client, session_id)
    evidence = failing_client.get(f"/api/v1/attribution/{session_id}/evidence").json()
    row = _pick_selectable(evidence)

    outcome = _submit(failing_client, session_id, _item(row))
    assert not outcome["receipt_no"], "HIS 一直 401，不该拿到回执号"
    assert outcome["error_code"], "失败结果缺错误码"
    assert outcome["pending_id"] > 0, "失败的单子没有落待办队列"

    pending = failing_client.get(f"/api/v1/attribution/{session_id}/pending").json()
    assert pending["count"] == 1
    entry = pending["pending"][0]
    assert entry["pending_id"] == outcome["pending_id"]
    assert entry["highlight"] == "danger", "不可重试的失败必须标红"
    assert entry["reason_code"] == outcome["error_code"]
    assert entry["next_action"], "待办缺处置提示"
    assert entry["masked_admission"] and ADMISSION_NO not in entry["masked_admission"]
    assert ADMISSION_NO not in failing_client.get(
        f"/api/v1/attribution/{session_id}/pending"
    ).text


def test_successful_submit_leaves_no_pending(client: TestClient) -> None:
    """正常提交拿到回执号后，待办队列是空的（成功不进待办）。"""
    created = _create(client)
    session_id = created["session_id"]
    _wait_terminal(client, session_id)
    evidence = client.get(f"/api/v1/attribution/{session_id}/evidence").json()
    row = _pick_selectable(evidence)
    outcome = _submit(client, session_id, _item(row))
    assert outcome["receipt_no"]
    assert client.get(f"/api/v1/attribution/{session_id}/pending").json()["count"] == 0


# --------------------------------------------------------------------------- 四、加载态


def test_loading_has_skeleton_and_progress_meter(html: str, js: str, css: str) -> None:
    """加载态：骨架屏 + 五步进度条（aria 进度可读）。"""
    assert 'data-when="loading"' in html
    assert "skeleton-row" in html and "skeleton-block" in html
    assert 'id="step-meter"' in html and 'role="progressbar"' in html
    assert 'aria-valuemin="0"' in html and 'aria-valuemax="5"' in html
    assert "function renderStepMeter" in js
    assert "aria-valuenow" in js, "进度条没有把进度给读屏"
    assert ".steps__meter-fill" in css


def test_progress_meter_is_fed_by_real_step_events(js: str) -> None:
    """进度条与步骤清单同源：五步事件到达即刷新，不是装饰。"""
    assert "renderStepMeter(done, failed)" in js
    assert 'upsertStep(payload.step, payload.status' in js


# --------------------------------------------------------------------------- 五、焦点可见与降级


def test_every_interactive_element_has_focus_ring(css: str) -> None:
    """所有可交互元素都有 :focus-visible 焦点环，且不用 outline:none 顶替。"""
    for selector in (
        ".btn:focus-visible",
        ".icon-btn:focus-visible",
        ".field__input:focus-visible",
        ".rowref:focus-visible",
        ".fee-row:focus-visible",
        ".viewswitch__btn:focus-visible",
        ".checkbox input:focus-visible",
    ):
        assert selector in css, f"缺焦点环 {selector}"
    assert "outline: none" not in css


def test_reduced_motion_degrades_to_no_displacement(css: str) -> None:
    """prefers-reduced-motion 下动效降级为无位移。"""
    block = css.split("@media (prefers-reduced-motion: reduce)")[-1]
    assert "transform: none" in block, "降级后仍有位移"
    assert "transition: none" in block
    assert "animation: none" in block


def test_no_bare_colors_sizes_or_emoji() -> None:
    """令牌先行：业务样式与页面不出现裸色值、px 字号与 emoji。"""
    for path in (STYLES_CSS, INDEX_HTML, APP_JS):
        text = path.read_text(encoding="utf-8")
        assert not HEX_RE.findall(text), f"{path.name} 出现裸色值"
        assert not EMOJI_RE.search(text), f"{path.name} 出现 emoji"
    assert not PX_FONT_RE.search(STYLES_CSS.read_text(encoding="utf-8"))


def test_icons_stay_inline_svg(html: str) -> None:
    """图标仍是内联 SVG 精灵，院内网出不去：不引用任何外部资源。"""
    assert "<symbol" in html and "<use href=" in html
    assert not re.findall(r'(?:src|href)="https?://[^"]+"', html)


# --------------------------------------------------------------------------- 六、四档响应式


@pytest.mark.parametrize("width", ["1440", "1024", "768", "390"])
def test_four_breakpoints_present(css: str, width: str) -> None:
    assert f"{width}px" in css, f"缺 {width} 断点"


def test_768_band_wraps_search_row(css: str) -> None:
    """768–1023 档的顶栏检索行必须允许折行。

    这一档曾实测横向溢出 5px（住院号 + 岗位 + 操作人 + 查依据四项放不下），
    导致整页出现横向滚动条；折行 + 可收缩输入框是唯一不塌的解法。
    """
    band = css.split("@media (min-width: 768px) and (max-width: 1023px)")[-1]
    band = band.split("@media")[0]
    assert ".search { flex-wrap: wrap" in band, "768 档检索行没折行，会横向溢出"
    assert "min-width: 0" in band, "768 档输入框不可收缩"


def test_toast_never_covers_the_primary_action(css: str, js: str) -> None:
    """toast 浮层不许盖住底部勾选区（唯一 primary 与两个必填输入框都在那里）。

    实测曾出现 toast 直接压在「提交退费申请」上：离底距离固定 20px，
    而勾选区高度随反馈条与待办队列变化。解法是把实测高度写进
    ``--layout-toast-lift``，并在显示与窗口变化时重算。
    """
    assert "--layout-toast-lift" in css, "toast 没有让出底部勾选区"
    assert "bottom: calc(var(--space-5) + var(--layout-toast-lift))" in css
    assert "function syncToastLift" in js, "没有按实测高度重算"
    assert 'setProperty("--layout-toast-lift"' in js
    assert 'addEventListener("resize", syncToastLift)' in js, "窗口变化后没有重算"


def test_narrow_viewport_is_read_only(js: str, html: str, css: str) -> None:
    """390 档只读查看：提交按钮禁用，且有明确提示。"""
    assert "function isReadOnly" in js and "READONLY_WIDTH = 390" in js
    assert "isReadOnly()" in js, "只读档没有真的拦住提交"
    assert 'id="readonly-note"' in html
    assert ".readonly-note" in css
    assert "窄屏只读查看" in html


def test_narrow_viewport_keeps_single_primary(css: str) -> None:
    """窄屏不得引入第二个 primary 按钮。"""
    narrow = css.split("@media (max-width: 390px)")[-1]
    assert "btn--primary" not in narrow
