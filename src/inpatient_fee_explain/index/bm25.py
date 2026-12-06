"""召回器 ②中文 BM25 词法召回：医学词条预切分 + 混排降级。

三路召回里**唯一一路看词面**的通道。精确键那一路只认主键（医嘱号 / 执行号），
项目内涵类别那一路只认结构化字典；只有这一路能在「医嘱内容写的是
"静脉输液"、费用项目名写的是"静脉输液（一次性管路）"」这种**说法不完全一致**
的情况下把两边拉到一起 —— 这恰恰是收费员被家属追问时最常见的形态：
项目名和医嘱内容对不上字面，但说的是同一件事。

打分用 Lucene 经典 BM25 公式::

    score(D, Q) = Σ_{t∈Q} IDF(t) · (f(t,D)·(k1+1)) / (f(t,D) + k1·(1-b+b·|D|/avgdl))
    IDF(t)      = ln(1 + (N - df(t) + 0.5) / (df(t) + 0.5))

``k1`` 与 ``b`` 可配置（构造参数优先，其次 ``FEE_BM25_K1`` / ``FEE_BM25_B``
环境变量）。查询词按**去重**处理（同一个词在查询串里出现两次不重复加分），
与 Lucene 的默认行为一致。

**切词降级**：医学词条词典随包发布、不联网。切词失败（词典缺失、切词过程
抛异常）**不报错**，改用**字符二元切分**并把该次召回标成「降级切分」——
降级只掉检索质量，不掉可用性；而且绝不静默：命中片段的
``metadata["tokenization"]`` 会写明这一路用的是哪种切法，
``metadata["dictionary_hit_rate"]`` 给出词典命中比例。

中英混排、缩写、全角括号、GB18030 生僻字都不抛异常。
"""

from __future__ import annotations

import math
import os
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .recall_base import RecallHit
from .store import IndexEntry, IndexStore
from .tokenizer import MedicalTermTokenizer, default_tokenizer, is_cjk, load_terms

#: 通道名（融合时按它加权）
CHANNEL = "bm25"

#: 通道中文名（界面显示用）
CHANNEL_NAME = "中文BM25"

#: 查一次时的默认返回条数上限
DEFAULT_LIMIT = 50

#: 语料扫描上限（一次召回最多看多少条索引条目）
DEFAULT_CORPUS_LIMIT = 5000

#: k1 / b 的环境变量位（构造参数优先于环境变量）
BM25_K1_ENV = "FEE_BM25_K1"
BM25_B_ENV = "FEE_BM25_B"


# ---------------------------------------------------------------------------
# 切词
# ---------------------------------------------------------------------------


def char_bigram_tokens(text: str) -> List[str]:
    """字符二元切分（降级路径）。

    汉字串切成重叠二元组（"静脉输液" → 静脉 / 脉输 / 输液），单字汉字保留；
    拉丁与数字整段保留并转小写；全角先做 NFKC 归一（"（" → "("）。
    与医学词条切分相比只丢粒度，不丢字。
    """
    if not text:
        return []
    normalized = unicodedata.normalize("NFKC", text)
    tokens: List[str] = []
    run = ""
    run_is_cjk = False

    def flush() -> None:
        nonlocal run, run_is_cjk
        if not run:
            return
        if run_is_cjk:
            if len(run) == 1:
                tokens.append(run)
            else:
                for offset in range(len(run) - 1):
                    tokens.append(run[offset : offset + 2])
        else:
            tokens.append(run.lower())
        run = ""
        run_is_cjk = False

    for char in normalized:
        if is_cjk(char):
            if not run_is_cjk:
                flush()
                run_is_cjk = True
            run += char
        elif char.isalnum():
            if run_is_cjk:
                flush()
                run_is_cjk = False
            run += char
        else:
            flush()
    flush()
    return tokens


def _terms_of(medical: Any) -> List[str]:
    """取切词器手上的词表（``terms`` 是属性还是方法都兼容）。"""
    attr = getattr(medical, "terms", [])
    if callable(attr):
        attr = attr()
    try:
        return [str(t) for t in attr]
    except TypeError:
        return []


