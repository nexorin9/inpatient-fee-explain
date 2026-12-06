"""召回器 ②中文 BM25 词法召回的验收测试。

覆盖四组硬要求：

1. **排序正确性** —— 构造词频差异样例，BM25 分与公式手算逐条相等，
   词频高 / 文档短的排前面，罕见词的靠前；
2. **混排不炸** —— 中英混排、缩写、全角括号、GB18030 生僻字都不抛异常；
3. **切词降级路径** —— 词典缺失或切词抛异常时降级为字符二元切分，
   并把「降级切分」标到命中片段上（不静默）；
4. **出处契约** —— 每条命中带 HIS 行号、按住院号范围收敛、限数生效。

另在 ``tests/stress/`` 上度量一次**分词命中率**（鲁棒性指标，
**不参与通过判定** —— 不断言阈值，只断言"跑得动、率在 0~1 之间"）。
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Dict, List, Sequence

import pytest

from inpatient_fee_explain.adapters.dropfile import read_sample_workbook
from inpatient_fee_explain.index.bm25 import (
    BM25_B_ENV,
    BM25_K1_ENV,
    BM25Corpus,
    BM25Params,
    BM25Tokenizer,
    Bm25Recall,
    char_bigram_tokens,
    recall_bm25,
)
from inpatient_fee_explain.index.store import IndexStore
from inpatient_fee_explain.index.tokenizer import MedicalTermTokenizer

FIXTURE = Path(__file__).parent / "fixtures" / "admission_A.xlsx"
STRESS_ROOT = Path(__file__).parent / "stress" / "synthetic-v1"

#: 样例住院号（明文只出现在测试里，持久层不许见）
PLAIN_ADMISSION = "ZY20260312001"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture()
def bundle():
    """样例投递文件（10 费用行 / 11 医嘱 / 9 执行 / 2 脏行）。"""
    return read_sample_workbook(FIXTURE)


@pytest.fixture()
def store(bundle):
    with IndexStore() as index:
        index.write_result(bundle)
        yield index


@pytest.fixture()
def admission_hash(bundle) -> str:
    return bundle.fee_lines[0].admission_hash


# ---------------------------------------------------------------------------
# 1. 排序正确性
# ---------------------------------------------------------------------------


def _manual_score(
    docs: Dict[str, Sequence[str]],
    query: Sequence[str],
    key: str,
    *,
    k1: float,
    b: float,
) -> float:
    """按公式手算一遍 BM25 分（测试里独立实现，不复用被测代码）。"""
    n = len(docs)
    lengths = {k: len(v) for k, v in docs.items()}
    avgdl = sum(lengths.values()) / n if n else 0.0
    total = 0.0
    for term in dict.fromkeys(query):
        df = sum(1 for tokens in docs.values() if term in tokens)
        idf = math.log(1.0 + (n - df + 0.5) / (df + 0.5))
        freq = sum(1 for token in docs[key] if token == term)
        if not freq:
            continue
        norm = k1 * (1.0 - b + b * (lengths[key] / avgdl if avgdl else 0.0))
        total += idf * (freq * (k1 + 1.0)) / (freq + norm)
    return total


class TestBM25Formula:
    def test_score_matches_hand_computation(self) -> None:
        docs = {
            "d1": ["静脉", "输液", "静脉", "输液", "静脉"],
            "d2": ["静脉", "输液", "血常规", "血常规"],
            "d3": ["ct", "平扫"],
        }
        corpus = BM25Corpus(docs, params=BM25Params(k1=1.5, b=0.75))
        for key in docs:
            expected = _manual_score(docs, ["静脉"], key, k1=1.5, b=0.75)
            assert corpus.score(["静脉"], key) == pytest.approx(expected, abs=1e-12)

    def test_term_frequency_and_length_decide_the_order(self) -> None:
        """词频高、文档短的排前面。"""
        docs = {
            "short_many": ["输液"] * 5,
            "long_few": ["输液"] + ["血常规"] * 40,
            "none": ["ct"] * 3,
        }
        corpus = BM25Corpus(docs)
        order = [key for key, _ in corpus.top(["输液"], limit=10)]
        assert order[0] == "short_many"
        assert order[1] == "long_few"
        assert "none" not in order

    def test_rare_term_outranks_common_term(self) -> None:
        """IDF 生效：出现在少数文档里的词更有区分度。"""
        docs = {
            "common": ["常规"] * 3,
            "rare": ["罕见词"] * 1,
            "other": ["常规"] * 3,
        }
        corpus = BM25Corpus(docs)
        assert corpus.idf("罕见词") > corpus.idf("常规")
        assert corpus.score(["罕见词"], "rare") > corpus.score(["常规"], "common")

    def test_query_terms_are_deduplicated(self) -> None:
        """同一个查询词重复出现不重复加分（与 Lucene 默认行为一致）。"""
        docs = {"d1": ["输液", "血常规"], "d2": ["输液"]}
        corpus = BM25Corpus(docs)
        once = corpus.score(["输液"], "d1")
        twice = corpus.score(["输液", "输液"], "d1")
        assert once == pytest.approx(twice, abs=1e-12)

    def test_k1_and_b_are_configurable(self) -> None:
        docs = {"d1": ["输液"] * 3, "d2": ["输液"] + ["血常规"] * 20}
        base = BM25Corpus(docs, params=BM25Params(k1=1.5, b=0.75))
        saturated = BM25Corpus(docs, params=BM25Params(k1=0.1, b=0.75))
        no_norm = BM25Corpus(docs, params=BM25Params(k1=1.5, b=0.0))
        # k1 变小 → 词频饱和更快 → 长文档不再吃亏
        assert saturated.score(["输液"], "d2") > base.score(["输液"], "d2")
        # b=0 → 不做长度归一 → 只看词频
        assert no_norm.score(["输液"], "d2") > base.score(["输液"], "d2")

    def test_params_read_from_environment(self, monkeypatch) -> None:
        monkeypatch.setenv(BM25_K1_ENV, "2.0")
        monkeypatch.setenv(BM25_B_ENV, "0.4")
        params = BM25Params.from_env()
        assert params.k1 == pytest.approx(2.0)
        assert params.b == pytest.approx(0.4)

    def test_invalid_environment_value_falls_back_to_default(
        self, monkeypatch
    ) -> None:
        monkeypatch.setenv(BM25_K1_ENV, "不是数字")
        params = BM25Params.from_env()
        assert params.k1 == pytest.approx(BM25Params.k1)

    def test_explicit_params_beat_environment(self, monkeypatch) -> None:
        monkeypatch.setenv(BM25_K1_ENV, "2.0")
        params = BM25Params.from_env(k1=1.2)
        assert params.k1 == pytest.approx(1.2)


class TestRecallOrdering:
    def test_hits_are_sorted_by_score_descending(self, store, admission_hash) -> None:
        hits = recall_bm25(store, query="口腔护理", admission_hash=admission_hash)
        assert hits, "样例里有「口腔护理」相关记录，应召回得到"
        scores = [hit.score for hit in hits]
        assert scores == sorted(scores, reverse=True)
        assert all(score > 0 for score in scores)

    def test_top_hit_is_the_most_similar_record(
        self, store, admission_hash
    ) -> None:
        hits = recall_bm25(store, query="导尿管留置", admission_hash=admission_hash)
        assert hits
        assert hits[0].entity in {"fee", "order"}
        assert "导尿" in hits[0].text

    def test_limit_is_respected(self, store, admission_hash) -> None:
        hits = recall_bm25(
            store, query="护理 输液 常规 检查", admission_hash=admission_hash, limit=3
        )
        assert len(hits) <= 3


# ---------------------------------------------------------------------------
# 2. 混排 · 生僻字 · 缩写 · 全角括号
# ---------------------------------------------------------------------------


class TestMixedLayoutRobustness:
    @pytest.mark.parametrize(
        "text",
        [
            "静脉输液（含药物配置）",  # 全角括号
            "CT平扫 0.5mg（生僻字𤭢）",  # 中英混排 + 生僻字
            "输液 IV 500ml",  # 缩写 + 拉丁
            "一次性注射器（低值耗材）",  # 括号 + 括号
            "𤭢口腔护理液（特殊配方）",  # GB18030 变体生僻字
            "生命体征监测 TPR BP HR",  # 纯缩写
            "",  # 空串
        ],
    )
    def test_tokenize_never_raises(self, text: str) -> None:
        tokenizer = BM25Tokenizer()
        result = tokenizer.tokenize(text)
        assert result.mode in {
            BM25Tokenizer.MODE_TERM,
            BM25Tokenizer.MODE_DEGRADED,
        }

    def test_search_over_mixed_query_returns_hits(self, store, admission_hash) -> None:
        hits = recall_bm25(
            store, query="CT平扫 0.5mg（生僻字𤭢）", admission_hash=admission_hash
        )
        assert isinstance(hits, list)  # 不抛异常即可

    def test_rare_character_item_is_retrievable(self, store, admission_hash) -> None:
        """样例里那条带生僻字的项目名（费用明细!7）能被词法召回到。"""
        hits = recall_bm25(store, query="口腔护理液", admission_hash=admission_hash)
        refs = {hit.source_row_ref for hit in hits}
        assert "费用明细!7" in refs

    def test_char_bigram_splits_cjk_and_keeps_latin(self) -> None:
        tokens = char_bigram_tokens("静脉输液 IV")
        assert "静脉" in tokens and "输液" in tokens and "iv" in tokens

    def test_char_bigram_on_single_character(self) -> None:
        assert char_bigram_tokens("静") == ["静"]

    def test_char_bigram_of_empty_text(self) -> None:
        assert char_bigram_tokens("") == []


# ---------------------------------------------------------------------------
# 3. 切词降级路径
# ---------------------------------------------------------------------------


class TestTokenizationDegradation:
    def test_missing_dictionary_degrades_to_bigram(self) -> None:
        tokenizer = BM25Tokenizer([])
        assert tokenizer.is_degraded
        result = tokenizer.tokenize("静脉输液")
        assert result.mode == BM25Tokenizer.MODE_DEGRADED
        assert result.tokens == ["静脉", "脉输", "输液"]

    def test_tokenizer_exception_degrades_to_bigram(self) -> None:
        """切词过程抛异常 → 降级，不许把整条归因带崩。"""

        class BrokenTokenizer(MedicalTermTokenizer):
            def tokenize(self, text: str) -> List[str]:
                raise RuntimeError("词典文件损坏")

        tokenizer = BM25Tokenizer(medical=BrokenTokenizer([]))
        result = tokenizer.tokenize("静脉输液")
        assert result.mode == BM25Tokenizer.MODE_DEGRADED
        assert result.tokens == ["静脉", "脉输", "输液"]

    def test_degraded_mode_is_marked_on_hits(self, store, admission_hash) -> None:
        """降级必须显式标出来，不许静默当正常切词用。"""
        recall = Bm25Recall(store, tokenizer=BM25Tokenizer([]))
        hits = recall.search(query="口腔护理", admission_hash=admission_hash)
        assert hits
        for hit in hits:
            assert hit.metadata["tokenization"] == BM25Tokenizer.MODE_DEGRADED
            assert hit.metadata["query_tokenization"] == BM25Tokenizer.MODE_DEGRADED

    def test_normal_mode_is_marked_on_hits(self, store, admission_hash) -> None:
        hits = recall_bm25(store, query="口腔护理", admission_hash=admission_hash)
        assert hits
        for hit in hits:
            assert hit.metadata["tokenization"] == BM25Tokenizer.MODE_TERM

    def test_degraded_recall_still_returns_results(
        self, store, admission_hash
    ) -> None:
        """降级只掉质量、不掉可用性。"""
        recall = Bm25Recall(store, tokenizer=BM25Tokenizer([]))
        hits = recall.search(query="口腔护理", admission_hash=admission_hash)
        assert hits, "降级切分也应当能召回得到"

    def test_degraded_recall_does_not_raise_on_mixed_text(
        self, store, admission_hash
    ) -> None:
        recall = Bm25Recall(store, tokenizer=BM25Tokenizer([]))
        hits = recall.search(
            query="CT平扫 0.5mg（生僻字𤭢）", admission_hash=admission_hash
        )
        assert isinstance(hits, list)

    def test_dictionary_hit_rate_is_reported(self, store, admission_hash) -> None:
        hits = recall_bm25(store, query="口腔护理", admission_hash=admission_hash)
        assert hits
        rate = hits[0].metadata["dictionary_hit_rate"]
        assert 0.0 <= rate <= 1.0


# ---------------------------------------------------------------------------
# 4. 出处契约与范围收敛
# ---------------------------------------------------------------------------


class TestOutContract:
    def test_every_hit_carries_source_row_ref(self, store, admission_hash) -> None:
        hits = recall_bm25(store, query="输液 护理", admission_hash=admission_hash)
        assert hits
        for hit in hits:
            assert hit.source_row_ref
            assert "!" in hit.source_row_ref

    def test_channel_name_is_bm25(self, store, admission_hash) -> None:
        hits = recall_bm25(store, query="输液", admission_hash=admission_hash)
        assert hits
        assert all(hit.channel == "bm25" for hit in hits)

    def test_score_is_positive_and_carried_in_metadata(
        self, store, admission_hash
    ) -> None:
        hits = recall_bm25(store, query="输液", admission_hash=admission_hash)
        assert hits
        for hit in hits:
            assert hit.score > 0
            assert hit.metadata["bm25_score"] == pytest.approx(hit.score)

    def test_results_stay_inside_the_admission_scope(
        self, store, bundle, admission_hash
    ) -> None:
        """范围收敛：别的住院的内容不许被召回进来。"""
        other = bundle.fee_lines[1].model_copy(
            update={"admission_no": "ZY20260312002"}
        )
        bundle.fee_lines[1] = other
        store.write_result(bundle)

        hits = recall_bm25(store, query="口腔护理", admission_hash=admission_hash)
        assert hits
        assert all(hit.admission_hash == admission_hash for hit in hits)

    def test_empty_query_returns_nothing(self, store, admission_hash) -> None:
        assert recall_bm25(store, query="", admission_hash=admission_hash) == []
        assert recall_bm25(store, query="   ", admission_hash=admission_hash) == []

    def test_query_without_any_overlap_returns_nothing(
        self, store, admission_hash
    ) -> None:
        """查询词在语料里一个都不沾 → 不返回片段（不硬凑结果）。"""
        hits = recall_bm25(
            store, query="qqzzxyz-plugh", admission_hash=admission_hash
        )
        assert hits == []

    def test_single_character_overlap_is_scored_low(self, store, admission_hash) -> None:
        """只有单字沾边的查询仍会召回，但分值远低于真正的词面命中。

        这是中文按字兜底切分的固有性质（词典没覆盖的汉字逐字切），
        断言的是"分值有区分度"，不是"不许召回"。
        """
        weak = recall_bm25(store, query="量子纠缠态制备", admission_hash=admission_hash)
        strong = recall_bm25(store, query="口腔护理", admission_hash=admission_hash)
        assert weak and strong
        assert max(hit.score for hit in weak) < max(hit.score for hit in strong)

    def test_recall_implements_the_channel_protocol(
        self, store, admission_hash
    ) -> None:
        from inpatient_fee_explain.index.recall_base import RecallChannel

        recall = Bm25Recall(store)
        assert isinstance(recall, RecallChannel)
        assert recall.channel == "bm25"
        assert recall.name == "中文BM25"

    def test_results_are_deterministic(self, store, admission_hash) -> None:
        first = recall_bm25(store, query="输液 护理", admission_hash=admission_hash)
        second = recall_bm25(store, query="输液 护理", admission_hash=admission_hash)
        assert [hit.key for hit in first] == [hit.key for hit in second]
        assert [hit.score for hit in first] == [hit.score for hit in second]


# ---------------------------------------------------------------------------
# 5. 压力集上的分词命中率（鲁棒性指标 · 不参与通过判定）
# ---------------------------------------------------------------------------


class TestStressTokenizationRobustness:
    def test_dictionary_hit_rate_measurable_on_stress_corpus(self) -> None:
        """在压力集上量一次分词命中率。

        **不设阈值门槛** —— 合成语料不是金标准，这里只度量鲁棒性：
        切词跑得动、命中率在 0~1 之间、不抛异常。
        """
        csv_root = STRESS_ROOT / "csv" / "batch_001"
        if not csv_root.exists():  # pragma: no cover - 压力集未入库时跳过
            pytest.skip("压力集未入库，跳过鲁棒性度量")

        from inpatient_fee_explain.adapters.dropfile_csv import read_csv_directory

        result = read_csv_directory(csv_root)
        tokenizer = BM25Tokenizer()
        total = 0
        dictionary = 0
        for kind, items in result.entities.items():
            for entity in items:
                content = _content_of(kind, entity)
                tokenized = tokenizer.tokenize(content)
                total += tokenized.total_tokens
                dictionary += tokenized.dictionary_tokens
        assert total > 0, "压力集上应切出词条"
        rate = dictionary / total
        assert 0.0 <= rate <= 1.0

    def test_pressure_set_tokenization_never_raises(self) -> None:
        csv_root = STRESS_ROOT / "csv" / "batch_001"
        if not csv_root.exists():  # pragma: no cover - 压力集未入库时跳过
            pytest.skip("压力集未入库，跳过鲁棒性度量")

        from inpatient_fee_explain.adapters.dropfile_csv import read_csv_directory

        result = read_csv_directory(csv_root)
        tokenizer = BM25Tokenizer()
        for kind, items in result.entities.items():
            for entity in items:
                tokenizer.tokenize(_content_of(kind, entity))


def _content_of(kind: str, entity: Any) -> str:
    """与索引层同一口径的正文拼接（测试里独立拼一份，避免耦合实现）。"""
    if kind == "fee":
        parts = [
            str(getattr(entity, "item_name", "")),
            str(getattr(entity, "item_code", "")),
            str(getattr(entity, "charge_type", "")),
            str(getattr(entity, "category_14", "")),
        ]
    elif kind == "order":
        parts = [
            str(getattr(entity, "order_content", "")),
            str(getattr(entity, "item_code", "")),
            str(getattr(entity, "order_dept", "")),
            str(getattr(entity, "order_doctor", "")),
        ]
    elif kind == "execution":
        parts = [
            str(getattr(entity, "exec_result", "")),
            str(getattr(entity, "exec_dept", "")),
            str(getattr(entity, "exec_nurse", "")),
            str(getattr(entity, "order_no", "")),
        ]
    elif kind == "note":
        parts = [
            str(getattr(entity, "note_type", "")),
            str(getattr(entity, "segment", "")),
            str(getattr(entity, "author", "")),
        ]
    else:  # pragma: no cover
        parts = [str(entity)]
    return " ".join(part for part in parts if part)
