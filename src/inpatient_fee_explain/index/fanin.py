"""fan-in 等齐栅栏 + 单路失败降级。

**这一步在归因主路径上的位置**：三路召回（精确键 / 中文 BM25 / 项目内涵
类别）跑完之后、RRF 融合（任务 22）之前。栅栏只干两件事：

1. **等齐** —— 三路都跑完（或判缺席）才进融合。不能让先返回的那一路
   提前进融合，否则同一次归因里两次融合看到的路数不一样，结论没法复现；
2. **不静默** —— 哪一路缺席、为什么缺席、证据薄了多少，全部写进结果集，
   依据卡据此显示「基于 2/3 路」。

**机制（参考实现证据见 spec.md → ## 开源对照）**：参考实现在
``aggregate_tool_results`` 里用 ``ctx.collect_events(ev,
expected=[ToolCallResult] * num_tool_calls)`` 等齐 N 路工具结果，
收不齐就不产出（``if not tool_call_results: return None``）；工具异常在
``_call_tool`` 里被转成 ``ToolOutput(is_error=True)`` 而不是往上抛。

本产品**保留**这两条（等齐 N 路 + 异常转数据不中断），**改写**一处：

    参考实现收不齐就整条停摆；本产品收不齐时按**实际路数**继续，
    并把缺席写进结果集（可用路数 / 总路数 / 缺席原因 / 折扣重算）。

理由是院里的现实：三路里有一路的字典维护不及时（内涵类别那一路）是常事，
整条归因因此停摆，收费窗口当场就解释不了费用 —— 这是本产品最不能接受
的失败形态。但**降级必须可见**：悄悄按 2/3 路算出来的结论，配上「基于
3/3 路」的标签，比没有依据更糟。

**缺席时的名次折扣重算**：缺席一路，就少一路互相印证，「排在第一」这件事
本身没那么值钱。本产品按缺席路数给名次折扣加一档
（:data:`DEGRADED_PENALTY_STEP`），把幸存各路的名次优势打折。公式写在
:func:`effective_penalty`。

**本产品不 import 参考包**：参考工作流模块缺依赖文件、不可导入，这里
只按机制重写，并用测试守住行为（等齐 / 缺席 / 降级标注 / 折扣重算）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..config.fusion import FusionConfig, default_fusion_config
from .fuse import FusedHit, fuse
from .recall_base import RecallHit

#: 三路召回的固定次序（依据卡与摘要按这个次序显示，避免每回顺序不同）
CHANNEL_ORDER: Tuple[str, ...] = ("exact", "bm25", "category")

#: 每缺席一路，名次折扣加的档数。
#:
#: 取 1 是因为 RRF 的分母就是 ``rank + penalty + 1``：penalty 加 1 恰好把
#: 「第 1 名」的分从 1.0 降到 0.5、「第 2 名」从 0.5 降到 0.33，量级与
#: 少一路之后实际证据强度下降相当，不至于把幸存各路的名次优势洗白。
DEGRADED_PENALTY_STEP = 1.0

#: 通道状态
STATUS_OK = "ok"
STATUS_FAILED = "failed"
STATUS_UNAVAILABLE = "unavailable"
STATUS_DISABLED = "disabled"


# ---------------------------------------------------------------------------
# 结果结构
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChannelFailure:
    """一路召回缺席的原因。

    * ``channel`` —— 通道名（``exact`` / ``bm25`` / ``category``）；
    * ``name`` —— 通道中文名（依据卡上写「中文BM25 这一路超时」用）；
    * ``error_type`` —— 异常类名或错误码（``TimeoutError`` / ``TIMEOUT_RETRYABLE``）；
    * ``message`` —— 人话说明；
    * ``retryable`` —— 这一路是否值得重试。
    """

    channel: str
    name: str = ""
    error_type: str = ""
    message: str = ""
    retryable: bool = False

    def as_dict(self) -> Dict[str, Any]:
        return {
            "channel": self.channel,
            "name": self.name,
            "error_type": self.error_type,
            "message": self.message,
            "retryable": self.retryable,
        }


@dataclass(frozen=True)
class ChannelOutcome:
    """一路召回的采集结果（栅栏的一格）。"""

    channel: str
    name: str = ""
    status: str = STATUS_OK
    hits: Tuple[RecallHit, ...] = ()
    failure: Optional[ChannelFailure] = None
    elapsed_ms: float = 0.0

    @property
    def available(self) -> bool:
        """这一路有没有真的出力（禁用 / 缺席都算没出力）。"""
        return self.status == STATUS_OK

    def as_dict(self) -> Dict[str, Any]:
        return {
            "channel": self.channel,
            "name": self.name,
            "status": self.status,
            "hit_count": len(self.hits),
            "elapsed_ms": round(self.elapsed_ms, 3),
            "failure": self.failure.as_dict() if self.failure else None,
        }


@dataclass(frozen=True)
class FanInResult:
    """一次 fan-in 的结果集（依据卡的数据源）。

    * ``hits`` —— 融合后的证据片段，每条带 HIS 行号出处；
    * ``available_channels`` —— 本次**真的出了力**的路；
    * ``total_channels`` —— 本次栅栏上的总路数；
    * ``failed_channels`` —— 缺席的路与原因；
    * ``disabled_channels`` —— 按配置停用（权重配 0）的路，不是故障；
    * ``base_penalty`` / ``effective_penalty`` —— 名次折扣重算前后；
    * ``label`` —— 依据卡上那句「基于 2/3 路」；
    * ``degraded`` —— 是否发生了降级（有路缺席）。
    """

    hits: Tuple[FusedHit, ...] = ()
    available_channels: Tuple[str, ...] = ()
    missing_channels: Tuple[str, ...] = ()
    failed_channels: Tuple[ChannelFailure, ...] = ()
    disabled_channels: Tuple[str, ...] = ()
    total_channels: int = 0
    base_penalty: float = 0.0
    effective_penalty: float = 0.0
    penalty_adjusted: bool = False
    degraded: bool = False
    label: str = ""
    notice: str = ""
    notes: Tuple[str, ...] = ()
    outcomes: Tuple[ChannelOutcome, ...] = ()

    @property
    def hit_count(self) -> int:
        return len(self.hits)

    def as_dict(self) -> Dict[str, Any]:
        """给接口层 / 审计用的结构化摘要（不含片段正文）。"""
        return {
            "total_channels": self.total_channels,
            "available_channels": list(self.available_channels),
            "missing_channels": list(self.missing_channels),
            "failed_channels": [item.as_dict() for item in self.failed_channels],
            "disabled_channels": list(self.disabled_channels),
            "used_channels": len(self.available_channels),
            "base_penalty": self.base_penalty,
            "effective_penalty": self.effective_penalty,
            "penalty_adjusted": self.penalty_adjusted,
            "degraded": self.degraded,
            "label": self.label,
            "notice": self.notice,
            "notes": list(self.notes),
            "hit_count": len(self.hits),
            "outcomes": [item.as_dict() for item in self.outcomes],
        }


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def _channel_name(obj: Any, fallback: str) -> str:
    """取通道名：优先用通道对象上的 ``channel`` 属性。"""
    name = str(getattr(obj, "channel", "") or "").strip()
    return name or fallback


def _channel_label(obj: Any) -> str:
    """取通道中文名（给界面写「中文BM25 这一路缺席」用）。"""
    return str(getattr(obj, "name", "") or "").strip()


def _normalize_channels(
    channels: Any,
) -> List[Tuple[str, str, Any]]:
    """把通道输入统一成 ``(通道名, 中文名, 通道对象)`` 列表。

    接受两种形状：映射（通道名 → 通道对象）或序列（按 ``channel`` 属性取名）。
    重复的通道名会报错 —— 两路同名会让「基于 2/3 路」的计数失真。
    """
    entries: List[Tuple[str, str, Any]] = []
    seen: Dict[str, int] = {}

    if channels is None:
        return entries

    if isinstance(channels, Mapping):
        raw_items: Iterable[Tuple[Any, Any]] = channels.items()
        for raw_name, obj in raw_items:
            key = str(raw_name or "").strip()
            attr = str(getattr(obj, "channel", "") or "").strip()
            if key and attr and key != attr:
                raise ValueError(
                    f"召回通道名与映射键不一致：键={key} 通道={attr}"
                    "（权重会算到别的路上，不能放行）"
                )
            name = key or attr
            entries.append((name, _channel_label(obj), obj))
    else:
        for index, obj in enumerate(channels):
            name = _channel_name(obj, f"channel_{index + 1}")
            entries.append((name, _channel_label(obj), obj))

    for name, _label, _obj in entries:
        seen[name] = seen.get(name, 0) + 1
    duplicated = sorted(name for name, count in seen.items() if count > 1)
    if duplicated:
        raise ValueError(f"召回通道重名：{duplicated}（路数会算错，不能放行）")
    return entries


def _invoke(channel: Any, kwargs: Mapping[str, Any]) -> Any:
    """调用一路召回。

    优先用 ``recall``（内涵类别那一路用它带回「字典是否可用」的状态），
    没有就退回 ``search``。两种入口的参数都是关键字参数。
    """
    runner = getattr(channel, "recall", None)
    if not callable(runner):
        runner = getattr(channel, "search", None)
    if not callable(runner):
        raise TypeError(
            f"召回通道 {type(channel).__name__} 既没有 recall() 也没有 search()"
        )
    return runner(**dict(kwargs))


def _unpack(raw: Any) -> Tuple[List[RecallHit], bool, str]:
    """把一路召回的返回值拆成 ``(片段列表, 是否可用, 状态串)``。

    普通通道回 ``List[RecallHit]``；内涵类别那一路回带状态的
    ``CategoryRecallResult``（``available=False`` 表示字典不可用，
    这一路**缺席**，不是「没查到」）。
    """
    hits = getattr(raw, "hits", None)
    if hits is not None:
        available = bool(getattr(raw, "available", True))
        status = str(getattr(raw, "status", "") or "")
        return list(hits or []), available, status
    if raw is None:
        return [], True, ""
    return list(raw), True, ""


def _classify(exc: BaseException) -> ChannelFailure:
    """把一路召回抛出的异常归成一条失败记录。

    只看**错误码与可重试标志**，不看异常文本（与适配层的错误契约一致：
    业务层只认 code，不认文案）。超时一律算可重试。
    """
    code = str(getattr(exc, "code", "") or "").strip()
    retryable = bool(getattr(exc, "retryable", False))
    error_type = code or type(exc).__name__
    message = str(getattr(exc, "message", "") or "").strip() or str(exc)

    if isinstance(exc, TimeoutError):
        error_type = code or "TIMEOUT_RETRYABLE"
        retryable = True
        message = message or "这一路召回超时了"
    return ChannelFailure(
        channel="",
        name="",
        error_type=error_type,
        message=message,
        retryable=retryable,
    )


def effective_penalty(base_penalty: float, missing_channels: int) -> float:
    """按缺席路数重算名次折扣。

    ``effective = base + 缺席路数 × DEGRADED_PENALTY_STEP``

    缺席一路 = 少一路互相印证，「排在第一」的含金量随之下降，所以把
    幸存各路的名次优势按档打折。**缺席 0 路时原样返回 base** —— 三路齐
    时的融合分与任务 22 的公式逐条相等（兼容性测试守的就是这条）。
    """
    missing = max(0, int(missing_channels))
    return round(float(base_penalty) + missing * DEGRADED_PENALTY_STEP, 10)


# ---------------------------------------------------------------------------
# 采集（栅栏的前半段）
# ---------------------------------------------------------------------------


def collect(
    channels: Any,
    *,
    search_kwargs: Optional[Mapping[str, Any]] = None,
    per_channel_kwargs: Optional[Mapping[str, Mapping[str, Any]]] = None,
    config: Optional[FusionConfig] = None,
) -> List[ChannelOutcome]:
    """把各路召回跑一遍，逐路记结果（**不融合**）。

    这一段就是栅栏的前半段：**每路都被调用过**（成功、失败、缺席都算
    跑过），融合只在 :func:`fan_in` 里、全部路都结束后发生。

    * 单路抛异常 / 超时 → 该路缺席，其余路照常；
    * 通道自报不可用（字典不可用）→ 该路缺席；
    * 权重配 0 的路 → 直接跳过不调用（按配置停用，不是故障）。
    """
    cfg = config if config is not None else default_fusion_config()
    common = dict(search_kwargs or {})
    per_channel = dict(per_channel_kwargs or {})

    outcomes: List[ChannelOutcome] = []
    for name, label, obj in _normalize_channels(channels):
        if cfg.weight_of(name) <= 0:
            outcomes.append(
                ChannelOutcome(
                    channel=name,
                    name=label,
                    status=STATUS_DISABLED,
                    failure=ChannelFailure(
                        channel=name,
                        name=label,
                        error_type="CHANNEL_DISABLED",
                        message=f"{label or name} 这一路按配置停用（权重配 0）",
                        retryable=False,
                    ),
                )
            )
            continue

        kwargs = dict(common)
        extra = per_channel.get(name)
        if extra:
            kwargs.update(extra)

        started = time.perf_counter()
        try:
            raw = _invoke(obj, kwargs)
        except Exception as exc:  # noqa: BLE001 - 单路失败不炸整条归因
            elapsed = (time.perf_counter() - started) * 1000.0
            failure = _classify(exc)
            outcomes.append(
                ChannelOutcome(
                    channel=name,
                    name=label,
                    status=STATUS_FAILED,
                    failure=ChannelFailure(
                        channel=failure.channel or name,
                        name=label or failure.name,
                        error_type=failure.error_type,
                        message=failure.message,
                        retryable=failure.retryable,
                    ),
                    elapsed_ms=elapsed,
                )
            )
            continue

        elapsed = (time.perf_counter() - started) * 1000.0
        hits, available, status = _unpack(raw)
        if not available:
            outcomes.append(
                ChannelOutcome(
                    channel=name,
                    name=label,
                    status=STATUS_UNAVAILABLE,
                    failure=ChannelFailure(
                        channel=name,
                        name=label,
                        error_type=status or "CHANNEL_UNAVAILABLE",
                        message=f"{label or name} 这一路不可用（{status or '通道自报不可用'}）",
                        retryable=False,
                    ),
                    elapsed_ms=elapsed,
                )
            )
            continue

        outcomes.append(
            ChannelOutcome(
                channel=name,
                name=label,
                status=STATUS_OK,
                hits=tuple(hits),
                elapsed_ms=elapsed,
            )
        )
    return outcomes


# ---------------------------------------------------------------------------
# 融合（栅栏的后半段）
# ---------------------------------------------------------------------------


def fan_in(
    channels: Any,
    *,
    search_kwargs: Optional[Mapping[str, Any]] = None,
    per_channel_kwargs: Optional[Mapping[str, Mapping[str, Any]]] = None,
    config: Optional[FusionConfig] = None,
    top_n: Optional[int] = None,
    fuse_fn: Optional[Callable[..., List[FusedHit]]] = None,
) -> FanInResult:
    """等齐各路召回 → 融合成一条排序 → 带上降级标注。

    参数
    ----
    channels:
        映射（通道名 → 通道对象）或序列（按 ``channel`` 属性取名）。
    search_kwargs:
        各路共用的查询参数（如 ``admission_hash``）。
    per_channel_kwargs:
        各路专属参数（如精确键要 ``order_no``、BM25 要 ``query``、
        内涵类别要 ``item_code``）。
    config:
        融合配置（penalty / 通道权重 / 截断条数）。
    top_n:
        覆盖配置里的截断条数。
    fuse_fn:
        融合函数（默认 :func:`~inpatient_fee_explain.index.fuse.fuse`）。
        测试用它来断言「栅栏等齐之后才融合」。

    返回
    ----
    :class:`FanInResult`：融合结果 + 可用路数 + 缺席原因 + 折扣重算记录。
    """
    cfg = config if config is not None else default_fusion_config()
    outcomes = collect(
        channels,
        search_kwargs=search_kwargs,
        per_channel_kwargs=per_channel_kwargs,
        config=cfg,
    )

    total = len(outcomes)
    available = tuple(item.channel for item in outcomes if item.status == STATUS_OK)
    failed = tuple(
        item.failure for item in outcomes if item.failure and item.status in (STATUS_FAILED, STATUS_UNAVAILABLE)
    )
    disabled = tuple(item.channel for item in outcomes if item.status == STATUS_DISABLED)
    missing = tuple(
        item.channel
        for item in outcomes
        if item.status in (STATUS_FAILED, STATUS_UNAVAILABLE, STATUS_DISABLED)
    )

    # 缺席路数 = 真的没出力的路（按配置停用的不算证据缺席）
    absent_evidence = len(failed)
    penalty = effective_penalty(cfg.penalty, absent_evidence)

    merged = cfg
    if penalty != cfg.penalty:
        merged = replace(cfg, penalty=penalty)

    # 栅栏：所有路都跑完了，现在才进融合
    hits_by_channel: Dict[str, Sequence[RecallHit]] = {
        item.channel: item.hits for item in outcomes if item.status == STATUS_OK
    }
    fuser = fuse_fn if fuse_fn is not None else fuse
    fused = list(fuser(hits_by_channel, config=merged, top_n=top_n))

    label = f"基于 {len(available)}/{total} 路" if total else "无可用召回路"
    notes: List[str] = []
    if failed:
        for failure in failed:
            notes.append(
                f"{failure.name or failure.channel} 这一路缺席（{failure.message}）"
            )
        notes.append(
            f"名次折扣按剩余路数重算：{cfg.penalty} → {penalty}（缺席 {absent_evidence} 路）"
        )
    if disabled:
        notes.append(
            "按配置停用的路：" + "、".join(disabled) + "（权重配 0，不计入缺席路数）"
        )

    return FanInResult(
        hits=tuple(fused),
        available_channels=available,
        missing_channels=missing,
        failed_channels=failed,
        disabled_channels=disabled,
        total_channels=total,
        base_penalty=cfg.penalty,
        effective_penalty=penalty,
        penalty_adjusted=penalty != cfg.penalty,
        degraded=bool(failed),
        label=label,
        notice=f"本次融合{label}",
        notes=tuple(notes),
        outcomes=tuple(outcomes),
    )


def fan_in_channels(*args: Any, **kwargs: Any) -> FanInResult:
    """:func:`fan_in` 的别名（读起来更顺口的一层薄壳）。"""
    return fan_in(*args, **kwargs)


def summarize(result: FanInResult) -> Dict[str, Any]:
    """给依据卡用的一句摘要（结构化，不含片段正文）。"""
    return result.as_dict()


__all__ = [
    "CHANNEL_ORDER",
    "DEGRADED_PENALTY_STEP",
    "STATUS_DISABLED",
    "STATUS_FAILED",
    "STATUS_OK",
    "STATUS_UNAVAILABLE",
    "ChannelFailure",
    "ChannelOutcome",
    "FanInResult",
    "collect",
    "effective_penalty",
    "fan_in",
    "fan_in_channels",
    "summarize",
]
