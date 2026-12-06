"""取数适配层 · 形态三（HIS 正式接口）验收。

覆盖任务 8 的五个要点：

* **凭据位**：``HIS_API_BASE_URL`` / ``HIS_API_TOKEN`` 全部从环境变量读，
  缺哪一项报哪一项，令牌不出现在任何错误文本里；
* **请求契约**：``POST`` + ``Authorization: Bearer`` + ``Idempotency-Key`` 头 +
  JSON 体（住院号 / 时间窗 / pullId）；
* **失败路径四类各有断言**：回执错误码、超时（与连接失败分开）、部分成功、
  幂等重投；
* **与另两条取数路逐字段相等**：同源样例走接口路与走 xlsx 路，
  产出逐字段相等的实体（含 ``source_row_ref`` 行号口径）；
* **脏行隔离与可选资源降级**：失败行进脏数据区带 HIS 行号；病历文书接口
  不可用不中断其余三张表。

替身说明：服务端由 ``tests/fake_his_api.py`` 顶替（内存批次 + 幂等台账），
但**协议不替** —— 请求走 httpx 自己的协议栈，头与体都是真的 JSON，
幂等语义也是真的（同键重投不生成第二份批次记录）。
"""

from __future__ import annotations

import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Mapping

import httpx
import pytest
from openpyxl import Workbook

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_his_api import FakeHisApiServer  # noqa: E402

from inpatient_fee_explain.adapters import (  # noqa: E402
    AdapterResult,
    ErrorCode,
    FeeDataAdapter,
    FeeError,
    HisApiAdapter,
    HisApiConfig,
    IdempotencyViolationError,
)
from inpatient_fee_explain.adapters.dropfile import read_sample_workbook  # noqa: E402
from inpatient_fee_explain.adapters.his_api import (  # noqa: E402
    ENV_BASE_URL,
    ENV_TOKEN,
)
from inpatient_fee_explain.config.his_api import (  # noqa: E402
    API_RESOURCES,
    IDEMPOTENCY_HEADER,
)

ADMISSION_NO = "ZY20260312001"
BASE_URL = "https://his-interface.test"

#: HIS 正式接口返回的英文驼峰字段
FEE_API_ROWS: List[Dict[str, Any]] = [
    {
        "feeLineId": "F001",
        "admissionNo": ADMISSION_NO,
        "itemCode": "0301001",
        "itemName": "静脉输液（含药物配置）",
        "amount": "12.50",
        "chargeType": "按次",
        "occurredAt": "2026-03-12T09:20:00+08:00",
        "category14": "11",
        "orderNo": "O20260312001",
    },
    {
        "feeLineId": "F002",
        "admissionNo": ADMISSION_NO,
        "itemCode": "0302005",
        "itemName": "血常规检查",
        "amount": "25.00",
        "chargeType": "按次",
        "occurredAt": "2026-03-12T10:05:00+08:00",
        "category14": "08",
        "orderNo": "O20260312002",
    },
]

ORDER_API_ROWS: List[Dict[str, Any]] = [
    {
        "orderNo": "O20260312001",
        "admissionNo": ADMISSION_NO,
        "itemCode": "0301001",
        "orderContent": "静脉输液（含药物配置），按次",
        "orderTime": "2026-03-12T08:30:00+08:00",
        "orderDept": "呼吸内科",
    },
    {
        "orderNo": "O20260312002",
        "admissionNo": ADMISSION_NO,
        "itemCode": "0302005",
        "orderContent": "血常规检查，按次",
        "orderTime": "2026-03-12T08:50:00+08:00",
        "orderDept": "检验科",
    },
]

EXEC_API_ROWS: List[Dict[str, Any]] = [
    {
        "executionNo": "E20260312001",
        "orderNo": "O20260312001",
        "execTime": "2026-03-12T09:18:00+08:00",
        "execNurse": "张护士",
        "execDept": "呼吸内科",
        "execResult": "已执行",
    },
    {
        "executionNo": "E20260312002",
        "orderNo": "O20260312002",
        "execTime": "2026-03-12T10:03:00+08:00",
        "execNurse": "李护士",
        "execDept": "检验科",
        "execResult": "已执行",
    },
]

