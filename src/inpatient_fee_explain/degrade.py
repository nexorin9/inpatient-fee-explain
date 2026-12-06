"""降级策略：数据源不可用时**不出结论**，缓存必须带抓取时刻。

收费窗口里最容易出事的不是报错，是「界面显示没有这笔费用」。
收费员看到空列表，会以为患者没消费，转头就当着家属的面这么解释 ——
把一次 HIS 连接故障说成了业务事实。

所以本产品把两件事分开：

* **本次没取到** —— 归因会话置「数据源不可用」，依据卡标「本次无数据」，
  界面不给任何费用行，也不给任何依据（没有依据的结论比没有结论更糟）；
* **上次取到过** —— 缓存里带着**抓取时刻**，界面明确写「缓存数据（非本次）」，
  绝不把旧数据摆成新数据。

缓存只是一层兜底，不是数据源：默认 30 分钟过期，超期直接当没有。

与参考产品的差别：源实现遇到取数失败会返回空列表，调用方无从区分
「确实没有这笔费用」和「没取到」；本产品把这件事提到**契约层**上，
取数结果一律经 ``fetch_with_degrade`` 落地，业务层拿到的 ``FetchOutcome``
自带状态、标注与缓存时刻。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Optional

from .adapters.base import AdapterResult, ErrorCode, FeeError, error_spec
from .models import SHANGHAI_TZ

#: 归因会话状态：数据可用
DATA_STATUS_OK = "数据可用"

#: 归因会话状态：数据源不可用（本次不出结论）
DATA_STATUS_UNAVAILABLE = "数据源不可用"

#: 依据卡标注：本次取到了
NOTICE_FRESH = "本次取数"

#: 依据卡标注：本次没取到 —— 任务 18 明确要出现的这四个字
NOTICE_NO_DATA = "本次无数据"

#: 缓存提示：缓存永远带着抓取时刻出现，不冒充新数据
NOTICE_CACHED = "缓存数据（非本次）"

#: 缓存默认存活时间（秒）
DEFAULT_CACHE_TTL = 1800.0


def _now() -> datetime:
    return datetime.now(tz=SHANGHAI_TZ)


def _iso(moment: Optional[datetime]) -> str:
    if moment is None:
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=SHANGHAI_TZ)
    return moment.astimezone(SHANGHAI_TZ).isoformat()


@dataclass(frozen=True)
class CachedSnapshot:
    """一份缓存快照：**必带抓取时刻**。

    ``fetched_at`` 是这份数据真正从数据源取到的时刻 —— 界面照着它显示，
    收费员才分得清「这是刚取的」和「这是半小时前的」。
    """

    result: AdapterResult
    fetched_at: str
    source: str = ""

    def age_seconds(self, now: Optional[datetime] = None) -> float:
        """这份缓存有多旧（秒）。"""
        try:
            moment = datetime.fromisoformat(self.fetched_at)
        except (TypeError, ValueError):
            return float("inf")
        reference = now or _now()
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=SHANGHAI_TZ)
        return max(0.0, (reference - moment).total_seconds())

    def describe(self) -> str:
        """一句话说明：缓存自哪个时刻起、来自哪个数据源。"""
        return f"{NOTICE_CACHED}：{self.fetched_at} 抓取自 {self.source or '未知数据源'}"


@dataclass
class SourceCache:
    """按数据源留一份最近一次成功取数，带抓取时刻，带过期时间。

    只存内存 —— 进程重启就该重新取数（重启后拿旧数据冒充新数据更危险）。
    """

    ttl_seconds: float = DEFAULT_CACHE_TTL
    _snapshot: Optional[CachedSnapshot] = None

    def put(
        self,
        result: AdapterResult,
        *,
        fetched_at: Optional[datetime] = None,
        source: str = "",
    ) -> CachedSnapshot:
        """记下一次成功取数（抓取时刻 = 这一刻）。"""
        snapshot = CachedSnapshot(
            result=result,
            fetched_at=_iso(fetched_at or _now()),
            source=source or result.source,
        )
        self._snapshot = snapshot
        return snapshot

    def get(self, now: Optional[datetime] = None) -> Optional[CachedSnapshot]:
        """取缓存；过期或没有就返回 None（当没有处理，不给旧数据）。"""
        snapshot = self._snapshot
        if snapshot is None:
            return None
        if snapshot.age_seconds(now) > self.ttl_seconds:
            return None
        return snapshot

    def clear(self) -> None:
        self._snapshot = None

    @property
    def snapshot(self) -> Optional[CachedSnapshot]:
        return self._snapshot


@dataclass(frozen=True)
class FetchOutcome:
    """一次取数的结果 —— **业务层唯一该拿到的结构**。

    成功与失败都在同一个类型里，这样业务层**不可能**把「没取到」
    当成「取到了但是空的」。
    """

    #: 归因会话状态：``数据可用`` / ``数据源不可用``
    status: str = DATA_STATUS_OK

    #: 本次真取到的数据；失败时一律为 None
    result: Optional[AdapterResult] = None

    #: 失败时的统一错误码（成功时为空串）
    error_code: str = ""

    #: 失败时的原始说明
    error_message: str = ""

    #: 失败时的中文定性（「数据源不可用」/「视图列结构已变更」……）
    error_title: str = ""

    #: 失败时的处置建议
    remedy: str = ""

    #: 失败是否可重试
    retryable: bool = False

    #: 依据卡上的标注：``本次取数`` / ``本次无数据``
    notice: str = NOTICE_FRESH

    #: 本次成功取数的抓取时刻；失败时为空串
    fetched_at: str = ""

    #: 降级时用到的缓存（**可能为 None**：没有缓存就老实说没有）
    cached: Optional[CachedSnapshot] = None

    @property
    def available(self) -> bool:
        """本次是否真取到了数据。"""
        return self.status == DATA_STATUS_OK and self.result is not None

    @property
    def has_data(self) -> bool:
        """本次是否出得了结论（缓存不算数 —— 缓存不冒充新数据）。"""
        return self.result is not None

    @property
    def is_cached(self) -> bool:
        """本次是否降级用了缓存。"""
        return self.cached is not None

    @property
    def cache_fetched_at(self) -> str:
        return self.cached.fetched_at if self.cached else ""

    @property
    def attribution_state(self) -> str:
        """归因会话状态（界面顶栏显示的就是它）。"""
        return self.status

    def as_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "available": self.available,
            "has_data": self.has_data,
            "error_code": self.error_code,
            "error_title": self.error_title,
            "error_message": self.error_message,
            "remedy": self.remedy,
            "retryable": self.retryable,
            "notice": self.notice,
            "fetched_at": self.fetched_at,
            "is_cached": self.is_cached,
            "cache_fetched_at": self.cache_fetched_at,
        }


@dataclass(frozen=True)
class BasisNotice:
    """依据卡上的状态标注。

    三个字段缺一不可：**标题**（收费员一眼看到）、**明细**（出什么事 +
    怎么办）、**抓取时刻**（这份数据是什么时候的）。
    """

    title: str
    detail: str = ""
    tone: str = "ok"
    fetched_at: str = ""
    is_cached: bool = False
    cache_notice: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "title": self.title,
            "detail": self.detail,
            "tone": self.tone,
            "fetched_at": self.fetched_at,
            "is_cached": self.is_cached,
            "cache_notice": self.cache_notice,
        }


def fetch_with_degrade(
    adapter: Any,
    *,
    cache: Optional[SourceCache] = None,
    now: Optional[datetime] = None,
) -> FetchOutcome:
    """取一次数，把成功与失败收敛成同一个 ``FetchOutcome``。

    * 成功 → ``数据可用``，标注「本次取数」，带抓取时刻，并写进缓存；
    * 失败 → ``数据源不可用``，标注「本次无数据」，**不出结论**；
      若缓存里有没过期的数据，一并挂上（``cached``），由界面标明时刻。

    失败时 ``result`` 恒为 ``None`` —— 拿不到就是拿不到，不拿缓存顶替。
    """
    try:
        result = adapter.fetch()
    except FeeError as exc:
        spec = exc.spec
        return FetchOutcome(
            status=DATA_STATUS_UNAVAILABLE,
            result=None,
            error_code=exc.code,
            error_message=exc.message,
            error_title=spec.title,
            remedy=exc.remedy,
            retryable=exc.retryable,
            notice=NOTICE_NO_DATA,
            fetched_at="",
            cached=cache.get(now) if cache is not None else None,
        )
    except Exception as exc:  # noqa: BLE001 - 取数失败不许把窗口带崩
        spec = error_spec(ErrorCode.DATA_SOURCE_UNAVAILABLE)
        return FetchOutcome(
            status=DATA_STATUS_UNAVAILABLE,
            result=None,
            error_code=ErrorCode.DATA_SOURCE_UNAVAILABLE,
            error_message=f"{exc.__class__.__name__}: {exc}",
            error_title=spec.title,
            remedy=spec.remedy,
            retryable=False,
            notice=NOTICE_NO_DATA,
            fetched_at="",
            cached=cache.get(now) if cache is not None else None,
        )

    fetched_at = _iso(now or _now())
    if cache is not None:
        cache.put(result, fetched_at=now or _now(), source=result.source)
    return FetchOutcome(
        status=DATA_STATUS_OK,
        result=result,
        error_code="",
        error_message="",
        error_title="",
        remedy="",
        retryable=False,
        notice=NOTICE_FRESH,
        fetched_at=fetched_at,
        cached=None,
    )


def basis_notice(outcome: FetchOutcome) -> BasisNotice:
    """依据卡上那段话 —— 界面照抄，不要自己编。

    数据源不可用时标题就是「本次无数据」；有缓存时另起一句标明
    缓存的抓取时刻，不让缓存混进「本次」的语义里。
    """
    if outcome.available:
        return BasisNotice(
            title=outcome.notice,
            detail=f"取数时刻 {outcome.fetched_at}",
            tone="ok",
            fetched_at=outcome.fetched_at,
            is_cached=False,
        )
    detail = outcome.error_message
    if outcome.remedy:
        detail = f"{detail}；{outcome.remedy}" if detail else outcome.remedy
    cache_notice = ""
    if outcome.cached is not None:
        cache_notice = outcome.cached.describe()
    return BasisNotice(
        title=NOTICE_NO_DATA,
        detail=detail,
        tone="error",
        fetched_at=outcome.cache_fetched_at,
        is_cached=outcome.is_cached,
        cache_notice=cache_notice,
    )


__all__ = [
    "DEFAULT_CACHE_TTL",
    "DATA_STATUS_OK",
    "DATA_STATUS_UNAVAILABLE",
    "NOTICE_CACHED",
    "NOTICE_FRESH",
    "NOTICE_NO_DATA",
    "BasisNotice",
    "CachedSnapshot",
    "FetchOutcome",
    "SourceCache",
    "basis_notice",
    "fetch_with_degrade",
]
