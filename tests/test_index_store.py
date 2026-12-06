"""索引存储与召回器 ①精确键的验收测试。

覆盖三类硬要求：

1. **增量更新** —— 同住院号重复导入只更新变化行，未变的一条都不重写；
2. **幂等 upsert** —— 按 ``(admission_hash, entity, entity_key)`` 重复导入不翻倍；
3. **脏行不进索引** —— 脏行被剔除、留档、且有落库后置断言兜着。

外加出处契约（每条召回片段带 HIS 行号）、分片、明文住院号不落盘、
索引量与延迟埋点。
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List

import pytest

from inpatient_fee_explain.adapters.base import (
    ENTITY_EXECUTION,
    ENTITY_FEE,
    ENTITY_NOTE,
    ENTITY_ORDER,
)
from inpatient_fee_explain.adapters.dirty_ledger import DirtyRowLedger
from inpatient_fee_explain.adapters.dropfile import read_sample_workbook
from inpatient_fee_explain.audit.hmac import admission_hash
from inpatient_fee_explain.index.recall_exact import ExactKeyRecall, recall_exact
from inpatient_fee_explain.index.store import IndexStore, shard_of
from inpatient_fee_explain.index.tokenizer import (
    MedicalTermTokenizer,
    default_tokenizer,
    load_terms,
)
from inpatient_fee_explain.models import DirtyRow, FeeLine, SHANGHAI_TZ

FIXTURE = Path(__file__).parent / "fixtures" / "admission_A.xlsx"

#: 样例住院号（明文只出现在测试里，持久层不许见）
PLAIN_ADMISSION = "ZY20260312001"


@pytest.fixture()
def bundle():
    """样例投递文件（10 费用行 / 11 医嘱 / 9 执行 / 2 脏行）。"""
    return read_sample_workbook(FIXTURE)


@pytest.fixture()
def store():
    with IndexStore() as index:
        yield index


# ---------------------------------------------------------------------------
# 预切分
# ---------------------------------------------------------------------------


class TestTokenizer:
    def test_bundled_dictionary_is_not_empty(self) -> None:
        terms = load_terms()
        assert terms, "医学词条词典应随包发布"
        assert "静脉输液" in terms
        assert "血常规" in terms

    def test_longest_match_and_sub_terms(self) -> None:
        tokenizer = default_tokenizer()
        tokens = tokenizer.tokenize("静脉输液（含药物配置）")
        assert "静脉输液" in tokens
        # 命中词条的子词一并产出：查"输液"也能命中这条
        assert "输液" in tokens
        assert "静脉" in tokens

    def test_unknown_chinese_is_split_per_character(self) -> None:
        tokenizer = default_tokenizer()
        tokens = tokenizer.tokenize("玄铁矿粉冲剂")
        assert "玄铁矿粉冲剂" not in tokens
        assert "玄" in tokens and "剂" in tokens

    def test_mixed_content_does_not_raise(self) -> None:
        tokenizer = default_tokenizer()
        for text in ("CT平扫 0.5mg（生僻字𤭢）", "输液 IV 500ml", "（全角括号）"):
            assert tokenizer.tokenize(text)

    def test_empty_dictionary_degrades_without_raising(self) -> None:
        tokenizer = MedicalTermTokenizer([])
        assert tokenizer.is_degraded
        assert tokenizer.tokenize("静脉输液") == ["静", "脉", "输", "液"]


# ---------------------------------------------------------------------------
# 写入 · 增量更新 · 幂等
# ---------------------------------------------------------------------------


class TestIndexWrite:
    def test_first_write_indexes_all_entities(self, store: IndexStore, bundle) -> None:
        report = store.write_result(bundle)
        assert report.inserted == 30  # 10 费用 + 11 医嘱 + 9 执行
        assert report.updated == 0
        assert report.unchanged == 0
        assert store.count() == 30
        assert store.counts_by_entity() == {
            ENTITY_FEE: 10,
            ENTITY_ORDER: 11,
            ENTITY_EXECUTION: 9,
        }

    def test_reimport_is_idempotent(self, store: IndexStore, bundle) -> None:
        store.write_result(bundle)
        second = store.write_result(bundle)
        assert second.inserted == 0
        assert second.updated == 0
        assert second.unchanged == 30
        assert store.count() == 30

    def test_only_changed_rows_are_rewritten(self, store: IndexStore, bundle) -> None:
        store.write_result(bundle)
        target = bundle.fee_lines[0]
        changed = target.model_copy(update={"amount": Decimal("99.00")})
        bundle.fee_lines[0] = changed

        report = store.write_result(bundle)
        assert report.updated == 1
        assert report.unchanged == 29
        assert report.inserted == 0
        assert store.count() == 30  # 条数不变

        entry = store.get(target.admission_hash, ENTITY_FEE, target.fee_line_id)
        assert entry is not None
        assert entry.payload["amount"] == "99.00"

    def test_upsert_keeps_one_row_per_key(self, store: IndexStore, bundle) -> None:
        store.write_result(bundle)
        store.write_result(bundle)
        store.write_result(bundle)
        keys = [
            (entry.admission_hash, entry.entity, entry.entity_key)
            for entry in store.entries(limit=1000)
        ]
        assert len(keys) == len(set(keys))


# ---------------------------------------------------------------------------
# 脏行不进索引
# ---------------------------------------------------------------------------


class TestDirtyRowsNotIndexed:
    def _leaked_fee_line(self, bundle) -> FeeLine:
        """造一条"本该判脏却混进实体列表"的费用行。"""
        dirty_ref = bundle.dirty_rows[0].source_row_ref
        template = bundle.fee_lines[0]
        return template.model_copy(
            update={
                "fee_line_id": "F999",
                "source_row_ref": dirty_ref,
                "amount": Decimal("66.00"),
            }
        )

    def test_dirty_row_is_skipped_and_not_indexed(
        self, store: IndexStore, bundle
    ) -> None:
        leaked = self._leaked_fee_line(bundle)
        bundle.fee_lines.append(leaked)

        report = store.write_result(bundle)
        assert report.skipped_dirty == 1
        assert report.dirty_row_refs == [f"{ENTITY_FEE}!{leaked.source_row_ref}"]

        indexed_refs = {entry.source_row_ref for entry in store.entries(limit=1000)}
        assert leaked.source_row_ref not in indexed_refs
        assert store.get(leaked.admission_hash, ENTITY_FEE, "F999") is None

    def test_dirty_rows_go_to_ledger(self, bundle) -> None:
        ledger = DirtyRowLedger()
        with IndexStore(dirty_ledger=ledger) as index:
            index.write_result(bundle)
        assert ledger.count() == len(bundle.dirty_rows)
        rows = ledger.rows()
        assert all(row["source_row_ref"] for row in rows)
        assert PLAIN_ADMISSION not in "".join(row["raw_snippet"] for row in rows)

    def test_post_write_guard_runs(self, store: IndexStore, bundle, monkeypatch) -> None:
        """落库后置断言必须真的被调用（脏行漏进索引要当场炸）。"""
        import inpatient_fee_explain.index.store as store_module

        calls: List[Any] = []
        original = store_module.assert_dirty_rows_not_indexed

        def spy(indexed_keys, dirty_rows):
            calls.append((list(indexed_keys), list(dirty_rows)))
            return original(indexed_keys, dirty_rows)

        monkeypatch.setattr(store_module, "assert_dirty_rows_not_indexed", spy)
        store.write_result(bundle)
        assert calls, "写入后置断言未被调用"
        indexed_keys, dirty_rows = calls[-1]
        assert dirty_rows
        assert not set(indexed_keys) & {
            (row.entity, row.source_row_ref) for row in dirty_rows
        }


# ---------------------------------------------------------------------------
# 召回器 ①精确键
# ---------------------------------------------------------------------------


class TestExactKeyRecall:
    def test_hit_by_order_no_carries_row_ref(self, store: IndexStore, bundle) -> None:
        store.write_result(bundle)
        hits = recall_exact(store, order_no="O20260312001")
        assert len(hits) == 1
        assert hits[0].source_row_ref == "医嘱!2"
        assert hits[0].entity == ENTITY_ORDER
        assert hits[0].channel == "exact"
        assert "静脉输液" in hits[0].text

    def test_hit_by_execution_no_and_fee_line_id(
        self, store: IndexStore, bundle
    ) -> None:
        store.write_result(bundle)
        exec_hits = recall_exact(store, execution_no="E20260312001")
        assert len(exec_hits) == 1
        assert exec_hits[0].source_row_ref == "护理执行!2"

        fee_hits = recall_exact(store, fee_line_id="F001")
        assert len(fee_hits) == 1
        assert fee_hits[0].source_row_ref == "费用明细!2"

    def test_miss_returns_empty(self, store: IndexStore, bundle) -> None:
        store.write_result(bundle)
        assert recall_exact(store, order_no="O00000000000") == []

    def test_scoped_by_admission_hash(self, store: IndexStore, bundle) -> None:
        store.write_result(bundle)
        right = admission_hash(PLAIN_ADMISSION)
        wrong = admission_hash("ZY99999999999")
        assert recall_exact(store, admission_hash=right, order_no="O20260312001")
        assert recall_exact(store, admission_hash=wrong, order_no="O20260312001") == []

    def test_search_many_returns_distinct_hits(self, store: IndexStore, bundle) -> None:
        store.write_result(bundle)
        channel = ExactKeyRecall(store)
        hits = channel.search_many(
            ["O20260312001", "O20260312002", "O20260312001"],
            entity=ENTITY_ORDER,
        )
        assert len(hits) == 2
        assert {hit.entity_key for hit in hits} == {"O20260312001", "O20260312002"}


# ---------------------------------------------------------------------------
# 倒排检索 · 分片 · 埋点 · 隐私
# ---------------------------------------------------------------------------


class TestFullTextIndex:
    def test_chinese_query_hits_fts(self, store: IndexStore, bundle) -> None:
        store.write_result(bundle)
        hits = store.search_text("静脉输液")
        assert hits, "中文检索应命中"
        assert any("静脉输液" in entry.content for entry in hits)
        assert all(entry.source_row_ref for entry in hits)

    def test_query_without_hit_returns_empty(self, store: IndexStore, bundle) -> None:
        store.write_result(bundle)
        assert store.search_text("冠状动脉旁路移植") == []


class TestSharding:
    def test_shard_is_hash_prefix(self) -> None:
        admission = admission_hash(PLAIN_ADMISSION)
        assert shard_of(admission) == admission[:2]

    def test_entries_route_by_shard(self, store: IndexStore, bundle) -> None:
        store.write_result(bundle)
        admission = admission_hash(PLAIN_ADMISSION)
        shard = shard_of(admission)
        routed = store.entries(shard=shard, limit=1000)
        assert routed
        assert all(entry.shard == shard for entry in routed)
        assert len(routed) == store.count()


class TestInstrumentation:
    def test_stats_report_size_and_latency(self, store: IndexStore, bundle) -> None:
        store.write_result(bundle)
        recall_exact(store, order_no="O20260312001")
        stats = store.stats()
        assert stats["entries"] == 30
        assert stats["fts_rows"] == 30
        assert stats["writes"] == 1
        assert stats["queries"] == 1
        assert stats["last_query_ms"] >= 0
        assert stats["last_write_ms"] >= 0
        assert stats["tokenizer_degraded"] is False


class TestPlainAdmissionNeverPersisted:
    def test_db_file_has_no_plain_admission_number(self, tmp_path: Path, bundle) -> None:
        db_path = tmp_path / "index.sqlite3"
        with IndexStore(db_path) as index:
            index.write_result(bundle)
        blob = db_path.read_bytes()
        assert PLAIN_ADMISSION.encode("utf-8") not in blob
        # 索引里只有加盐 HMAC
        assert admission_hash(PLAIN_ADMISSION).encode("utf-8") in blob
