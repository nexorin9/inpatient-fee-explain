"""索引存储：SQLite FTS5 倒排 + 按住院号分片的元数据表 + 幂等增量更新。

这一步是检索增强归因的**地基**：HIS 行级记录要先变成可检索结构，
才谈得上多路召回与融合。

**索引条目 = 正文 + 出处**（沿用参考产品"摄取产出带 metadata 的统一对象"
的骨架）：每条索引条目带 ``source_row_ref``（HIS 行号），
依据卡上的每一项都能点回原文行 —— 出处是索引层就该守住的契约，
不是界面层临时拼的。

**分片**：元数据表按 ``shard``（住院号哈希前两位，256 桶）分区，
``admission_hash`` 是分区键。任务 41 的滚动归档按分片搬数据，
查询按分片路由。

**增量更新**：同住院号重复导入时，只有内容变了的条目才重写 ——
未变的条目**一条都不动**（连 FTS 都不碰）。写入按
``(admission_hash, entity, entity_key)`` 幂等 upsert，重复导入不会翻倍。

**脏行不进索引**：取数阶段判脏的行带着 HIS 行号进脏数据台账，
写入前先按 ``(实体, HIS 行号)`` 剔掉，写完再做一次落库后置断言 ——
**脏数据漏进索引比索引少一条更难查**（依据卡会引用一条站不住脚的记录）。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..adapters.base import (
    ENTITY_EXECUTION,
    ENTITY_FEE,
    ENTITY_NOTE,
    ENTITY_ORDER,
    AdapterResult,
)
from ..adapters.dirty_ledger import (
    DirtyRowLedger,
    assert_dirty_rows_not_indexed,
    index_key,
)
from ..models import SHANGHAI_TZ, DirtyRow
from .recall_base import RecallHit
from .tokenizer import MedicalTermTokenizer, default_tokenizer

#: 索引表结构（幂等）
SCHEMA = """
CREATE TABLE IF NOT EXISTS index_entries (
    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,
    admission_hash TEXT NOT NULL,
    entity TEXT NOT NULL,
    entity_key TEXT NOT NULL,
    shard TEXT NOT NULL,
    source_row_ref TEXT NOT NULL,
    content TEXT NOT NULL,
    tokenized TEXT NOT NULL,
    payload TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_index_entries_key
    ON index_entries (admission_hash, entity, entity_key);
CREATE INDEX IF NOT EXISTS ix_index_entries_shard
    ON index_entries (shard, admission_hash);
CREATE INDEX IF NOT EXISTS ix_index_entries_rowref
    ON index_entries (source_row_ref);
CREATE VIRTUAL TABLE IF NOT EXISTS index_fts USING fts5(
    content,
    tokenize = "unicode61 remove_diacritics 2"
);
"""

#: 四类实体 → 主键字段（医嘱号 / 执行号 / 费用行号 / 文书号）
ENTITY_KEY_FIELD: Dict[str, str] = {
    ENTITY_FEE: "fee_line_id",
    ENTITY_ORDER: "order_no",
    ENTITY_EXECUTION: "execution_no",
    ENTITY_NOTE: "note_id",
}

#: 实体种类 → 中文名（统计与日志用）
ENTITY_LABEL: Dict[str, str] = {
    ENTITY_FEE: "费用行",
    ENTITY_ORDER: "医嘱",
    ENTITY_EXECUTION: "护理执行",
    ENTITY_NOTE: "病历文书",
}


def _now_iso() -> str:
    return datetime.now(tz=SHANGHAI_TZ).isoformat(timespec="seconds")


def shard_of(admission_hash: str) -> str:
    """住院号哈希 → 分片号（前两位十六进制，256 桶）。"""
    return (admission_hash or "")[:2]


@dataclass
class IndexEntry:
    """一条索引条目。"""

    admission_hash: str
    entity: str
    entity_key: str
    shard: str
    source_row_ref: str
    content: str
    payload: Dict[str, Any] = field(default_factory=dict)
    updated_at: str = ""

    def to_hit(self, channel: str = "exact", score: float = 0.0) -> RecallHit:
        """转成召回片段（出处一并带走）。"""
        return RecallHit(
            entity=self.entity,
            entity_key=self.entity_key,
            admission_hash=self.admission_hash,
            source_row_ref=self.source_row_ref,
            text=self.content,
            metadata=dict(self.payload),
            channel=channel,
            score=score,
        )


@dataclass
class IndexWriteReport:
    """一次写入的结果统计（任务 41 的容量验收取数用）。"""

    source: str = ""
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    skipped_dirty: int = 0
    unresolved: int = 0
    elapsed_ms: float = 0.0
    dirty_row_refs: List[str] = field(default_factory=list)
    unresolved_refs: List[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return self.inserted + self.updated + self.unchanged

    def as_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "inserted": self.inserted,
            "updated": self.updated,
            "unchanged": self.unchanged,
            "skipped_dirty": self.skipped_dirty,
            "unresolved": self.unresolved,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "dirty_row_refs": list(self.dirty_row_refs),
            "unresolved_refs": list(self.unresolved_refs),
        }


class IndexStore:
    """索引存储（SQLite + FTS5 倒排）。

    默认落在内存库（``:memory:``）；传路径即落盘。
    """

    def __init__(
        self,
        db_path: Any = ":memory:",
        *,
        tokenizer: Optional[MedicalTermTokenizer] = None,
        dirty_ledger: Optional[DirtyRowLedger] = None,
    ) -> None:
        self.db_path = str(db_path)
        self._connection = sqlite3.connect(self.db_path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.executescript(SCHEMA)
        self._connection.commit()
        self._tokenizer = tokenizer or default_tokenizer()
        self._dirty_ledger = dirty_ledger
        # 埋点：写入条数 / 查询耗时（任务 41 的容量与延迟验收取数）
        self._writes = 0
        self._queries = 0
        self._inserted = 0
        self._updated = 0
        self._unchanged = 0
        self._last_write_ms = 0.0
        self._last_query_ms = 0.0
        self._total_write_ms = 0.0
        self._total_query_ms = 0.0

    # -- 写入 ---------------------------------------------------------------

    def write(
        self,
        entities: Mapping[str, Sequence[Any]],
        *,
        dirty_rows: Sequence[DirtyRow] = (),
        source: str = "",
    ) -> IndexWriteReport:
        """把四类实体写进索引。

        * **幂等**：按 ``(admission_hash, entity, entity_key)`` upsert；
        * **增量**：内容没变的条目一条都不重写（连 FTS 都不碰）；
        * **脏行不进索引**：命中的脏行被剔除并留档，不写入。
        """
        started = time.perf_counter()
        report = IndexWriteReport(source=source)

        dirty = list(dirty_rows)
        if dirty and self._dirty_ledger is not None:
            for row in dirty:
                self._dirty_ledger.record(row, source=source)

        dirty_keys = {(row.entity, row.source_row_ref) for row in dirty}
        order_admission = self._order_admission_map(entities)

        written_keys: List[Tuple[str, str]] = []
        for kind, items in entities.items():
            if kind not in ENTITY_KEY_FIELD:
                continue
            for entity in items:
                key = index_key(kind, getattr(entity, "source_row_ref", ""))
                if key in dirty_keys:
                    report.skipped_dirty += 1
                    report.dirty_row_refs.append(f"{kind}!{key[1]}")
                    continue
                admission = self._admission_hash_of(kind, entity, order_admission)
                if not admission:
                    # 护理执行不带住院号，找不到对应医嘱就无法归属住院 ——
                    # 不猜、不塞进空住院分片，直接记为未归属。
                    report.unresolved += 1
                    report.unresolved_refs.append(f"{kind}!{key[1]}")
                    continue
                status = self._write_entry(kind, entity, admission)
                if status == "inserted":
                    report.inserted += 1
                elif status == "updated":
                    report.updated += 1
                elif status == "unchanged":
                    report.unchanged += 1
                if status in ("inserted", "updated"):
                    written_keys.append(key)

        # 落库后置断言：写进去的条目不许与脏行相交
        assert_dirty_rows_not_indexed(written_keys, dirty)

        self._connection.commit()
        self._writes += 1
        report.elapsed_ms = (time.perf_counter() - started) * 1000
        self._last_write_ms = report.elapsed_ms
        self._total_write_ms += report.elapsed_ms
        self._inserted += report.inserted
        self._updated += report.updated
        self._unchanged += report.unchanged
        return report

    def write_result(self, result: AdapterResult, *, source: str = "") -> IndexWriteReport:
        """把一次取数的结果整体写进索引（实体 + 脏行一起过）。"""
        return self.write(
            result.entities,
            dirty_rows=result.dirty_rows,
            source=source or result.source,
        )

    def _write_entry(self, kind: str, entity: Any, admission: str) -> str:
        """写一条索引条目。返回 ``inserted`` / ``updated`` / ``unchanged``。"""
        entity_key = str(getattr(entity, ENTITY_KEY_FIELD[kind], "") or "")
        if not entity_key:
            return "unchanged"
        content = _content_of(kind, entity)
        tokenized = self._tokenizer.pre_tokenize(content)
        payload = entity.persist_dict()
        payload.setdefault("admission_hash", admission)
        content_hash = _content_hash(content, tokenized, payload)
        now = _now_iso()

        row = self._connection.execute(
            "SELECT entry_id, content_hash FROM index_entries "
            "WHERE admission_hash = ? AND entity = ? AND entity_key = ?",
            (admission, kind, entity_key),
        ).fetchone()

        if row is not None:
            if row["content_hash"] == content_hash:
                # 内容没变 → 这一条一个字节都不动（连 FTS 都不碰）
                return "unchanged"
            self._connection.execute(
                "UPDATE index_entries SET source_row_ref = ?, content = ?, tokenized = ?, "
                "payload = ?, content_hash = ?, updated_at = ? WHERE entry_id = ?",
                (
                    getattr(entity, "source_row_ref", ""),
                    content,
                    tokenized,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    content_hash,
                    now,
                    row["entry_id"],
                ),
            )
            self._connection.execute(
                "UPDATE index_fts SET content = ? WHERE rowid = ?",
                (tokenized, row["entry_id"]),
            )
            return "updated"

        cursor = self._connection.execute(
            "INSERT INTO index_entries (admission_hash, entity, entity_key, shard, "
            "source_row_ref, content, tokenized, payload, content_hash, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                admission,
                kind,
                entity_key,
                shard_of(admission),
                getattr(entity, "source_row_ref", ""),
                content,
                tokenized,
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                content_hash,
                now,
            ),
        )
        self._connection.execute(
            "INSERT INTO index_fts (rowid, content) VALUES (?, ?)",
            (int(cursor.lastrowid), tokenized),
        )
        return "inserted"

    # -- 查询 ---------------------------------------------------------------

    def get(
        self, admission_hash: str, entity: str, entity_key: str
    ) -> Optional[IndexEntry]:
        """按主键取一条索引条目。

        ``admission_hash`` 给了就限定住院范围；不给则按 ``(实体, 主键)``
        命中（医嘱号 / 执行号在 HIS 里是全局主键，不跨住院重复）。
        """
        started = time.perf_counter()
        if admission_hash:
            row = self._connection.execute(
                "SELECT * FROM index_entries WHERE admission_hash = ? AND entity = ? "
                "AND entity_key = ?",
                (admission_hash, entity, entity_key),
            ).fetchone()
        else:
            row = self._connection.execute(
                "SELECT * FROM index_entries WHERE entity = ? AND entity_key = ? "
                "ORDER BY entry_id DESC LIMIT 1",
                (entity, entity_key),
            ).fetchone()
        self._record_query(started)
        return _row_to_entry(row)

    def entries(
        self,
        *,
        admission_hash: str = "",
        entity: str = "",
        shard: str = "",
        limit: int = 200,
    ) -> List[IndexEntry]:
        """按住院号 / 实体 / 分片检索条目（任务 41 的归档路由也用它）。"""
        clauses: List[str] = []
        params: List[Any] = []
        if admission_hash:
            clauses.append("admission_hash = ?")
            params.append(admission_hash)
        if entity:
            clauses.append("entity = ?")
            params.append(entity)
        if shard:
            clauses.append("shard = ?")
            params.append(shard)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        started = time.perf_counter()
        cursor = self._connection.execute(
            f"SELECT * FROM index_entries{where} ORDER BY entry_id LIMIT ?", params
        )
        results = [_row_to_entry(row) for row in cursor.fetchall()]
        self._record_query(started)
        return results

    def search_text(
        self, query: str, *, admission_hash: str = "", entity: str = "", limit: int = 20
    ) -> List[IndexEntry]:
        """FTS5 全文检索（查询串按同一套词典预切分，口径与入库一致）。

        这是召回器 ② 中文 BM25 那一路的**倒排底座**：
        本方法只负责"哪些条目含这些词"，打分在 BM25 那一路做。
        """
        tokens = self._tokenizer.tokenize(query)
        if not tokens:
            return []
        expression = " ".join(f'"{token}"' for token in tokens)
        clauses = ["index_fts MATCH ?"]
        # 注意：MATCH 的左值必须是 FTS5 表的**真名**（不能写别名）
        params: List[Any] = [expression]
        if admission_hash:
            clauses.append("e.admission_hash = ?")
            params.append(admission_hash)
        if entity:
            clauses.append("e.entity = ?")
            params.append(entity)
        params.append(int(limit))
        started = time.perf_counter()
        cursor = self._connection.execute(
            "SELECT e.* FROM index_fts JOIN index_entries e "
            "ON e.entry_id = index_fts.rowid "
            f"WHERE {' AND '.join(clauses)} ORDER BY index_fts.rank LIMIT ?",
            params,
        )
        results = [_row_to_entry(row) for row in cursor.fetchall()]
        self._record_query(started)
        return results

    def count(self, *, entity: str = "", admission_hash: str = "") -> int:
        """索引条数（容量验收取数）。"""
        clauses: List[str] = []
        params: List[Any] = []
        if entity:
            clauses.append("entity = ?")
            params.append(entity)
        if admission_hash:
            clauses.append("admission_hash = ?")
            params.append(admission_hash)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        cursor = self._connection.execute(
            f"SELECT COUNT(*) FROM index_entries{where}", params
        )
        return int(cursor.fetchone()[0])

    def counts_by_entity(self) -> Dict[str, int]:
        """按实体种类统计条数。"""
        cursor = self._connection.execute(
            "SELECT entity, COUNT(*) FROM index_entries GROUP BY entity"
        )
        return {str(row[0]): int(row[1]) for row in cursor.fetchall()}

    # -- 埋点 ---------------------------------------------------------------

    def stats(self) -> Dict[str, Any]:
        """索引量与延迟埋点（任务 41 的容量验收直接取这里的数据）。"""
        return {
            "entries": self.count(),
            "entries_by_entity": self.counts_by_entity(),
            "fts_rows": self._fts_count(),
            "writes": self._writes,
            "inserted": self._inserted,
            "updated": self._updated,
            "unchanged": self._unchanged,
            "queries": self._queries,
            "last_write_ms": round(self._last_write_ms, 3),
            "last_query_ms": round(self._last_query_ms, 3),
            "total_write_ms": round(self._total_write_ms, 3),
            "total_query_ms": round(self._total_query_ms, 3),
            "avg_write_ms": round(
                self._total_write_ms / self._writes if self._writes else 0.0, 3
            ),
            "avg_query_ms": round(
                self._total_query_ms / self._queries if self._queries else 0.0, 3
            ),
            "tokenizer_degraded": self._tokenizer.is_degraded,
            "db_path": self.db_path,
        }

    def _fts_count(self) -> int:
        cursor = self._connection.execute("SELECT COUNT(*) FROM index_fts")
        return int(cursor.fetchone()[0])

    def _record_query(self, started: float) -> None:
        """记一次查询的耗时（毫秒）——任务 41 的延迟验收取这里的数据。"""
        elapsed = (time.perf_counter() - started) * 1000
        self._queries += 1
        self._last_query_ms = elapsed
        self._total_query_ms += elapsed

    def _order_admission_map(
        self, entities: Mapping[str, Sequence[Any]]
    ) -> Dict[str, str]:
        """医嘱号 → 住院号哈希（本批次的医嘱优先）。"""
        mapping: Dict[str, str] = {}
        for order in entities.get(ENTITY_ORDER, ()) or ():
            order_no = str(getattr(order, "order_no", "") or "")
            admission = _admission_hash_of_entity(order)
            if order_no and admission:
                mapping[order_no] = admission
        return mapping

    def _admission_hash_of(
        self, kind: str, entity: Any, order_admission: Mapping[str, str]
    ) -> str:
        """取住院号哈希。护理执行不带住院号 → 靠医嘱号挂到住院上。"""
        direct = _admission_hash_of_entity(entity)
        if direct:
            return direct
        if kind == ENTITY_EXECUTION:
            order_no = str(getattr(entity, "order_no", "") or "")
            if not order_no:
                return ""
            if order_no in order_admission:
                return order_admission[order_no]
            # 本批次没有这条医嘱，但索引里可能有（前一次投递）→ 查库
            row = self._connection.execute(
                "SELECT admission_hash FROM index_entries WHERE entity = ? AND entity_key = ?",
                (ENTITY_ORDER, order_no),
            ).fetchone()
            if row is not None:
                return str(row[0])
        return ""

    # -- 归档（任务 41：按住院分片搬数据） ---------------------------------

    def admission_hashes(self) -> List[str]:
        """当前库里出现过的住院号哈希（归档扫描用）。"""
        cursor = self._connection.execute(
            "SELECT DISTINCT admission_hash FROM index_entries ORDER BY admission_hash"
        )
        return [str(row[0]) for row in cursor.fetchall()]

    def export_admission(self, admission_hash: str) -> List[Dict[str, Any]]:
        """把一次住院的全部索引行原样取出来（搬到归档库用，正文与出处一个不改）。"""
        cursor = self._connection.execute(
            "SELECT admission_hash, entity, entity_key, shard, source_row_ref, "
            "content, tokenized, payload, content_hash, updated_at "
            "FROM index_entries WHERE admission_hash = ? ORDER BY entry_id",
            (admission_hash,),
        )
        return [dict(row) for row in cursor.fetchall()]

    def import_rows(self, rows: Sequence[Mapping[str, Any]]) -> int:
        """把 ``export_admission`` 取出的行写进另一个索引库（幂等）。

        返回真正新写入的条数；已存在且内容指纹一致的条目跳过（重复归档不翻倍）。
        """
        inserted = 0
        for row in rows:
            admission = str(row["admission_hash"])
            entity = str(row["entity"])
            entity_key = str(row["entity_key"])
            existing = self._connection.execute(
                "SELECT entry_id, content_hash FROM index_entries "
                "WHERE admission_hash = ? AND entity = ? AND entity_key = ?",
                (admission, entity, entity_key),
            ).fetchone()
            if existing is not None:
                if existing["content_hash"] == str(row["content_hash"]):
                    continue
                self._connection.execute(
                    "UPDATE index_entries SET source_row_ref = ?, content = ?, tokenized = ?, "
                    "payload = ?, content_hash = ?, updated_at = ?, shard = ? WHERE entry_id = ?",
                    (
                        str(row["source_row_ref"]),
                        str(row["content"]),
                        str(row["tokenized"]),
                        str(row["payload"]),
                        str(row["content_hash"]),
                        str(row["updated_at"]),
                        str(row["shard"]),
                        existing["entry_id"],
                    ),
                )
                self._connection.execute(
                    "UPDATE index_fts SET content = ? WHERE rowid = ?",
                    (str(row["tokenized"]), existing["entry_id"]),
                )
                continue
            cursor = self._connection.execute(
                "INSERT INTO index_entries (admission_hash, entity, entity_key, shard, "
                "source_row_ref, content, tokenized, payload, content_hash, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    admission,
                    entity,
                    entity_key,
                    str(row["shard"]),
                    str(row["source_row_ref"]),
                    str(row["content"]),
                    str(row["tokenized"]),
                    str(row["payload"]),
                    str(row["content_hash"]),
                    str(row["updated_at"]),
                ),
            )
            self._connection.execute(
                "INSERT INTO index_fts (rowid, content) VALUES (?, ?)",
                (int(cursor.lastrowid), str(row["tokenized"])),
            )
            inserted += 1
        self._connection.commit()
        return inserted

    def delete_admission(self, admission_hash: str) -> int:
        """删掉一次住院的全部索引条目（倒排一起删）。返回删掉的条数。"""
        rows = self._connection.execute(
            "SELECT entry_id FROM index_entries WHERE admission_hash = ?",
            (admission_hash,),
        ).fetchall()
        entry_ids = [int(row["entry_id"]) for row in rows]
        for entry_id in entry_ids:
            self._connection.execute("DELETE FROM index_fts WHERE rowid = ?", (entry_id,))
        self._connection.execute(
            "DELETE FROM index_entries WHERE admission_hash = ?", (admission_hash,)
        )
        self._connection.commit()
        return len(entry_ids)

    def last_activity(self, admission_hash: str) -> str:
        """一次住院在索引里的最晚业务时间（滚动归档按它判新旧）。

        取四类实体各自的时间字段（费用发生 / 医嘱开立 / 执行 / 文书）的最大值；
        一条都取不到时退回该住院条目的最晚 ``updated_at``（至少不会把新数据误归档）。
        """
        cursor = self._connection.execute(
            "SELECT entity, payload, updated_at FROM index_entries WHERE admission_hash = ?",
            (admission_hash,),
        )
        latest = ""
        latest_updated = ""
        for row in cursor.fetchall():
            payload = _loads(row["payload"])
            stamp = _payload_time(str(row["entity"]), payload)
            if stamp > latest:
                latest = stamp
            updated = str(row["updated_at"] or "")
            if updated > latest_updated:
                latest_updated = updated
        return latest or latest_updated

    # -- 生命周期 -----------------------------------------------------------

    def close(self) -> None:
        try:
            self._connection.close()
        except Exception:  # pragma: no cover - 关闭失败不该盖掉主流程
            pass

    def __enter__(self) -> "IndexStore":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------


def _admission_hash_of_entity(entity: Any) -> str:
    """实体上的住院号哈希（没有住院号的实体返回空串）。"""
    admission_no = getattr(entity, "admission_no", "")
    if not admission_no:
        return ""
    return str(entity.admission_hash)


def _content_of(kind: str, entity: Any) -> str:
    """实体 → 可检索正文。

    正文只放**能解释这笔费用的文字**：项目名、医嘱内容、执行人、文书片段。
    金额与时间进 metadata（比对用，不参与词法检索）。
    """
    if kind == ENTITY_FEE:
        parts = [
            str(getattr(entity, "item_name", "")),
            str(getattr(entity, "item_code", "")),
            str(getattr(entity, "charge_type", "")),
            str(getattr(entity, "category_14", "")),
        ]
    elif kind == ENTITY_ORDER:
        parts = [
            str(getattr(entity, "order_content", "")),
            str(getattr(entity, "item_code", "")),
            str(getattr(entity, "order_dept", "")),
            str(getattr(entity, "order_doctor", "")),
        ]
    elif kind == ENTITY_EXECUTION:
        parts = [
            str(getattr(entity, "exec_result", "")),
            str(getattr(entity, "exec_dept", "")),
            str(getattr(entity, "exec_nurse", "")),
            str(getattr(entity, "order_no", "")),
        ]
    elif kind == ENTITY_NOTE:
        parts = [
            str(getattr(entity, "note_type", "")),
            str(getattr(entity, "segment", "")),
            str(getattr(entity, "author", "")),
        ]
    else:  # pragma: no cover - 内部约定错误
        parts = [str(entity)]
    return " ".join(part for part in parts if part)


#: 实体种类 → payload 里的业务时间字段（滚动归档判新旧用）
ENTITY_TIME_FIELD: Dict[str, str] = {
    ENTITY_FEE: "occurred_at",
    ENTITY_ORDER: "order_time",
    ENTITY_EXECUTION: "exec_time",
    ENTITY_NOTE: "note_time",
}


def _loads(raw: Any) -> Dict[str, Any]:
    """payload 文本 → 字典（坏数据按空字典处理，不让归档扫描炸掉）。"""
    try:
        data = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _payload_time(entity: str, payload: Mapping[str, Any]) -> str:
    """取一条索引条目的业务时间（取不到给空串）。"""
    field = ENTITY_TIME_FIELD.get(entity, "")
    if not field:
        return ""
    return str(payload.get(field, "") or "")


def _content_hash(content: str, tokenized: str, payload: Mapping[str, Any]) -> str:
    """内容指纹：正文 + 切词结果 + 结构化字段。变了才算"这一行变了"。"""
    digest = hashlib.sha256()
    digest.update(content.encode("utf-8"))
    digest.update(b"\x00")
    digest.update(tokenized.encode("utf-8"))
    digest.update(b"\x00")
    digest.update(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    )
    return digest.hexdigest()


def _row_to_entry(row: Optional[sqlite3.Row]) -> Optional[IndexEntry]:
    if row is None:
        return None
    try:
        payload = json.loads(row["payload"])
    except (ValueError, TypeError):  # pragma: no cover - 防御性
        payload = {}
    return IndexEntry(
        admission_hash=row["admission_hash"],
        entity=row["entity"],
        entity_key=row["entity_key"],
        shard=row["shard"],
        source_row_ref=row["source_row_ref"],
        content=row["content"],
        payload=payload,
        updated_at=row["updated_at"],
    )


__all__ = [
    "ENTITY_KEY_FIELD",
    "ENTITY_LABEL",
    "SCHEMA",
    "IndexEntry",
    "IndexStore",
    "IndexWriteReport",
    "shard_of",
]
