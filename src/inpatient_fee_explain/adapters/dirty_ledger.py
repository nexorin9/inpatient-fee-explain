"""脏数据台账：脏行留档、CSV 导出，以及「脏行不进索引」的可复用断言。

三路取数都会把不合规的行隔离出来（金额为空、必填列缺值、字段越界……
），这些行**不能进索引** —— 进了索引，收费员看到的依据卡就会引用一条
根本站不住脚的记录。所以脏行必须**有台账、可导出、可核对**：

* **台账表** ``dirty_rows``：住院号哈希 / HIS 行号 / 实体 / 原因 / 留档片段；
* **CSV 导出**：给收费科与信息科核对用（住院号只出哈希，不出明文）；
* **索引闸门**：``assert_dirty_rows_not_indexed`` —— 索引层写入前调用，
  脏行一旦出现在待写入集合里就地拦下（任务 9 / 12 的索引实现复用这条断言）。

留档片段（``raw_snippet``）是**解析当时那一行的原样**，各形态的字段顺序
天然不同（投递文件按「必需列 + 可选列」，视图按「视图列序」，接口按
「厂商字段序」），所以片段**不按字节比对**，只按「这一行确实被留了档」核对。
"""

from __future__ import annotations

import csv
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from ..models import SHANGHAI_TZ, DirtyRow
from .base import AdapterResult

#: 台账表的建表语句（幂等）
SCHEMA = """
CREATE TABLE IF NOT EXISTS dirty_rows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recorded_at TEXT NOT NULL,
    source TEXT NOT NULL,
    admission_hash TEXT NOT NULL,
    source_row_ref TEXT NOT NULL,
    entity TEXT NOT NULL,
    reason TEXT NOT NULL,
    raw_snippet TEXT NOT NULL
)
"""

#: CSV 导出的表头（中文，给收费科看）
CSV_HEADER: Tuple[str, ...] = (
    "记录时间",
    "来源",
    "住院号哈希",
    "HIS行号",
    "实体",
    "原因",
    "留档片段",
)


def _now_iso() -> str:
    return datetime.now(tz=SHANGHAI_TZ).isoformat(timespec="seconds")


class DirtyRowLedger:
    """脏数据台账（SQLite ``dirty_rows`` 表）。

    默认落在内存库（``:memory:``）；传路径即落盘，收费科核对时导 CSV。
    """

    def __init__(self, db_path: Any = ":memory:") -> None:
        self.db_path = str(db_path)
        self._connection = sqlite3.connect(self.db_path)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute(SCHEMA)
        self._connection.commit()

    # -- 写入 ---------------------------------------------------------------

    def record(self, dirty: DirtyRow, *, source: str = "") -> None:
        """记一条脏行（住院号只存哈希，不存明文）。"""
        self._connection.execute(
            "INSERT INTO dirty_rows "
            "(recorded_at, source, admission_hash, source_row_ref, entity, reason, raw_snippet) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                _now_iso(),
                source,
                dirty.admission_hash or "",
                dirty.source_row_ref,
                dirty.entity,
                dirty.reason,
                dirty.raw_snippet,
            ),
        )
        self._connection.commit()

    def record_result(self, result: AdapterResult, *, source: str = "") -> int:
        """把一次取数里的全部脏行记进台账，返回记了几条。"""
        origin = source or result.source or ""
        for dirty in result.dirty_rows:
            self.record(dirty, source=origin)
        return len(result.dirty_rows)

    # -- 查询 ---------------------------------------------------------------

    def count(self) -> int:
        return int(self._connection.execute("SELECT COUNT(*) FROM dirty_rows").fetchone()[0])

    def rows(
        self,
        *,
        entity: str = "",
        source: str = "",
        admission_hash: str = "",
    ) -> List[Dict[str, Any]]:
        """按实体 / 来源 / 住院号哈希检索（住院号明文查不到，也不存）。"""
        clauses: List[str] = []
        params: List[Any] = []
        if entity:
            clauses.append("entity = ?")
            params.append(entity)
        if source:
            clauses.append("source = ?")
            params.append(source)
        if admission_hash:
            clauses.append("admission_hash = ?")
            params.append(admission_hash)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        cursor = self._connection.execute(
            f"SELECT recorded_at, source, admission_hash, source_row_ref, entity, reason, raw_snippet "
            f"FROM dirty_rows{where} ORDER BY id",
            params,
        )
        return [dict(row) for row in cursor.fetchall()]

    # -- 导出 ---------------------------------------------------------------

    def export_csv(self, path: Any) -> Path:
        """导出 CSV（住院号脱敏：只出加盐哈希，不出明文）。"""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        rows = self.rows()
        with target.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(CSV_HEADER)
            for row in rows:
                writer.writerow(
                    [
                        row["recorded_at"],
                        row["source"],
                        row["admission_hash"],
                        row["source_row_ref"],
                        row["entity"],
                        row["reason"],
                        row["raw_snippet"],
                    ]
                )
        return target

    def close(self) -> None:
        try:
            self._connection.close()
        except Exception:  # pragma: no cover - 关闭失败不该盖掉主流程
            pass

    def __enter__(self) -> "DirtyRowLedger":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


# ---------------------------------------------------------------------------
# 索引闸门（任务 9 / 12 的索引实现复用）
# ---------------------------------------------------------------------------


def dirty_row_keys(dirty_rows: Iterable[DirtyRow]) -> Set[Tuple[str, str]]:
    """脏行的 ``(实体, HIS 行号)`` 集合 —— 索引层用它在写入前拦掉脏行。"""
    return {(row.entity, row.source_row_ref) for row in dirty_rows}


def index_key(entity: str, source_row_ref: str) -> Tuple[str, str]:
    """索引条目的键（与 ``dirty_row_keys`` 同一口径）。"""
    return (entity, source_row_ref)


def assert_dirty_rows_not_indexed(
    indexed_keys: Iterable[Tuple[str, str]],
    dirty_rows: Iterable[DirtyRow],
) -> None:
    """断言脏行没有进索引；进了就地报错。

    ``indexed_keys`` 是索引里条目的 ``(实体, HIS 行号)`` 集合。
    任务 9 / 12 的索引写入路径在 upsert 之前调用这条断言 ——
    **脏数据漏进索引，比索引少一条更难查**（依据卡会引用一条站不住脚的记录）。
    """
    dirty = dirty_row_keys(dirty_rows)
    leaked = sorted(set(indexed_keys) & dirty)
    if leaked:
        detail = "、".join(f"{entity}!{ref}" for entity, ref in leaked)
        raise ValueError(f"脏行进了索引（{len(leaked)} 条）：{detail}")


__all__ = [
    "CSV_HEADER",
    "SCHEMA",
    "DirtyRowLedger",
    "assert_dirty_rows_not_indexed",
    "dirty_row_keys",
    "index_key",
]