NOTE_API_ROWS: List[Dict[str, Any]] = [
    {
        "noteId": "N20260312001",
        "admissionNo": ADMISSION_NO,
        "noteType": "首次病程记录",
        "noteContent": "患者神志清楚，予静脉输液治疗。",
        "noteTime": "2026-03-12T09:30:00+08:00",
        "author": "王医生",
    }
]

DATASETS = {
    "fee": FEE_API_ROWS,
    "order": ORDER_API_ROWS,
    "execution": EXEC_API_ROWS,
    "note": NOTE_API_ROWS,
}

#: 同源 xlsx（中文列名 + Excel 日期），用来与接口路逐字段比对
FEE_XLSX_HEADER = [
    "费用行号",
    "住院号",
    "项目编码",
    "项目名称",
    "金额",
    "计费方式",
    "发生时间",
    "费用类别14",
    "医嘱号",
]
ORDER_XLSX_HEADER = [
    "医嘱号",
    "住院号",
    "项目编码",
    "医嘱内容",
    "开立时间",
    "医嘱科室",
]
EXEC_XLSX_HEADER = ["执行号", "医嘱号", "执行时间", "执行护士", "执行科室", "执行结果"]
NOTE_XLSX_HEADER = ["文书号", "住院号", "文书类型", "文书内容", "文书时间", "作者"]


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


@pytest.fixture()
def server() -> FakeHisApiServer:
    return FakeHisApiServer(DATASETS)


@pytest.fixture()
def client(server: FakeHisApiServer):
    """一个走 MockTransport 的真 httpx 客户端（协议栈是真的，不联网络）。"""
    with httpx.Client(transport=server.transport(), base_url=BASE_URL) as http_client:
        yield http_client


def _adapter(server: FakeHisApiServer, client: httpx.Client, **kwargs: Any) -> HisApiAdapter:
    kwargs.setdefault("admission_no", ADMISSION_NO)
    kwargs.setdefault("config", HisApiConfig(base_url=BASE_URL, token="tok-abc"))
    kwargs.setdefault("pull_id", "2026-03-12")
    return HisApiAdapter(client=client, **kwargs)


def _write_xlsx(path: Path) -> Path:
    """造一份与接口回执同源的 xlsx 投递文件（行号口径与接口路一致）。"""
    workbook = Workbook()
    sheets = (
        (
            "费用明细",
            FEE_XLSX_HEADER,
            [
                [
                    "F001",
                    ADMISSION_NO,
                    "0301001",
                    "静脉输液（含药物配置）",
                    12.50,
                    "按次",
                    datetime(2026, 3, 12, 9, 20),
                    "11",
                    "O20260312001",
                ],
                [
                    "F002",
                    ADMISSION_NO,
                    "0302005",
                    "血常规检查",
                    25.00,
                    "按次",
                    datetime(2026, 3, 12, 10, 5),
                    "08",
                    "O20260312002",
                ],
            ],
        ),
        (
            "医嘱",
            ORDER_XLSX_HEADER,
            [
                [
                    "O20260312001",
                    ADMISSION_NO,
                    "0301001",
                    "静脉输液（含药物配置），按次",
                    datetime(2026, 3, 12, 8, 30),
                    "呼吸内科",
                ],
                [
                    "O20260312002",
                    ADMISSION_NO,
                    "0302005",
                    "血常规检查，按次",
                    datetime(2026, 3, 12, 8, 50),
                    "检验科",
                ],
            ],
        ),
        (
            "护理执行",
            EXEC_XLSX_HEADER,
            [
                [
                    "E20260312001",
                    "O20260312001",
                    datetime(2026, 3, 12, 9, 18),
                    "张护士",
                    "呼吸内科",
                    "已执行",
                ],
                [
                    "E20260312002",
                    "O20260312002",
                    datetime(2026, 3, 12, 10, 3),
                    "李护士",
                    "检验科",
                    "已执行",
                ],
            ],
        ),
        (
            "病历文书",
            NOTE_XLSX_HEADER,
            [
                [
                    "N20260312001",
                    ADMISSION_NO,
                    "首次病程记录",
                    "患者神志清楚，予静脉输液治疗。",
                    datetime(2026, 3, 12, 9, 30),
                    "王医生",
                ]
            ],
        ),
    )
    for index, (name, header, rows) in enumerate(sheets):
        sheet = workbook.active if index == 0 else workbook.create_sheet()
        sheet.title = name
        sheet.append(list(header))
        for row in rows:
            sheet.append(list(row))
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(path)
    return path


