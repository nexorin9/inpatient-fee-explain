"""RRF 融合：把三路召回的排名合成一条排序。

**这一步在归因主路径上的位置**：三路召回（精确键 / 中文 BM25 / 项目内涵
类别）各自给出「同一批 HIS 记录的不同排序」，谁都不比谁更权威 ——
精确键给的是主键级证据但只认主键，BM25 给的是词面相似度但可能召回跑偏，
类别那一路给的是字典口径但受覆盖率限制。融合层要回答的是：

    这几条候选依据，谁更值得放到依据卡上第一位？

**机制（参考实现证据见 spec.md → ## 开源对照）**：倒数名次融合（RRF）。
参考实现的融合 stage 写成

    rrf := 1.0 / ($rank + penalty + 1)

其中 ``$rank`` 由结果集展开时的 ``includeArrayIndex`` 产生，**0 起算**；
参考实现的 docstring 写的是 ``1/(rank+penalty)`` 且 rank 从 1 起算，
与代码不符 —— **以代码为准**（docstring 笔误）。

融合分再按路加权求和（参考实现是 ``alpha * 向量分 + (1-alpha) * 词法分``，
本产品改为按路配置权重、支持三路），然后**排序 → 截断 top-N**。
缺失的通道按 0 计入（等价于参考实现里的 ``$ifNull: 0``）：一条只在
精确键出现的依据不会因为另外两路没召回它而被抹掉。

**与参考实现的两处有意偏离**（都写在这里，便于事后核对）：

1. 同一路里重复出现的条目**只取第一次出现**（名次更好的那一条），
   参考实现会把每次出现各算一次分。本产品同一路重复加分没有业务含义，
   反而会让重复条目凭空排到前面；
2. 权重**不强制归一**。参考实现用 ``alpha`` 与 ``1-alpha``（两者恰好和为 1），
   本产品三路的权重由配置给出，权重之和只影响绝对分值，不影响各路之间
   谁更被信任 —— 调权重就是调信任度，这正是本产品要暴露给信息科的口径。

**penalty 的含义**：分母上的常量折扣。``penalty=0`` 时第 1 名得 1.0、
第 2 名得 0.5、第 11 名得约 0.09；penalty 调大会**压平名次之间的分差**，
让「排在第 1」这件事本身没那么值钱，适合召回结果噪声大的院。

**每条融合结果都保留来源通道与 HIS 行号出处**（``source_row_ref``）——
依据卡上的每一项都要能点回原文行，这条契约从召回层一路守到融合层。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..config.fusion import FusionConfig, default_fusion_config, load_fusion_config
from .recall_base import RecallHit

#: 融合分保留的小数位（写进依据卡时显示，避免 0.30000000000000004 这种浮点噪声）
SCORE_PRECISION = 10


def rrf_score(rank: int, penalty: float = 0.0) -> float:
    """第 ``rank`` 名（**0 起算**）的 RRF 分：``1 / (rank + penalty + 1)``。

    这是融合公式的唯一定义处 —— 测试里按同一条公式独立重算逐条比对，
    公式改了就该改测试（而不是反过来）。
    """
    if not isinstance(rank, int) or isinstance(rank, bool):
        raise TypeError(f"rank 必须是整数，收到 {type(rank).__name__}")
    if rank < 0:
        raise ValueError(f"rank 不能为负（0 起算），收到 {rank}")
    denominator = rank + float(penalty) + 1.0
    if denominator <= 0:
        raise ValueError(f"RRF 分母必须为正，收到 rank={rank} penalty={penalty}")
    return round(1.0 / denominator, SCORE_PRECISION)


@dataclass(frozen=True)
class FusedHit:
    """一条融合后的证据片段。

    * ``score`` —— 融合总分（各路加权贡献之和）；
    * ``rrf_scores`` —— 各路的 RRF 分（未加权）；
    * ``contributions`` —— 各路加权后的贡献（``权重 × RRF 分``）；
    * ``channels`` —— 命中了哪几路（按通道名排序，确定性输出）；
    * ``channel_ranks`` —— 各路名次（0 起算）；
    * ``best_rank`` —— 各路中最好的名次；
    * ``source_row_ref`` —— HIS 行号出处，依据卡据此点回原文行。
    """

    entity: str
    entity_key: str
    admission_hash: str
    source_row_ref: str
    text: str
    metadata: Dict[str, Any] = field(default_factory=dict)
    score: float = 0.0
    rrf_scores: Dict[str, float] = field(default_factory=dict)
    contributions: Dict[str, float] = field(default_factory=dict)
    channels: Tuple[str, ...] = ()
    channel_ranks: Dict[str, int] = field(default_factory=dict)
    best_rank: int = 0

    @property
    def key(self) -> str:
        """片段主键（与 :class:`RecallHit` 同一把尺子）。"""
        return f"{self.entity}:{self.entity_key}:{self.source_row_ref}"

    @property
    def primary_channel(self) -> str:
        """贡献最大的那一路（依据卡标「本条主要由哪一路找到」）。"""
        if not self.contributions:
            return ""
        return max(self.contributions.items(), key=lambda kv: (kv[1], kv[0]))[0]

    def as_dict(self) -> Dict[str, Any]:
        return {
            "entity": self.entity,
            "entity_key": self.entity_key,
            "admission_hash": self.admission_hash,
            "source_row_ref": self.source_row_ref,
            "text": self.text,
            "metadata": dict(self.metadata),
            "score": self.score,
            "rrf_scores": dict(self.rrf_scores),
            "contributions": dict(self.contributions),
            "channels": list(self.channels),
            "channel_ranks": dict(self.channel_ranks),
            "best_rank": self.best_rank,
            "primary_channel": self.primary_channel,
        }


@dataclass
class _Doc:
    """融合过程中的累加器。"""

    hit: RecallHit
    rrf_scores: Dict[str, float] = field(default_factory=dict)
    contributions: Dict[str, float] = field(default_factory=dict)
    channel_ranks: Dict[str, int] = field(default_factory=dict)


def _iter_channel(
    channel: str, hits: Sequence[RecallHit]
) -> List[Tuple[RecallHit, int]]:
    """把一路的召回列表变成 ``(片段, 名次)``，同键重复只取第一次出现。"""
    seen: set = set()
    out: List[Tuple[RecallHit, int]] = []
    for hit in hits:
        if hit is None:
            continue
        key = hit.key
        if key in seen:
            continue
        seen.add(key)
        out.append((hit, len(out)))
    return out


def fuse(
    channels: Mapping[str, Sequence[RecallHit]],
    *,
    config: Optional[FusionConfig] = None,
    top_n: Optional[int] = None,
) -> List[FusedHit]:
    """把多路召回融合成一条排序。

    参数
    ----
    channels:
        通道名 → 该路的召回片段（**按分数从高到低排好**，名次即下标，0 起算）。
    config:
        融合配置（penalty / 通道权重 / 截断条数）。不给就用基线配置。
    top_n:
        覆盖配置里的截断条数；``None`` 用配置值；``<=0`` 表示不截断。

    **权重配 0 的通道整路停用**：它的召回结果不进融合，也不以 0 分出现在
    依据卡里 —— 「不信任这一路」与「这一路没召回」都不该产出条目。

    返回
    ----
    融合后的片段列表，按总分降序；每条带 ``source_row_ref`` 与来源通道。
    """
    cfg = config if config is not None else default_fusion_config()
    limit = cfg.top_n if top_n is None else int(top_n)

    docs: Dict[str, _Doc] = {}
    for raw_channel, hits in (channels or {}).items():
        channel = str(raw_channel or "").strip()
        if not channel:
            continue
        weight = cfg.weight_of(channel)
        if weight <= 0:
            # 权重显式配 0 = 停用该路：它的召回结果整路不参与融合
            # （不是「参与但贡献 0 分」—— 那会把它的条目以 0 分塞进依据卡）
            continue
        for hit, rank in _iter_channel(channel, hits):
            score = rrf_score(rank, cfg.penalty)
            doc = docs.get(hit.key)
            if doc is None:
                doc = _Doc(hit=hit)
                docs[hit.key] = doc
            doc.rrf_scores[channel] = score
            doc.contributions[channel] = round(weight * score, SCORE_PRECISION)
            doc.channel_ranks[channel] = rank

    fused: List[FusedHit] = []
    for doc in docs.values():
        total = round(sum(doc.contributions.values()), SCORE_PRECISION)
        best = min(doc.channel_ranks.values()) if doc.channel_ranks else 0
        fused.append(
            FusedHit(
                entity=doc.hit.entity,
                entity_key=doc.hit.entity_key,
                admission_hash=doc.hit.admission_hash,
                source_row_ref=doc.hit.source_row_ref,
                text=doc.hit.text,
                metadata=dict(doc.hit.metadata),
                score=total,
                rrf_scores=dict(doc.rrf_scores),
                contributions=dict(doc.contributions),
                channels=tuple(sorted(doc.contributions)),
                channel_ranks=dict(doc.channel_ranks),
                best_rank=best,
            )
        )

    # 排序：总分降序 → 最好名次升序 → 主键字典序（保证同样输入同样输出）
    fused.sort(key=lambda item: (-item.score, item.best_rank, item.key))

    if limit > 0:
        fused = fused[:limit]
    return fused


def fuse_channels(
    channels: Mapping[str, Sequence[RecallHit]],
    *,
    config: Optional[FusionConfig] = None,
    top_n: Optional[int] = None,
) -> List[FusedHit]:
    """:func:`fuse` 的别名（读起来更顺口的一层薄壳）。"""
    return fuse(channels, config=config, top_n=top_n)


def summarize(fused: Sequence[FusedHit], channels: Sequence[str] = ()) -> Dict[str, Any]:
    """给归因会话用的一句摘要（依据卡上标「基于 2/3 路」用）。

    ``channels`` 传参与融合的通道名；``fused`` 里出现过的通道即「本次实际
    用上的路」。缺席的路不算失败，只是没有贡献。
    """
    used = sorted({ch for item in fused for ch in item.channels})
    total = len(channels) if channels else len(used)
    return {
        "total_channels": total,
        "available_channels": used,
        "used_channels": len(used),
        "fused_count": len(fused),
        "label": f"基于 {len(used)}/{total} 路" if total else f"基于 {len(used)} 路",
    }


def load_config(path: Optional[Any] = None) -> FusionConfig:
    """读融合配置（薄壳，便于调用方少写一层 import）。"""
    return load_fusion_config(path)


__all__ = [
    "SCORE_PRECISION",
    "FusedHit",
    "fuse",
    "fuse_channels",
    "load_config",
    "rrf_score",
    "summarize",
]