@dataclass
class TokenizedText:
    """一次切词的结果。"""

    tokens: List[str]
    mode: str
    dictionary_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return len(self.tokens)

    @property
    def dictionary_hit_rate(self) -> float:
        """词典命中率：切出来的词里有多少真来自医学词条词典。"""
        if not self.tokens:
            return 0.0
        return self.dictionary_tokens / len(self.tokens)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "tokens": len(self.tokens),
            "mode": self.mode,
            "dictionary_hit_rate": round(self.dictionary_hit_rate, 4),
        }


class BM25Tokenizer:
    """BM25 用的切词器：医学词条预切分优先，失败降级为字符二元切分。

    降级的两种触发：

    * **词典缺失** —— 医学词典为空（未随包发布或 ``FEE_MED_TERMS_FILE``
      指到了不存在的文件），此时词条切分退化成逐字，检索质量差但能用；
      这一路直接改用字符二元切分。
    * **切词抛异常** —— 词典文件损坏、切分过程遇到意外。**catch 住**，
      改用字符二元切分：检索质量掉一档，但不能因为切词把整条归因带崩
      （家属还站在窗口等着）。
    """

    #: 正常切分（医学词条命中）
    MODE_TERM = "词条切分"

    #: 降级切分（字符二元）
    MODE_DEGRADED = "降级切分"

    def __init__(
        self,
        terms: Optional[Iterable[str]] = None,
        *,
        medical: Optional[MedicalTermTokenizer] = None,
    ) -> None:
        if medical is not None:
            self._medical = medical
            self._dictionary = set(_terms_of(medical))
        else:
            # terms 省略 = 用随包基线词典；显式传空表 = 故意让词典缺失（走降级）
            term_list = [t for t in (load_terms() if terms is None else terms) if t]
            self._medical = MedicalTermTokenizer(term_list)
            self._dictionary = set(term_list)

    @property
    def is_degraded(self) -> bool:
        """词典为空 = 词条切分不可用（只能走降级路径）。"""
        return self._medical.is_degraded

    @property
    def dictionary_size(self) -> int:
        return len(self._dictionary)

    def tokenize(self, text: str) -> TokenizedText:
        """切词；返回词条序列 + 切分模式标记。"""
        if not text:
            return TokenizedText([], self.MODE_TERM, 0)
        try:
            tokens = self._medical.tokenize(text)
        except Exception:  # noqa: BLE001 - 切词失败只降级，不许打断归因
            return self._degraded(text)
        if self._medical.is_degraded:
            return self._degraded(text)
        hits = sum(1 for token in tokens if token in self._dictionary)
        return TokenizedText(list(tokens), self.MODE_TERM, hits)

    def _degraded(self, text: str) -> TokenizedText:
        return TokenizedText(char_bigram_tokens(text), self.MODE_DEGRADED, 0)


# ---------------------------------------------------------------------------
# 打分
# ---------------------------------------------------------------------------


def _env_float(name: str, default: float) -> float:
    """读环境变量里的浮点数；读不到或不是数就用默认值（不抛异常）。"""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class BM25Params:
    """BM25 参数。``k1`` 管词频饱和，``b`` 管文档长度归一。"""

    k1: float = 1.5
    b: float = 0.75

    @classmethod
    def from_env(cls, **overrides: Any) -> "BM25Params":
        """构造参数 > 环境变量 > 默认值。"""
        k1 = _env_float(BM25_K1_ENV, cls.k1)
        b = _env_float(BM25_B_ENV, cls.b)
        if overrides.get("k1") is not None:
            k1 = float(overrides["k1"])
        if overrides.get("b") is not None:
            b = float(overrides["b"])
        return cls(k1=k1, b=b)

    def as_dict(self) -> Dict[str, Any]:
        return {"k1": self.k1, "b": self.b}


