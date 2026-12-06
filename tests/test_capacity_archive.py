"""容量与归档验收测试（任务 41）。

三类硬断言，对应 steps 里的三条验收要求：

1. **分片路由** —— 给了住院号，查询只路由到该住院所在分片（当前库优先，
   搬走之后自动走归档片）；
2. **归档后仍可查** —— 整笔搬进归档库之后，主键取条目 / 按住院列条目 /
   全文检索三条路都还能拿到，且出处（``source_row_ref``）一个不少；
3. **归档移出后当前库变小** —— 当前库条目数下降、归档库条目数上升，
   总数守恒（搬走不是删掉）。

外加保留期口径：只搬窗口外的住院、窗口内一条不动；业务时间读不出来的
住院不搬（宁可留着，也不把不确定的数据搬走）。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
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
from inpatient_fee_explain.audit.hmac import admission_hash
from inpatient_fee_explain.index.archive import ShardedIndex
from inpatient_fee_explain.index.store import shard_of
from inpatient_fee_explain.models import (
    SHANGHAI_TZ,
    ExecutionRef,
    FeeLine,
    NoteSnippet,
    OrderRef,
)

#: 三条测试住院：两笔「老」、一笔「新」，用于保留期口径
OLD_ADMISSION = "ZY20240101001"
OLDER_ADMISSION = "ZY20240101002"
RECENT_ADMISSION = "ZY20260601001"


def _moment(days_ago: int, hour: int = 9) -> str:
    base = datetime.now(tz=SHANGHAI_TZ) - timedelta(days=days_ago)
    return base.replace(hour=hour, minute=18, second=0, microsecond=0).isoformat()


def build_admission(admission_no: str, *, when: str, lines: int = 2) -> Dict[str, List[Any]]:
    """造一笔住院的四类实体（费用 / 医嘱 / 执行 / 文书）。"""
    fees: List[FeeLine] = []
    orders: List[OrderRef] = []
    executions: List[ExecutionRef] = []
    notes: List[NoteSnippet] = []
    for index in range(lines):
        order_no = f"O{admission_no}-{index}"
        execution_no = f"E{admission_no}-{index}"
        orders.append(
            OrderRef(
                order_no=order_no,
                admission_no=admission_no,
                item_code="0301001",
                order_content="静脉输液（含药物配置）",
                order_time=when,
                order_dept="心内科",
                order_doctor="王医生",
                source_row_ref=f"医嘱!{index + 2}",
            )
        )
        executions.append(
            ExecutionRef(
                execution_no=execution_no,
                order_no=order_no,
                exec_time=when,
                exec_nurse="张护士",
                exec_dept="心内科",
                exec_result="已执行",
                source_row_ref=f"护理执行!{index + 2}",
            )
        )
        fees.append(
            FeeLine(
                fee_line_id=f"F{admission_no}-{index}",
                admission_no=admission_no,
                item_code="0301001",
                item_name="静脉输液（含药物配置）",
                amount=Decimal("12.50"),
                charge_type="按次",
                occurred_at=when,
                category_14="11",
                source_row_ref=f"费用明细!{index + 2}",
                order_no=order_no,
            )
        )
        notes.append(
            NoteSnippet(
                note_id=f"N{admission_no}-{index}",
                admission_no=admission_no,
                note_type="护理记录",
                segment="患者输液过程顺利，无不良反应。",
                note_time=when,
                author="张护士",
                source_row_ref=f"病历文书!{index + 2}",
            )
        )
    return {
        ENTITY_FEE: fees,
        ENTITY_ORDER: orders,
        ENTITY_EXECUTION: executions,
        ENTITY_NOTE: notes,
    }


@pytest.fixture()
def sharded(tmp_path: Path):
    index = ShardedIndex(tmp_path / "index", retention_days=180)
    index.write(build_admission(OLD_ADMISSION, when=_moment(400), lines=3))
    index.write(build_admission(OLDER_ADMISSION, when=_moment(500), lines=2))
    index.write(build_admission(RECENT_ADMISSION, when=_moment(10), lines=2))
    yield index
    index.close()


# ---------------------------------------------------------------------------
# 1. 分片路由
# ---------------------------------------------------------------------------


class TestShardRouting:
    def test_entries_carry_their_admission_shard(self, sharded: ShardedIndex) -> None:
        shard = shard_of(admission_hash(OLD_ADMISSION))
        rows = sharded.current.entries(admission_hash=admission_hash(OLD_ADMISSION), limit=50)
        assert rows, "刚写进去的住院应该在当前库里有条目"
        assert {row.shard for row in rows} == {shard}

    def test_get_routes_to_current_before_archive(self, sharded: ShardedIndex) -> None:
        hashed = admission_hash(OLD_ADMISSION)
        entry = sharded.get(hashed, ENTITY_FEE, f"F{OLD_ADMISSION}-0")
        assert entry is not None
        assert entry.source_row_ref == "费用明细!2"
        assert not sharded.archive_shards(), "还没归档，不该凭空出现归档片"

    def test_archive_is_one_shard_per_admission(self, sharded: ShardedIndex) -> None:
        sharded.archive_admission(admission_hash(OLD_ADMISSION))
        sharded.archive_admission(admission_hash(OLDER_ADMISSION))
        expected = {
            shard_of(admission_hash(OLD_ADMISSION)),
            shard_of(admission_hash(OLDER_ADMISSION)),
        }
        assert set(sharded.archive_shards()) == expected
        # 同一片里可能落了两笔住院：搬走的条目数与住院数不是一一对应
        assert sharded.current.count(admission_hash=admission_hash(OLD_ADMISSION)) == 0

    def test_unknown_admission_without_archive_returns_none(self, sharded: ShardedIndex) -> None:
        assert sharded.get(admission_hash("ZY20990101001"), ENTITY_FEE, "F-not-exist") is None


# ---------------------------------------------------------------------------
# 2. 归档后仍可查
# ---------------------------------------------------------------------------


class TestArchiveStillQueryable:
    def test_get_falls_back_to_archive(self, sharded: ShardedIndex) -> None:
        hashed = admission_hash(OLD_ADMISSION)
        moved = sharded.archive_admission(hashed)
        assert moved > 0
        assert sharded.current.count(admission_hash=hashed) == 0

        entry = sharded.get(hashed, ENTITY_FEE, f"F{OLD_ADMISSION}-1")
        assert entry is not None, "归档后主键取条目必须还能取到"
        assert entry.source_row_ref == "费用明细!3"
        assert entry.content, "正文也一起搬过去了"

    def test_entries_by_admission_reads_archive(self, sharded: ShardedIndex) -> None:
        hashed = admission_hash(OLD_ADMISSION)
        before = {row.entity_key for row in sharded.entries(admission_hash=hashed, limit=100)}
        sharded.archive_admission(hashed)
        after = {row.entity_key for row in sharded.entries(admission_hash=hashed, limit=100)}
        assert after == before, "按住院列条目：归档前后拿到的是同一批"

    def test_search_text_spans_current_and_archive(self, sharded: ShardedIndex) -> None:
        sharded.archive_admission(admission_hash(OLD_ADMISSION))
        hits = sharded.search_text("静脉输液", limit=50)
        hashes = {hit.admission_hash for hit in hits}
        assert admission_hash(OLD_ADMISSION) in hashes, "归档片的条目也要能被全文检索到"
        assert all(hit.source_row_ref for hit in hits), "归档检索同样要带出处"

    def test_total_count_is_conserved(self, sharded: ShardedIndex) -> None:
        total_before = sharded.count()
        sharded.archive_admission(admission_hash(OLD_ADMISSION))
        assert sharded.count() == total_before, "搬走不是删掉：总数守恒"

    def test_reimporting_archived_admission_does_not_duplicate(
        self, sharded: ShardedIndex
    ) -> None:
        hashed = admission_hash(OLD_ADMISSION)
        sharded.archive_admission(hashed)
        archived_before = sharded.archive_store(shard_of(hashed)).count()
        # 重新投递同一笔住院：会写回当前库，再归档一次不该翻倍
        sharded.write(build_admission(OLD_ADMISSION, when=_moment(400), lines=3))
        sharded.archive_admission(hashed)
        assert sharded.archive_store(shard_of(hashed)).count() == archived_before


# ---------------------------------------------------------------------------
# 3. 归档移出后当前库变小
# ---------------------------------------------------------------------------


class TestArchiveShrinksCurrent:
    def test_retention_moves_only_old_admissions(self, sharded: ShardedIndex) -> None:
        current_before = sharded.current.count()
        report = sharded.archive_by_retention()

        assert report.moved_admissions == 2, "两笔 400/500 天前的住院该被搬走"
        assert report.moved_entries > 0
        assert sharded.current.count() < current_before, "当前库应变小"
        assert sharded.current.count(admission_hash=admission_hash(RECENT_ADMISSION)) > 0
        assert report.remaining_entries == sharded.current.count()

    def test_archive_entries_grow_by_what_current_lost(self, sharded: ShardedIndex) -> None:
        current_before = sharded.current.count()
        total_before = sharded.count()
        report = sharded.archive_by_retention()
        lost = current_before - sharded.current.count()
        assert lost == report.moved_entries
        assert sharded.count() == total_before, "当前库少了多少，归档库就该多多少"

        stats = sharded.stats()
        assert stats["current_entries"] == sharded.current.count()
        assert stats["archive_entries"] == report.moved_entries
        assert stats["archive_shard_count"] >= 1
        assert stats["retention_days"] == 180

    def test_archive_is_idempotent(self, sharded: ShardedIndex) -> None:
        first = sharded.archive_by_retention()
        second = sharded.archive_by_retention()
        assert first.moved_admissions == 2
        assert second.moved_admissions == 0, "第二次没有可搬的住院"
        assert second.remaining_entries == sharded.current.count()

    def test_last_activity_uses_business_time(self, sharded: ShardedIndex) -> None:
        """判新旧看业务时间，不看导入时间（补录的历史数据不该算新数据）。"""
        hashed = admission_hash(OLD_ADMISSION)
        assert sharded.current.last_activity(hashed) == _moment(400)

    def test_missing_business_time_falls_back_to_ingest_time(self, tmp_path: Path) -> None:
        """业务时间整片读不出来时退回导入时间：刚导进来的数据不会被误搬走。"""
        index = ShardedIndex(tmp_path / "index")
        try:
            hashed = admission_hash(OLD_ADMISSION)
            index.write(build_admission(OLD_ADMISSION, when=_moment(400), lines=1))
            # 抹掉全部业务时间字段（模拟上游导出缺时间列）
            cursor = index.current._connection  # noqa: SLF001 - 测试里造数据故障
            for row in cursor.execute(
                "SELECT entry_id, payload FROM index_entries WHERE admission_hash = ?", (hashed,)
            ).fetchall():
                payload = json.loads(row["payload"])
                for field_name in ("occurred_at", "order_time", "exec_time", "note_time"):
                    payload.pop(field_name, None)
                cursor.execute(
                    "UPDATE index_entries SET payload = ? WHERE entry_id = ?",
                    (json.dumps(payload, ensure_ascii=False), row["entry_id"]),
                )
            cursor.commit()

            activity = index.current.last_activity(hashed)
            assert activity, "退回导入时间后仍要给出一个时间"
            report = index.archive_by_retention()
            assert report.moved_admissions == 0, "导入时间在窗口内，不该被搬走"
            assert index.current.count() > 0
        finally:
            index.close()