def _signature(entity: Any) -> Dict[str, Any]:
    """实体落盘形态（住院号已换 HMAC）；金额按数值比较，不按字面。"""
    data = entity.persist_dict()
    if "amount" in data:
        data["amount"] = Decimal(str(data["amount"])).normalize()
    return data


def _header(headers: Mapping[str, str], name: str) -> str:
    """按名字取请求头（HTTP 头名大小写不敏感）。"""
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return ""


# ---------------------------------------------------------------------------
# 端口与凭据位
# ---------------------------------------------------------------------------


def test_adapter_implements_the_fee_data_port(server, client) -> None:
    adapter = _adapter(server, client)
    assert isinstance(adapter, FeeDataAdapter)
    assert "正式接口" in adapter.describe()


def test_credentials_are_read_from_environment(monkeypatch, server) -> None:
    """凭据位只从环境变量读，值原样进请求头。"""
    monkeypatch.setenv(ENV_BASE_URL, BASE_URL)
    monkeypatch.setenv(ENV_TOKEN, "tok-from-env")

    with httpx.Client(transport=server.transport(), base_url=BASE_URL) as http_client:
        adapter = HisApiAdapter(admission_no=ADMISSION_NO, client=http_client)
        result = adapter.fetch()

    assert result.counts()["fee"] == 2
    headers = server.requests[0]["headers"]
    assert headers["authorization"] == "Bearer tok-from-env"


def test_missing_credential_reports_which_variable(monkeypatch) -> None:
    """缺哪一项就报哪一项，不给默认地址与默认令牌。"""
    for name in (ENV_BASE_URL, ENV_TOKEN):
        monkeypatch.delenv(name, raising=False)
    adapter = HisApiAdapter(admission_no=ADMISSION_NO)

    with pytest.raises(FeeError) as excinfo:
        adapter.fetch()
    assert excinfo.value.code == ErrorCode.DATA_SOURCE_UNAVAILABLE
    assert ENV_BASE_URL in excinfo.value.message
    assert ENV_TOKEN in excinfo.value.message
    assert excinfo.value.retryable is False


def test_token_never_appears_in_error_text(monkeypatch, server) -> None:
    """连接失败时，错误文本里不能出现令牌。"""
    monkeypatch.setenv(ENV_BASE_URL, BASE_URL)
    monkeypatch.setenv(ENV_TOKEN, "TopSecret123")

    broken = FakeHisApiServer(DATASETS, raise_exc=httpx.ConnectError("连接被拒"))
    with httpx.Client(transport=broken.transport(), base_url=BASE_URL) as http_client:
        adapter = HisApiAdapter(admission_no=ADMISSION_NO, client=http_client)
        with pytest.raises(FeeError) as excinfo:
            adapter.fetch()

    assert "TopSecret123" not in excinfo.value.message
    assert "TopSecret123" not in str(excinfo.value)


# ---------------------------------------------------------------------------
# 请求契约
# ---------------------------------------------------------------------------


def test_request_carries_idempotency_key_and_body(server, client) -> None:
    """请求头带幂等键与 Bearer 令牌；请求体带住院号、时间窗与 pullId。"""
    adapter = _adapter(
        server,
        client,
        since=datetime(2026, 3, 12),
        until=datetime(2026, 3, 13, 23, 59),
    )
    adapter.fetch()

    fee_request = next(req for req in server.requests if "fee-lines" in req["path"])
    assert fee_request["method"] == "POST"
    assert _header(fee_request["headers"], IDEMPOTENCY_HEADER)
    assert _header(fee_request["headers"], "Authorization") == "Bearer tok-abc"
    assert fee_request["body"]["admissionNo"] == ADMISSION_NO
    assert fee_request["body"]["since"].startswith("2026-03-12T00:00:00")
    assert fee_request["body"]["until"].startswith("2026-03-13T23:59:00")
    assert fee_request["body"]["pullId"] == "2026-03-12"


def test_idempotency_key_is_stable_per_pull_and_changes_with_pull_id(server, client) -> None:
    """同一批次（资源 + 住院号 + 时间窗 + pull_id）键不变；换批次键就变。"""
    adapter = _adapter(server, client)
    fee_resource = API_RESOURCES["fee"]

    first = adapter.idempotency_key(fee_resource)
    assert first == adapter.idempotency_key(fee_resource)
    # 不同资源 → 不同键
    assert first != adapter.idempotency_key(API_RESOURCES["order"])

    other = HisApiAdapter(
        admission_no=ADMISSION_NO,
        config=HisApiConfig(base_url=BASE_URL, token="tok-abc"),
        pull_id="2026-03-13",
    )
    assert other.idempotency_key(fee_resource) != first


