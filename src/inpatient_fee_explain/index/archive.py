"""按住院号分片的索引归档与滚动归档（任务 41）。

为什么按住院号分片
------------------
一次住院的费用、医嘱、执行、文书是**一起产生、一起解释、一起过期**的。
分片键取住院号哈希的前两位（256 桶，见 ``store.shard_of``），同一笔住院的
四类实体必然落在同一片：归档时整片搬走，不会出现「费用行在归档区、医嘱还在
当前库」这种半截数据 —— 依据卡少一项出处比没有出处更糟。

三层结构
--------

* **当前库** ``<root>/index.sqlite3`` —— 新入库与近窗口数据的读写路径；
* **归档库** ``<root>/archive/<分片>.sqlite3`` —— 一个分片一个库文件，
  搬过来的是原样的索引行（正文、出处、内容指纹都不变），只读语义；
* **查询路由** —— 给了住院号就只查该住院的分片（当前库没有就查归档片）；
  不给住院号才扫当前库 + 全部归档片（全局检索，代价换完整）。

滚动归档
--------
保留期 ``retention_days`` 可配；``archive_by_retention()`` 把「最后一次业务时间」
早于保留窗口的住院整笔搬进归档区，当前库随即变小，归档后仍可查。
判新旧用的是**业务时间**（费用发生 / 医嘱开立 / 执行 / 文书），不是导入时间 ——
补录的历史数据不该因为「昨天刚导进来」就被当成新数据。

**不删数据**：滚动归档只搬不移除，归档库是唯一的长期留档；
真要清理得走院内数据销毁流程，不在本模块里做。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

from ..adapters.base import AdapterResult
from ..models import SHANGHAI_TZ
from .store import IndexEntry, IndexStore, IndexWriteReport, shard_of

#: 归档目录名（与当前库同级）
ARCHIVE_DIRNAME = "archive"

#: 当前库文件名
CURRENT_DBNAME = "index.sqlite3"

#: 默认保留期（天）：一年内的数据留在当前库
DEFAULT_RETENTION_DAYS = 365


@dataclass
class ArchiveReport:
    """一次滚动归档的结果（容量验收与运维日志用）。"""

    cutoff: str = ""
    moved_admissions: int = 0
    moved_entries: int = 0
    shards: Dict[str, int] = field(default_factory=dict)
    remaining_entries: int = 0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "cutoff": self.cutoff,
            "moved_admissions": self.moved_admissions,
            "moved_entries": self.moved_entries,
            "shards": dict(sorted(self.shards.items())),
            "remaining_entries": self.remaining_entries,
        }


class ShardedIndex:
    """当前库 + 按住院分片的归档库，查询自动路由。"""

    def __init__(
        self,
        root: Any,
        *,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        current_db: Optional[Any] = None,
        tokenizer: Any = None,
        dirty_ledger: Any = None,
    ) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.archive_dir = self.root / ARCHIVE_DIRNAME
        self.retention_days = int(retention_days)
        self.current = IndexStore(
            current_db or (self.root / CURRENT_DBNAME),
            tokenizer=tokenizer,
            dirty_ledger=dirty_ledger,
        )
        self._archives: Dict[str, IndexStore] = {}

    # -- 路径 ---------------------------------------------------------------

    def shard_path(self, shard: str) -> Path:
        return self.archive_dir / f"{shard or '00'}.sqlite3"

    def archive_store(self, shard: str, *, create: bool = True) -> Optional[IndexStore]:
        """取一个分片的归档库；``create=False`` 时库不存在返回 ``None``。"""
        key = shard or "00"
        existing = self._archives.get(key)
        if existing is not None:
            return existing
        path = self.shard_path(key)
        if not path.exists() and not create:
            return None
        if create:
            self.archive_dir.mkdir(parents=True, exist_ok=True)
        store = IndexStore(path)
        self._archives[key] = store
        return store

    def archive_shards(self) -> List[str]:
        """已存在的归档分片号（按文件名排序）。"""
        if not self.archive_dir.is_dir():
            return []
        return sorted(path.stem for path in self.archive_dir.glob("*.sqlite3"))

    # -- 写入 ---------------------------------------------------------------

    def write(
        self,
        entities: Mapping[str, Sequence[Any]],
        *,
        dirty_rows: Sequence[Any] = (),
        source: str = "",
    ) -> IndexWriteReport:
        return self.current.write(entities, dirty_rows=dirty_rows, source=source)

    def write_result(self, result: AdapterResult, *, source: str = "") -> IndexWriteReport:
        return self.current.write_result(result, source=source)

    # -- 查询路由 -----------------------------------------------------------

    def get(
        self, admission_hash: str, entity: str, entity_key: str
    ) -> Optional[IndexEntry]:
        """按主键取条目：先当前库，再该住院分片的归档库。"""
        entry = self.current.get(admission_hash, entity, entity_key)
        if entry is not None or not admission_hash:
            return entry
        archive = self.archive_store(shard_of(admission_hash), create=False)
        if archive is None:
            return None
        return archive.get(admission_hash, entity, entity_key)

    def entries(
        self,
        *,
        admission_hash: str = "",
        entity: str = "",
        shard: str = "",
        limit: int = 200,
    ) -> List[IndexEntry]:
        """按住院 / 实体 / 分片检索：路由规则与 :meth:`get` 一致。"""
        results = self.current.entries(
            admission_hash=admission_hash, entity=entity, shard=shard, limit=limit
        )
        if len(results) >= limit:
            return results
        for archive_shard in self._shards_for(admission_hash, shard):
            archive = self.archive_store(archive_shard, create=False)
            if archive is None:
                continue
            results.extend(
                archive.entries(
                    admission_hash=admission_hash,
                    entity=entity,
                    shard=archive_shard,
                    limit=limit - len(results),
                )
            )
            if len(results) >= limit:
                break
        return results

    def search_text(
        self, query: str, *, admission_hash: str = "", entity: str = "", limit: int = 20
    ) -> List[IndexEntry]:
        """全文检索：当前库 + 相关归档片（给了住院号就只查该片）。"""
        results = self.current.search_text(
            query, admission_hash=admission_hash, entity=entity, limit=limit
        )
        if len(results) >= limit:
            return results
        for archive_shard in self._shards_for(admission_hash, ""):
            archive = self.archive_store(archive_shard, create=False)
            if archive is None:
                continue
            results.extend(
                archive.search_text(
                    query, admission_hash=admission_hash, entity=entity, limit=limit - len(results)
                )
            )
            if len(results) >= limit:
                break
        return results

    def count(self, *, entity: str = "", admission_hash: str = "") -> int:
        """条目总数（当前库 + 归档库）。"""
        total = self.current.count(entity=entity, admission_hash=admission_hash)
        if admission_hash:
            store = self.archive_store(shard_of(admission_hash), create=False)
            if store is not None:
                total += store.count(entity=entity, admission_hash=admission_hash)
            return total
        for shard in self.archive_shards():
            store = self.archive_store(shard, create=False)
            if store is not None:
                total += store.count(entity=entity)
        return total

    def _shards_for(self, admission_hash: str, shard: str) -> List[str]:
        """该查哪些归档分片：给了住院号就一片，否则全部分片。"""
        if admission_hash:
            return [shard] if shard else [shard_of(admission_hash)]
        if shard:
            return [shard]
        return self.archive_shards()

    # -- 归档 ---------------------------------------------------------------

    def archive_admission(self, admission_hash: str) -> int:
        """把一笔住院整笔搬进归档区。返回搬走的条目数（0 = 当前库没有这笔）。"""
        rows = self.current.export_admission(admission_hash)
        if not rows:
            return 0
        shard = shard_of(admission_hash)
        archive = self.archive_store(shard)
        assert archive is not None  # create=True 必然拿得到
        archive.import_rows(rows)
        self.current.delete_admission(admission_hash)
        return len(rows)

    def archive_older_than(self, cutoff: str) -> ArchiveReport:
        """把最后一次业务时间早于 ``cutoff`` 的住院整笔搬进归档区。"""
        report = ArchiveReport(cutoff=cutoff)
        cutoff_moment = _parse_moment(cutoff)
        if cutoff_moment is None:
            raise ValueError(f"归档截止时间无法解析：{cutoff}")
        for admission in self.current.admission_hashes():
            last = _parse_moment(self.current.last_activity(admission))
            if last is None:
                # 时间读不出来就不归档：宁可留着，也不把不确定的数据搬走
                continue
            if last >= cutoff_moment:
                continue
            moved = self.archive_admission(admission)
            if moved:
                shard = shard_of(admission)
                report.moved_admissions += 1
                report.moved_entries += moved
                report.shards[shard] = report.shards.get(shard, 0) + moved
        report.remaining_entries = self.current.count()
        return report

    def archive_by_retention(
        self, *, now: Optional[datetime] = None, retention_days: Optional[int] = None
    ) -> ArchiveReport:
        """按保留期滚动归档（默认用构造时的 ``retention_days``）。"""
        days = self.retention_days if retention_days is None else int(retention_days)
        moment = now or datetime.now(tz=SHANGHAI_TZ)
        cutoff = (moment - timedelta(days=days)).isoformat(timespec="seconds")
        return self.archive_older_than(cutoff)

    # -- 观测 ---------------------------------------------------------------

    def stats(self) -> Dict[str, Any]:
        """容量口径：当前库 / 归档库各多少条、几片、保留期多久。"""
        archive_counts: Dict[str, int] = {}
        for shard in self.archive_shards():
            store = self.archive_store(shard, create=False)
            archive_counts[shard] = store.count() if store is not None else 0
        current = self.current.stats()
        archive_total = sum(archive_counts.values())
        return {
            "current": current,
            "current_entries": current["entries"],
            "archive_entries": archive_total,
            "archive_shards": archive_counts,
            "archive_shard_count": len(archive_counts),
            "total_entries": current["entries"] + archive_total,
            "retention_days": self.retention_days,
            "root": str(self.root),
        }

    def close(self) -> None:
        self.current.close()
        for store in self._archives.values():
            store.close()
        self._archives.clear()

    def __enter__(self) -> "ShardedIndex":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def _parse_moment(value: str) -> Optional[datetime]:
    """ISO 时间串 → 带时区的时间；解析不了返回 ``None``。"""
    text = str(value or "").strip()
    if not text:
        return None
    normalized = text.replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=SHANGHAI_TZ)
    return moment


__all__ = [
    "ARCHIVE_DIRNAME",
    "ArchiveReport",
    "CURRENT_DBNAME",
    "DEFAULT_RETENTION_DAYS",
    "ShardedIndex",
]
