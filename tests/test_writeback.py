"""写回去向三处 + 「未经勾选不得出站」的确认回写闭环（任务 34）。

这一层守的是**钱**：退费申请一旦送进 HIS 审批流，就是真的资金状态。所以断言
只有三条主线：

* **未经勾选 / 未经授权，一个字节都不许出站** —— 两种越权场景各造一次，
  断言**出站客户端一次都没被调用**（不是「发出去再过滤」：那样 HIS 侧已经
  收到了未经确认的条目）；
* **三个写回去向各自有回执落库** —— 退费、解释单归档、收费备注（含院内
  消息推送）逐处留回执号，界面上能逐处核对；
* **一处失败不回滚另一处** —— 退费已生效之后备注回写失败，不能反过来把
  退费撤掉（源实现 ``_call_tool`` 把工具异常翻成 ``is_error=True`` 结果，
  本产品把这条骨架用在三处写回的编排上）。

另外守三条边界：**明文住院号不落盘**（回执台账只存 HMAC + 掩码 + 载荷
指纹）、**字段规范与端点契约不漂移**、**被拒绝的写回也记审计**。

替身说明：服务端由 ``tests/fake_his_writeback.py`` 顶替（内存写回台账 +
幂等台账），但**协议不替** —— 请求走 httpx 自己的协议栈，头与体都是真的
JSON，同一个 ``Idempotency-Key`` 重投返回同一份回执。
"""

from __future__ import annotations

import asyncio
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_his_writeback import FakeWritebackServer  # noqa: E402

from inpatient_fee_explain.adapters.base import ErrorCode  # noqa: E402
from inpatient_fee_explain.audit.ledger import (  # noqa: E402
    ACTION_WRITEBACK_AUTHORIZED,
    ACTION_WRITEBACK_REJECTED,
    ACTION_WRITEBACK_SELECTED,
    ACTION_WRITEBACK_SUBMITTED,
    AuditLedger,
)
from inpatient_fee_explain.config.outbound import (  # noqa: E402
    ENDPOINT_BY_PATH,
    IDEMPOTENCY_HEADER,
)
from inpatient_fee_explain.outbound.client import OutboundClient, OutboundConfig  # noqa: E402
from inpatient_fee_explain.outbound.refund import (  # noqa: E402
    RefundService,
    RefundStore,
)
from inpatient_fee_explain.outbound.writeback import (  # noqa: E402
    AUTHORIZED_DESTINATIONS,
    CONFIRM_AUTHORIZED,
    CONFIRM_SELECTED,
    DESTINATIONS,
    PAYLOAD_SPECS,
    WRITEBACK_DESTINATIONS,
    ConfirmationMissingError,
    ConfirmationStore,
    WritebackItem,
    WritebackNotAllowedError,
    WritebackReceiptStore,
    WritebackService,
)

#: 测试里的住院号（**只在本测试文件里出现**；落盘物里不许出现明文）
ADMISSION_NO = "ZY20260315021"

#: 住院消息中心地址（替身用同一个 MockTransport，靠 base_url 区分通道）
HIS_BASE_URL = "https://his.example.internal"
MESSAGE_BASE_URL = "https://message.example.internal"