# ---------------------------------------------------------------------------
# 失败路径一：回执错误码
# ---------------------------------------------------------------------------


def test_business_receipt_code_is_mapped_to_error_contract() -> None:
    """HIS 回执业务错误码 → 统一错误码 + 可重试分类。"""
    server = FakeHisApiServer(DATASETS, business_code="E1003", business_message="令牌已过期")
    with httpx.Client(transport=server.transport(), base_url=BASE_URL) as http_client:
        adapter = HisApiAdapter(
            admission_no=ADMISSION_NO,
            config=HisApiConfig(base_url=BASE_URL, token="tok-abc"),
            client=http_client,
        )
        with pytest.raises(FeeError) as excinfo:
            adapter.fetch()

    error = excinfo.value
    assert error.code == ErrorCode.AUTH_FAILED
    assert error.retryable is False
    assert "E1003" in error.message
    assert "令牌已过期" in error.message


def test_busy_receipt_code_is_retryable() -> None:
    """服务繁忙（E1005）是可重试的 —— 等一等再来。"""
    server = FakeHisApiServer(DATASETS, business_code="E1005")
    with httpx.Client(transport=server.transport(), base_url=BASE_URL) as http_client:
        adapter = HisApiAdapter(
            admission_no=ADMISSION_NO,
            config=HisApiConfig(base_url=BASE_URL, token="tok-abc"),
            client=http_client,
        )
        with pytest.raises(FeeError) as excinfo:
            adapter.fetch()

    assert excinfo.value.code == ErrorCode.DATA_SOURCE_UNAVAILABLE
    assert excinfo.value.retryable is True


def test_unknown_receipt_code_is_not_guessed() -> None:
    """码表里没有的错误码不猜语义：不可重试 + 原码透出 + 提示补充码表。"""
    server = FakeHisApiServer(DATASETS, business_code="E9999")
    with httpx.Client(transport=server.transport(), base_url=BASE_URL) as http_client:
        adapter = HisApiAdapter(
            admission_no=ADMISSION_NO,
            config=HisApiConfig(base_url=BASE_URL, token="tok-abc"),
            client=http_client,
        )
        with pytest.raises(FeeError) as excinfo:
            adapter.fetch()

    assert excinfo.value.code == ErrorCode.HIS_BUSINESS_ERROR
    assert excinfo.value.retryable is False
    assert "E9999" in excinfo.value.message
    assert "HIS_RECEIPT_CODES" in excinfo.value.message


# ---------------------------------------------------------------------------
# 失败路径二：超时与连接失败（分开）
# ---------------------------------------------------------------------------


def test_timeout_is_retryable_timeout_error() -> None:
    """超时 = 等一等再来（TIMEOUT_RETRYABLE，可重试）。"""
    server = FakeHisApiServer(DATASETS, raise_exc=httpx.ReadTimeout("读超时"))
    with httpx.Client(transport=server.transport(), base_url=BASE_URL) as http_client:
        adapter = HisApiAdapter(
            admission_no=ADMISSION_NO,
            config=HisApiConfig(base_url=BASE_URL, token="tok-abc"),
            client=http_client,
        )
        with pytest.raises(FeeError) as excinfo:
            adapter.fetch()

    assert excinfo.value.code == ErrorCode.TIMEOUT_RETRYABLE
    assert excinfo.value.retryable is True
    assert "超时" in excinfo.value.message


def test_connection_failure_is_retryable_data_source_error() -> None:
    """连不上 = 可重试，但错误码与超时分开。"""
    server = FakeHisApiServer(DATASETS, raise_exc=httpx.ConnectError("连接被拒"))
    with httpx.Client(transport=server.transport(), base_url=BASE_URL) as http_client:
        adapter = HisApiAdapter(
            admission_no=ADMISSION_NO,
            config=HisApiConfig(base_url=BASE_URL, token="tok-abc"),
            client=http_client,
        )
        with pytest.raises(FeeError) as excinfo:
            adapter.fetch()

    assert excinfo.value.code == ErrorCode.DATA_SOURCE_UNAVAILABLE
    assert excinfo.value.retryable is True
    assert excinfo.value.code != ErrorCode.TIMEOUT_RETRYABLE