class BM25Corpus:
    """BM25 语料：倒排统计（df / 文档长度 / 平均长度）与打分。

    ``docs`` 是「文档键 → 词条序列」的映射。文档键取索引条目的
    ``entity:entity_key:source_row_ref``，与召回片段的 ``key`` 同口径，
    融合层去重时才对得上。
    """

    def __init__(
        self,
        docs: Mapping[str, Sequence[str]],
        *,
        params: Optional[BM25Params] = None,
    ) -> None:
        self._params = params or BM25Params()
        self._docs: Dict[str, List[str]] = {
            str(key): list(tokens) for key, tokens in docs.items()
        }
        self._lengths: Dict[str, int] = {
            key: len(tokens) for key, tokens in self._docs.items()
        }
        self._n = len(self._docs)
        total = sum(self._lengths.values())
        self._avgdl = (total / self._n) if self._n else 0.0
        self._df: Counter = Counter()
        for tokens in self._docs.values():
            self._df.update(set(tokens))

    # -- 统计 ---------------------------------------------------------------

    @property
    def params(self) -> BM25Params:
        return self._params

    @property
    def n_docs(self) -> int:
        """语料文档数 N。"""
        return self._n

    @property
    def avgdl(self) -> float:
        """平均文档长度。"""
        return self._avgdl

    def document_frequency(self, term: str) -> int:
        """某个词出现在多少篇文档里。"""
        return int(self._df.get(term, 0))

    def idf(self, term: str) -> float:
        """逆文档频率。"""
        df = self.document_frequency(term)
        return math.log(1.0 + (self._n - df + 0.5) / (df + 0.5))

    def document_length(self, key: str) -> int:
        return self._lengths.get(key, 0)

    # -- 打分 ---------------------------------------------------------------

    def score(self, query_tokens: Sequence[str], key: str) -> float:
        """给一篇文档打 BM25 分。查询词去重后逐词累加。"""
        doc = self._docs.get(key)
        if not doc:
            return 0.0
        length = self._lengths.get(key, 0)
        if self._avgdl:
            norm = self._params.k1 * (
                1.0 - self._params.b + self._params.b * (length / self._avgdl)
            )
        else:
            norm = self._params.k1
        frequencies = Counter(doc)
        total = 0.0
        for term in dict.fromkeys(query_tokens):
            freq = frequencies.get(term, 0)
            if not freq:
                continue
            total += self.idf(term) * (freq * (self._params.k1 + 1.0)) / (freq + norm)
        return total

    def top(
        self, query_tokens: Sequence[str], limit: int = DEFAULT_LIMIT
    ) -> List[Tuple[str, float]]:
        """按分降序返回 (文档键, 分值)。同分按文档键排序，保证结果可复现。"""
        scored = [
            (key, self.score(query_tokens, key))
            for key in self._docs
        ]
        scored = [item for item in scored if item[1] > 0.0]
        scored.sort(key=lambda item: (-item[1], item[0]))
        return scored[: max(0, int(limit))]


# ---------------------------------------------------------------------------
# 召回通道
# ---------------------------------------------------------------------------


@dataclass
class _Scope:
    """一次范围扫描的产物（语料 + 索引条目 + 切词统计）。"""

    corpus: BM25Corpus
    entries: Dict[str, IndexEntry]
    mode: str
    dictionary_tokens: int = 0
    total_tokens: int = 0
    degraded: bool = False

    @property
    def dictionary_hit_rate(self) -> float:
        if not self.total_tokens:
            return 0.0
        return self.dictionary_tokens / self.total_tokens


