"""出站写回的传输层：httpx 异步客户端 + 回执解析 + 凭据位 + 请求日志。

这一层只管**怎么把一个包送出去、把回执读回来**，不做业务判断 ——
「哪几条能退」「谁授权了」是任务 32 / 34 的事。

四条硬要求，都落在这一个文件里：

1. **凭据只从环境变量读**（``HIS_API_BASE_URL`` / ``HIS_API_TOKEN`` /
   ``MESSAGE_CENTER_BASE_URL`` / ``MESSAGE_CENTER_TOKEN``），缺哪一项就报
   哪一项，**启动即报错**，不写死、不进代码、不留默认地址；
2. **默认启动路径不得指向本地替身**：地址指向回环地址时直接拒绝
   （除非显式设置 ``FEE_ALLOW_LOOPBACK=1``）—— 替身只允许出现在测试层，
   否则「本地跑通了」会被当成「生产通了」；
3. **错误按三类分流**：传输层异常（连不上 / 超时）、HTTP 状态（5xx / 4xx）、
   HIS 回执码 —— 三路都翻成本产品的统一错误码，**业务层只认错误码，
   不认异常文本**（同一张码表见 ``adapters/base.py``）；
4. **请求日志不记患者明细**：只记端点、幂等键、耗时、状态码、回执号与
   载荷指纹，**不记住院号明文、不记项目名、不记请求体**。日志会落到院内
   运维机器上，明文住院号进了日志就等于扩散了。

**参考机制**（见 ``spec.md`` → 「开源对照」→ 「正式接口错误按类型分类」行）：
源实现按 ``httpx.HTTPStatusError`` 的状态码分流、错误文案常量化。本产品按
同一骨架改写：端点与回执码表外置到 ``config/outbound.py``，并把「传输异常 /
HTTP 状态 / 回执码」三路都收敛成统一错误码；未知回执码**不猜语义**，原码透出。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import urlparse

import httpx

# 统一错误码契约定义在 adapters/base.py（任务 18 定死）：出站层复用同一张
# 码表 —— 两边若各写一套，业务层就得同时认两套码，出错时反而分不清。
from ..adapters.base import ErrorCode, FeeError
from ..audit.hmac import admission_hash
from ..config.outbound import (
    CHARGE_REMARK,
    CLIENT_HEADER,
    CLIENT_NAME,
    CREDENTIAL_ENV,
    ENDPOINT_BY_PATH,
    ENV_HIS_BASE_URL,
    ENV_HIS_TOKEN,
    ENV_MESSAGE_BASE_URL,
    ENV_MESSAGE_TOKEN,
    EXPLANATION_ARCHIVE,
    IDEMPOTENCY_HEADER,
    MESSAGE_NOTIFY,
    OUTBOUND_ENDPOINTS,
    OUTBOUND_RECEIPT_CODES,
    RECEIPT_OK,
    RECEIPT_PARTIAL,
    REFUND_APPLY,
    TARGET_HIS,
    TARGET_LABEL,
    TARGET_MESSAGE_CENTER,
    OutboundEndpoint,
    lookup_outbound_code,
)
from ..timezone import SHANGHAI_TZ

#: 默认单次请求超时（秒）
DEFAULT_TIMEOUT = 10.0

#: 超时环境变量（秒）
ENV_TIMEOUT = "FEE_OUTBOUND_TIMEOUT"

#: 允许把出站地址指向本地回环的环境变量（**仅联调 / 测试**；生产不配）
ENV_ALLOW_LOOPBACK = "FEE_ALLOW_LOOPBACK"

#: 回环地址主机名（默认启动路径不得指向这些）
LOOPBACK_HOSTS = frozenset(
    {"localhost", "127.0.0.1", "0.0.0.0", "::1", "0:0:0:0:0:0:0:1", "[::1]"}
)

#: 脱敏占位符（出现在日志与错误文本里）
REDACTED = "***"


# ---------------------------------------------------------------------------
# 错误类型
# ---------------------------------------------------------------------------


class OutboundError(FeeError):
    """出站写回的统一错误。

    ``code`` 是映射后的统一错误码（业务层只认它），``his_code`` 是 HIS
    原样回执码（给信息科对着 HIS 文档查）—— 两个都留着。
    """

    code: str = ErrorCode.DATA_SOURCE_UNAVAILABLE

    def __init__(
        self,
        message: str,
        *,
        code: Optional[str] = None,
        retryable: Optional[bool] = None,
        endpoint: str = "",
        path: str = "",
        status_code: int = 0,
        receipt_no: str = "",
        his_code: str = "",
        missing: Sequence[str] = (),
    ) -> None:
        super().__init__(message, code=code, retryable=retryable)
        self.endpoint = endpoint
        self.path = path
        self.status_code = status_code
        self.receipt_no = receipt_no
        self.his_code = his_code
        self.missing = tuple(missing)

    def as_dict(self) -> Dict[str, Any]:
        data = super().as_dict()
        data.update(
            {
                "endpoint": self.endpoint,
                "path": self.path,
                "status_code": self.status_code,
                "receipt_no": self.receipt_no,
                "his_code": self.his_code,
                "missing": list(self.missing),
            }
        )
        return data


class OutboundCredentialError(OutboundError):
    """凭据位缺失 —— 启动即报错，并点名缺哪一项。

    不可重试：配好之前重试多少次都没用。
    """

    code: str = ErrorCode.OUTBOUND_MISCONFIGURED

    def __init__(self, message: str, *, missing: Sequence[str] = ()) -> None:
        super().__init__(
            message,
            code=ErrorCode.OUTBOUND_MISCONFIGURED,
            retryable=False,
            missing=missing,
        )


class OutboundBusinessError(OutboundError):
    """HIS 回执里的业务错误码（不可重试）。"""

    code: str = ErrorCode.HIS_BUSINESS_ERROR

    def __init__(
        self,
        message: str,
        *,
        his_code: str = "",
        receipt_no: str = "",
        endpoint: str = "",
        path: str = "",
        error_code: Optional[str] = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(
            message,
            code=error_code or ErrorCode.HIS_BUSINESS_ERROR,
            retryable=retryable,
            endpoint=endpoint,
            path=path,
            receipt_no=receipt_no,
            his_code=his_code,
        )


class PartialWritebackError(OutboundError):
    """部分成功：成功的条目已经生效，失败的条目逐条带回来。

    退费是动钱的，所以「部分成功」必须**响亮**：调用方要么处理失败条目，
    要么把整笔置待办 —— 不能当成普通成功。
    """

    code: str = ErrorCode.PARTIAL_SUCCESS

    def __init__(
        self,
        message: str,
        *,
        receipt_no: str = "",
        endpoint: str = "",
        path: str = "",
        failed_rows: Sequence["FailedRow"] = (),
    ) -> None:
        super().__init__(
            message,
            code=ErrorCode.PARTIAL_SUCCESS,
            retryable=False,
            endpoint=endpoint,
            path=path,
            receipt_no=receipt_no,
        )
        self.failed_rows = tuple(failed_rows)


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OutboundConfig:
    """出站写回的连接参数（全部来自环境变量，无默认值）。"""

    base_url: str
    token: str
    target: str = TARGET_HIS
    timeout: float = DEFAULT_TIMEOUT

    @classmethod
    def from_env(
        cls, target: str = TARGET_HIS, env: Optional[Mapping[str, str]] = None
    ) -> "OutboundConfig":
        """从环境变量读凭据位；缺哪一项就报哪一项（不写死默认值）。

        同时守一条红线：**默认启动路径不得指向本地替身** —— 地址指向回环
        主机时直接拒绝，除非显式设置 ``FEE_ALLOW_LOOPBACK=1``。
        """
        source = os.environ if env is None else env
        if target not in CREDENTIAL_ENV:
            raise OutboundError(
                f"未知的出站通道：{target or '（空）'}"
                f"（可用通道：{'、'.join(sorted(CREDENTIAL_ENV))}）",
                code=ErrorCode.OUTBOUND_MISCONFIGURED,
                retryable=False,
            )
        base_key, token_key = CREDENTIAL_ENV[target]
        base_url = (source.get(base_key) or "").strip()
        token = (source.get(token_key) or "").strip()
        missing = [
            name
            for name, value in ((base_key, base_url), (token_key, token))
            if not value
        ]
        if missing:
            raise OutboundCredentialError(
                f"缺少出站写回凭据位：{'、'.join(missing)}"
                f"（{TARGET_LABEL.get(target, target)}）。"
                "本产品不提供默认地址与默认令牌 —— 请在环境变量里配好后重启服务。",
                missing=missing,
            )
        config = cls(
            base_url=base_url.rstrip("/"),
            token=token,
            target=target,
            timeout=_timeout_from_env(source),
        )
        config.assert_not_loopback(source)
        return config

    def assert_not_loopback(self, env: Optional[Mapping[str, str]] = None) -> None:
        """出站地址不得指向本地回环（替身只允许出现在测试层）。"""
        source = os.environ if env is None else env
        allow = (source.get(ENV_ALLOW_LOOPBACK) or "").strip().lower()
        if allow in ("1", "true", "yes", "on"):
            return
        host = (urlparse(self.base_url).hostname or "").strip().lower()
        if host in LOOPBACK_HOSTS:
            raise OutboundError(
                f"出站写回地址指向本地回环地址（{host}）："
                "默认启动路径不得指向本地替身 —— 替身只允许出现在测试层。"
                f"如确为联调环境，请显式设置 {ENV_ALLOW_LOOPBACK}=1。",
                code=ErrorCode.OUTBOUND_MISCONFIGURED,
                retryable=False,
            )

    def url_for(self, path: str) -> str:
        """端点路径 → 完整 URL。"""
        return f"{self.base_url}{path}"

    @property
    def label(self) -> str:
        return TARGET_LABEL.get(self.target, self.target)


def _timeout_from_env(env: Mapping[str, str]) -> float:
    """超时配置（秒）：非法值回退默认，不抛异常（不该为一次笔误挡住启动）。"""
    raw = (env.get(ENV_TIMEOUT) or "").strip()
    if not raw:
        return DEFAULT_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_TIMEOUT
    if value <= 0:
        return DEFAULT_TIMEOUT
    return value


# ---------------------------------------------------------------------------
# 回执
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FailedRow:
    """回执里逐条列出的失败条目。"""

    row_ref: str
    code: str = ""
    message: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {"row_ref": self.row_ref, "code": self.code, "message": self.message}


@dataclass(frozen=True)
class OutboundReceipt:
    """一次写回请求的回执。

    * ``receipt_no`` —— 业务回执号（进 HIS 退费审批流后拿它对账）；
    * ``success`` / ``partial`` —— 成功标志与部分成功标志；
    * ``failed_rows`` —— **部分成功时逐条返回的失败条目**（不整包丢弃）。
    """

    endpoint_key: str = ""
    endpoint_label: str = ""
    path: str = ""
    target: str = TARGET_HIS
    receipt_no: str = ""
    code: str = RECEIPT_OK
    success: bool = False
    partial: bool = False
    message: str = ""
    accepted_count: int = 0
    total_count: int = 0
    failed_rows: Tuple[FailedRow, ...] = ()
    idempotency_key: str = ""
    status_code: int = 0
    elapsed_ms: float = 0.0
    admission_hash: str = ""

    @property
    def failed_count(self) -> int:
        """失败条目数。"""
        return len(self.failed_rows)

    def raise_if_partial(self) -> None:
        """部分成功就抛 —— 调用方不许把「退了一半」当成「退成了」。"""
        if not self.partial:
            return
        detail = "；".join(
            f"{row.row_ref or '（未标注行号）'} {row.code} {row.message}".strip()
            for row in self.failed_rows
        )
        raise PartialWritebackError(
            f"写回部分成功：受理 {self.accepted_count} 条、失败 {self.failed_count} 条"
            f"（回执号 {self.receipt_no or '（无）'}）。失败明细：{detail or '（无）'}",
            receipt_no=self.receipt_no,
            endpoint=self.endpoint_key,
            path=self.path,
            failed_rows=self.failed_rows,
        )

    def as_dict(self) -> Dict[str, Any]:
        return {
            "endpoint_key": self.endpoint_key,
            "endpoint_label": self.endpoint_label,
            "path": self.path,
            "target": self.target,
            "receipt_no": self.receipt_no,
            "code": self.code,
            "success": self.success,
            "partial": self.partial,
            "message": self.message,
            "accepted_count": self.accepted_count,
            "total_count": self.total_count,
            "failed_count": self.failed_count,
            "failed_rows": [row.as_dict() for row in self.failed_rows],
            "idempotency_key": self.idempotency_key,
            "status_code": self.status_code,
            "elapsed_ms": self.elapsed_ms,
            "admission_hash": self.admission_hash,
        }


# ---------------------------------------------------------------------------
# 请求日志
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OutboundRequestLog:
    """一条出站请求的日志。

    **只记元数据**：端点、幂等键、耗时、状态码、回执号、载荷指纹、
    住院号加盐 HMAC。**不记请求体、不记住院号明文、不记项目名** ——
    日志会落到院内运维机器上，明文住院号进了日志就等于扩散了。
    """

    path: str
    endpoint_key: str = ""
    idempotency_key: str = ""
    status_code: int = 0
    elapsed_ms: float = 0.0
    receipt_no: str = ""
    error_code: str = ""
    outcome: str = ""
    payload_fingerprint: str = ""
    admission_hash: str = ""
    his_code: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "path": self.path,
            "endpoint_key": self.endpoint_key,
            "idempotency_key": self.idempotency_key,
            "status_code": self.status_code,
            "elapsed_ms": self.elapsed_ms,
            "receipt_no": self.receipt_no,
            "error_code": self.error_code,
            "outcome": self.outcome,
            "payload_fingerprint": self.payload_fingerprint,
            "admission_hash": self.admission_hash,
            "his_code": self.his_code,
        }


def payload_fingerprint(payload: Mapping[str, Any]) -> str:
    """载荷指纹 = 规范化 JSON 的 sha256。

    用来在日志里「证明发的是哪一包」，但**不泄露包里写了什么**。
    """
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 错误分类
# ---------------------------------------------------------------------------


def classify_status(status_code: int) -> Tuple[str, bool, str]:
    """HTTP 状态码 → ``(错误码, 是否可重试, 中文处置提示)``。

    5xx 与 429 是对端的事，等一等再来；4xx 是请求本身不对，重试没用。
    """
    if status_code in (401, 403):
        return (
            ErrorCode.AUTH_FAILED,
            False,
            "HIS 拒绝了这次写回：请核对令牌是否过期、是否开通了写回接口权限",
        )
    if status_code == 404:
        return (
            ErrorCode.NOT_FOUND,
            False,
            "写回端点不存在：请核对端点路径与 HIS 版本（有的院把接口挂在 /his 之下）",
        )
    if status_code in (408, 425, 429):
        return (
            ErrorCode.TIMEOUT_RETRYABLE,
            True,
            "HIS 侧限流或排队超时：等几秒重试即可（重试带同一个幂等键，不会重复退费）",
        )
    if status_code >= 500:
        return (
            ErrorCode.DATA_SOURCE_UNAVAILABLE,
            True,
            "HIS 写回接口报服务端错误：等几秒重试即可，持续失败请信息科看 HIS 前置机状态",
        )
    if status_code >= 400:
        return (
            ErrorCode.HIS_BUSINESS_ERROR,
            False,
            "HIS 拒绝了这次写回请求：请核对请求字段与接口权限",
        )
    return "", False, ""


def classify_transport_error(exc: BaseException) -> Tuple[str, bool, str]:
    """传输层异常 → ``(错误码, 是否可重试, 中文处置提示)``。

    只看**异常类型**，不看异常文本措辞 —— 业务层认错误码，不认异常文本。
    """
    if isinstance(exc, httpx.TimeoutException):
        return (
            ErrorCode.TIMEOUT_RETRYABLE,
            True,
            "出站写回请求超时：等几秒重试即可（重试带同一个幂等键，不会重复退费）",
        )
    if isinstance(exc, httpx.ConnectError):
        return (
            ErrorCode.DATA_SOURCE_UNAVAILABLE,
            True,
            "连不上 HIS 写回接口：请检查网络与防火墙是否放行该端口",
        )
    if isinstance(exc, httpx.TransportError):
        return (
            ErrorCode.DATA_SOURCE_UNAVAILABLE,
            True,
            "出站写回连接中断：等几秒重试即可",
        )
    if isinstance(exc, httpx.InvalidURL):
        return (
            ErrorCode.OUTBOUND_MISCONFIGURED,
            False,
            "出站写回地址不合法：请核对 HIS_API_BASE_URL",
        )
    if isinstance(exc, httpx.HTTPError):
        return (
            ErrorCode.DATA_SOURCE_UNAVAILABLE,
            False,
            "出站写回调用失败：请信息科核对接口地址与网络策略",
        )
    return (ErrorCode.DATA_SOURCE_UNAVAILABLE, False, "出站写回调用失败")


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------


class OutboundClient:
    """出站写回客户端（httpx 异步）。

    用法::

        client = OutboundClient(OutboundConfig.from_env())
        try:
            receipt = await client.post(REFUND_APPLY, payload, idempotency_key=key)
            receipt.raise_if_partial()
        finally:
            await client.aclose()
    """

    def __init__(
        self,
        config: OutboundConfig,
        *,
        client: Optional[httpx.AsyncClient] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        timeout: Optional[float] = None,
    ) -> None:
        self.config = config
        self._client = client
        self._transport = transport
        self._timeout = timeout if timeout is not None else config.timeout
        #: 请求日志（只记元数据）
        self.request_log: List[OutboundRequestLog] = []
        #: 需要在文本里抹掉的明文（住院号等）—— 任何对外文本都过一遍
        self._secrets: List[str] = []

    @classmethod
    def from_env(
        cls,
        target: str = TARGET_HIS,
        env: Optional[Mapping[str, str]] = None,
        **kwargs: Any,
    ) -> "OutboundClient":
        """从环境变量建客户端（缺凭据即报错）。"""
        return cls(OutboundConfig.from_env(target, env), **kwargs)

    # -- 上下文管理器 -------------------------------------------------------

    async def __aenter__(self) -> "OutboundClient":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """关掉自建的 HTTP 客户端（连接池回收）。注入的客户端由调用方管。"""
        client = self._client
        self._client = None
        if client is not None:
            try:
                await client.aclose()
            except Exception:  # pragma: no cover - 关闭失败不该盖掉主流程异常
                pass

    # -- 主调用 -------------------------------------------------------------

    async def post(
        self,
        endpoint: OutboundEndpoint,
        payload: Mapping[str, Any],
        *,
        idempotency_key: str = "",
        secrets: Sequence[str] = (),
    ) -> OutboundReceipt:
        """把一个包送出去，拿回回执。

        * 载荷缺必填字段 → **不出站**，直接报错（宁可不出站，也不发一个
          HIS 会半途接不住的包）；
        * 传输层异常 / HTTP 错误 / 业务错误码 → 一律翻成 ``OutboundError``；
        * 部分成功 → 返回带 ``failed_rows`` 的回执（**逐条**，不整包丢弃），
          调用方用 ``raise_if_partial()`` 决定要不要响亮地失败。
        """
        self._register_secrets(secrets)
        # 载荷里的住院号自动登记为「要抹掉的明文」：HIS 回执里若把它原样带回来
        # （回执文案常常会写「住院号 ZY… 已退费」），错误文本里也不能留明文。
        admission_no = _first_admission(payload)
        if admission_no:
            self._register_secrets([admission_no])
        self._require_fields(endpoint, payload)
        if not idempotency_key:
            raise OutboundError(
                "出站写回必须带幂等键：没有幂等键的重试可能重复退费。"
                "请用 sha256(住院号哈希 + 费用行号 + 依据指纹) 生成。",
                code=ErrorCode.SCHEMA_ERROR,
                retryable=False,
                endpoint=endpoint.key,
                path=endpoint.path,
            )

        url = self.config.url_for(endpoint.path)
        headers = {
            "Authorization": f"Bearer {self.config.token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            IDEMPOTENCY_HEADER: idempotency_key,
            CLIENT_HEADER: CLIENT_NAME,
        }
        fingerprint = payload_fingerprint(payload)
        adm_hash = admission_hash(admission_no) if admission_no else ""

        started = time.perf_counter()
        try:
            response = await self._http().post(url, json=dict(payload), headers=headers)
        except Exception as exc:  # noqa: BLE001 - 传输层异常一律翻译成错误码
            code, retryable, hint = classify_transport_error(exc)
            elapsed_ms = (time.perf_counter() - started) * 1000
            self._log(
                OutboundRequestLog(
                    path=endpoint.path,
                    endpoint_key=endpoint.key,
                    idempotency_key=idempotency_key,
                    status_code=0,
                    elapsed_ms=elapsed_ms,
                    error_code=code,
                    outcome="error",
                    payload_fingerprint=fingerprint,
                    admission_hash=adm_hash,
                )
            )
            raise OutboundError(
                self._scrub(f"出站写回失败（{endpoint.label}）：{hint}"),
                code=code,
                retryable=retryable,
                endpoint=endpoint.key,
                path=endpoint.path,
            ) from exc

        elapsed_ms = (time.perf_counter() - started) * 1000
        status_code = response.status_code

        code, retryable, hint = classify_status(status_code)
        if code:
            self._log(
                OutboundRequestLog(
                    path=endpoint.path,
                    endpoint_key=endpoint.key,
                    idempotency_key=idempotency_key,
                    status_code=status_code,
                    elapsed_ms=elapsed_ms,
                    error_code=code,
                    outcome="error",
                    payload_fingerprint=fingerprint,
                    admission_hash=adm_hash,
                )
            )
            raise OutboundError(
                self._scrub(
                    f"出站写回返回 HTTP {status_code}（{endpoint.label}）：{hint}"
                ),
                code=code,
                retryable=retryable,
                endpoint=endpoint.key,
                path=endpoint.path,
                status_code=status_code,
            )

        try:
            envelope = response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            self._log(
                OutboundRequestLog(
                    path=endpoint.path,
                    endpoint_key=endpoint.key,
                    idempotency_key=idempotency_key,
                    status_code=status_code,
                    elapsed_ms=elapsed_ms,
                    error_code=ErrorCode.SCHEMA_ERROR,
                    outcome="error",
                    payload_fingerprint=fingerprint,
                    admission_hash=adm_hash,
                )
            )
            raise OutboundError(
                self._scrub(
                    f"出站写回返回的不是 JSON（{endpoint.label}）："
                    "请信息科确认该端点返回的是接口回执而不是登录页或网关错误页"
                ),
                code=ErrorCode.SCHEMA_ERROR,
                retryable=False,
                endpoint=endpoint.key,
                path=endpoint.path,
                status_code=status_code,
            ) from exc

        if not isinstance(envelope, Mapping):
            raise OutboundError(
                self._scrub(
                    f"出站写回回执不是对象（{endpoint.label}）：请信息科核对回执信封格式"
                ),
                code=ErrorCode.SCHEMA_ERROR,
                retryable=False,
                endpoint=endpoint.key,
                path=endpoint.path,
                status_code=status_code,
            )

        receipt = self._parse_receipt(
            endpoint,
            envelope,
            idempotency_key=idempotency_key,
            status_code=status_code,
            elapsed_ms=elapsed_ms,
            admission_hash_value=adm_hash,
        )
        self._log(
            OutboundRequestLog(
                path=endpoint.path,
                endpoint_key=endpoint.key,
                idempotency_key=idempotency_key,
                status_code=status_code,
                elapsed_ms=elapsed_ms,
                receipt_no=receipt.receipt_no,
                error_code=ErrorCode.PARTIAL_SUCCESS if receipt.partial else "",
                outcome="partial" if receipt.partial else "ok",
                payload_fingerprint=fingerprint,
                admission_hash=adm_hash,
                his_code=receipt.code,
            )
        )
        return receipt

    # -- 回执解析 -----------------------------------------------------------

    def _parse_receipt(
        self,
        endpoint: OutboundEndpoint,
        envelope: Mapping[str, Any],
        *,
        idempotency_key: str,
        status_code: int,
        elapsed_ms: float,
        admission_hash_value: str,
    ) -> OutboundReceipt:
        """回执信封 → ``OutboundReceipt``。

        * ``code = "0"`` —— 全部受理成功；
        * ``code = "PARTIAL"`` —— 部分成功，失败条目**逐条**带回来；
        * 其他 code —— 业务错误码，按码表映射；**未知码不猜**，原码透出。
        """
        code = _text(envelope.get("code"))
        receipt_no = _text(envelope.get("receiptNo"))
        message = _text(envelope.get("message"))

        if "code" not in envelope:
            raise OutboundError(
                self._scrub(
                    f"出站写回回执缺少 code 字段（{endpoint.label}）："
                    "这不是接口回执（多半是网关拦截页或错误页），"
                    "请信息科核对接口地址与网络策略"
                ),
                code=ErrorCode.SCHEMA_ERROR,
                retryable=False,
                endpoint=endpoint.key,
                path=endpoint.path,
                status_code=status_code,
            )

        if code not in (RECEIPT_OK, RECEIPT_PARTIAL):
            spec = lookup_outbound_code(code)
            if spec is None:
                # 未知码不猜：按不可重试的 HIS 业务错误处理，原码透出
                raise OutboundBusinessError(
                    self._scrub(
                        f"出站写回回执报错（{endpoint.label}）："
                        f"错误码 {code or '（空）'}、说明 {message or '（无）'}。"
                        "该错误码不在本产品的码表里，请信息科核对 HIS 接口文档后补充到 "
                        "src/inpatient_fee_explain/config/outbound.py 的 OUTBOUND_RECEIPT_CODES。"
                    ),
                    his_code=code,
                    receipt_no=receipt_no,
                    endpoint=endpoint.key,
                    path=endpoint.path,
                )
            raise OutboundBusinessError(
                self._scrub(
                    f"出站写回回执报错（{endpoint.label}）：错误码 {code}、"
                    f"说明 {message or '（无）'}。{spec.hint}"
                ),
                his_code=code,
                receipt_no=receipt_no,
                endpoint=endpoint.key,
                path=endpoint.path,
                error_code=spec.error_code,
                retryable=spec.retryable,
            )

        failed_rows = _failed_rows(envelope.get("failedRows"))
        data = envelope.get("data")
        accepted = _count(data, ("accepted", "acceptedCount", "successCount"))
        total = _count(data, ("total", "totalCount", "count"))
        if total < accepted:
            total = accepted
        if total == 0:
            total = accepted + len(failed_rows)

        return OutboundReceipt(
            endpoint_key=endpoint.key,
            endpoint_label=endpoint.label,
            path=endpoint.path,
            target=endpoint.target,
            receipt_no=receipt_no,
            code=code,
            success=code == RECEIPT_OK and not failed_rows,
            partial=code == RECEIPT_PARTIAL,
            message=self._scrub(message),
            accepted_count=accepted,
            total_count=total,
            failed_rows=failed_rows,
            idempotency_key=idempotency_key,
            status_code=status_code,
            elapsed_ms=elapsed_ms,
            admission_hash=admission_hash_value,
        )

    # -- 内部 ---------------------------------------------------------------

    def _require_fields(
        self, endpoint: OutboundEndpoint, payload: Mapping[str, Any]
    ) -> None:
        """载荷缺必填字段 → 不出站。"""
        missing = [
            field
            for field in endpoint.required_fields
            if payload.get(field) in (None, "", [], {})
        ]
        if missing:
            raise OutboundError(
                f"出站载荷缺必填字段：{'、'.join(missing)}（{endpoint.label}）"
                "—— 缺字段就不出站，请先补齐后再提交。",
                code=ErrorCode.SCHEMA_ERROR,
                retryable=False,
                endpoint=endpoint.key,
                path=endpoint.path,
            )

    def _register_secrets(self, secrets: Iterable[str]) -> None:
        """登记需要抹掉的明文（住院号等）。"""
        for secret in secrets or ():
            text = str(secret or "").strip()
            if text and text not in self._secrets:
                self._secrets.append(text)

    def _scrub(self, text: Any) -> str:
        """把登记过的明文从文本里抹掉（住院号不出现在错误文本与日志里）。"""
        result = str(text or "")
        for secret in self._secrets:
            if secret and secret in result:
                result = result.replace(secret, REDACTED)
        return result

    def _log(self, entry: OutboundRequestLog) -> None:
        self.request_log.append(entry)

    def _http(self) -> httpx.AsyncClient:
        """HTTP 客户端：优先用注入的（测试用 httpx 原生 MockTransport），否则自建。"""
        if self._client is not None:
            return self._client
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(self._timeout),
            transport=self._transport,
        )
        return self._client


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _failed_rows(raw: Any) -> Tuple[FailedRow, ...]:
    """回执里的失败条目 → 逐条 ``FailedRow``（不整包丢弃）。"""
    if not isinstance(raw, (list, tuple)):
        return ()
    rows: List[FailedRow] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        rows.append(
            FailedRow(
                row_ref=_text(item.get("rowNo") or item.get("rowRef") or item.get("feeLineId")),
                code=_text(item.get("code")),
                message=_text(item.get("message")),
            )
        )
    return tuple(rows)


def _count(data: Any, keys: Sequence[str]) -> int:
    """从 ``data`` 里取一个计数字段（取不到按 0 算，不猜）。"""
    if not isinstance(data, Mapping):
        return 0
    for key in keys:
        value = data.get(key)
        if value is None:
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return 0


def _first_admission(payload: Mapping[str, Any]) -> str:
    """取载荷里的住院号（只用于算加盐 HMAC 记进日志，不进日志明文）。"""
    for key in ("admissionNo", "admission_no", "住院号"):
        value = payload.get(key)
        if value:
            return str(value)
    return ""


__all__ = [
    "DEFAULT_TIMEOUT",
    "ENV_ALLOW_LOOPBACK",
    "ENV_HIS_BASE_URL",
    "ENV_HIS_TOKEN",
    "ENV_MESSAGE_BASE_URL",
    "ENV_MESSAGE_TOKEN",
    "ENV_TIMEOUT",
    "LOOPBACK_HOSTS",
    "OUTBOUND_ENDPOINTS",
    "OUTBOUND_RECEIPT_CODES",
    "REDACTED",
    "TARGET_HIS",
    "TARGET_MESSAGE_CENTER",
    "FailedRow",
    "OutboundBusinessError",
    "OutboundClient",
    "OutboundConfig",
    "OutboundCredentialError",
    "OutboundError",
    "OutboundReceipt",
    "OutboundRequestLog",
    "PartialWritebackError",
    "classify_status",
    "classify_transport_error",
    "payload_fingerprint",
]
