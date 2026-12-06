"""退费幂等写回验收（任务 32）。

退费是**动钱**的一步，这一层要守的是「不丢不重」：

* **重复提交单据数不变** —— 收费员点两下「提交退费」，本地单据表只有一张，
  HIS 侧也只有一张，第二次直接返回**原回执号**，一次都不出站；
* **退避次数上限** —— 可重试错误按指数退避重试，但**总发送次数 ≤ 3**
  （退避重试 ≤ 2 次），间隔 ``base·2^(n-1)``；不可重试错误一次就停；
* **超次进待办队列** —— 退避用尽仍失败的单子落 ``pending_writeback``，
  **保留幂等键与出站载荷**，界面标红等人重投，绝不静默丢弃；
* **待办重投仍不重复** —— 重投**复用同一个幂等键**，所以 HIS 侧不产生第二张单，
  本地单据表也不叠第二行。

另外守三条边界：

* **明文住院号不落盘** —— 单据表与待办表只存加盐 HMAC 与掩码，SQLite 字节里
  查不到明文住院号；重投时由人重新给出住院号，服务端比对 HMAC，对不上就拒；
* **请求不合格不出站** —— 缺条目 / 缺原因 / 缺依据指纹，一律不出站；
* **部分成功不整包丢弃** —— 失败的条目逐条留档并落待办。

替身说明：服务端由 ``tests/fake_his_writeback.py`` 顶替（内存写回台账 +
幂等台账），但**协议不替** —— 请求走 httpx 自己的协议栈，头与体都是真的
JSON，同一个 ``Idempotency-Key`` 重投返回同一份回执。

异步说明：退费服务是 ``async``（出站走 httpx 异步客户端），测试用
``asyncio.run`` 驱动，退避等待用注入的假 sleep（不真的等）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_his_writeback import FakeWritebackServer  # noqa: E402

from inpatient_fee_explain.adapters.base import ErrorCode  # noqa: E402
from inpatient_fee_explain.config.outbound import IDEMPOTENCY_HEADER, REFUND_APPLY  # noqa: E402
from inpatient_fee_explain.outbound.client import OutboundClient, OutboundConfig  # noqa: E402
from inpatient_fee_explain.outbound.refund import (  # noqa: E402
    DEFAULT_MAX_ATTEMPTS,
    ENV_BACKOFF_BASE,
    ENV_MAX_ATTEMPTS,
    PENDING_OPEN,
    PENDING_RESOLVED,
    SEVERITY_ERROR,
    SEVERITY_WARNING,
    STATUS_PARTIAL,
    STATUS_PENDING,
    STATUS_SUBMITTED,
    AdmissionMismatchError,
    RefundItem,
    RefundRequest,
    RefundRequestError,
    RefundService,
    RefundStore,
    backoff_delay,
    compute_idempotency_key,
    item_idempotency_key,
)

#: 测试里的住院号（**只在本测试文件里出现**；落盘物里不许出现明文）
ADMISSION_NO = "ZY20260315007"

#: 退避基数（测试里取小值，间隔本身另有断言）
BASE = 0.01
CAP = 0.05


class SleepRecorder:
    """假 sleep：记录退避间隔，不真的等。"""

    def __init__(self) -> None:
        self.delays: List[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


def make_items() -> List[RefundItem]:
    """两条待退费用行。"""
    return [
        RefundItem(
            fee_line_id="F0101",
            basis_fingerprint="b" * 64,
            item_code="0301001",
            item_name="静脉输液（含药物配置）",
            amount=Decimal("12.50"),
            source_row_ref="费用明细!2",
        ),
        RefundItem(
            fee_line_id="F0102",
            basis_fingerprint="c" * 64,
            item_code="0302005",
            item_name="血常规检查",
            amount=Decimal("25.00"),
            source_row_ref="费用明细!3",
        ),
    ]


def make_request(**kwargs: Any) -> RefundRequest:
    """一笔正常的退费申请。"""
    defaults: Dict[str, Any] = {
        "admission_no": ADMISSION_NO,
        "items": tuple(make_items()),
        "reason": "经核对，该笔费用与医嘱不符，按家属申请办理退费",
        "operator": "收费员张三",
        "approver": "收费组长李四",
        "explanation_no": "EX20260315001",
    }
    defaults.update(kwargs)
    return RefundRequest(**defaults)


def make_service(
    fake: FakeWritebackServer,
    store: RefundStore,
    *,
    sleeper: SleepRecorder = None,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> RefundService:
    """退费服务 + 假 HIS 写回服务端。

    ``base_url`` 用一个**非回环**地址：默认启动路径不得指向本地替身这条红线
    由 ``OutboundConfig`` 守住，这里靠注入的 MockTransport 不联网络。
    """
    config = OutboundConfig(base_url="https://his.example.internal", token="test-token")
    client = OutboundClient(config, transport=fake.transport())
    return RefundService(
        client,
        store,
        max_attempts=max_attempts,
        backoff_base=BASE,
        backoff_cap=CAP,
        sleep=sleeper or SleepRecorder(),
    )


def sent_idempotency_key(fake: FakeWritebackServer, index: int = -1) -> str:
    """取某次请求带的头里的幂等键（httpx 把头名归一成小写）。"""
    headers = {key.lower(): value for key, value in fake.requests[index]["headers"].items()}
    return headers.get(IDEMPOTENCY_HEADER.lower(), "")


# ---------------------------------------------------------------------------
# ① 重复提交：单据数不变
# ---------------------------------------------------------------------------


def test_duplicate_submit_keeps_one_document_and_returns_original_receipt() -> None:
    """同一笔退费提交两次 → 本地一张单据、HIS 一张单、第二次不出站。"""
    fake = FakeWritebackServer()
    store = RefundStore()
    service = make_service(fake, store)

    first = asyncio.run(service.submit(make_request()))
    assert first.status == STATUS_SUBMITTED
    assert first.receipt_no
    assert first.duplicate is False
    assert first.attempts == 1
    assert store.count_documents() == 1
    assert fake.record_count == 1
    assert len(fake.requests) == 1

    # 收费员又点了一次「提交退费」
    second = asyncio.run(service.submit(make_request()))
    assert second.status == STATUS_SUBMITTED
    assert second.receipt_no == first.receipt_no  # **原回执号**
    assert second.duplicate is True
    assert second.attempts == 0  # 幂等命中：一次都没出站

    # 单据数不变、HIS 侧单据数不变、请求数不变
    assert store.count_documents() == 1
    assert fake.record_count == 1
    assert len(fake.requests) == 1


def test_duplicate_submit_reuses_the_same_idempotency_key() -> None:
    """重复提交用的还是同一个幂等键（键变了他就当成另一笔了）。"""
    fake = FakeWritebackServer()
    store = RefundStore()
    service = make_service(fake, store)

    first = asyncio.run(service.submit(make_request()))
    asyncio.run(service.submit(make_request()))

    sent = sent_idempotency_key(fake, 0)
    assert sent == first.idempotency_key
    assert len(sent) == 64  # sha256 十六进制


def test_idempotency_key_is_stable_across_item_order_and_hides_plaintext() -> None:
    """幂等键 = sha256(住院号哈希 + 费用行号 + 依据指纹)；勾选顺序不影响键。"""
    from inpatient_fee_explain.audit.hmac import admission_hash

    adm_hash = admission_hash(ADMISSION_NO)
    items = make_items()
    key_a = compute_idempotency_key(adm_hash, items)
    key_b = compute_idempotency_key(adm_hash, list(reversed(items)))
    assert key_a == key_b  # 换个勾选顺序仍是同一笔

    # 单条键与公式逐字相符（测试内独立重算，不调产品函数）
    expected = hashlib.sha256(
        f"{adm_hash}|F0101|{'b' * 64}".encode("utf-8")
    ).hexdigest()
    assert item_idempotency_key(adm_hash, "F0101", "b" * 64) == expected

    # 键里没有明文住院号，也没有住院号哈希的明文
    assert ADMISSION_NO not in key_a
    assert adm_hash not in key_a


# ---------------------------------------------------------------------------
# ② 退避：次数上限与指数间隔
# ---------------------------------------------------------------------------


def test_retryable_failure_stops_at_max_attempts_with_exponential_backoff() -> None:
    """可重试错误（超时）：总发送 ≤ 3 次，间隔 base·2^(n-1)。"""
    fake = FakeWritebackServer(raise_exc=httpx.ReadTimeout("模拟 HIS 超时"))
    store = RefundStore()
    sleeper = SleepRecorder()
    service = make_service(fake, store, sleeper=sleeper)

    outcome = asyncio.run(service.submit(make_request()))

    assert outcome.status == STATUS_PENDING
    assert outcome.error_code == ErrorCode.TIMEOUT_RETRYABLE
    assert outcome.attempts == DEFAULT_MAX_ATTEMPTS == 3  # 上限 3 次
    assert len(fake.requests) == 3  # 出站 3 次，不多不少
    assert sleeper.delays == [pytest.approx(BASE), pytest.approx(BASE * 2)]
    assert outcome.backoff_delays == tuple(sleeper.delays)


def test_backoff_delay_is_exponential_and_capped() -> None:
    """退避间隔：指数递增且封顶。"""
    assert backoff_delay(1, base=0.5, cap=8.0) == pytest.approx(0.5)
    assert backoff_delay(2, base=0.5, cap=8.0) == pytest.approx(1.0)
    assert backoff_delay(3, base=0.5, cap=8.0) == pytest.approx(2.0)
    assert backoff_delay(9, base=0.5, cap=8.0) == pytest.approx(8.0)  # 封顶


def test_non_retryable_failure_does_not_retry() -> None:
    """不可重试错误（令牌无效）：一次就停，不退避、不重试。"""
    fake = FakeWritebackServer(business_code="E2003", business_message="令牌无效")
    store = RefundStore()
    sleeper = SleepRecorder()
    service = make_service(fake, store, sleeper=sleeper)

    outcome = asyncio.run(service.submit(make_request()))

    assert outcome.status == STATUS_PENDING
    assert outcome.error_code == ErrorCode.AUTH_FAILED
    assert outcome.attempts == 1
    assert len(fake.requests) == 1
    assert sleeper.delays == []  # 没退避


def test_backoff_parameters_are_configurable_from_env() -> None:
    """退避参数可配（环境变量）；非法值回退默认不抛异常。"""
    env = {
        ENV_MAX_ATTEMPTS: "2",
        ENV_BACKOFF_BASE: "0.25",
    }
    service = RefundService.from_env(
        OutboundClient(OutboundConfig(base_url="https://his.example.internal", token="t")),
        RefundStore(),
        env=env,
    )
    assert service.max_attempts == 2
    assert service.backoff_base == pytest.approx(0.25)

    broken = RefundService.from_env(
        OutboundClient(OutboundConfig(base_url="https://his.example.internal", token="t")),
        RefundStore(),
        env={ENV_MAX_ATTEMPTS: "abc", ENV_BACKOFF_BASE: "-1"},
    )
    assert broken.max_attempts == DEFAULT_MAX_ATTEMPTS
    assert broken.backoff_base == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# ③ 超次进待办队列
# ---------------------------------------------------------------------------


def test_failed_refund_lands_in_pending_queue_with_key_and_payload() -> None:
    """退避用尽 → 落 pending_writeback：保留幂等键与出站载荷，界面标黄/标红。"""
    fake = FakeWritebackServer(raise_exc=httpx.ReadTimeout("模拟 HIS 超时"))
    store = RefundStore()
    service = make_service(fake, store)

    outcome = asyncio.run(service.submit(make_request()))

    assert outcome.status == STATUS_PENDING
    assert outcome.needs_todo is True
    assert outcome.pending_id > 0
    assert store.count_pending(status=PENDING_OPEN) == 1

    row = store.get_pending(outcome.pending_id)
    assert row is not None
    assert row["idempotency_key"] == outcome.idempotency_key  # 幂等键留着，重投复用
    assert row["reason_code"] == ErrorCode.TIMEOUT_RETRYABLE
    assert row["retryable"] == 1
    assert row["severity"] == SEVERITY_WARNING  # 等一会儿重投即可 → 标黄
    assert row["next_action"]  # 有中文处置提示

    payload = json.loads(row["payload_json"])
    assert payload["items"][0]["feeLineId"] == "F0101"  # 出站载荷留着
    assert payload["items"][0]["amount"] == "12.50"
    assert payload["reason"].startswith("经核对")

    # 界面视图：给出标红/标黄、条目数与金额合计
    views = service.pending_queue()
    assert len(views) == 1
    view = views[0]
    assert view["highlight"] == "warning"
    assert view["item_count"] == 2
    assert view["amount_total"] == "37.50"
    assert view["idempotency_key"] == outcome.idempotency_key


def test_non_retryable_pending_is_marked_red() -> None:
    """不可重试的失败标红（要先解决权限/配置，不是等一会儿就好）。"""
    fake = FakeWritebackServer(http_status=401)
    store = RefundStore()
    service = make_service(fake, store)

    outcome = asyncio.run(service.submit(make_request()))
    assert outcome.status == STATUS_PENDING
    assert outcome.severity == SEVERITY_ERROR
    assert service.pending_queue()[0]["highlight"] == "danger"


def test_pending_queue_never_stacks_two_rows_for_the_same_refund() -> None:
    """同一笔退费反复失败 → 待办表只有一条（唯一键），不叠行。"""
    fake = FakeWritebackServer(raise_exc=httpx.ReadTimeout("模拟 HIS 超时"))
    store = RefundStore()
    service = make_service(fake, store)

    asyncio.run(service.submit(make_request()))
    asyncio.run(service.submit(make_request()))

    assert store.count_pending() == 1
    assert store.count_documents() == 1  # 单据表也不叠第二张


def test_partial_success_keeps_every_failed_row() -> None:
    """部分成功：受理了一部分，失败条目逐条留档，不整包丢弃。"""
    fake = FakeWritebackServer(
        failed_rows=[{"rowNo": "F0102", "code": "E2002", "message": "该行已退费"}]
    )
    store = RefundStore()
    service = make_service(fake, store)

    outcome = asyncio.run(service.submit(make_request()))

    assert outcome.status == STATUS_PARTIAL
    assert outcome.needs_todo is True
    assert list(outcome.failed_rows) == [
        {"row_ref": "F0102", "code": "E2002", "message": "该行已退费"}
    ]
    assert len(fake.requests) == 1  # 部分成功不重试（重试也退不成）
    assert store.count_pending(status=PENDING_OPEN) == 1
    assert store.count_documents(status=STATUS_PARTIAL) == 1


# ---------------------------------------------------------------------------
# ④ 待办重投仍不重复
# ---------------------------------------------------------------------------


def test_pending_retry_reuses_key_and_creates_no_second_document() -> None:
    """待办重投：同一个幂等键 → HIS 一张单、本地一张单，待办销账。"""
    fake = FakeWritebackServer(raise_exc=httpx.ReadTimeout("模拟 HIS 超时"))
    store = RefundStore()
    sleeper = SleepRecorder()
    service = make_service(fake, store, sleeper=sleeper)

    first = asyncio.run(service.submit(make_request()))
    assert first.status == STATUS_PENDING
    assert len(fake.requests) == 3  # 三次退避重试

    # HIS 恢复
    fake.raise_exc = None

    retried = asyncio.run(service.retry_pending(first.pending_id, ADMISSION_NO))
    assert retried.status == STATUS_SUBMITTED
    assert retried.receipt_no
    assert retried.idempotency_key == first.idempotency_key  # **同一个幂等键**

    # 重投带的键与首次一致
    retry_key = sent_idempotency_key(fake)
    assert retry_key == first.idempotency_key

    # 不丢不重：HIS 一张单、本地一张单、待办销账
    assert fake.record_count == 1
    assert store.count_documents() == 1
    assert store.count_pending(status=PENDING_OPEN) == 0
    assert store.get_pending(first.pending_id)["status"] == PENDING_RESOLVED


def test_retrying_a_resolved_pending_returns_the_original_receipt() -> None:
    """已销账的待办再点重投 → 直接返回原回执号，不出站。"""
    fake = FakeWritebackServer()
    store = RefundStore()
    service = make_service(fake, store)

    outcome = asyncio.run(service.submit(make_request()))
    assert outcome.status == STATUS_SUBMITTED
    sent_before = len(fake.requests)

    # 人为把这次退费置为待办（模拟超次失败后的状态），再重投
    store.enqueue_pending(
        endpoint_key=REFUND_APPLY.key,
        idempotency_key=outcome.idempotency_key,
        admission_hash_value=outcome.admission_hash,
        payload=make_request().to_payload(),
        reason_code=ErrorCode.TIMEOUT_RETRYABLE,
        reason_text="模拟超时",
    )
    pending = store.list_pending()[0]
    store.resolve_pending(int(pending["id"]), outcome.receipt_no)

    again = asyncio.run(service.retry_pending(int(pending["id"]), ADMISSION_NO))
    assert again.status == STATUS_SUBMITTED
    assert again.receipt_no == outcome.receipt_no
    assert again.duplicate is True
    assert len(fake.requests) == sent_before  # 没多发


def test_pending_retry_refuses_a_mismatched_admission_number() -> None:
    """重投的住院号与待办对不上 → 拒绝出站（防退错人）。"""
    fake = FakeWritebackServer(raise_exc=httpx.ReadTimeout("模拟 HIS 超时"))
    store = RefundStore()
    service = make_service(fake, store)

    outcome = asyncio.run(service.submit(make_request()))
    sent_before = len(fake.requests)

    with pytest.raises(AdmissionMismatchError):
        asyncio.run(service.retry_pending(outcome.pending_id, "ZY99999999999"))

    assert len(fake.requests) == sent_before  # 一个请求都没多发


# ---------------------------------------------------------------------------
# 边界：明文不落盘 / 请求不合格不出站
# ---------------------------------------------------------------------------


def test_plaintext_admission_number_never_reaches_the_disk(tmp_path: Path) -> None:
    """单据表与待办表里查不到明文住院号（只有加盐 HMAC 与掩码）。"""
    fake = FakeWritebackServer(raise_exc=httpx.ReadTimeout("模拟 HIS 超时"))
    db_path = tmp_path / "refund.db"
    store = RefundStore(db_path)
    service = make_service(fake, store)

    outcome = asyncio.run(service.submit(make_request()))
    assert outcome.status == STATUS_PENDING

    blob = db_path.read_bytes()
    assert ADMISSION_NO.encode("utf-8") not in blob

    row = store.get_pending(outcome.pending_id)
    assert row is not None
    assert "admissionNo" not in json.loads(row["payload_json"])  # 载荷里也不带明文
    assert row["masked_admission"].startswith("ZY")  # 只剩掩码
    assert "*" in row["masked_admission"]


def test_invalid_request_never_leaves_the_process() -> None:
    """缺条目 / 缺原因 / 缺依据指纹 → 不出站。"""
    fake = FakeWritebackServer()
    store = RefundStore()
    service = make_service(fake, store)

    with pytest.raises(RefundRequestError):
        asyncio.run(service.submit(make_request(items=())))
    with pytest.raises(RefundRequestError):
        asyncio.run(service.submit(make_request(reason="  ")))
    with pytest.raises(RefundRequestError):
        asyncio.run(
            service.submit(
                make_request(
                    items=(
                        RefundItem(fee_line_id="F0101", basis_fingerprint=""),
                    )
                )
            )
        )

    assert fake.requests == []  # 一个请求都没发出去
    assert store.count_documents() == 0
    assert store.count_pending() == 0


def test_refund_amount_is_decimal_and_serialised_as_two_decimal_text() -> None:
    """金额内部用 Decimal，出站按 HIS 接口惯例给两位小数字符串。"""
    fake = FakeWritebackServer()
    store = RefundStore()
    service = make_service(fake, store)

    request = make_request()
    assert request.amount_total == Decimal("37.50")

    asyncio.run(service.submit(request))
    body = fake.requests[0]["body"]
    assert body["items"][0]["amount"] == "12.50"
    assert body["items"][1]["amount"] == "25.00"
    assert isinstance(body["items"][0]["amount"], str)
