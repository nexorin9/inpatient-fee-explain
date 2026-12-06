"""三路一致性 conformance 验收（任务 17）。

三种取数形态 —— 收费科投递文件（xlsx）/ HIS Oracle 只读视图 / HIS 正式接口
—— 必须产出**逐字段相等**的内部结构。否则同一个住院号换一种取数方式就得出
不一样的依据，收费员无从判断哪一路是对的。

覆盖本任务的六个要点：

* **同源三份产物**：投递 xlsx / Oracle 建表与 INSERT 脚本 / HIS 接口回放 JSON，
  字段名与顺序一一对应，覆盖 12 笔住院；
* **逐字段相等**：四类实体（费用行 / 医嘱 / 执行 / 文书）在三路上逐字段相等，
  含 ``source_row_ref`` 行号口径；
* **12 笔住院逐笔相等**：按住院切片后逐笔再比一次；
* **差异可定位**：故意改掉一路的一栏，比对结果要指出「哪一路、哪一类实体、
  哪一行、哪一栏、两边各是什么」；
* **脏数据台账**：脏行落 ``dirty_rows`` 表（住院号哈希 / HIS 行号 / 实体 /
  原因 / 留档片段），可导出 CSV 给收费科核对；
* **脏行不进索引**：索引写入前的闸门断言可用，脏行漏进索引就地报错。

替身说明：服务端由 ``tests/fake_oracle.py`` 与 ``tests/fake_his_api.py`` 顶替，
但**协议不替** —— 异常类型是真的 ``oracledb`` 异常、请求走 httpx 自己的协议栈、
``WHERE`` 条件与住院号过滤**真的会筛行**（不然「按住院号取数」验不出东西）。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))

from conformance_dataset import ADMISSION_COUNT, admission_no  # noqa: E402
from conformance_loaders import load_his_datasets, load_oracle_views  # noqa: E402
from fake_his_api import FakeHisApiServer  # noqa: E402
from fake_oracle import FakeOracleServer  # noqa: E402

from inpatient_fee_explain.adapters import (  # noqa: E402
    AdapterResult,
    DirtyRowLedger,
    OracleViewAdapter,
    assert_dirty_rows_not_indexed,
    compare_routes,
    dirty_row_keys,
    normalize,
    slice_by_admission,
)
from inpatient_fee_explain.adapters.dropfile import read_sample_workbook  # noqa: E402
from inpatient_fee_explain.adapters.his_api import HisApiAdapter  # noqa: E402

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "conformance"
XLSX_PATH = FIXTURE_DIR / "dropfile_12.xlsx"
SQL_PATH = FIXTURE_DIR / "oracle_12.sql"
JSON_PATH = FIXTURE_DIR / "his_api_12.json"

ROUTES = ("dropfile", "oracle", "his_api")


# ---------------------------------------------------------------------------
# 三路取数
# ---------------------------------------------------------------------------


def _dropfile_result() -> AdapterResult:
    """形态一：收费科投递文件（xlsx）。"""
    return read_sample_workbook(XLSX_PATH)


def _oracle_result(admission_no_filter: str = "") -> AdapterResult:
    """形态二：HIS Oracle 只读视图（凭据走环境变量，列名指纹校验生效）。"""
    views = load_oracle_views(SQL_PATH)
    server = FakeOracleServer(views=views)
    adapter = OracleViewAdapter(
        admission_no=admission_no_filter,
        env={
            "HIS_DB_DSN": "hisdb.test:1521/ORCL",
            "HIS_DB_USER": "fee_readonly",
            "HIS_DB_PASSWORD": "conformance-only",
        },
        connector=server.connect,
    )
    return adapter.fetch()


def _his_api_result(admission_no_filter: str = "") -> AdapterResult:
    """形态三：HIS 正式接口（凭据走环境变量，幂等键与回执号真实生效）。"""
    datasets = load_his_datasets(JSON_PATH)
    server = FakeHisApiServer(datasets=datasets)
    client = httpx.Client(transport=server.transport())
    adapter = HisApiAdapter(
        admission_no=admission_no_filter,
        env={
            "HIS_API_BASE_URL": "https://his-interface.test",
            "HIS_API_TOKEN": "conformance-only-token",
        },
        client=client,
        pull_id="conformance",
    )
    try:
        return adapter.fetch()
    finally:
        client.close()


@pytest.fixture(scope="module")
def routes() -> Dict[str, AdapterResult]:
    """三路各取一次全量数据。"""
    return {
        "dropfile": _dropfile_result(),
        "oracle": _oracle_result(),
        "his_api": _his_api_result(),
    }


# ---------------------------------------------------------------------------
# 同源产物
# ---------------------------------------------------------------------------


def test_three_artifacts_exist_and_are_regenerable() -> None:
    """三份同源产物都在，且能由脚本重新生成（结果一致）。"""
    for path in (XLSX_PATH, SQL_PATH, JSON_PATH):
        assert path.is_file(), f"缺少产物：{path}"
    from conformance_dataset import build_all

    regenerated = build_all()
    assert regenerated["dropfile"].name == XLSX_PATH.name
    assert regenerated["oracle"].read_text(encoding="utf-8") == SQL_PATH.read_text(
        encoding="utf-8"
    )
    assert regenerated["his_api"].read_text(encoding="utf-8") == JSON_PATH.read_text(
        encoding="utf-8"
    )


def test_the_three_artifacts_cover_twelve_admissions(routes) -> None:
    """12 笔住院，四类实体条数三路一致。"""
    for result in routes.values():
        numbers = {
            fee.admission_no for fee in result.fee_lines
        }
        assert len(numbers) == ADMISSION_COUNT
    counts = {name: result.counts() for name, result in routes.items()}
    assert counts["dropfile"] == counts["oracle"] == counts["his_api"]
    assert counts["dropfile"]["fee"] > 0
    assert counts["dropfile"]["order"] > 0
    assert counts["dropfile"]["execution"] > 0
    assert counts["dropfile"]["note"] > 0


def test_sql_view_columns_match_the_view_contract(routes) -> None:
    """脚本里建的视图列序与列约定一致 —— 列名指纹校验没报错就是一致。

    真漂了的话，适配层会中止取数并抛 ``ColumnDriftError``，这里能取到数就说明对上了。
    """
    from inpatient_fee_explain.config.db_views import verify_fingerprints

    assert verify_fingerprints() == []
    assert routes["oracle"].counts()["fee"] > 0


# ---------------------------------------------------------------------------
# 逐字段相等
# ---------------------------------------------------------------------------


def test_three_routes_produce_field_by_field_equal_entities(routes) -> None:
    """三路全量数据逐字段相等（含行号口径）。"""
    report = compare_routes(routes)
    assert report.ok, report.describe_differences()
    assert report.routes == ROUTES
    assert report.baseline == "dropfile"


def test_row_reference_is_identical_across_routes(routes) -> None:
    """同一条记录在三路上拿到同一个 HIS 行号（能逐行对照）。"""
    for kind in ("fee", "order", "execution", "note"):
        refs = {
            name: [entity.source_row_ref for entity in result.entities[kind]]
            for name, result in routes.items()
        }
        assert refs["dropfile"] == refs["oracle"] == refs["his_api"], kind
        assert refs["dropfile"][0].endswith("!2"), kind


def test_every_admission_matches_across_three_routes(routes) -> None:
    """12 笔住院逐笔再比一次（切片后逐字段相等）。"""
    for index in range(ADMISSION_COUNT):
        number = admission_no(index + 1)
        report = compare_routes(routes, admission_no=number)
        assert report.ok, f"住院 {number} 不一致：{report.describe_differences()}"
        assert report.entity_counts["fee"] > 0


def test_scoped_fetch_returns_the_same_data_as_the_slice(routes) -> None:
    """按住院号取数（视图 WHERE / 接口 admissionNo）拿到的就是那一次住院的数据。"""
    number = admission_no(3)
    scoped_oracle = _oracle_result(number)
    scoped_api = _his_api_result(number)

    for kind in ("fee", "order", "execution", "note"):
        scoped_rows = {
            entity.source_row_ref for entity in scoped_oracle.entities[kind]
        }
        assert scoped_rows, kind
        assert scoped_rows.issubset(
            {entity.source_row_ref for entity in routes["dropfile"].entities[kind]}
        )
    assert {fee.admission_no for fee in scoped_oracle.fee_lines} == {number}
    assert {fee.admission_no for fee in scoped_api.fee_lines} == {number}


def test_charge_type_inference_is_consistent_across_routes(routes) -> None:
    """计费方式为空时三路按同一份项目码目录推断，且都标「推断」。"""
    inferred = {
        name: [
            fee
            for fee in result.fee_lines
            if fee.charge_type_inferred
        ]
        for name, result in routes.items()
    }
    for name, fees in inferred.items():
        assert fees, f"{name} 路没有触发计费方式推断"
        for fee in fees:
            assert fee.charge_type == "按次"
            assert "推断" in fee.charge_type_display
    first = inferred["dropfile"][0]
    assert (
        first.fee_line_id
        == inferred["oracle"][0].fee_line_id
        == inferred["his_api"][0].fee_line_id
    )


def test_dirty_rows_are_judged_identically_across_routes(routes) -> None:
    """脏行：三条路判出同一批行、同一批原因（这正是适配层最容易走偏的地方）。"""
    report = compare_routes(routes)
    assert report.ok, report.describe_differences()
    dirty = {name: result.dirty_rows for name, result in routes.items()}
    assert dirty["dropfile"], "样例里应当有脏行"
    for name in ("oracle", "his_api"):
        assert len(dirty[name]) == len(dirty["dropfile"])
    reasons = {
        (row.entity, row.source_row_ref, row.reason)
        for row in dirty["dropfile"]
    }
    for name in ("oracle", "his_api"):
        assert {
            (row.entity, row.source_row_ref, row.reason) for row in dirty[name]
        } == reasons


# ---------------------------------------------------------------------------
# 差异定位
# ---------------------------------------------------------------------------


def test_difference_is_located_to_entity_and_field(routes) -> None:
    """改掉一路的一栏，比对结果要指出是哪一路、哪一行、哪一栏。"""
    tampered = routes["oracle"]
    assert tampered.fee_lines
    original = tampered.fee_lines[0].item_name
    tampered.fee_lines[0].item_name = "被改过的项目名"

    report = compare_routes(routes)
    assert not report.ok
    difference = report.differences[0]
    assert difference.route_a == "dropfile"
    assert difference.route_b == "oracle"
    assert difference.entity == "fee"
    assert difference.field == "item_name"
    assert difference.key
    assert "被改过的项目名" in report.describe_differences()
    tampered.fee_lines[0].item_name = original


def test_missing_entity_in_one_route_is_reported(routes) -> None:
    """一路少了一条实体 → 报「整条缺失」，不是悄悄少算。"""
    tampered = routes["his_api"]
    removed = tampered.notes.pop()
    try:
        report = compare_routes(routes)
        assert not report.ok
        assert any(
            difference.field == "(整条缺失)" for difference in report.differences
        )
    finally:
        tampered.notes.append(removed)


def test_normalize_sorts_by_primary_key(routes) -> None:
    """归一后按主键排序 —— 两路才能逐字段对照。"""
    normalized = normalize(routes["dropfile"])
    keys = list(normalized["fee"])
    assert keys == sorted(keys)
    assert keys[0].startswith("F")


# ---------------------------------------------------------------------------
# 脏数据台账
# ---------------------------------------------------------------------------


def test_dirty_ledger_records_every_dirty_row(routes, tmp_path) -> None:
    """脏行进台账：住院号哈希 / HIS 行号 / 实体 / 原因 / 留档片段齐全。"""
    with DirtyRowLedger(tmp_path / "ledger.sqlite") as ledger:
        recorded = ledger.record_result(routes["dropfile"], source="dropfile")
        assert recorded == len(routes["dropfile"].dirty_rows)
        assert ledger.count() == recorded

        rows = ledger.rows()
        assert rows
        for row in rows:
            assert row["source_row_ref"]
            assert row["entity"]
            assert row["reason"]
            assert row["source"] == "dropfile"
        fee_rows = ledger.rows(entity="fee")
        assert fee_rows
        assert all(row["admission_hash"] for row in fee_rows)


def test_dirty_ledger_csv_export_contains_row_reference(routes, tmp_path) -> None:
    """台账导出 CSV：含 HIS 行号与原因，且查不到明文住院号。"""
    target = tmp_path / "dirty_rows.csv"
    with DirtyRowLedger() as ledger:
        ledger.record_result(routes["dropfile"], source="dropfile")
        ledger.export_csv(target)

    content = target.read_text(encoding="utf-8-sig")
    assert "HIS行号" in content
    assert "费用明细!" in content
    for number in {fee.admission_no for fee in routes["dropfile"].fee_lines}:
        assert number not in content


def test_dirty_rows_never_enter_the_index(routes) -> None:
    """索引闸门：脏行一旦混进待写入集合，就地报错。"""
    dirty = routes["dropfile"].dirty_rows
    assert dirty
    dirty_keys = dirty_row_keys(dirty)

    clean_index = {
        ("fee", fee.source_row_ref)
        for fee in routes["dropfile"].fee_lines
    }
    assert not (clean_index & dirty_keys)
    assert_dirty_rows_not_indexed(clean_index, dirty)  # 不抛异常即通过

    with pytest.raises(ValueError) as excinfo:
        assert_dirty_rows_not_indexed(clean_index | dirty_keys, dirty)
    assert "脏行进了索引" in str(excinfo.value)


def test_slice_by_admission_keeps_executions_linked_to_orders(routes) -> None:
    """护理执行不带住院号 —— 切片时靠医嘱号挂到该住院的医嘱上。"""
    number = admission_no(1)
    sliced = slice_by_admission(routes["dropfile"], number)
    order_numbers = {order.order_no for order in sliced["order"]}
    assert sliced["execution"]
    for execution in sliced["execution"]:
        assert execution.order_no in order_numbers
    for fee in sliced["fee"]:
        assert fee.admission_no == number


def test_report_summary_is_readable(routes) -> None:
    """结论行是人能读的（给日志与 CLI 用）。"""
    report = compare_routes(routes)
    summary = report.summary()
    assert "3 路一致" in summary
    assert "费用明细" in summary
    assert "无差异" in report.describe_differences()
