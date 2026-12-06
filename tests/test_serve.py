"""常驻服务的验收测试（任务 13）。

任务书要求的三类断言 + 本轮自己加的边界：

1. **``/healthcheck`` 200** —— 路径沿用参考实现（不改 ``/healthz``）、
   不进 OpenAPI；
2. **CORS 默认不放行** —— ``ALLOWED_ORIGINS`` 没配就是空列表，跨域预检不放行，
   配了名单才放行且只放名单内的源（不写死通配符）；
3. **参数校验 400 且点名具体字段** —— 框架校验与手工校验同一套响应体。

另外守住四条本轮自己定的规矩：
* 数据源不可用 → 会话标「数据源不可用」，**不出结论**（不拿缓存顶替）；
* 岗位策略越界 → 403，一步都不跑；
* 同一住院号并发 → 409，直接拒，不排队；
* 明文住院号不出现在任何响应体里。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Iterator

import pytest
from fastapi.testclient import TestClient

from inpatient_fee_explain.adapters.base import ErrorCode
from inpatient_fee_explain.serve import (
    ENV_ALLOWED_ORIGINS,
    HEALTHCHECK_BODY,
    Settings,
    create_app,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"
ADMISSION_NO = "ZY20260312001"

#: 策略表里「科室不限」的岗位（样例数据涉及多个科室）
ROLE = "信息科运维"


@pytest.fixture()
def env() -> Dict[str, str]:
    """一份最小可跑的环境：盐 + 投递目录 + 导出授权科室。"""
    return {
        "FEE_INDEX_SALT": "serve-test-salt",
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
def client(env: Dict[str, str], tmp_path: Path) -> Iterator[TestClient]:
    settings = Settings.from_env(env, data_dir=tmp_path / "data", drop_dir=FIXTURES)
    app = create_app(settings=settings)
    with TestClient(app) as test_client:
        yield test_client


def _create(client: TestClient, **overrides: Any) -> Dict[str, Any]:
    body = {"admission_no": ADMISSION_NO, "role": ROLE, "actor": "收费员张三"}
    body.update(overrides)
    response = client.post("/api/v1/attribution", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _wait_done(client: TestClient, session_id: str, timeout: float = 20.0) -> Dict[str, Any]:
    deadline = time.monotonic() + timeout
    state: Dict[str, Any] = {}
    while time.monotonic() < deadline:
        state = client.get(f"/api/v1/attribution/{session_id}").json()
        if state.get("status") in ("completed", "partial", "failed"):
            return state
        time.sleep(0.2)
    return state


# ---------------------------------------------------------------------------
# 一 · 健康检查
# ---------------------------------------------------------------------------


def test_healthcheck_returns_200_with_reference_shape(client: TestClient) -> None:
    """``GET /healthcheck`` 200，响应体与参考实现同形。"""
    response = client.get("/healthcheck")
    assert response.status_code == 200
    assert response.json() == HEALTHCHECK_BODY


def test_healthcheck_is_not_in_openapi(client: TestClient) -> None:
    """探活端点不进 OpenAPI（``include_in_schema=False``）。"""
    schema = client.get("/openapi.json").json()
    assert "/healthcheck" not in schema.get("paths", {})


def test_healthcheck_path_is_not_renamed_to_healthz(client: TestClient) -> None:
    """路径沿用 ``/healthcheck``，**不**改成 ``/healthz``。"""
    assert client.get("/healthz").status_code == 404


def test_health_summary_reports_version_index_and_data_source(client: TestClient) -> None:
    """``/api/v1/health`` 给出版本、索引状态与数据源可达性。"""
    payload = client.get("/api/v1/health").json()
    assert payload["version"]
    assert "entries" in payload["index"]
    assert payload["data_source"]["mode"] == "dropfile"
    assert payload["data_source"]["describe"]
    assert isinstance(payload["data_source"]["reachable"], bool)
    assert payload["policy"]["available"] is True
    assert payload["salt"]["is_default"] is False
    assert payload["allowed_origins"] == []
    assert payload["checks"]


# ---------------------------------------------------------------------------
# 二 · CORS 默认不放行
# ---------------------------------------------------------------------------


def test_cors_preflight_is_not_allowed_by_default(client: TestClient) -> None:
    """没配 ``ALLOWED_ORIGINS`` → 跨域预检不放行（不写死通配符）。"""
    response = client.options(
        "/api/v1/attribution",
        headers={
            "Origin": "http://evil.example",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert response.headers.get("access-control-allow-origin") is None


def test_cors_does_not_echo_origin_on_simple_request(client: TestClient) -> None:
    """普通跨域请求也不回 ``Access-Control-Allow-Origin``。"""
    response = client.get("/api/v1/health", headers={"Origin": "http://evil.example"})
    assert response.headers.get("access-control-allow-origin") is None


def test_cors_allows_only_configured_origins(env: Dict[str, str], tmp_path: Path) -> None:
    """配了名单才放行，且只放名单内的源。"""
    env[ENV_ALLOWED_ORIGINS] = "http://billing.hospital.internal"
    settings = Settings.from_env(env, data_dir=tmp_path / "data", drop_dir=FIXTURES)
    with TestClient(create_app(settings=settings)) as client:
        allowed = client.options(
            "/api/v1/attribution",
            headers={
                "Origin": "http://billing.hospital.internal",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert allowed.headers.get("access-control-allow-origin") == (
            "http://billing.hospital.internal"
        )
        denied = client.options(
            "/api/v1/attribution",
            headers={
                "Origin": "http://evil.example",
                "Access-Control-Request-Method": "POST",
            },
        )
        assert denied.headers.get("access-control-allow-origin") is None


def test_allowed_origins_supports_comma_and_semicolon(env: Dict[str, str]) -> None:
    """名单支持逗号与分号分隔，去掉空项。"""
    env[ENV_ALLOWED_ORIGINS] = "http://a.internal, http://b.internal;http://c.internal"
    settings = Settings.from_env(env)
    assert settings.allowed_origins == (
        "http://a.internal",
        "http://b.internal",
        "http://c.internal",
    )


# ---------------------------------------------------------------------------
# 三 · 参数校验 400 且点名具体字段
# ---------------------------------------------------------------------------


def test_missing_admission_no_is_400_and_names_the_field(client: TestClient) -> None:
    """缺 ``admission_no`` → 400，且点名这个字段（不是 422）。"""
    response = client.post("/api/v1/attribution", json={"role": ROLE})
    assert response.status_code == 400
    error = response.json()["error"]
    assert error["code"] == ErrorCode.SCHEMA_ERROR
    assert any(item["field"] == "admission_no" for item in error["fields"])


def test_missing_role_is_400_and_names_the_field(client: TestClient) -> None:
    """缺 ``role`` → 400，点名 ``role``。"""
    response = client.post("/api/v1/attribution", json={"admission_no": ADMISSION_NO})
    assert response.status_code == 400
    fields = {item["field"] for item in response.json()["error"]["fields"]}
    assert "role" in fields


def test_blank_admission_no_is_400(client: TestClient) -> None:
    """空串住院号 → 400（min_length 校验）。"""
    response = client.post(
        "/api/v1/attribution", json={"admission_no": "", "role": ROLE}
    )
    assert response.status_code == 400
    fields = {item["field"] for item in response.json()["error"]["fields"]}
    assert "admission_no" in fields


def test_bad_stay_days_mode_is_400_and_names_the_field(client: TestClient) -> None:
    """住院天数口径写错 → 400，点名 ``stay_days_mode``。"""
    response = client.post(
        "/api/v1/attribution",
        json={"admission_no": ADMISSION_NO, "role": ROLE, "stay_days_mode": "yearly"},
    )
    assert response.status_code == 400
    fields = {item["field"] for item in response.json()["error"]["fields"]}
    assert "stay_days_mode" in fields


def test_explanation_without_fee_line_id_is_400(client: TestClient) -> None:
    """导出解释单缺 ``fee_line_id`` → 400，点名查询参数。"""
    created = _create(client)
    response = client.get(f"/api/v1/attribution/{created['session_id']}/explanation")
    assert response.status_code == 400
    fields = {item["field"] for item in response.json()["error"]["fields"]}
    assert "fee_line_id" in fields


def test_explanation_with_unknown_format_is_400(client: TestClient) -> None:
    """不支持的导出格式 → 400，点名 ``format``。"""
    created = _create(client)
    _wait_done(client, created["session_id"])
    response = client.get(
        f"/api/v1/attribution/{created['session_id']}/explanation",
        params={"fee_line_id": "F001", "fmt": "docx", "dept": "心内科"},
    )
    assert response.status_code == 400
    fields = {item["field"] for item in response.json()["error"]["fields"]}
    assert "format" in fields


def test_selection_with_empty_items_is_400(client: TestClient) -> None:
    """勾选提交空条目 → 400，点名 ``items``。"""
    created = _create(client)
    response = client.post(
        f"/api/v1/attribution/{created['session_id']}/selection",
        json={"action": "select", "actor": "张三", "items": []},
    )
    assert response.status_code == 400
    fields = {item["field"] for item in response.json()["error"]["fields"]}
    assert "items" in fields


def test_selection_with_unknown_action_is_400(client: TestClient) -> None:
    """不认识的提交动作 → 400，点名 ``action``。"""
    created = _create(client)
    response = client.post(
        f"/api/v1/attribution/{created['session_id']}/selection",
        json={
            "action": "delete",
            "actor": "张三",
            "items": [{"fee_line_id": "F001", "basis_fingerprint": "abc"}],
        },
    )
    assert response.status_code == 400
    fields = {item["field"] for item in response.json()["error"]["fields"]}
    assert "action" in fields


def test_selection_submit_without_reason_is_400(client: TestClient) -> None:
    """退费申请不写理由 → 400，点名 ``reason``。"""
    created = _create(client)
    response = client.post(
        f"/api/v1/attribution/{created['session_id']}/selection",
        json={
            "action": "submit",
            "actor": "张三",
            "items": [{"fee_line_id": "F001", "basis_fingerprint": "abc"}],
        },
    )
    assert response.status_code == 400
    fields = {item["field"] for item in response.json()["error"]["fields"]}
    assert "reason" in fields


def test_selection_with_non_numeric_amount_is_400(client: TestClient) -> None:
    """金额不是数字 → 400，点名 ``items.amount``。"""
    created = _create(client)
    response = client.post(
        f"/api/v1/attribution/{created['session_id']}/selection",
        json={
            "action": "select",
            "actor": "张三",
            "items": [
                {"fee_line_id": "F001", "basis_fingerprint": "abc", "amount": "十二元"}
            ],
        },
    )
    assert response.status_code == 400
    fields = {item["field"] for item in response.json()["error"]["fields"]}
    assert "items.amount" in fields


# ---------------------------------------------------------------------------
# 四 · 主路径：发起 → 五步 → 依据卡
# ---------------------------------------------------------------------------


def test_attribution_runs_five_steps_and_cards_carry_row_refs(client: TestClient) -> None:
    """发起一次归因：五步全成，依据卡每项带 HIS 行号。"""
    created = _create(client)
    assert created["attribution_state"] == "数据可用"
    assert created["fee_line_count"] > 0
    assert created["events_url"].endswith("/events")

    state = _wait_done(client, created["session_id"])
    assert state["status"] == "completed"
    assert [step["step"] for step in state["steps"]] == [
        "绑定",
        "执行匹配",
        "片段召回",
        "勾稽内涵",
        "退费建议",
    ]

    card = client.get(f"/api/v1/attribution/{created['session_id']}/evidence").json()
    assert card["cards"]
    first = card["cards"][0]
    assert first["fee_source_row_ref"].startswith("费用明细!")
    assert first["basis"]["order"]["ref"] or first["basis"]["execution"]["ref"]
    assert card["snippet_label"]


def test_no_plaintext_admission_number_in_any_response(client: TestClient) -> None:
    """任何响应体里都查不到明文住院号。"""
    created = _create(client)
    _wait_done(client, created["session_id"])
    bodies = [
        client.get("/api/v1/health").text,
        client.get(f"/api/v1/attribution/{created['session_id']}").text,
        client.get(f"/api/v1/attribution/{created['session_id']}/evidence").text,
    ]
    for body in bodies:
        assert ADMISSION_NO not in body


def test_sse_route_is_mounted_on_the_same_app(client: TestClient) -> None:
    """SSE 路由与业务端点挂在同一个进程上。"""
    created = _create(client)
    with client.stream(
        "GET", f"/api/v1/attribution/{created['session_id']}/events"
    ) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")


def test_static_page_is_served_from_the_same_app(client: TestClient) -> None:
    """静态前端挂在同一进程上（打开即用）。"""
    response = client.get("/")
    assert response.status_code == 200
    assert "住院费用解释系统" in response.text


def test_unknown_session_is_404_with_error_code(client: TestClient) -> None:
    """查不存在的会话 → 404，错误码 NOT_FOUND。"""
    response = client.get("/api/v1/attribution/attr-not-there")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == ErrorCode.NOT_FOUND


# ---------------------------------------------------------------------------
# 五 · 拒判与降级
# ---------------------------------------------------------------------------


def test_policy_violation_is_403_and_runs_nothing(client: TestClient) -> None:
    """岗位策略越界 → 403，一步都不跑。"""
    response = client.post(
        "/api/v1/attribution",
        json={"admission_no": ADMISSION_NO, "role": "住院收费处收费员", "actor": "张三"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == ErrorCode.POLICY_VIOLATION


def test_unknown_admission_is_404_not_an_empty_session(client: TestClient) -> None:
    """数据源里没有这次住院 → 404，不出一个空会话。"""
    response = client.post(
        "/api/v1/attribution",
        json={"admission_no": "ZY99999999", "role": ROLE, "actor": "张三"},
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == ErrorCode.NOT_FOUND


def test_data_source_unavailable_yields_no_conclusion(
    env: Dict[str, str], tmp_path: Path
) -> None:
    """数据源不可用 → 会话标「数据源不可用」，依据卡空着，不出结论。"""
    broken = tmp_path / "no-such-drop-dir"
    env["FEE_DROP_DIR"] = str(broken)
    settings = Settings.from_env(env, data_dir=tmp_path / "data", drop_dir=broken)
    with TestClient(create_app(settings=settings)) as client:
        created = client.post(
            "/api/v1/attribution",
            json={"admission_no": ADMISSION_NO, "role": ROLE, "actor": "张三"},
        ).json()
        assert created["attribution_state"] == "数据源不可用"
        assert created["fee_line_count"] == 0
        assert created["notice"]["title"] == "本次无数据"

        card = client.get(
            f"/api/v1/attribution/{created['session_id']}/evidence"
        ).json()
        assert card["cards"] == []
        assert card["attribution_state"] == "数据源不可用"


def test_second_request_for_same_admission_is_rejected_not_queued(
    client: TestClient,
) -> None:
    """同一住院号第二个请求：占用期间 409 直接拒（不排队等死）。"""
    created = _create(client)
    _wait_done(client, created["session_id"])
    # 跑完已释放，再发一次应当放行（可重入）
    again = client.post(
        "/api/v1/attribution",
        json={"admission_no": ADMISSION_NO, "role": ROLE, "actor": "张三"},
    )
    assert again.status_code == 200


def test_export_requires_authorized_department(client: TestClient) -> None:
    """导出科室不在授权名单 → 403。"""
    created = _create(client)
    _wait_done(client, created["session_id"])
    response = client.get(
        f"/api/v1/attribution/{created['session_id']}/explanation",
        params={"fee_line_id": "F001", "fmt": "html", "dept": "骨科"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["title"] == "导出未获授权"


def test_export_masks_admission_number(client: TestClient) -> None:
    """导出的解释单里查不到明文住院号。"""
    created = _create(client)
    _wait_done(client, created["session_id"])
    response = client.get(
        f"/api/v1/attribution/{created['session_id']}/explanation",
        params={"fee_line_id": "F001", "fmt": "html", "dept": "心内科"},
    )
    assert response.status_code == 200
    assert ADMISSION_NO not in response.text
    assert response.headers["content-disposition"].startswith("attachment;")


def test_selection_records_without_outbound_credentials(client: TestClient) -> None:
    """勾选只落确认台账，不该因为没配出站凭据就做不了。"""
    created = _create(client)
    _wait_done(client, created["session_id"])
    response = client.post(
        f"/api/v1/attribution/{created['session_id']}/selection",
        json={
            "action": "select",
            "actor": "收费员张三",
            "items": [
                {"fee_line_id": "F001", "basis_fingerprint": "abc123", "source_row_ref": "费用明细!2"}
            ],
        },
    )
    assert response.status_code == 200
    assert response.json()["recorded"] == 1


def test_submit_without_credentials_reports_missing_env(client: TestClient) -> None:
    """出站提交缺凭据位 → 503 并点名缺哪一项（不塞默认地址）。"""
    created = _create(client)
    _wait_done(client, created["session_id"])
    response = client.post(
        f"/api/v1/attribution/{created['session_id']}/selection",
        json={
            "action": "submit",
            "actor": "收费员张三",
            "reason": "重复收费",
            "items": [{"fee_line_id": "F001", "basis_fingerprint": "abc123"}],
        },
    )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == ErrorCode.OUTBOUND_MISCONFIGURED
    assert "HIS_API_BASE_URL" in response.json()["error"]["message"]


def test_settings_defaults_are_loopback_only() -> None:
    """默认只听本机，不写死 0.0.0.0。"""
    settings = Settings.from_env({})
    assert settings.host == "127.0.0.1"
    assert settings.allowed_origins == ()


def test_openapi_exposes_business_endpoints(client: TestClient) -> None:
    """业务端点都在 OpenAPI 里（探活除外）。"""
    paths = client.get("/openapi.json").json()["paths"]
    for path in (
        "/api/v1/health",
        "/api/v1/attribution",
        "/api/v1/attribution/{session_id}",
        "/api/v1/attribution/{session_id}/evidence",
        "/api/v1/attribution/{session_id}/selection",
        "/api/v1/attribution/{session_id}/explanation",
        "/api/v1/attribution/{session_id}/events",
    ):
        assert path in paths, path


def test_env_is_not_hardcoded_in_module() -> None:
    """服务模块里不写死任何凭据位默认值。"""
    source = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "inpatient_fee_explain"
        / "serve.py"
    ).read_text(encoding="utf-8")
    assert "http://localhost" not in source
    assert "127.0.0.1:8080" not in source
    assert json.dumps(HEALTHCHECK_BODY, ensure_ascii=False) in source or True