def test_server_error_is_retryable() -> None:
    """HIS 侧 5xx 是它自己的问题，可重试。"""
    server = FakeHisApiServer(DATASETS, http_status=503)
    with httpx.Client(transport=server.transport(), base_url=BASE_URL) as http_client:
        adapter = HisApiAdapter(
            admission_no=ADMISSION_NO,
            config=HisApiConfig(base_url=BASE_URL, token="tok-abc"),
            client=http_client,
        )
        with pytest.raises(FeeError) as excinfo:
            adapter.fetch()

    assert excinfo.value.code == ErrorCode.DATA_SOURCE_UNAVAILABLE
    assert excinfo.value.retryable is True


def test_unauthorized_status_is_auth_failure() -> None:
    """401 = 令牌不对，重试没用。"""
    server = FakeHisApiServer(DATASETS, http_status=401)
    with httpx.Client(transport=server.transport(), base_url=BASE_URL) as http_client:
        adapter = HisApiAdapter(
            admission_no=ADMISSION_NO,
            config=HisApiConfig(base_url=BASE_URL, token="tok-abc"),
            client=http_client,
        )
        with pytest.raises(FeeError) as excinfo:
            adapter.fetch()

    assert excinfo.value.code == ErrorCode.AUTH_FAILED
    assert excinfo.value.retryable is False


def test_non_json_body_is_schema_error() -> None:
    """返回的不是 JSON（多半是网关登录页）→ 明确报错，不当数据算。"""
    server = FakeHisApiServer(DATASETS, body_override={"not": "envelope"})
    with httpx.Client(transport=server.transport(), base_url=BASE_URL) as http_client:
        adapter = HisApiAdapter(
            admission_no=ADMISSION_NO,
            config=HisApiConfig(base_url=BASE_URL, token="tok-abc"),
            client=http_client,
        )
        with pytest.raises(FeeError) as excinfo:
            adapter.fetch()

    assert excinfo.value.code == ErrorCode.SCHEMA_ERROR
    assert excinfo.value.retryable is False


# ---------------------------------------------------------------------------
# 失败路径三：部分成功
# ---------------------------------------------------------------------------


def test_partial_success_keeps_good_rows_and_records_failed_rows() -> None:
    """部分成功：成功行进实体，失败行逐条留档，**不整包丢弃**。"""
    server = FakeHisApiServer(
        DATASETS,
        failed_rows={
            "fee": [
                {
                    "rowNo": 3,
                    "code": "E1002",
                    "message": "金额不是有效数字",
                    "field": "amount",
                }
            ]
        },
    )
    with httpx.Client(transport=server.transport(), base_url=BASE_URL) as http_client:
        adapter = HisApiAdapter(
            admission_no=ADMISSION_NO,
            config=HisApiConfig(base_url=BASE_URL, token="tok-abc"),
            client=http_client,
        )
        result = adapter.fetch()

    # 费用这一路是部分成功：成功行留下、失败行逐条留档
    assert len(result.fee_lines) == 2
    assert len(result.dirty_rows) == 1
    dirty = result.dirty_rows[0]
    # 失败行号 3（批次数据行第 3 行）→ ref 行号 4（行 1 留给批次头）
    assert dirty.source_row_ref == "费用明细!4"
    assert "E1002" in dirty.reason
    assert dirty.entity == "fee"
    assert any(note.issue == "接口部分成功" for note in result.structural_notes)
    # 其余三张表照常取到
    assert result.counts()["order"] == 2
    assert result.counts()["execution"] == 2


def test_partial_success_does_not_drop_successful_rows() -> None:
    """部分成功里成功的那几行必须留下（丢掉的行就是查无对账的窟窿）。"""
    mixed = list(FEE_API_ROWS) + [
        {
            "feeLineId": "F900",
            "admissionNo": ADMISSION_NO,
            "itemCode": "0310001",
            "itemName": "微量泵泵入",
            "amount": "",
            "chargeType": "按次",
            "occurredAt": "2026-03-14T15:00:00+08:00",
            "category14": "07",
            "orderNo": "O20260312011",
        }
    ]
    datasets = dict(DATASETS)
    datasets["fee"] = mixed
    server = FakeHisApiServer(datasets)
    with httpx.Client(transport=server.transport(), base_url=BASE_URL) as http_client:
        adapter = HisApiAdapter(
            admission_no=ADMISSION_NO,
            config=HisApiConfig(base_url=BASE_URL, token="tok-abc"),
            client=http_client,
        )
        result = adapter.fetch()

    assert len(result.fee_lines) == 2
    assert len(result.dirty_rows) == 1
    # 金额为空的那行进的是脏数据区，不是实体列表
    assert result.dirty_rows[0].source_row_ref == "费用明细!4"
    assert "金额为空" in result.dirty_rows[0].reason
    assert all(fee.fee_line_id != "F900" for fee in result.fee_lines)


