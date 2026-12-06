"""出站写回接口的**协议替身**（测试层专用）。

替身说明（与 ``tests/fake_his_api.py`` 同一口径）：服务端由本模块顶替
（内存里的写回台账），但**协议不替** ——

* 请求是真正的 HTTP 请求（``httpx.MockTransport`` 走 httpx 自己的协议栈），
  带 ``Authorization: Bearer`` / ``Content-Type`` / ``Idempotency-Key`` 头；
* 回执信封是真的 JSON，字段名与 ``config/outbound.py`` 的约定一致
  （``code`` / ``message`` / ``receiptNo`` / ``data`` / ``failedRows``）；
* **幂等语义是真的**：同一个 ``Idempotency-Key`` 再次投递，返回同一份回执
  与同一个回执号，**不生成第二张退费单** —— 这正是任务 32 要守住的行为；
* **部分成功语义是真的**：失败条目逐条列在 ``failedRows`` 里，**不整包丢弃**。

可拧的旋钮（用来造失败路径）：``http_status`` / ``business_code`` /
``raise_exc`` / ``body_override`` / ``ignore_idempotency`` / ``failed_rows``。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Mapping, Optional, Sequence

import httpx

from inpatient_fee_explain.config.outbound import (
    ENDPOINT_BY_PATH,
    IDEMPOTENCY_HEADER,
    RECEIPT_OK,
    RECEIPT_PARTIAL,
)


class FakeWritebackServer:
    """一台内存里的 HIS 出站写回服务器。"""

    def __init__(
        self,
        *,
        http_status: Optional[int] = None,
        http_status_by_path: Optional[Mapping[str, int]] = None,
        business_code: Optional[str] = None,
        business_message: str = "写回失败",
        raise_exc: Optional[BaseException] = None,
        body_override: Optional[Mapping[str, Any]] = None,
        ignore_idempotency: bool = False,
        failed_rows: Optional[Sequence[Mapping[str, Any]]] = None,
        receipt_prefix: str = "HIS-TK",
    ) -> None:
        self.http_status = http_status
        self.http_status_by_path: Dict[str, int] = dict(http_status_by_path or {})
        self.business_code = business_code
        self.business_message = business_message
        self.raise_exc = raise_exc
        self.body_override = dict(body_override) if body_override else None
        self.ignore_idempotency = ignore_idempotency
        #: 逐条列出的失败条目（退费是动钱的，失败的条目必须看得见）
        self.failed_rows: List[Dict[str, Any]] = [dict(row) for row in (failed_rows or ())]
        self.receipt_prefix = receipt_prefix

        #: 幂等台账：幂等键 → 回执（**这就是「不产生第二张单」的落点**）
        self.records: Dict[str, Dict[str, Any]] = {}
        #: 收到的请求（端点、头、体），用来断言调用契约
        self.requests: List[Dict[str, Any]] = []
        self._receipt_seq = 0

    # -- 台账 ---------------------------------------------------------------

    @property
    def record_count(self) -> int:
        """HIS 侧生成的写回单据数（幂等生效时重复投递不增加）。"""
        return len(self.records)

    def next_receipt(self) -> str:
        self._receipt_seq += 1
        return f"{self.receipt_prefix}-2026031200{self._receipt_seq:04d}"

    # -- 传输 ---------------------------------------------------------------

    def transport(self) -> httpx.MockTransport:
        """httpx 原生 MockTransport（不联网络，协议栈是真的）。"""
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        """处理一次写回请求。"""
        path = request.url.path
        body: Dict[str, Any] = {}
        raw = request.content.decode("utf-8") if request.content else ""
        if raw:
            try:
                body = json.loads(raw)
            except ValueError:
                body = {}
        self.requests.append(
            {
                "path": path,
                "method": request.method,
                "headers": dict(request.headers),
                "body": body,
                "idempotency_key": request.headers.get(IDEMPOTENCY_HEADER, ""),
            }
        )

        if self.raise_exc is not None:
            raise self.raise_exc

        if self.http_status is not None:
            return httpx.Response(self.http_status, json={"message": "错误"})

        path_status = self.http_status_by_path.get(path)
        if path_status is not None:
            return httpx.Response(path_status, json={"message": "错误"})

        if self.body_override is not None:
            return httpx.Response(200, json=dict(self.body_override))

        if path not in ENDPOINT_BY_PATH:
            return httpx.Response(404, json={"code": "E2001", "message": "端点不存在"})

        if self.business_code is not None:
            return httpx.Response(
                200,
                json={
                    "code": self.business_code,
                    "message": self.business_message,
                    "receiptNo": "",
                },
            )

        key = request.headers.get(IDEMPOTENCY_HEADER, "")
        # 幂等台账按「端点 + 幂等键」分桶 —— 真 HIS 也是这么分的：
        # 同一个键用在两个不同端点上，不算重复提交。
        bucket = f"{path}|{key}"
        if not self.ignore_idempotency and bucket in self.records:
            # 幂等命中：同一份回执、同一个回执号，**不新增单据**
            return httpx.Response(200, json=self.records[bucket]["payload"])

        total = _item_count(body)
        failed = [dict(row) for row in self.failed_rows]
        accepted = max(total - len(failed), 0)
        code = RECEIPT_PARTIAL if failed else RECEIPT_OK
        payload = {
            "code": code,
            "message": "成功" if code == RECEIPT_OK else "部分成功",
            "receiptNo": self.next_receipt(),
            "data": {"accepted": accepted, "total": total},
            "failedRows": failed,
        }
        if not self.ignore_idempotency:
            self.records[bucket] = {"payload": payload, "path": path}
        return httpx.Response(200, json=payload)


def _item_count(body: Mapping[str, Any]) -> int:
    """载荷里的条目数（``items`` 是列表时按列表长度算）。"""
    items = body.get("items")
    if isinstance(items, (list, tuple)):
        return len(items)
    return 1


__all__ = ["FakeWritebackServer"]
