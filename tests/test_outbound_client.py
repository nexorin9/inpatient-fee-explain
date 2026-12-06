"""出站写回客户端验收（任务 31）。

覆盖任务 31 的五个要点：

* **凭据位**（``HIS_API_BASE_URL`` / ``HIS_API_TOKEN`` /
  ``MESSAGE_CENTER_BASE_URL`` / ``MESSAGE_CENTER_TOKEN``）全部从环境变量读，
  缺哪一项报哪一项，令牌不出现在任何错误文本里；
* **默认启动路径不得指向本地替身**：地址指向回环地址直接拒绝
  （除非显式 ``FEE_ALLOW_LOOPBACK=1``）；
* **回执解析**：回执号、错误码、成功标志、部分成功列表
  （部分成功**逐条**返回，不整包丢弃）；
* **失败路径四类各有断言**：超时 / 连接失败 / 5xx / 4xx 业务错误，
  外加 HIS 回执业务错误码（已知码映射、未知码不猜）；
* **请求日志**：只记端点、幂等键、耗时、状态码 —— **查不到明文住院号、
  查不到项目名、查不到请求体**。

替身说明：服务端由 ``tests/fake_his_writeback.py`` 顶替（内存写回台账 +
幂等台账），但**协议不替** —— 请求走 httpx 自己的协议栈，头与体都是真的
JSON，幂等语义也是真的（同键重投不生成第二张单）。

异步说明：出站客户端用 ``httpx.AsyncClient``（常驻服务里不阻塞事件循环），
测试用 ``asyncio.run`` 驱动，不额外引入 pytest 插件依赖。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_his_writeback import FakeWritebackServer  # noqa: E402

from inpatient_fee_explain.adapters.base import ErrorCode  # noqa: E402
from inpatient_fee_explain.config.outbound import (  # noqa: E402
    ENV_HIS_BASE_URL,
    ENV_HIS_TOKEN,
    ENV_MESSAGE_BASE_URL,
    ENV_MESSAGE_TOKEN,
    IDEMPOTENCY_HEADER,
    MESSAGE_NOTIFY,
    OUTBOUND_ENDPOINTS,
    REFUND_APPLY,
    TARGET_HIS,
    TARGET_MESSAGE_CENTER,
)
from inpatient_fee_explain.doctor import (  # noqa: E402
    CheckStatus,
    run_doctor,
)
from inpatient_fee_explain.outbound.client import (  # noqa: E402
    ENV_ALLOW_LOOPBACK,
    ENV_TIMEOUT,
    OutboundBusinessError,
    OutboundClient,
    OutboundConfig,
    OutboundCredentialError,
    OutboundError,
    PartialWritebackError,
    payload_fingerprint,
)

#: 测试里的住院号（**只在本测试文件里出现**；产品代码与日志里不许出现明文）
ADMISSION_NO = "ZY20260315007"

#: 院内真实 HIS 接口地址的**示意**（不是替身，也不是可连地址）
REAL_BASE_URL = "http://his-charge.internal"

#: 幂等键（内容哈希，不含明文住院号）
IDEMPOTENCY_KEY = "c0ffee" + "0" * 58


def _payload(**overrides: Any) -> Dict[str, Any]:
    """一份退费申请载荷（三处必填字段齐）。"""
    payload: Dict[str, Any] = {
        "admissionNo": ADMISSION_NO,
        "items": [
            {"feeLineId": "FL20260315001", "itemName": "雾化吸入", "amount": "12.00"},
            {"feeLineId": "FL20260315002", "itemName": "静脉输液", "amount": "35.00"},
        ],
        "reason": "家属当面质疑，核对后确认多收",
        "operator": "收费员张三",
    }
    payload.update(overrides)
    return payload


def _client(server: FakeWritebackServer, **kwargs: Any) -> OutboundClient:
    """建一个走协议替身的出站客户端。"""
    config = OutboundConfig(
        base_url=REAL_BASE_URL,
        token="tk-unit-test",
        target=TARGET_HIS,
    )
    return OutboundClient(config, transport=server.transport(), **kwargs)


def _run(coro: Any) -> Any:
    """驱动一次协程（不引入 pytest 插件依赖）。"""
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# 一、凭据位
# ---------------------------------------------------------------------------


def test_credentials_come_from_env_and_name_the_missing_one() -> None:
    """缺凭据 → 启动即报错，并点名缺哪一项。"""
    with pytest.raises(OutboundCredentialError) as excinfo:
        OutboundConfig.from_env(TARGET_HIS, env={})
    error = excinfo.value
    assert list(error.missing) == [ENV_HIS_BASE_URL, ENV_HIS_TOKEN]
    assert ENV_HIS_BASE_URL in str(error)
    assert ENV_HIS_TOKEN in str(error)
    assert error.retryable is False
    assert error.code == ErrorCode.OUTBOUND_MISCONFIGURED


def test_credentials_partial_missing_names_only_that_one() -> None:
    """只缺令牌时，只点名令牌（不误报地址）。"""
    env = {ENV_HIS_BASE_URL: REAL_BASE_URL}
    with pytest.raises(OutboundCredentialError) as excinfo:
        OutboundConfig.from_env(TARGET_HIS, env=env)
    assert list(excinfo.value.missing) == [ENV_HIS_TOKEN]
    assert ENV_HIS_BASE_URL not in excinfo.value.missing


def test_credentials_never_print_the_token_value() -> None:
    """令牌不出现在任何错误文本里。"""
    env = {ENV_HIS_BASE_URL: REAL_BASE_URL, ENV_HIS_TOKEN: "super-secret-token"}
    config = OutboundConfig.from_env(TARGET_HIS, env=env)
    assert config.token == "super-secret-token"

    with pytest.raises(OutboundError) as excinfo:
        OutboundConfig.from_env(TARGET_HIS, env={ENV_HIS_BASE_URL: REAL_BASE_URL})
    assert "super-secret-token" not in str(excinfo.value)


def test_message_center_credentials_are_separate() -> None:
    """消息中心走自己那套凭据位，缺了就报缺哪一项。"""
    env = {ENV_HIS_BASE_URL: REAL_BASE_URL, ENV_HIS_TOKEN: "tk"}
    with pytest.raises(OutboundCredentialError) as excinfo:
        OutboundConfig.from_env(TARGET_MESSAGE_CENTER, env=env)
    assert list(excinfo.value.missing) == [ENV_MESSAGE_BASE_URL, ENV_MESSAGE_TOKEN]

    env.update({ENV_MESSAGE_BASE_URL: "http://msg.internal", ENV_MESSAGE_TOKEN: "mt"})
    config = OutboundConfig.from_env(TARGET_MESSAGE_CENTER, env=env)
    assert config.target == TARGET_MESSAGE_CENTER
    assert config.base_url == "http://msg.internal"


def test_default_path_must_not_point_at_local_substitute() -> None:
    """默认启动路径不得指向本地替身 —— 替身只允许出现在测试层。"""
    env = {
        ENV_HIS_BASE_URL: "http://127.0.0.1:8080",
        ENV_HIS_TOKEN: "tk",
    }
    with pytest.raises(OutboundError) as excinfo:
        OutboundConfig.from_env(TARGET_HIS, env=env)
    error = excinfo.value
    assert error.code == ErrorCode.OUTBOUND_MISCONFIGURED
    assert "127.0.0.1" in str(error)
    assert ENV_ALLOW_LOOPBACK in str(error)


def test_loopback_only_allowed_with_explicit_opt_in() -> None:
    """显式设置开关才放行本地回环（联调 / 测试场景）。"""
    env = {
        ENV_HIS_BASE_URL: "http://localhost:8080",
        ENV_HIS_TOKEN: "tk",
        ENV_ALLOW_LOOPBACK: "1",
    }
    config = OutboundConfig.from_env(TARGET_HIS, env=env)
    assert config.base_url == "http://localhost:8080"


def test_timeout_from_env_with_fallback() -> None:
    """超时可配；非法值回退默认，不为一次笔误挡住启动。"""
    env = {ENV_HIS_BASE_URL: REAL_BASE_URL, ENV_HIS_TOKEN: "tk"}
    assert OutboundConfig.from_env(TARGET_HIS, env=env).timeout == 10.0
    env[ENV_TIMEOUT] = "3.5"
    assert OutboundConfig.from_env(TARGET_HIS, env=env).timeout == 3.5
    env[ENV_TIMEOUT] = "不是数字"
    assert OutboundConfig.from_env(TARGET_HIS, env=env).timeout == 10.0
    env[ENV_TIMEOUT] = "-1"
    assert OutboundConfig.from_env(TARGET_HIS, env=env).timeout == 10.0


def test_doctor_reports_outbound_credentials() -> None:
    """doctor 自检里带出站写回这一项（复用任务 18 的自检口径）。"""
    env = {
        ENV_HIS_BASE_URL: REAL_BASE_URL,
        ENV_HIS_TOKEN: "tk",
        "HIS_DB_DSN": "x",
        "HIS_DB_USER": "y",
        "HIS_DB_PASSWORD": "z",
    }
    report = run_doctor(env)
    check = next(
        item for item in report.checks if item.name.startswith("凭据位 · 出站写回")
    )
    assert check.status == CheckStatus.OK
    assert "均已配置" in check.detail

    # 缺 HIS 写回凭据 → 该项不通过
    bad = run_doctor({k: v for k, v in env.items() if k != ENV_HIS_TOKEN})
    bad_check = next(
        item for item in bad.checks if item.name.startswith("凭据位 · 出站写回")
    )
    assert bad_check.status == CheckStatus.FAIL
    assert bad_check.failed is True
    assert ENV_HIS_TOKEN in bad_check.detail


# ---------------------------------------------------------------------------
# 二、回执解析
# ---------------------------------------------------------------------------


def test_receipt_parsing_returns_receipt_no_and_success_flag() -> None:
    """全量成功：回执号、成功标志、受理条数都对得上。"""
    server = FakeWritebackServer()
    client = _client(server)
    receipt = _run(client.post(REFUND_APPLY, _payload(), idempotency_key=IDEMPOTENCY_KEY))

    assert receipt.success is True
    assert receipt.partial is False
    assert receipt.receipt_no.startswith("HIS-TK-")
    assert receipt.code == "0"
    assert receipt.accepted_count == 2
    assert receipt.total_count == 2
    assert receipt.failed_count == 0
    assert receipt.endpoint_key == REFUND_APPLY.key
    assert receipt.path == REFUND_APPLY.path
    assert receipt.idempotency_key == IDEMPOTENCY_KEY
    assert receipt.status_code == 200


def test_receipt_parsing_uses_one_request_contract() -> None:
    """请求契约：POST + Bearer + Idempotency-Key + JSON 体。"""
    server = FakeWritebackServer()
    client = _client(server)
    _run(client.post(REFUND_APPLY, _payload(), idempotency_key=IDEMPOTENCY_KEY))

    assert len(server.requests) == 1
    request = server.requests[0]
    assert request["method"] == "POST"
    assert request["path"] == REFUND_APPLY.path
    assert request["headers"]["authorization"] == "Bearer tk-unit-test"
    assert request["headers"]["idempotency-key"] == IDEMPOTENCY_KEY
    assert request["headers"]["content-type"] == "application/json"
    assert request["body"]["admissionNo"] == ADMISSION_NO
    assert len(request["body"]["items"]) == 2


def test_missing_idempotency_key_does_not_leave_the_process() -> None:
    """没幂等键就不出站（重试可能重复退费）。"""
    server = FakeWritebackServer()
    client = _client(server)
    with pytest.raises(OutboundError) as excinfo:
        _run(client.post(REFUND_APPLY, _payload(), idempotency_key=""))
    assert "幂等键" in str(excinfo.value)
    assert server.requests == []


def test_missing_required_field_does_not_leave_the_process() -> None:
    """载荷缺必填字段 → 不出站。"""
    server = FakeWritebackServer()
    client = _client(server)
    payload = _payload()
    del payload["reason"]
    with pytest.raises(OutboundError) as excinfo:
        _run(client.post(REFUND_APPLY, payload, idempotency_key=IDEMPOTENCY_KEY))
    assert "reason" in str(excinfo.value)
    assert server.requests == []


def test_receipt_without_code_field_is_rejected() -> None:
    """回执缺 code 字段 → 明确报错，不当成成功。"""
    server = FakeWritebackServer(body_override={"nope": 1})
    client = _client(server)
    with pytest.raises(OutboundError) as excinfo:
        _run(client.post(REFUND_APPLY, _payload(), idempotency_key=IDEMPOTENCY_KEY))
    assert excinfo.value.code == ErrorCode.SCHEMA_ERROR
    assert excinfo.value.retryable is False


# ---------------------------------------------------------------------------
# 三、失败路径四类
# ---------------------------------------------------------------------------


def test_timeout_is_retryable() -> None:
    """超时：可重试（重试带同一个幂等键，不会重复退费）。"""
    server = FakeWritebackServer(raise_exc=httpx.ReadTimeout("读超时"))
    client = _client(server)
    with pytest.raises(OutboundError) as excinfo:
        _run(client.post(REFUND_APPLY, _payload(), idempotency_key=IDEMPOTENCY_KEY))
    error = excinfo.value
    assert error.code == ErrorCode.TIMEOUT_RETRYABLE
    assert error.retryable is True
    assert error.title == "请求超时"


def test_connect_error_is_retryable_and_distinct_from_timeout() -> None:
    """连不上：也是可重试，但与超时分得开（错误码不同）。"""
    server = FakeWritebackServer(raise_exc=httpx.ConnectError("连不上"))
    client = _client(server)
    with pytest.raises(OutboundError) as excinfo:
        _run(client.post(REFUND_APPLY, _payload(), idempotency_key=IDEMPOTENCY_KEY))
    error = excinfo.value
    assert error.code == ErrorCode.DATA_SOURCE_UNAVAILABLE
    assert error.retryable is True


def test_server_error_is_retryable() -> None:
    """5xx：对端的事，等一等再来。"""
    server = FakeWritebackServer(http_status=503)
    client = _client(server)
    with pytest.raises(OutboundError) as excinfo:
        _run(client.post(REFUND_APPLY, _payload(), idempotency_key=IDEMPOTENCY_KEY))
    error = excinfo.value
    assert error.code == ErrorCode.DATA_SOURCE_UNAVAILABLE
    assert error.retryable is True
    assert error.status_code == 503


def test_business_error_code_is_mapped_not_guessed() -> None:
    """4xx 业务错误：不可重试。"""
    server = FakeWritebackServer(http_status=400)
    client = _client(server)
    with pytest.raises(OutboundError) as excinfo:
        _run(client.post(REFUND_APPLY, _payload(), idempotency_key=IDEMPOTENCY_KEY))
    error = excinfo.value
    assert error.code == ErrorCode.HIS_BUSINESS_ERROR
    assert error.retryable is False
    assert error.status_code == 400


def test_auth_failure_is_not_retryable() -> None:
    """401/403：授权失败，去找信息科，重试没用。"""
    server = FakeWritebackServer(http_status=401)
    client = _client(server)
    with pytest.raises(OutboundError) as excinfo:
        _run(client.post(REFUND_APPLY, _payload(), idempotency_key=IDEMPOTENCY_KEY))
    error = excinfo.value
    assert error.code == ErrorCode.AUTH_FAILED
    assert error.retryable is False


def test_known_receipt_code_maps_to_unified_error_code() -> None:
    """已知回执码 → 映射到统一错误码 + 可重试性 + 中文处置提示。"""
    server = FakeWritebackServer(business_code="E2003", business_message="令牌无效")
    client = _client(server)
    with pytest.raises(OutboundBusinessError) as excinfo:
        _run(client.post(REFUND_APPLY, _payload(), idempotency_key=IDEMPOTENCY_KEY))
    error = excinfo.value
    assert error.his_code == "E2003"
    assert error.code == ErrorCode.AUTH_FAILED
    assert error.retryable is False
    assert "令牌无效" in str(error)


def test_unknown_receipt_code_is_not_guessed() -> None:
    """未知回执码：不猜语义，原码透出，让人对着 HIS 文档查。"""
    server = FakeWritebackServer(business_code="E9999", business_message="未知情况")
    client = _client(server)
    with pytest.raises(OutboundBusinessError) as excinfo:
        _run(client.post(REFUND_APPLY, _payload(), idempotency_key=IDEMPOTENCY_KEY))
    error = excinfo.value
    assert error.his_code == "E9999"
    assert error.code == ErrorCode.HIS_BUSINESS_ERROR
    assert error.retryable is False
    assert "OUTBOUND_RECEIPT_CODES" in str(error)


# ---------------------------------------------------------------------------
# 四、部分成功
# ---------------------------------------------------------------------------


def test_partial_success_returns_every_failed_row() -> None:
    """部分成功：失败条目**逐条**返回，不整包丢弃。"""
    server = FakeWritebackServer(
        failed_rows=[
            {"rowNo": "FL20260315002", "code": "E2002", "message": "该费用行已退费"},
            {"rowNo": "FL20260315003", "code": "E2007", "message": "该退费未获授权"},
        ]
    )
    client = _client(server)
    receipt = _run(
        client.post(REFUND_APPLY, _payload(), idempotency_key=IDEMPOTENCY_KEY)
    )

    assert receipt.partial is True
    assert receipt.success is False
    assert receipt.failed_count == 2
    assert [row.row_ref for row in receipt.failed_rows] == [
        "FL20260315002",
        "FL20260315003",
    ]
    assert receipt.failed_rows[0].code == "E2002"
    assert receipt.failed_rows[1].message == "该退费未获授权"
    assert receipt.receipt_no.startswith("HIS-TK-")


def test_partial_success_can_be_raised_loudly() -> None:
    """部分成功可以「响亮地」失败 —— 不许把「退了一半」当成「退成了」。"""
    server = FakeWritebackServer(
        failed_rows=[{"rowNo": "FL20260315002", "code": "E2002", "message": "已退费"}]
    )
    client = _client(server)
    receipt = _run(
        client.post(REFUND_APPLY, _payload(), idempotency_key=IDEMPOTENCY_KEY)
    )
    with pytest.raises(PartialWritebackError) as excinfo:
        receipt.raise_if_partial()
    error = excinfo.value
    assert error.code == ErrorCode.PARTIAL_SUCCESS
    assert error.failed_rows[0].row_ref == "FL20260315002"
    assert "FL20260315002" in str(error)


def test_full_success_does_not_raise_on_partial_check() -> None:
    """全量成功时 raise_if_partial 不抛。"""
    server = FakeWritebackServer()
    client = _client(server)
    receipt = _run(
        client.post(REFUND_APPLY, _payload(), idempotency_key=IDEMPOTENCY_KEY)
    )
    receipt.raise_if_partial()


def test_idempotent_retry_returns_the_same_receipt() -> None:
    """同键重投：HIS 侧不生成第二张单，回执号一致。"""
    server = FakeWritebackServer()
    client = _client(server)
    first = _run(client.post(REFUND_APPLY, _payload(), idempotency_key=IDEMPOTENCY_KEY))
    second = _run(client.post(REFUND_APPLY, _payload(), idempotency_key=IDEMPOTENCY_KEY))
    assert first.receipt_no == second.receipt_no
    assert server.record_count == 1
    assert len(server.requests) == 2


# ---------------------------------------------------------------------------
# 五、请求日志
# ---------------------------------------------------------------------------


def test_request_log_keeps_metadata_only() -> None:
    """请求日志记端点 / 幂等键 / 耗时 / 状态码。"""
    server = FakeWritebackServer()
    client = _client(server)
    _run(client.post(REFUND_APPLY, _payload(), idempotency_key=IDEMPOTENCY_KEY))

    assert len(client.request_log) == 1
    entry = client.request_log[0]
    assert entry.path == REFUND_APPLY.path
    assert entry.endpoint_key == REFUND_APPLY.key
    assert entry.idempotency_key == IDEMPOTENCY_KEY
    assert entry.status_code == 200
    assert entry.elapsed_ms >= 0
    assert entry.receipt_no.startswith("HIS-TK-")
    assert entry.outcome == "ok"
    assert entry.payload_fingerprint == payload_fingerprint(_payload())


def test_request_log_has_no_plaintext_admission_no_or_item_name() -> None:
    """日志里查不到明文住院号、查不到项目名、查不到请求体。"""
    server = FakeWritebackServer()
    client = _client(server)
    _run(client.post(REFUND_APPLY, _payload(), idempotency_key=IDEMPOTENCY_KEY))

    dumped = json.dumps([entry.as_dict() for entry in client.request_log], ensure_ascii=False)
    assert ADMISSION_NO not in dumped
    assert "雾化吸入" not in dumped
    assert "静脉输液" not in dumped
    assert "家属当面质疑" not in dumped
    # 住院号只以加盐 HMAC 形式出现
    assert client.request_log[0].admission_hash
    assert ADMISSION_NO not in client.request_log[0].admission_hash


def test_error_messages_scrub_the_plaintext_admission_no() -> None:
    """HIS 回执把住院号原样带回来时，错误文本里也不能留明文。"""
    server = FakeWritebackServer(
        business_code="E2002",
        business_message=f"住院号 {ADMISSION_NO} 的费用行已退费",
    )
    client = _client(server)
    with pytest.raises(OutboundBusinessError) as excinfo:
        _run(client.post(REFUND_APPLY, _payload(), idempotency_key=IDEMPOTENCY_KEY))
    assert ADMISSION_NO not in str(excinfo.value)
    assert "***" in str(excinfo.value)


def test_failed_request_is_logged_with_error_code() -> None:
    """失败也要留日志（信息科要看得见发生了什么）。"""
    server = FakeWritebackServer(raise_exc=httpx.ReadTimeout("读超时"))
    client = _client(server)
    with pytest.raises(OutboundError):
        _run(client.post(REFUND_APPLY, _payload(), idempotency_key=IDEMPOTENCY_KEY))

    assert len(client.request_log) == 1
    entry = client.request_log[0]
    assert entry.outcome == "error"
    assert entry.error_code == ErrorCode.TIMEOUT_RETRYABLE
    assert entry.status_code == 0


def test_message_center_endpoint_uses_its_own_channel() -> None:
    """消息推送走自己的通道与凭据位。"""
    server = FakeWritebackServer()
    config = OutboundConfig(
        base_url=REAL_BASE_URL,
        token="mt",
        target=TARGET_MESSAGE_CENTER,
    )
    client = OutboundClient(config, transport=server.transport())
    receipt = _run(
        client.post(
            MESSAGE_NOTIFY,
            {"receiver": "收费组长李四", "title": "退费待授权", "body": "3 条待处理"},
            idempotency_key=IDEMPOTENCY_KEY,
        )
    )
    assert receipt.target == TARGET_MESSAGE_CENTER
    assert receipt.path == MESSAGE_NOTIFY.path
    assert server.requests[0]["path"] == MESSAGE_NOTIFY.path


def test_endpoint_table_covers_the_three_writebacks() -> None:
    """三处写回端点都在表里（退费 / 归档 / 备注），路径互不重复。"""
    keys = {endpoint.key for endpoint in OUTBOUND_ENDPOINTS.values()}
    assert {"refund_apply", "explanation_archive", "charge_remark"} <= keys
    paths = [endpoint.path for endpoint in OUTBOUND_ENDPOINTS.values()]
    assert len(paths) == len(set(paths))
    assert all(path.startswith("/") for path in paths)


def test_same_key_different_path_is_not_deduplicated_across_endpoints() -> None:
    """幂等台账按端点分：同一个键用在两个端点上不算重复提交。"""
    from inpatient_fee_explain.config.outbound import EXPLANATION_ARCHIVE

    server = FakeWritebackServer()
    client = _client(server)
    first = _run(
        client.post(REFUND_APPLY, _payload(), idempotency_key=IDEMPOTENCY_KEY)
    )
    second = _run(
        client.post(
            EXPLANATION_ARCHIVE,
            {
                "admissionNo": ADMISSION_NO,
                "explanationNo": "EX-0001",
                "items": [{"feeLineId": "FL20260315001", "amount": "12.00"}],
            },
            idempotency_key=IDEMPOTENCY_KEY,
        )
    )
    assert len(server.requests) == 2
    assert server.requests[0]["path"] != server.requests[1]["path"]
    assert first.receipt_no != second.receipt_no
    assert server.record_count == 2