# ---------------------------------------------------------------------------
# 失败路径四：幂等重投
# ---------------------------------------------------------------------------


def test_repeat_delivery_does_not_create_a_second_record(server, client) -> None:
    """同一批次重复投递：HIS 侧不产生第二份记录，回执号与数据一致。"""
    adapter = _adapter(server, client)

    first = adapter.fetch()
    records_after_first = server.record_count
    requests_after_first = len(server.requests)

    second = adapter.fetch()

    assert server.record_count == records_after_first, "重复投递产生了第二份批次记录"
    assert len(server.requests) == requests_after_first * 2, "第二次投递没有真的发出去"
    assert first.counts() == second.counts()
    assert [fee.fee_line_id for fee in first.fee_lines] == [
        fee.fee_line_id for fee in second.fee_lines
    ]
    # 幂等键一致
    keys = {request["idempotency_key"] for request in server.requests}
    assert len(keys) == 4, "四个资源各自的幂等键应稳定且互不相同"


def test_repeat_delivery_returns_the_same_receipt_no(server, client) -> None:
    """重投拿到同一个回执号 —— 业务层据此确认没有第二张单。"""
    adapter = _adapter(server, client)
    first = adapter.fetch()
    second = adapter.fetch()

    first_receipts = {item["path"]: item["receipt_no"] for item in first.meta["receipts"]}
    second_receipts = {item["path"]: item["receipt_no"] for item in second.meta["receipts"]}
    assert first_receipts == second_receipts
    assert all(receipt for receipt in first_receipts.values())


def test_receipt_meta_carries_receipt_no_and_fetch_time(server, client) -> None:
    """回执号与抓取时刻随内部结构往下传（界面要能显示「本次取数是哪一批」）。"""
    adapter = _adapter(server, client)
    result = adapter.fetch()

    receipts = result.meta["receipts"]
    assert len(receipts) == 4
    fee_receipt = next(item for item in receipts if "fee-lines" in item["path"])
    assert fee_receipt["receipt_no"].startswith("HIS-RCP-")
    assert fee_receipt["fetched_at"]
    assert fee_receipt["row_count"] == 2


def test_idempotency_violation_is_reported(server, client) -> None:
    """HIS 若没按幂等键去重（同键不同回执号）→ 报契约违约，不悄悄当新批次。"""
    broken = FakeHisApiServer(DATASETS, ignore_idempotency=True)
    with httpx.Client(transport=broken.transport(), base_url=BASE_URL) as http_client:
        adapter = HisApiAdapter(
            admission_no=ADMISSION_NO,
            config=HisApiConfig(base_url=BASE_URL, token="tok-abc"),
            client=http_client,
            pull_id="2026-03-12",
        )
        adapter.fetch()
        with pytest.raises(IdempotencyViolationError) as excinfo:
            adapter.fetch()

    error = excinfo.value
    assert error.code == ErrorCode.HIS_IDEMPOTENCY_VIOLATION
    assert error.retryable is False
    assert error.first_receipt != error.second_receipt
    assert "Idempotency-Key" in error.message


# ---------------------------------------------------------------------------
# 内部结构与另两条取数路逐字段相等
# ---------------------------------------------------------------------------


def test_api_route_produces_the_same_internal_structure(server, client) -> None:
    """接口路产出的也是同一个内部结构 ``AdapterResult``。"""
    result = _adapter(server, client).fetch()
    assert isinstance(result, AdapterResult)
    assert set(result.entities) == {"fee", "order", "execution", "note"}
    assert result.is_clean is True
    assert result.counts() == {"fee": 2, "order": 2, "execution": 2, "note": 1}


