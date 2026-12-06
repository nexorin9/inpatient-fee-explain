"""取数形态三：HIS 正式接口。

院内信息科与 HIS 厂商对接的**正式接口**（不是只读视图、不是投递文件），
是本产品三种取数形态里最权威的一条：它给的是 HIS 自己认的账。

这个模块把它接成端口 ``FeeDataAdapter`` 的第三个实现，产出的内部结构与
投递文件、Oracle 视图两条路**逐字段相等**（任务 17 三路 conformance 的第三路）。

真实世界的五个硬要求，都落在这一个文件里：

1. **凭据只从环境变量读**（``HIS_API_BASE_URL`` / ``HIS_API_TOKEN``），
   缺哪一项就报哪一项，不写死、不进代码；令牌不出现在任何错误文本里；
2. **回执错误码**按 ``config/his_api.py`` 的码表映射成可重试 / 不可重试，
   业务层只认错误码，不认异常文本；
3. **部分成功**：``code=PARTIAL`` 时成功行进实体、失败行进脏数据区，
   **逐条留档**，绝不整包丢弃 —— 丢掉的行就是查无对账的窟窿；
4. **超时与连接失败分开**：超时（``TIMEOUT_RETRYABLE``）与连不上
   （``DATA_SOURCE_UNAVAILABLE``）都是可重试；业务错误码不可重试；
5. **幂等重投**：每次请求带 ``Idempotency-Key``（资源 + 住院号 + 时间窗 +
   ``pull_id`` 的 sha256）。同键重投由 HIS 按键去重，**不产生第二份批次记录**；
   若 HIS 对同一个键回了不同的回执号，本产品**报出契约违约**而不是悄悄当成新批次。

与参考产品的差别：源实现把结构化失败只 ``warnings.warn`` 放过、失败即整批丢弃；
本产品把失败**拦在边界外**——脏行逐条留档、失败分类明确、幂等契约有守卫。

行号口径：接口批次没有表头行，本产品统一按「批次数据行序号 + 1」记
（行 1 留给批次头），与投递文件 sheet 行号、只读视图数据行序号**同口径**，
这样同一条费用在三条取数路上拿到同一个 ``source_row_ref``，能逐行对照。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

import httpx

from ..config.his_api import (
    API_ORDER,
    API_RESOURCES,
    CLIENT_HEADER,
    CLIENT_NAME,
    IDEMPOTENCY_HEADER,
    RECEIPT_OK,
    RECEIPT_PARTIAL,
    ApiResource,
    lookup_receipt_code,
)
from ..models import SHANGHAI_TZ, StructuralNote, make_dirty_row
from .base import (
    EXEC_SPEC,
    FEE_SPEC,
    NOTE_SPEC,
    ORDER_SPEC,
    AdapterResult,
    ErrorCode,
    FeeDataAdapter,
    FeeError,
    TableSpec,
    build_entity_from_row,
    clean_text,
)

#: 凭据位：全部环境变量，无硬编码
ENV_BASE_URL = "HIS_API_BASE_URL"
ENV_TOKEN = "HIS_API_TOKEN"

#: 单次请求超时（秒）
DEFAULT_TIMEOUT = 10.0

#: 实体种类 → 内部列约定（与另两条取数路共用，实体构造才可能逐字段相等）
TABLE_SPECS: Dict[str, TableSpec] = {
    "fee": FEE_SPEC,
    "order": ORDER_SPEC,
    "execution": EXEC_SPEC,
    "note": NOTE_SPEC,
}


# ---------------------------------------------------------------------------
# 错误类型
# ---------------------------------------------------------------------------


class HisApiError(FeeError):
    """HIS 回执里的业务错误码。

    ``code`` 是**映射后**的统一错误码（码表在 ``config/his_api.py``），
    ``his_code`` 是 HIS 原样回执码 —— 两个都留着：前者给业务层分支，
    后者给信息科对着 HIS 文档查。
    """

    code: str = ErrorCode.HIS_BUSINESS_ERROR

    def __init__(
        self,
        message: str,
        *,
        code: Optional[str] = None,
        his_code: str = "",
        receipt_no: str = "",
        retryable: bool = False,
        source_row_ref: str = "",
    ) -> None:
        super().__init__(
            message,
            code=code or self.code,
            retryable=retryable,
            source_row_ref=source_row_ref,
        )
        self.his_code = his_code
        self.receipt_no = receipt_no

    def as_dict(self) -> Dict[str, Any]:
        data = super().as_dict()
        data.update({"his_code": self.his_code, "receipt_no": self.receipt_no})
        return data


class HisApiAuthError(FeeError):
    """令牌无效 / 无接口权限（不可重试，只能找信息科）。"""

    code: str = ErrorCode.AUTH_FAILED

    def __init__(self, message: str, *, his_code: str = "") -> None:
        super().__init__(message, code=ErrorCode.AUTH_FAILED, retryable=False)
        self.his_code = his_code


class HisApiTimeoutError(FeeError):
    """接口超时（可重试）。"""

    code: str = ErrorCode.TIMEOUT_RETRYABLE

    def __init__(self, message: str) -> None:
        super().__init__(message, code=ErrorCode.TIMEOUT_RETRYABLE, retryable=True)


class IdempotencyViolationError(FeeError):
    """同一个幂等键回执号变了 —— HIS 侧幂等契约没生效（可能生成了第二份批次）。"""

    code: str = ErrorCode.HIS_IDEMPOTENCY_VIOLATION

    def __init__(
        self,
        message: str,
        *,
        idempotency_key: str = "",
        first_receipt: str = "",
        second_receipt: str = "",
    ) -> None:
        super().__init__(message, code=ErrorCode.HIS_IDEMPOTENCY_VIOLATION, retryable=False)
        self.idempotency_key = idempotency_key
        self.first_receipt = first_receipt
        self.second_receipt = second_receipt


# ---------------------------------------------------------------------------
# 配置与回执
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HisApiConfig:
    """HIS 正式接口的连接参数（全部来自环境变量）。"""

    base_url: str
    token: str
    timeout: float = DEFAULT_TIMEOUT

    @classmethod
    def from_env(cls, env: Optional[Dict[str, str]] = None) -> "HisApiConfig":
        """从环境变量读凭据位；缺哪一项就报哪一项（不写死默认值）。"""
        source = os.environ if env is None else env
        base_url = (source.get(ENV_BASE_URL) or "").strip()
        token = (source.get(ENV_TOKEN) or "").strip()
        missing = [
            name
            for name, value in ((ENV_BASE_URL, base_url), (ENV_TOKEN, token))
            if not value
        ]
        if missing:
            raise FeeError(
                f"缺少 HIS 正式接口凭据位：{'、'.join(missing)}"
                "（请在环境变量里配置后重试；本产品不提供默认地址与默认令牌）",
                code=ErrorCode.DATA_SOURCE_UNAVAILABLE,
                retryable=False,
            )
        return cls(base_url=base_url.rstrip("/"), token=token)


@dataclass(frozen=True)
class HisReceipt:
    """一次资源拉取的回执记录（幂等台账的一格）。"""

    idempotency_key: str
    path: str
    receipt_no: str
    fetched_at: str
    row_count: int = 0
    failed_count: int = 0
    his_code: str = RECEIPT_OK


@dataclass
class RequestRecord:
    """一条请求日志：只记端点、幂等键、耗时与状态码。

    **不记患者明细、不记住院号明文** —— 日志会落到院内运维机器上。
    """

    path: str
    idempotency_key: str
    status_code: int = 0
    elapsed_ms: float = 0.0
    receipt_no: str = ""


# ---------------------------------------------------------------------------
# HTTP 状态与异常 → 统一错误码
# ---------------------------------------------------------------------------


def classify_status(status_code: int) -> Tuple[str, bool, str]:
    """HTTP 状态码 → ``(错误码, 是否可重试, 中文处置提示)``。

    5xx 与 429 是 HIS 侧的事，等一等再来；4xx 是请求本身不对，重试没用。
    """
    if status_code in (401, 403):
        return (
            ErrorCode.AUTH_FAILED,
            False,
            "HIS 拒绝了这次调用：请核对 HIS_API_TOKEN 是否过期、是否开通了本接口权限",
        )
    if status_code == 404:
        return (
            ErrorCode.NOT_FOUND,
            False,
            "HIS 接口路径不存在：请核对端点路径与 HIS 版本（有的院把接口挂在 /his 之下）",
        )
    if status_code in (408, 425, 429):
        return (
            ErrorCode.TIMEOUT_RETRYABLE,
            True,
            "HIS 侧限流或排队超时：等几秒重试即可，持续失败请信息科看接口队列",
        )
    if status_code >= 500:
        return (
            ErrorCode.DATA_SOURCE_UNAVAILABLE,
            True,
            "HIS 接口报服务端错误：等几秒重试即可，持续失败请信息科看 HIS 前置机状态",
        )
    if status_code >= 400:
        return (
            ErrorCode.HIS_BUSINESS_ERROR,
            False,
            "HIS 拒绝了这次请求：请核对请求参数与接口权限",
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
            "HIS 正式接口请求超时：等几秒重试即可，持续超时请信息科看 HIS 接口队列",
        )
    if isinstance(exc, httpx.ConnectError):
        return (
            ErrorCode.DATA_SOURCE_UNAVAILABLE,
            True,
            "连不上 HIS 正式接口：请检查网络与防火墙是否放行 HIS 接口端口",
        )
    if isinstance(exc, httpx.TransportError):
        return (
            ErrorCode.DATA_SOURCE_UNAVAILABLE,
            True,
            "HIS 正式接口连接中断：等几秒重试即可",
        )
    if isinstance(exc, httpx.InvalidURL):
        return (
            ErrorCode.SCHEMA_ERROR,
            False,
            "HIS 正式接口地址不合法：请核对 HIS_API_BASE_URL",
        )
    if isinstance(exc, httpx.HTTPError):
        return (
            ErrorCode.DATA_SOURCE_UNAVAILABLE,
            False,
            "HIS 正式接口调用失败：请信息科核对接口地址与网络策略",
        )
    return (ErrorCode.DATA_SOURCE_UNAVAILABLE, False, "HIS 正式接口调用失败")


# ---------------------------------------------------------------------------
# 适配器
# ---------------------------------------------------------------------------


class HisApiAdapter:
    """HIS 正式接口适配器 —— 端口 ``FeeDataAdapter`` 的实现。

    归因主路径只认端口，不认形态：换数据源时业务代码一行不改。
    """

    name = "his_api"

    def __init__(
        self,
        *,
        admission_no: str = "",
        config: Optional[HisApiConfig] = None,
        client: Optional[httpx.Client] = None,
        transport: Optional[httpx.BaseTransport] = None,
        since: Optional[datetime] = None,
        until: Optional[datetime] = None,
        pull_id: str = "",
        env: Optional[Dict[str, str]] = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.admission_no = admission_no
        self._config = config
        self._client = client
        self._transport = transport
        self._since = since
        self._until = until
        self.pull_id = pull_id
        self._env = env
        self.timeout = timeout

        #: 幂等台账：幂等键 → 回执（同键不同回执 = 契约违约）
        self.receipts: Dict[str, HisReceipt] = {}
        #: 请求日志（只记端点 / 幂等键 / 耗时 / 状态码，不记明细）
        self.request_log: List[RequestRecord] = []

    # -- 端口 ---------------------------------------------------------------

    def describe(self) -> str:
        """一句话说明这个适配器连的是什么（给 doctor 与日志用）。"""
        config = self._config
        base = config.base_url if config else self._peek_env(ENV_BASE_URL)
        return f"HIS 正式接口：{base or f'{ENV_BASE_URL} 未配置'}"

    def fetch(self) -> AdapterResult:
        """取数并归一成内部结构；失败抛 ``FeeError``，不返回半截结果。"""
        config = self._resolve_config()
        result = AdapterResult(source=f"his_api:{config.base_url}")
        for entity in API_ORDER:
            resource = API_RESOURCES[entity]
            try:
                self._load_resource(resource, config, result)
            except FeeError as exc:
                if resource.optional and exc.code in (
                    ErrorCode.DATA_SOURCE_UNAVAILABLE,
                    ErrorCode.AUTH_FAILED,
                    ErrorCode.NOT_FOUND,
                    ErrorCode.HIS_BUSINESS_ERROR,
                ):
                    # 病历文书接口不可用：不中断其余三张表，但要说清楚
                    result.add_note(
                        StructuralNote(
                            sheet=resource.label,
                            issue="接口不可用",
                            detail=f"{exc.message}（本次不召回{resource.label}）",
                        )
                    )
                    continue
                raise
        return result

    # -- 取一个资源 ---------------------------------------------------------

    def _load_resource(
        self, resource: ApiResource, config: HisApiConfig, result: AdapterResult
    ) -> None:
        key = self.idempotency_key(resource)
        payload = self._post(resource, config, self._request_body(resource), key)
        envelope = self._parse_envelope(resource, payload)

        previous = self.receipts.get(key)
        if previous is not None and previous.receipt_no != envelope.receipt_no:
            raise IdempotencyViolationError(
                f"同一个幂等键在 HIS 侧回执号变了（{previous.receipt_no} → "
                f"{envelope.receipt_no}）：HIS 没有按 Idempotency-Key 去重，"
                "可能已经生成了第二份批次记录。请信息科核对 HIS 接口的幂等配置，"
                "或换一个 pull_id 重新拉一批。",
                idempotency_key=key,
                first_receipt=previous.receipt_no,
                second_receipt=envelope.receipt_no,
            )

        table_spec = TABLE_SPECS[resource.entity]
        rows = envelope.rows
        failed_numbers = envelope.failed_row_numbers()
        for index, raw in enumerate(rows):
            row_number = index + 1
            if row_number in failed_numbers:
                # HIS 已声明这一行失败 → 已在脏数据区留档，不再重复解析（同一行只留一条）
                continue
            # 行号口径：批次第一行对应 ref 行号 2（行 1 留给批次头）
            ref = f"{resource.label}!{index + 2}"
            values = resource.translate(raw)
            values.setdefault("住院号", self.admission_no)
            entity_obj, dirty = build_entity_from_row(table_spec, values, ref)
            if entity_obj is not None:
                result.add_entity(resource.entity, entity_obj)
            elif dirty is not None:
                result.add_dirty(dirty)

        for failure in envelope.failed_rows:
            result.add_dirty(self._failed_row(resource, failure))

        if envelope.code == RECEIPT_PARTIAL:
            result.add_note(
                StructuralNote(
                    sheet=resource.label,
                    issue="接口部分成功",
                    detail=(
                        f"回执号 {envelope.receipt_no or '（无）'}：成功 {len(rows)} 行、"
                        f"失败 {len(envelope.failed_rows)} 行（失败行已逐条留档在脏数据区）"
                    ),
                )
            )

        self.receipts[key] = HisReceipt(
            idempotency_key=key,
            path=resource.path,
            receipt_no=envelope.receipt_no,
            fetched_at=_now_iso(),
            row_count=len(rows),
            failed_count=len(envelope.failed_rows),
            his_code=envelope.code,
        )
        # 回执随内部结构一起往下传：业务层要能显示「本次取数回执号 + 抓取时刻」
        result.meta.setdefault("receipts", []).append(
            {
                "idempotency_key": key,
                "path": resource.path,
                "receipt_no": envelope.receipt_no,
                "fetched_at": self.receipts[key].fetched_at,
                "row_count": len(rows),
                "failed_count": len(envelope.failed_rows),
                "his_code": envelope.code,
            }
        )

    def _failed_row(self, resource: ApiResource, failure: Mapping[str, Any]) -> Any:
        """回执里的失败行 → 脏行对象（带 HIS 行号与原因，逐条留档）。"""
        row_no = failure.get("rowNo")
        try:
            number = int(row_no)
        except (TypeError, ValueError):
            number = 0
        ref = f"{resource.label}!{number + 1}" if number > 0 else f"{resource.label}!?"
        his_code = clean_text(failure.get("code"))
        message = clean_text(failure.get("message"))
        reason = "HIS 回执失败行"
        if his_code:
            reason += f"（{his_code}）"
        if message:
            reason += f"：{message}"
        return make_dirty_row(
            entity=resource.entity,
            reason=reason,
            values={},
            source_row_ref=ref,
            field=clean_text(failure.get("field")),
        )

    # -- 请求 ---------------------------------------------------------------

    def idempotency_key(self, resource: ApiResource) -> str:
        """幂等键 = sha256(资源路径 + 住院号 + 时间窗 + pull_id)。

        * **同一窗口内的重投**带同一个键 → HIS 按键去重，不产生第二份批次记录；
        * **换窗口或换 ``pull_id``** → 新键 → 新批次（要新数据就换 pull_id，
          不要去改幂等键的算法）；
        * 键里只进住院号明文的哈希，不进明文本身。
        """
        identity = "|".join(
            (
                resource.path,
                self.admission_no,
                _iso(self._since),
                _iso(self._until),
                self.pull_id,
            )
        )
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    def _request_body(self, resource: ApiResource) -> Dict[str, Any]:
        """请求体：住院号 + 时间窗 + pull_id（字段名按 HIS 惯例用驼峰）。"""
        body: Dict[str, Any] = {"admissionNo": self.admission_no}
        if self._since is not None:
            body["since"] = _iso(self._since)
        if self._until is not None:
            body["until"] = _iso(self._until)
        if self.pull_id:
            body["pullId"] = self.pull_id
        return body

    def _post(
        self,
        resource: ApiResource,
        config: HisApiConfig,
        body: Dict[str, Any],
        key: str,
    ) -> Dict[str, Any]:
        """发一次请求，拿回回执信封。失败一律翻成 ``FeeError``。"""
        url = f"{config.base_url}{resource.path}"
        headers = {
            "Authorization": f"Bearer {config.token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            IDEMPOTENCY_HEADER: key,
            CLIENT_HEADER: CLIENT_NAME,
        }
        started = time.perf_counter()
        try:
            response = self._http().post(url, json=body, headers=headers)
        except Exception as exc:  # noqa: BLE001 - 传输层异常一律翻译成错误码
            code, retryable, hint = classify_transport_error(exc)
            raise FeeError(
                f"HIS 正式接口调用失败（{resource.label}）：{hint}",
                code=code,
                retryable=retryable,
            ) from exc
        elapsed_ms = (time.perf_counter() - started) * 1000

        status_code = response.status_code
        record = RequestRecord(
            path=resource.path,
            idempotency_key=key,
            status_code=status_code,
            elapsed_ms=elapsed_ms,
        )
        self.request_log.append(record)

        code, retryable, hint = classify_status(status_code)
        if code:
            raise FeeError(
                f"HIS 正式接口返回 HTTP {status_code}（{resource.label}）：{hint}",
                code=code,
                retryable=retryable,
            )

        try:
            payload = response.json()
        except (json.JSONDecodeError, ValueError) as exc:
            raise FeeError(
                f"HIS 正式接口返回的不是 JSON（{resource.label}）："
                "请信息科确认该端点返回的是接口数据而不是登录页或网关错误页",
                code=ErrorCode.SCHEMA_ERROR,
                retryable=False,
            ) from exc
        if not isinstance(payload, dict):
            raise FeeError(
                f"HIS 正式接口回执不是对象（{resource.label}）：请信息科核对回执信封格式",
                code=ErrorCode.SCHEMA_ERROR,
                retryable=False,
            )
        return payload

    # -- 回执信封 -----------------------------------------------------------

    def _parse_envelope(self, resource: ApiResource, payload: Mapping[str, Any]):
        """回执信封 → ``(code, receipt_no, rows, failed_rows)``。

        业务错误码在这里翻成 ``FeeError``；部分成功不报错，走脏数据区逐条留档。
        """
        code = clean_text(payload.get("code"))
        receipt_no = clean_text(payload.get("receiptNo"))
        message = clean_text(payload.get("message"))

        if "code" not in payload:
            raise FeeError(
                f"HIS 正式接口回执缺少 code 字段（{resource.label}）："
                "这不是接口回执（多半是网关拦截页或错误页），"
                "请信息科核对 HIS 接口地址与网络策略",
                code=ErrorCode.SCHEMA_ERROR,
                retryable=False,
            )

        if code not in (RECEIPT_OK, RECEIPT_PARTIAL):
            spec = lookup_receipt_code(code)
            if spec is None:
                # 未知码不猜：按不可重试的 HIS 业务错误处理，原码透出
                raise HisApiError(
                    f"HIS 正式接口回执报错（{resource.label}）："
                    f"错误码 {code or '（空）'}、说明 {message or '（无）'}。"
                    "该错误码不在本产品的码表里，请信息科核对 HIS 接口文档后补充到 "
                    "src/inpatient_fee_explain/config/his_api.py 的 HIS_RECEIPT_CODES。",
                    his_code=code,
                    receipt_no=receipt_no,
                    retryable=False,
                )
            raise HisApiError(
                f"HIS 正式接口回执报错（{resource.label}）：错误码 {code}、"
                f"说明 {message or '（无）'}。{spec.hint}",
                code=spec.error_code,
                his_code=code,
                receipt_no=receipt_no,
                retryable=spec.retryable,
            )

        data = payload.get("data")
        rows: List[Mapping[str, Any]] = []
        if isinstance(data, Mapping):
            raw_rows = data.get("rows")
            if isinstance(raw_rows, list):
                rows = [row for row in raw_rows if isinstance(row, Mapping)]
        elif isinstance(data, list):
            rows = [row for row in data if isinstance(row, Mapping)]

        failed_raw = payload.get("failedRows")
        failed: List[Mapping[str, Any]] = []
        if isinstance(failed_raw, list):
            failed = [item for item in failed_raw if isinstance(item, Mapping)]

        return _Envelope(
            code=code,
            receipt_no=receipt_no,
            message=message,
            rows=rows,
            failed_rows=failed,
        )

    # -- 配置与客户端 -------------------------------------------------------

    def _resolve_config(self) -> HisApiConfig:
        if self._config is not None:
            return self._config
        if self._env is not None:
            return HisApiConfig.from_env(self._env)
        return HisApiConfig.from_env()

    def _peek_env(self, name: str) -> str:
        source = self._env if self._env is not None else os.environ
        return clean_text(source.get(name, ""))

    def _http(self) -> httpx.Client:
        """HTTP 客户端：优先用注入的（测试用 httpx 原生 MockTransport），否则自建。"""
        if self._client is not None:
            return self._client
        self._client = httpx.Client(
            timeout=self.timeout,
            transport=self._transport,
        )
        return self._client

    def close(self) -> None:
        """关掉自建的 HTTP 客户端（连接池回收）。注入的客户端由调用方管。"""
        client = self._client
        self._client = None
        if client is not None:
            try:
                client.close()
            except Exception:  # pragma: no cover - 关闭失败不该盖掉主流程异常
                pass


@dataclass
class _Envelope:
    """一次回执解析的结果。"""

    code: str
    receipt_no: str
    message: str
    rows: List[Mapping[str, Any]]
    failed_rows: List[Mapping[str, Any]]

    def failed_row_numbers(self) -> set:
        """回执里声明失败的行号集合（1 起算，按批次数据行）。"""
        numbers: set = set()
        for failure in self.failed_rows:
            try:
                numbers.add(int(failure.get("rowNo")))
            except (TypeError, ValueError):
                continue
        return numbers


def _iso(moment: Optional[datetime]) -> str:
    """时间 → 带时区 ISO 串（统一 Asia/Shanghai）。"""
    if moment is None:
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=SHANGHAI_TZ)
    return moment.astimezone(SHANGHAI_TZ).isoformat()


def _now_iso() -> str:
    """当前时刻（带时区）—— 回执上要带抓取时刻，界面才分得清是不是新数据。"""
    return datetime.now(tz=SHANGHAI_TZ).isoformat()


__all__ = [
    "DEFAULT_TIMEOUT",
    "ENV_BASE_URL",
    "ENV_TOKEN",
    "HisApiAdapter",
    "HisApiAuthError",
    "HisApiConfig",
    "HisApiError",
    "HisApiTimeoutError",
    "HisReceipt",
    "IdempotencyViolationError",
    "RequestRecord",
    "classify_status",
    "classify_transport_error",
]
