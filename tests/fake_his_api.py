"""HIS 正式接口的**协议替身**（测试层专用）。

替身说明（与 ``tests/fake_oracle.py`` 同一口径）：服务端由本模块顶替
（内存里的批次 + 回执台账），但**协议不替** ——

* 请求是真正的 HTTP 请求（``httpx.MockTransport`` 走 httpx 自己的协议栈），
  带 ``Authorization: Bearer`` / ``Content-Type`` / ``Idempotency-Key`` 头；
* 回执信封是真的 JSON，字段名与 ``config/his_api.py`` 的约定一致；
* **幂等语义是真的**：同一个 ``Idempotency-Key`` 再次投递，返回同一份批次与
  同一个回执号，**不生成第二份批次记录** —— 这正是任务 8 要守住的行为；
* **按住院号过滤是真的**：请求体带 ``admissionNo`` 时，只回该住院的数据行
  （真 HIS 也只回该住院的）—— 不然「按住院号取数」在替身上永远是全量。

可拧的旋钮（用来造失败路径）：``http_status`` / ``body_override`` /
``business_code`` / ``raise_exc`` / ``ignore_idempotency`` / ``partial_rows``。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Mapping, Optional, Sequence

import httpx

from inpatient_fee_explain.config.his_api import (
    API_RESOURCES,
    IDEMPOTENCY_HEADER,
    RECEIPT_OK,
    RECEIPT_PARTIAL,
)

#: 端点路径 → 实体种类
PATH_TO_ENTITY: Dict[str, str] = {
    resource.path: entity for entity, resource in API_RESOURCES.items()
}


class FakeHisApiServer:
    """一台内存里的 HIS 接口服务器。"""

    def __init__(
        self,
        datasets: Optional[Mapping[str, Sequence[Mapping[str, Any]]]] = None,
        *,
        http_status: Optional[int] = None,
        body_override: Optional[Mapping[str, Any]] = None,
        business_code: Optional[str] = None,
        business_message: str = "接口处理失败",
        raise_exc: Optional[BaseException] = None,
        ignore_idempotency: bool = False,
        failed_rows: Optional[Mapping[str, Sequence[Mapping[str, Any]]]] = None,
        business_code_by_path: Optional[Mapping[str, str]] = None,
        http_status_by_path: Optional[Mapping[str, int]] = None,
    ) -> None:
        self.datasets: Dict[str, List[Mapping[str, Any]]] = {
            entity: [dict(row) for row in rows]
            for entity, rows in (datasets or {}).items()
        }
        self.http_status = http_status
        self.body_override = dict(body_override) if body_override else None
        self.business_code = business_code
        self.business_message = business_message
        self.raise_exc = raise_exc
        self.ignore_idempotency = ignore_idempotency
        #: 回执里逐条列出的失败行（实体种类 → 失败行清单）
        #: HIS 只把**成功的行**放进 data.rows，失败的行在 failedRows 里逐条列出。
        self.failed_rows: Dict[str, List[Dict[str, Any]]] = {
            entity: [dict(row) for row in rows]
            for entity, rows in (failed_rows or {}).items()
        }
        #: 端点级失败（只让某一个资源出错，其余照常）
        self.business_code_by_path: Dict[str, str] = dict(business_code_by_path or {})
        self.http_status_by_path: Dict[str, int] = dict(http_status_by_path or {})

        #: 幂等台账：幂等键 → 批次记录（**这就是 HIS 侧「不产生第二份记录」的落点**）
        self.records: Dict[str, Dict[str, Any]] = {}
        #: 收到的请求（端点、头、体），用来断言调用契约
        self.requests: List[Dict[str, Any]] = []
        self._receipt_seq = 0

    # -- 台账 ---------------------------------------------------------------

    @property
    def record_count(self) -> int:
        """HIS 侧生成的批次记录数（幂等生效时重复投递不增加）。"""
        return len(self.records)

    def next_receipt(self) -> str:
        self._receipt_seq += 1
        return f"HIS-RCP-2026031200{self._receipt_seq:04d}"

    # -- 传输 ---------------------------------------------------------------

    def transport(self) -> httpx.MockTransport:
        """httpx 原生 MockTransport（不联网络，协议栈是真的）。"""
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        """处理一次请求。"""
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

        entity = PATH_TO_ENTITY.get(path)
        if entity is None:
            return httpx.Response(404, json={"code": "E1001", "message": "端点不存在"})

        path_code = self.business_code_by_path.get(path)
        if path_code is not None:
            return httpx.Response(
                200,
                json={
                    "code": path_code,
                    "message": self.business_message,
                    "receiptNo": "",
                },
            )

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
        if not self.ignore_idempotency and key in self.records:
            # 幂等命中：同一批次、同一回执号，**不新增记录**
            record = self.records[key]
            return httpx.Response(200, json=record["payload"])

        rows = self.datasets.get(entity, [])
        rows = _filter_by_admission(rows, body.get("admissionNo"))
        failed_rows: List[Dict[str, Any]] = [
            dict(item) for item in self.failed_rows.get(entity, [])
        ]
        code = RECEIPT_PARTIAL if failed_rows else RECEIPT_OK

        payload = {
            "code": code,
            "message": "成功" if code == RECEIPT_OK else "部分成功",
            "receiptNo": self.next_receipt(),
            "data": {"rows": [dict(row) for row in rows], "total": len(rows)},
            "failedRows": failed_rows,
        }
        if not self.ignore_idempotency:
            self.records[key] = {"payload": payload, "path": path}
        return httpx.Response(200, json=payload)


__all__ = ["FakeHisApiServer", "PATH_TO_ENTITY"]


#: 行里住院号字段的可能写法（HIS 厂商各家叫法不同）
_ADMISSION_KEYS = ("admissionNo", "admission_no", "ADMISSION_NO", "住院号")


def _row_admission(row: Mapping[str, Any]) -> str:
    """取一行里的住院号（取不到返回空串）。"""
    for key in _ADMISSION_KEYS:
        if key in row:
            value = row.get(key)
            if value:
                return str(value).strip()
    return ""


def _filter_by_admission(
    rows: Sequence[Mapping[str, Any]], admission_no: Any
) -> List[Dict[str, Any]]:
    """按请求体里的住院号过滤数据行。

    **不带住院号的行一律保留** —— 护理执行这类资源在本产品里靠医嘱号定位，
    接口返回体未必带住院号，替身不该擅自把这类行滤掉。
    """
    wanted = str(admission_no or "").strip()
    if not wanted:
        return [dict(row) for row in rows]
    return [
        dict(row)
        for row in rows
        if _row_admission(row) in ("", wanted)
    ]