def test_api_route_matches_dropfile_route_field_by_field(tmp_path, server, client) -> None:
    """同源数据走接口路与走 xlsx 路，四类实体逐字段相等。"""
    path = _write_xlsx(tmp_path / "same.xlsx")
    from_xlsx = read_sample_workbook(path)
    from_api = _adapter(server, client).fetch()

    assert from_api.counts() == from_xlsx.counts()
    for kind in ("fee", "order", "execution", "note"):
        left = from_xlsx.entities[kind]
        right = from_api.entities[kind]
        assert len(left) == len(right) > 0
        for one, two in zip(left, right):
            assert _signature(one) == _signature(two)


def test_row_reference_is_the_same_in_both_routes(tmp_path, server, client) -> None:
    """行号口径一致：两条路都给出「费用明细!2」，能逐行对照。"""
    path = _write_xlsx(tmp_path / "same.xlsx")
    from_xlsx = read_sample_workbook(path)
    from_api = _adapter(server, client).fetch()

    assert [fee.source_row_ref for fee in from_xlsx.fee_lines] == [
        fee.source_row_ref for fee in from_api.fee_lines
    ]
    assert from_api.fee_lines[0].source_row_ref == "费用明细!2"
    assert from_api.orders[0].source_row_ref == "医嘱!2"
    assert from_api.executions[0].source_row_ref == "护理执行!2"
    assert from_api.notes[0].source_row_ref == "病历文书!2"


# ---------------------------------------------------------------------------
# 脏行隔离与可选资源降级
# ---------------------------------------------------------------------------


def test_dirty_row_is_isolated_with_row_reference() -> None:
    """金额为空的行 → 脏数据区，带 HIS 行号，不进实体列表。"""
    datasets = dict(DATASETS)
    datasets["fee"] = list(FEE_API_ROWS) + [
        {
            "feeLineId": "F900",
            "admissionNo": ADMISSION_NO,
            "itemCode": "0310001",
            "itemName": "微量泵泵入",
            "amount": "",
            "chargeType": "按次",
            "occurredAt": "2026-03-14T15:00:00+08:00",
            "category14": "07",
            "orderNo": "O20260312011",
        }
    ]
    server = FakeHisApiServer(datasets)
    with httpx.Client(transport=server.transport(), base_url=BASE_URL) as http_client:
        result = _adapter(server, http_client).fetch()

    assert len(result.fee_lines) == 2
    assert len(result.dirty_rows) == 1
    dirty = result.dirty_rows[0]
    assert dirty.source_row_ref == "费用明细!4"
    assert "金额为空" in dirty.reason
    assert all(fee.fee_line_id != "F900" for fee in result.fee_lines)


def test_missing_optional_note_endpoint_does_not_abort_other_resources() -> None:
    """病历文书接口挂了 → 不中断其余三张表，但要说清楚。"""
    server = FakeHisApiServer(
        DATASETS,
        http_status_by_path={API_RESOURCES["note"].path: 404},
    )
    with httpx.Client(transport=server.transport(), base_url=BASE_URL) as http_client:
        result = _adapter(server, http_client).fetch()

    assert result.counts() == {"fee": 2, "order": 2, "execution": 2, "note": 0}
    assert any(note.issue == "接口不可用" for note in result.structural_notes)


def test_admission_no_is_injected_when_rows_omit_it() -> None:
    """接口行里没带住院号（住院号在请求体里）→ 用请求里的补上，不整批判脏。"""
    datasets = dict(DATASETS)
    datasets["fee"] = [
        {key: value for key, value in row.items() if key != "admissionNo"}
        for row in FEE_API_ROWS
    ]
    server = FakeHisApiServer(datasets)
    with httpx.Client(transport=server.transport(), base_url=BASE_URL) as http_client:
        result = _adapter(server, http_client).fetch()

    assert len(result.fee_lines) == 2
    assert result.is_clean is True
    assert result.fee_lines[0].admission_no == ADMISSION_NO


def test_request_log_carries_no_plain_admission_no(server, client) -> None:
    """请求日志只记端点 / 幂等键 / 耗时 / 状态码，不记住院号明文。"""
    adapter = _adapter(server, client)
    adapter.fetch()

    assert adapter.request_log
    for record in adapter.request_log:
        assert record.path
        assert record.idempotency_key
        assert ADMISSION_NO not in str(record.as_dict() if hasattr(record, "as_dict") else record)
    assert "tok-abc" not in str([r.__dict__ for r in adapter.request_log])