class SleepRecorder:
    """假 sleep：记录退避间隔，不真的等。"""

    def __init__(self) -> None:
        self.delays: List[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


def make_items() -> List[WritebackItem]:
    """两条待写回的费用行。"""
    return [
        WritebackItem(
            fee_line_id="F0101",
            basis_fingerprint="b" * 64,
            item_code="0301001",
            item_name="静脉输液（含药物配置）",
            amount=Decimal("12.50"),
            source_row_ref="费用明细!2",
            occurred_at="2026-03-12 09:20:00+08:00",
            charge_type="按次",
        ),
        WritebackItem(
            fee_line_id="F0102",
            basis_fingerprint="c" * 64,
            item_code="0302005",
            item_name="血常规检查",
            amount=Decimal("25.00"),
            source_row_ref="费用明细!3",
            occurred_at="2026-03-12 10:05:00+08:00",
            charge_type="按次",
        ),
    ]


def make_service(
    fake: FakeWritebackServer,
    *,
    message_fake: FakeWritebackServer = None,
    confirmations: ConfirmationStore = None,
    receipts: WritebackReceiptStore = None,
    audit: AuditLedger = None,
) -> WritebackService:
    """写回服务 + 假 HIS 写回服务端。

    ``base_url`` 用**非回环**地址：默认启动路径不得指向本地替身这条红线由
    ``OutboundConfig`` 守住，这里靠注入的 MockTransport 不联网络。
    """
    config = OutboundConfig(base_url=HIS_BASE_URL, token="test-token")
    client = OutboundClient(config, transport=fake.transport())
    message_client = None
    if message_fake is not None:
        message_config = OutboundConfig(
            base_url=MESSAGE_BASE_URL, token="test-message-token", target="message_center"
        )
        message_client = OutboundClient(message_config, transport=message_fake.transport())
    refund_store = RefundStore(":memory:")
    refund_service = RefundService(
        client,
        refund_store,
        backoff_base=0.01,
        backoff_cap=0.05,
        sleep=SleepRecorder(),
    )
    return WritebackService(
        client,
        confirmations if confirmations is not None else ConfirmationStore(":memory:"),
        receipts=receipts if receipts is not None else WritebackReceiptStore(":memory:"),
        audit=audit,
        refund_service=refund_service,
        message_client=message_client,
    )


def confirm_all(
    service: WritebackService,
    items: List[WritebackItem],
    *,
    operator: str = "收费员张三",
    approver: str = "收费组长李四",
    authorize: bool = True,
) -> None:
    """给一批条目走完「勾选（+ 授权）」。"""
    for item in items:
        service.select(admission_no=ADMISSION_NO, item=item, actor=operator)
        if authorize:
            service.authorize(admission_no=ADMISSION_NO, item=item, actor=approver)


def sent_idempotency_key(fake: FakeWritebackServer, index: int = -1) -> str:
    """取某次请求带的头里的幂等键（httpx 把头名归一成小写）。"""
    headers = {key.lower(): value for key, value in fake.requests[index]["headers"].items()}
    return headers.get(IDEMPOTENCY_HEADER.lower(), "")


# ---------------------------------------------------------------------------
# ① 三个写回去向：各有回执落库
# ---------------------------------------------------------------------------


def test_refund_writeback_records_receipt_and_hits_refund_endpoint() -> None:
    """退费申请：勾选 + 授权齐了才出站，回执落库。"""
    fake = FakeWritebackServer()
    receipts = WritebackReceiptStore(":memory:")
    service = make_service(fake, receipts=receipts)
    items = make_items()
    confirm_all(service, items)

    outcome = asyncio.run(
        service.submit_refund(
            admission_no=ADMISSION_NO,
            items=items,
            reason="经核对，该笔费用与医嘱不符，按家属申请办理退费",
            operator="收费员张三",
            approver="收费组长李四",
            explanation_no="EX20260315002",
        )
    )

    assert outcome.status == "submitted"
    assert outcome.receipt_no.startswith("HIS-TK")
    assert outcome.item_count == 2
    assert outcome.amount_total == "37.50"
    # 出站契约：端点、幂等键、条目
    assert len(fake.requests) == 1
    assert fake.requests[0]["path"] == "/api/v1/fee/refund/apply"
    assert sent_idempotency_key(fake)
    body = fake.requests[0]["body"]
    assert [item["feeLineId"] for item in body["items"]] == ["F0101", "F0102"]
    assert body["items"][0]["amount"] == "12.50"
    assert body["items"][0]["basisFingerprint"] == "b" * 64
    # 回执落库：退费这一处有一条
    rows = receipts.list_for_admission(outcome.admission_hash)
    assert len(rows) == 1
    assert rows[0]["endpoint_key"] == "refund_apply"
    assert rows[0]["receipt_no"] == outcome.receipt_no
    assert rows[0]["status"] == "submitted"
    assert rows[0]["item_count"] == 2


def test_explanation_archive_writeback_records_receipt() -> None:
    """解释单归档：只需勾选（复核），不需组长授权。"""
    fake = FakeWritebackServer()
    receipts = WritebackReceiptStore(":memory:")
    service = make_service(fake, receipts=receipts)
    items = make_items()
    confirm_all(service, items, authorize=False)

    outcome = asyncio.run(
        service.archive_explanation(
            admission_no=ADMISSION_NO,
            explanation_no="EX20260315002",
            items=items,
            operator="收费员张三",
            archive_remark="家属当面质疑，已逐项回溯",
        )
    )

    assert outcome.status == "submitted"
    assert fake.requests[0]["path"] == "/api/v1/fee/explanation/archive"
    body = fake.requests[0]["body"]
    assert body["explanationNo"] == "EX20260315002"
    assert body["items"][0]["occurredAt"].startswith("2026-03-12")
    rows = receipts.list_for_admission(outcome.admission_hash)
    assert [row["endpoint_key"] for row in rows] == ["explanation_archive"]


def test_charge_remark_writeback_records_receipt() -> None:
    """收费备注回写：备注 + 关联的费用行号一起写回 HIS。"""
    fake = FakeWritebackServer()
    receipts = WritebackReceiptStore(":memory:")
    service = make_service(fake, receipts=receipts)
    items = make_items()
    confirm_all(service, items, authorize=False)

    outcome = asyncio.run(
        service.write_charge_remark(
            admission_no=ADMISSION_NO,
            items=items,
            remark="已按医嘱与执行记录逐项核对，费用属实",
            operator="收费员张三",
            explanation_no="EX20260315002",
            refund_receipt_no="HIS-TK-202603120001",
        )
    )

    assert outcome.status == "submitted"
    assert fake.requests[0]["path"] == "/api/v1/fee/remark"
    body = fake.requests[0]["body"]
    assert body["remark"].startswith("已按医嘱")
    assert body["feeLineIds"] == ["F0101", "F0102"]
    rows = receipts.list_for_admission(outcome.admission_hash)
    assert [row["endpoint_key"] for row in rows] == ["charge_remark"]


def test_message_notify_uses_its_own_channel() -> None:
    """院内消息推送走**消息中心**通道（凭据位与 HIS 不同）。"""
    fake = FakeWritebackServer()
    message_fake = FakeWritebackServer()
    receipts = WritebackReceiptStore(":memory:")
    service = make_service(fake, message_fake=message_fake, receipts=receipts)
    items = make_items()
    confirm_all(service, items, authorize=False)

    outcome = asyncio.run(
        service.notify_message(
            receiver="收费组长李四",
            title="有一笔住院费用待授权",
            body="住院 ZY****21 有一笔费用待退，请授权。",
            admission_no=ADMISSION_NO,
            items=items,
            biz_type="fee_refund",
            biz_id="EX20260315002",
        )
    )

    assert outcome.status == "submitted"
    # HIS 通道一次都没被调用
    assert fake.requests == []
    assert message_fake.requests[0]["path"] == "/api/v1/notify"
    rows = receipts.list_for_admission(outcome.admission_hash)
    assert [row["endpoint_key"] for row in rows] == ["message_notify"]


def test_three_writebacks_each_have_a_receipt_row() -> None:
    """三处写回各有一条回执落库（收齐再展示，不是一句「提交成功」）。"""
    fake = FakeWritebackServer()
    receipts = WritebackReceiptStore(":memory:")
    service = make_service(fake, receipts=receipts)
    items = make_items()
    confirm_all(service, items)

    refund = asyncio.run(
        service.submit_refund(
            admission_no=ADMISSION_NO,
            items=items,
            reason="经核对，该笔费用与医嘱不符",
            operator="收费员张三",
            approver="收费组长李四",
        )
    )
    archive = asyncio.run(
        service.archive_explanation(
            admission_no=ADMISSION_NO,
            explanation_no="EX20260315002",
            items=items,
            operator="收费员张三",
        )
    )
    remark = asyncio.run(
        service.write_charge_remark(
            admission_no=ADMISSION_NO,
            items=items,
            remark="已逐项核对",
            operator="收费员张三",
        )
    )

    rows = receipts.list_for_admission(refund.admission_hash)
    assert [row["endpoint_key"] for row in rows] == list(WRITEBACK_DESTINATIONS)
    assert all(row["receipt_no"] for row in rows)
    assert len({row["idempotency_key"] for row in rows}) == 3
    # 三个回执号互不相同（HIS 侧逐笔生成）
    assert len({row["receipt_no"] for row in rows}) == 3
    assert archive.receipt_no and remark.receipt_no


# ---------------------------------------------------------------------------
# ② 未经勾选 / 未经授权：一律不出站
# ---------------------------------------------------------------------------


def test_unselected_item_never_leaves_the_process() -> None:
    """未勾选的条目：**出站客户端一次都不被调用**。"""
    fake = FakeWritebackServer()
    audit = AuditLedger(":memory:")
    service = make_service(fake, audit=audit)
    items = make_items()
    # 只确认第一条，第二条没勾选
    confirm_all(service, items[:1])

    with pytest.raises(WritebackNotAllowedError) as excinfo:
        asyncio.run(
            service.submit_refund(
                admission_no=ADMISSION_NO,
                items=items,
                reason="经核对，该笔费用与医嘱不符",
                operator="收费员张三",
                approver="收费组长李四",
            )
        )

    assert excinfo.value.code == ErrorCode.WRITEBACK_NOT_ALLOWED
    assert excinfo.value.retryable is False
    assert fake.requests == []
    assert [entry["fee_line_id"] for entry in excinfo.value.rejected] == ["F0102"]
    assert excinfo.value.rejected[0]["reason"] == "未勾选"
    # 被拒绝的写回也记审计
    assert audit.count(action=ACTION_WRITEBACK_REJECTED) == 1
    assert audit.count(action=ACTION_WRITEBACK_SUBMITTED) == 0


def test_unauthorized_item_never_leaves_the_process() -> None:
    """已勾选但**未授权**（组长没点头）：一样不出站。"""
    fake = FakeWritebackServer()
    audit = AuditLedger(":memory:")
    service = make_service(fake, audit=audit)
    items = make_items()
    confirm_all(service, items, authorize=False)

    with pytest.raises(WritebackNotAllowedError) as excinfo:
        asyncio.run(
            service.submit_refund(
                admission_no=ADMISSION_NO,
                items=items,
                reason="经核对，该笔费用与医嘱不符",
                operator="收费员张三",
                approver="收费组长李四",
            )
        )

    assert excinfo.value.rejected[0]["reason"] == "未授权"
    assert fake.requests == []
    assert audit.count(action=ACTION_WRITEBACK_REJECTED) == 1


def test_authorization_is_bound_to_the_basis_it_was_given_for() -> None:
    """依据变了 = 另一件事：旧授权当场作废，不拿旧授权退新条目。"""
    fake = FakeWritebackServer()
    service = make_service(fake)
    item = make_items()[0]
    service.select(admission_no=ADMISSION_NO, item=item, actor="收费员张三")
    service.authorize(admission_no=ADMISSION_NO, item=item, actor="收费组长李四")

    # 依据变了（重新归因后指纹变化）→ 重新勾选，旧授权作废
    changed = WritebackItem(
        fee_line_id=item.fee_line_id,
        basis_fingerprint="d" * 64,
        item_code=item.item_code,
        item_name=item.item_name,
        amount=item.amount,
        source_row_ref=item.source_row_ref,
    )
    service.select(admission_no=ADMISSION_NO, item=changed, actor="收费员张三")

    row = service.confirmations.get(admission_hash=outcome_hash(ADMISSION_NO), fee_line_id=item.fee_line_id)
    assert row is not None
    assert row["status"] == CONFIRM_SELECTED
    assert row["approver"] == ""

    with pytest.raises(WritebackNotAllowedError) as excinfo:
        asyncio.run(
            service.submit_refund(
                admission_no=ADMISSION_NO,
                items=[changed],
                reason="经核对，该笔费用与医嘱不符",
                operator="收费员张三",
            )
        )
    assert excinfo.value.rejected[0]["reason"] == "未授权"
    assert fake.requests == []


def test_authorization_without_selection_is_refused() -> None:
    """没勾选就授权 —— 这一步本身就不该发生，直接拒绝。"""
    service = make_service(FakeWritebackServer())
    item = make_items()[0]
    with pytest.raises(ConfirmationMissingError):
        service.authorize(admission_no=ADMISSION_NO, item=item, actor="收费组长李四")


def test_selection_and_authorization_are_audited() -> None:
    """勾选与授权都留痕（谁、何时、哪一行）。"""
    audit = AuditLedger(":memory:")
    service = make_service(FakeWritebackServer(), audit=audit)
    item = make_items()[0]
    service.select(admission_no=ADMISSION_NO, item=item, actor="收费员张三")
    service.authorize(admission_no=ADMISSION_NO, item=item, actor="收费组长李四")

    assert audit.count(action=ACTION_WRITEBACK_SELECTED) == 1
    assert audit.count(action=ACTION_WRITEBACK_AUTHORIZED) == 1
    events = audit.events(action=ACTION_WRITEBACK_SELECTED)
    assert events[0]["actor"] == "收费员张三"
    assert events[0]["detail_ref"] == "费用明细!2"
    assert ADMISSION_NO not in str(events)


# ---------------------------------------------------------------------------
# ③ 失败与降级
# ---------------------------------------------------------------------------


def test_partial_success_keeps_failed_rows_and_records_receipt() -> None:
    """部分成功：失败条目逐条留档，回执台账记 partial（不整包丢弃）。"""
    fake = FakeWritebackServer(
        failed_rows=[{"rowNo": "F0102", "code": "E2002", "message": "该费用行已退费"}]
    )
    receipts = WritebackReceiptStore(":memory:")
    service = make_service(fake, receipts=receipts)
    items = make_items()
    confirm_all(service, items)

    outcome = asyncio.run(
        service.submit_refund(
            admission_no=ADMISSION_NO,
            items=items,
            reason="经核对，该笔费用与医嘱不符",
            operator="收费员张三",
            approver="收费组长李四",
        )
    )

    # 退费是动钱的一步：部分成功**不当作成功**，失败条目逐条带回来
    assert outcome.status == "partial"
    assert outcome.error_code == ErrorCode.PARTIAL_SUCCESS
    assert outcome.failed_rows and outcome.failed_rows[0]["row_ref"] == "F0102"
    rows = receipts.list_for_admission(outcome.admission_hash)
    assert len(rows) == 1
    assert rows[0]["status"] == "partial"
    assert rows[0]["receipt_no"]


def test_one_failed_destination_does_not_roll_back_the_others() -> None:
    """退费已生效之后备注回写失败，**不回头撤退费**（源 ``_call_tool`` 语义）。"""
    fake = FakeWritebackServer(http_status_by_path={"/api/v1/fee/remark": 500})
    receipts = WritebackReceiptStore(":memory:")
    service = make_service(fake, receipts=receipts)
    items = make_items()
    confirm_all(service, items)

    outcomes = asyncio.run(
        service.submit_bundle(
            admission_no=ADMISSION_NO,
            items=items,
            reason="经核对，该笔费用与医嘱不符",
            operator="收费员张三",
            approver="收费组长李四",
            explanation_no="EX20260315002",
            remark="已逐项核对",
        )
    )

    statuses = {outcome.destination: outcome.status for outcome in outcomes}
    assert statuses["refund_apply"] == "submitted"
    assert statuses["charge_remark"] == "failed"
    # 退费的那张单还在 —— 没有被后续失败撤掉
    assert statuses["explanation_archive"] == "submitted"
    refund_receipt = next(
        row for row in receipts.list_for_admission(outcome_hash(ADMISSION_NO))
        if row["endpoint_key"] == "refund_apply"
    )
    assert refund_receipt["receipt_no"]


# ---------------------------------------------------------------------------
# ④ 边界：明文不落盘 / 字段规范不漂移
# ---------------------------------------------------------------------------


def test_receipt_store_never_persists_the_plaintext_admission_number(tmp_path: Path) -> None:
    """回执台账只存 HMAC + 掩码 + 载荷指纹，不留明文住院号。"""
    fake = FakeWritebackServer()
    db_path = tmp_path / "receipts.db"
    receipts = WritebackReceiptStore(str(db_path))
    service = make_service(fake, receipts=receipts)
    items = make_items()
    confirm_all(service, items)

    outcome = asyncio.run(
        service.submit_refund(
            admission_no=ADMISSION_NO,
            items=items,
            reason="经核对，该笔费用与医嘱不符",
            operator="收费员张三",
            approver="收费组长李四",
        )
    )

    assert outcome.submitted
    raw = db_path.read_bytes()
    assert ADMISSION_NO.encode("utf-8") not in raw
    row = receipts.list_for_admission(outcome.admission_hash)[0]
    assert row["masked_admission"].startswith("ZY")
    assert "*" in row["masked_admission"]
    assert row["payload_fingerprint"]


def test_payload_specs_match_the_endpoint_contract() -> None:
    """字段规范与 ``config/outbound.py`` 的端点必填字段一一对应（防漂移）。"""
    for key, spec in PAYLOAD_SPECS.items():
        endpoint = ENDPOINT_BY_PATH[
            next(path for path, ep in ENDPOINT_BY_PATH.items() if ep.key == key)
        ]
        assert spec.required == endpoint.required_fields, key
        assert set(spec.optional) <= set(endpoint.optional_fields), key
    # 动钱的只有退费申请一处，且它必须要求授权
    assert AUTHORIZED_DESTINATIONS == ("refund_apply",)
    assert DESTINATIONS["refund_apply"].moves_money is True
    assert all(
        rule.require_authorization is False
        for key, rule in DESTINATIONS.items()
        if key != "refund_apply"
    )


def test_unknown_destination_is_refused() -> None:
    """未登记的写回去向直接拒绝（不猜）。"""
    service = make_service(FakeWritebackServer())
    with pytest.raises(Exception):
        service.verify(
            admission_no=ADMISSION_NO, items=make_items(), destination="not_a_destination"
        )


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def outcome_hash(admission_no: str) -> str:
    """住院号 → 加盐 HMAC（与写回层同一口径）。"""
    from inpatient_fee_explain.audit.hmac import admission_hash

    return admission_hash(admission_no)