class Bm25Recall:
    """召回器 ②：中文 BM25 词法召回通道。

    输入一个查询串（费用项目名 / 医嘱内容 / 病历片段里的词面），
    在**住院号范围**内按 BM25 分降序返回片段，每条带 HIS 行号出处与分值。
    """

    channel = CHANNEL
    name = CHANNEL_NAME

    def __init__(
        self,
        store: IndexStore,
        *,
        tokenizer: Optional[BM25Tokenizer] = None,
        params: Optional[BM25Params] = None,
        corpus_limit: int = DEFAULT_CORPUS_LIMIT,
    ) -> None:
        self.store = store
        self._tokenizer = tokenizer or BM25Tokenizer(medical=default_tokenizer())
        self._params = params or BM25Params.from_env()
        self._corpus_limit = max(1, int(corpus_limit))
        self._cache: Optional[Tuple[Any, _Scope]] = None

    # -- 对外 ---------------------------------------------------------------

    @property
    def tokenizer(self) -> BM25Tokenizer:
        return self._tokenizer

    @property
    def params(self) -> BM25Params:
        return self._params

    def search(
        self,
        *,
        query: str = "",
        admission_hash: str = "",
        entity: str = "",
        limit: int = DEFAULT_LIMIT,
        **_ignored: Any,
    ) -> List[RecallHit]:
        """词法召回。

        ``admission_hash`` 给了就限定住院范围（住院号明文不出内存，
        这里用的是加盐 HMAC）；不给则全库词法召回。
        """
        query_text = str(query or "")
        if not query_text.strip():
            return []
        scope = self._scope(admission_hash=admission_hash, entity=entity)
        if scope.corpus.n_docs == 0:
            return []

        tokenized = self._tokenizer.tokenize(query_text)
        if not tokenized.tokens:
            return []

        mode = (
            BM25Tokenizer.MODE_DEGRADED
            if (tokenized.mode == BM25Tokenizer.MODE_DEGRADED or scope.degraded)
            else BM25Tokenizer.MODE_TERM
        )
        hit_rate = scope.dictionary_hit_rate
        hits: List[RecallHit] = []
        for key, score in scope.corpus.top(tokenized.tokens, limit=limit):
            entry = scope.entries.get(key)
            if entry is None:  # pragma: no cover - 语料与条目表同源
                continue
            hit = entry.to_hit(channel=self.channel, score=round(score, 6))
            hit.metadata["tokenization"] = mode
            hit.metadata["query_tokenization"] = tokenized.mode
            hit.metadata["bm25_score"] = round(score, 6)
            hit.metadata["dictionary_hit_rate"] = round(hit_rate, 4)
            hits.append(hit)
        return hits

    def search_text(
        self, query: str, *, admission_hash: str = "", limit: int = DEFAULT_LIMIT
    ) -> List[RecallHit]:
        """函数式别名（与索引层 ``search_text`` 同名不同义：这一路带打分）。"""
        return self.search(query=query, admission_hash=admission_hash, limit=limit)

    # -- 内部 ---------------------------------------------------------------

    def _scope(self, *, admission_hash: str, entity: str) -> _Scope:
        """取范围内的语料；范围没变且索引没动过就复用上一次的结果。"""
        version = self.store.stats().get("writes", 0)
        cache_key = (admission_hash, entity, version)
        if self._cache is not None and self._cache[0] == cache_key:
            return self._cache[1]

        entries = self.store.entries(
            admission_hash=admission_hash, entity=entity, limit=self._corpus_limit
        )
        docs: Dict[str, List[str]] = {}
        by_key: Dict[str, IndexEntry] = {}
        dictionary_tokens = 0
        total_tokens = 0
        degraded = False
        for entry in entries:
            tokenized = self._tokenizer.tokenize(entry.content)
            if not tokenized.tokens:
                continue
            key = f"{entry.entity}:{entry.entity_key}:{entry.source_row_ref}"
            docs[key] = tokenized.tokens
            by_key[key] = entry
            dictionary_tokens += tokenized.dictionary_tokens
            total_tokens += tokenized.total_tokens
            if tokenized.mode == BM25Tokenizer.MODE_DEGRADED:
                degraded = True

        scope = _Scope(
            corpus=BM25Corpus(docs, params=self._params),
            entries=by_key,
            mode=(
                BM25Tokenizer.MODE_DEGRADED
                if degraded
                else BM25Tokenizer.MODE_TERM
            ),
            dictionary_tokens=dictionary_tokens,
            total_tokens=total_tokens,
            degraded=degraded,
        )
        self._cache = (cache_key, scope)
        return scope


def recall_bm25(
    store: IndexStore,
    *,
    query: str = "",
    admission_hash: str = "",
    entity: str = "",
    limit: int = DEFAULT_LIMIT,
    tokenizer: Optional[BM25Tokenizer] = None,
    params: Optional[BM25Params] = None,
) -> List[RecallHit]:
    """函数式入口：一次性做一次中文 BM25 词法召回。"""
    return Bm25Recall(store, tokenizer=tokenizer, params=params).search(
        query=query,
        admission_hash=admission_hash,
        entity=entity,
        limit=limit,
    )


__all__ = [
    "BM25_B_ENV",
    "BM25_K1_ENV",
    "CHANNEL",
    "CHANNEL_NAME",
    "DEFAULT_CORPUS_LIMIT",
    "DEFAULT_LIMIT",
    "BM25Corpus",
    "BM25Params",
    "BM25Tokenizer",
    "Bm25Recall",
    "TokenizedText",
    "char_bigram_tokens",
    "recall_bm25",
]
