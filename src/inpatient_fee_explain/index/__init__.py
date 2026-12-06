"""索引与召回层。

* ``store.py`` —— SQLite FTS5 倒排 + 按住院号分片的元数据表 + 幂等增量更新；
* ``recall_exact.py`` —— 召回器 ①精确键（医嘱号 / 执行号 / 费用行号）；
* ``bm25.py`` —— 召回器 ②中文 BM25 词法召回（医学词条预切分 + 混排降级）；
* ``recall_category.py`` —— 召回器 ③项目内涵类别字典召回（字典未覆盖即明说，不猜）；
* ``recall_base.py`` —— 三路召回共用的片段形状与通道协议；
* ``fuse.py`` —— RRF 倒数名次融合 + 通道权重 + 截断（三路 → 一条排序）；
* ``fanin.py`` —— fan-in 等齐栅栏 + 单路失败降级（标「基于 2/3 路」）；
* ``archive.py`` —— 按住院号分片的归档库 + 滚动归档与查询路由（任务 41）；
* ``tokenizer.py`` —— 自建医学词条词典 + 中文预切分（随包，不联网）。

三路召回（精确键 / 中文 BM25 / 项目内涵类别）产出同一种片段，
融合层（任务 22 / 23）按同一份 kwargs 逐路调用再融合。
"""

from .bm25 import (
    CHANNEL as BM25_CHANNEL,
    BM25Corpus,
    BM25Params,
    BM25Tokenizer,
    Bm25Recall,
    recall_bm25,
)
from .fanin import (
    DEGRADED_PENALTY_STEP,
    ChannelFailure,
    ChannelOutcome,
    FanInResult,
    collect,
    effective_penalty,
    fan_in,
    fan_in_channels,
)
from .fuse import FusedHit, fuse, fuse_channels, rrf_score
from .recall_base import RecallChannel, RecallHit
from .recall_category import (
    CHANNEL as CATEGORY_CHANNEL,
    CategoryRecall,
    CategoryRecallResult,
    recall_category,
)
from .archive import ArchiveReport, ShardedIndex
from .recall_exact import CHANNEL as EXACT_CHANNEL, ExactKeyRecall, recall_exact
from .store import IndexEntry, IndexStore, IndexWriteReport, shard_of
from .tokenizer import MedicalTermTokenizer, default_tokenizer, load_terms

__all__ = [
    "ArchiveReport",
    "BM25_CHANNEL",
    "BM25Corpus",
    "BM25Params",
    "BM25Tokenizer",
    "Bm25Recall",
    "CATEGORY_CHANNEL",
    "CategoryRecall",
    "CategoryRecallResult",
    "ChannelFailure",
    "ChannelOutcome",
    "DEGRADED_PENALTY_STEP",
    "EXACT_CHANNEL",
    "ExactKeyRecall",
    "FanInResult",
    "FusedHit",
    "IndexEntry",
    "IndexStore",
    "IndexWriteReport",
    "MedicalTermTokenizer",
    "RecallChannel",
    "ShardedIndex",
    "RecallHit",
    "collect",
    "default_tokenizer",
    "effective_penalty",
    "fan_in",
    "fan_in_channels",
    "fuse",
    "fuse_channels",
    "load_terms",
    "recall_bm25",
    "recall_category",
    "recall_exact",
    "rrf_score",
    "shard_of",
]
