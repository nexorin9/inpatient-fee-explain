"""取数适配层 · 形态二（HIS Oracle 只读视图 + 列名指纹校验）验收。

覆盖任务 7 的五个要点：

* **凭据位**：``HIS_DB_DSN`` / ``HIS_DB_USER`` / ``HIS_DB_PASSWORD`` 全部从环境变量读，
  缺哪一项报哪一项，密码不出现在任何错误文本里；
* **列名指纹**：视图列名改了 / 列顺序换了 → **中止并报出实际列名**，
  绝不静默返回空集（界面看到「没有费用行」和「视图改版了」是两回事）；
* **失败路径四类各有断言**：连不上、只读账号无权限、列名改名、非 UTF-8 编码；
* **与投递文件逐字段相等**：同源样例走视图路与走 xlsx 路，产出逐字段相等的实体
  （含 ``source_row_ref`` 行号口径）—— 这是任务 17 三路 conformance 的地基；
* **脏行隔离**：视图里金额为空的行进脏数据区，带 HIS 行号，不进实体列表。

替身说明：服务端由 ``tests/fake_oracle.py`` 顶替（内存行集），
但**协议不替** —— 异常类型是真的 ``oracledb`` 异常，连接参数走真的
``oracledb.connect(dsn=..., user=..., password=...)`` 签名。
"""

from __future__ import annotations

import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Sequence

import oracledb
import pytest
from openpyxl import Workbook

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_oracle import FakeOracleServer, view  # noqa: E402

from inpatient_fee_explain.adapters import (  # noqa: E402
    AdapterResult,
    AuthError,
    ColumnDriftError,
    EncodingError,
    ErrorCode,
    FeeDataAdapter,
    FeeError,
    OracleViewAdapter,
)
from inpatient_fee_explain.adapters.db_oracle import (  # noqa: E402
    ENV_DSN,
    ENV_PASSWORD,
    ENV_USER,
    DbConfig,
    default_connector,
)
from inpatient_fee_explain.adapters.dropfile import read_sample_workbook  # noqa: E402
from inpatient_fee_explain.config.db_views import (  # noqa: E402
    EXPECTED_FINGERPRINTS,
    VIEW_SPECS,
    verify_fingerprints,
)

ADMISSION_NO = "ZY20260312001"

#: HIS 项目目录里由扫描件录入产生的生僻字
RARE_CHAR = "𤭢"

# ---------------------------------------------------------------------------
# 同源样例：一份数据，两个形态（xlsx 投递文件 / Oracle 只读视图）
# ---------------------------------------------------------------------------

FEE_XLSX_HEADER = [
    "费用行号",
    "住院号",
    "项目编码",
    "项目名称",
    "金额",
    "计费方式",
    "发生时间",
    "费用类别14",
    "医嘱号",
]
ORDER_XLSX_HEADER = [
    "医嘱号",
    "住院号",
    "项目编码",
    "医嘱内容",
    "开立时间",
    "医嘱科室",
]
EXEC_XLSX_HEADER = ["执行号", "医嘱号", "执行时间", "执行护士", "执行科室", "执行结果"]
NOTE_XLSX_HEADER = ["文书号", "住院号", "文书类型", "文书内容", "文书时间", "作者"]

FEE_XLSX_ROWS: List[List[Any]] = [
    [
        "F001",
        ADMISSION_NO,
        "0301001",
        "静脉输液（含药物配置）",
        12.50,
        "按次",
        datetime(2026, 3, 12, 9, 20),
        "11",
        "O20260312001",
    ],
    [
        "F002",
        ADMISSION_NO,
        "0302005",
        "血常规检查",
        25.00,
        "按次",
        "2026-03-12 10:05",
        "08",
        "O20260312002",
    ],
]
ORDER_XLSX_ROWS: List[List[Any]] = [
    [
        "O20260312001",
        ADMISSION_NO,
        "0301001",
        "静脉输液（含药物配置），按次",
        datetime(2026, 3, 12, 8, 30),
        "呼吸内科",
    ],
    [
        "O20260312002",
        ADMISSION_NO,
        "0302005",
        "血常规检查，按次",
        "2026-03-12 08:50",
        "检验科",
    ],
]
EXEC_XLSX_ROWS: List[List[Any]] = [
    [
        "E20260312001",
        "O20260312001",
        datetime(2026, 3, 12, 9, 18),
        "张护士",
        "呼吸内科",
        "已执行",
    ],
    [
        "E20260312002",
        "O20260312002",
        "2026-03-12 10:03",
        "李护士",
        "检验科",
        "已执行",
    ],
]
NOTE_XLSX_ROWS: List[List[Any]] = [
    [
        "N20260312001",
        ADMISSION_NO,
        "首次病程记录",
        "患者神志清楚，予静脉输液治疗。",
        datetime(2026, 3, 12, 9, 30),
        "王医生",
    ],
    [
        "N20260312002",
        ADMISSION_NO,
        "日常病程记录",
        f"口腔护理使用{RARE_CHAR}配方护理液。",
        "2026-03-13 08:00",
        "王医生",
    ],
]

FEE_VIEW_COLUMNS = [
    "FEE_LINE_ID",
    "ADMISSION_NO",
    "ITEM_CODE",
    "ITEM_NAME",
    "AMOUNT",
    "CHARGE_TYPE",
    "OCCURRED_AT",
    "CATEGORY_14",
    "ORDER_NO",
]
ORDER_VIEW_COLUMNS = [
    "ORDER_NO",
    "ADMISSION_NO",
    "ITEM_CODE",
    "ORDER_CONTENT",
    "ORDER_TIME",
    "ORDER_DEPT",
    "ORDER_DOCTOR",
    "ORDER_STATUS",
]
EXEC_VIEW_COLUMNS = [
    "EXECUTION_NO",
    "ORDER_NO",
    "EXEC_TIME",
    "EXEC_NURSE",
    "EXEC_DEPT",
    "EXEC_RESULT",
    "ADMISSION_NO",
]
NOTE_VIEW_COLUMNS = [
    "NOTE_ID",
    "ADMISSION_NO",
    "NOTE_TYPE",
    "NOTE_CONTENT",
    "NOTE_TIME",
    "AUTHOR",
]

FEE_VIEW_ROWS = [
    (
        "F001",
        ADMISSION_NO,
        "0301001",
        "静脉输液（含药物配置）",
        Decimal("12.50"),
        "按次",
        datetime(2026, 3, 12, 9, 20),
        "11",
        "O20260312001",
    ),
    (
        "F002",
        ADMISSION_NO,
        "0302005",
        "血常规检查",
        Decimal("25.00"),
        "按次",
        "2026-03-12 10:05",
        "08",
        "O20260312002",
    ),
]
ORDER_VIEW_ROWS = [
    (
        "O20260312001",
        ADMISSION_NO,
        "0301001",
        "静脉输液（含药物配置），按次",
        datetime(2026, 3, 12, 8, 30),
        "呼吸内科",
        "",
        "",
    ),
    (
        "O20260312002",
        ADMISSION_NO,
        "0302005",
        "血常规检查，按次",
        "2026-03-12 08:50",
        "检验科",
        "",
        "",
    ),
]
EXEC_VIEW_ROWS = [
    (
        "E20260312001",
        "O20260312001",
        datetime(2026, 3, 12, 9, 18),
        "张护士",
        "呼吸内科",
        "已执行",
        ADMISSION_NO,
    ),
    (
        "E20260312002",
        "O20260312002",
        "2026-03-12 10:03",
        "李护士",
        "检验科",
        "已执行",
        ADMISSION_NO,
    ),
]
NOTE_VIEW_ROWS = [
    (
        "N20260312001",
        ADMISSION_NO,
        "首次病程记录",
        "患者神志清楚，予静脉输液治疗。",
        datetime(2026, 3, 12, 9, 30),
        "王医生",
    ),
    (
        "N20260312002",
        ADMISSION_NO,
        "日常病程记录",
        f"口腔护理使用{RARE_CHAR}配方护理液。",
        "2026-03-13 08:00",
        "王医生",
    ),
]


# ---------------------------------------------------------------------------
# 造样例
# ---------------------------------------------------------------------------


def _server(**kwargs: Any) -> FakeOracleServer:
    """一台内存里的 HIS Oracle 实例（四张视图齐全）。"""
    views = {
        "V_FEE_DETAIL": view(FEE_VIEW_COLUMNS, FEE_VIEW_ROWS),
        "V_ORDER_INFO": view(ORDER_VIEW_COLUMNS, ORDER_VIEW_ROWS),
        "V_NURSE_EXEC": view(EXEC_VIEW_COLUMNS, EXEC_VIEW_ROWS),
        "V_EMR_NOTE": view(NOTE_VIEW_COLUMNS, NOTE_VIEW_ROWS),
    }
    views.update(kwargs.pop("views", {}))
    return FakeOracleServer(views, **kwargs)


def _write_xlsx(path: Path) -> Path:
    """造一份与视图同源的 xlsx 投递文件（单行表头，行号口径与视图一致）。"""
    workbook = Workbook()
    sheets = (
        ("费用明细", FEE_XLSX_HEADER, FEE_XLSX_ROWS),
        ("医嘱", ORDER_XLSX_HEADER, ORDER_XLSX_ROWS),
        ("护理执行", EXEC_XLSX_HEADER, EXEC_XLSX_ROWS),
        ("病历文书", NOTE_XLSX_HEADER, NOTE_XLSX_ROWS),
    )
    for index, (name, header, rows) in enumerate(sheets):
        sheet = workbook.active if index == 0 else workbook.create_sheet()
        sheet.title = name
        sheet.append(list(header))
        for row in rows:
            sheet.append(list(row))
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook.save(path)
    return path


def _adapter(server: FakeOracleServer, **kwargs: Any) -> OracleViewAdapter:
    """造一个连着内存实例的视图适配器。"""
    kwargs.setdefault("admission_no", ADMISSION_NO)
    kwargs.setdefault(
        "config", DbConfig(dsn="hisdb:1521/FEE", user="fee_ro", password="secret")
    )
    return OracleViewAdapter(connector=server.connect, **kwargs)


def _signature(entity: Any) -> Dict[str, Any]:
    """实体落盘形态（住院号已换 HMAC）；金额按数值比较，不按字面。"""
    data = entity.persist_dict()
    if "amount" in data:
        data["amount"] = Decimal(str(data["amount"])).normalize()
    return data


# ---------------------------------------------------------------------------
# 端口与凭据位
# ---------------------------------------------------------------------------


def test_adapter_implements_the_fee_data_port() -> None:
    adapter = _adapter(_server())
    assert isinstance(adapter, FeeDataAdapter)
    assert "Oracle" in adapter.describe()


def test_credentials_are_read_from_environment(monkeypatch) -> None:
    """凭据位只从环境变量读，值原样交给驱动。"""
    monkeypatch.setenv(ENV_DSN, "hisdb:1521/FEE")
    monkeypatch.setenv(ENV_USER, "fee_ro")
    monkeypatch.setenv(ENV_PASSWORD, "ro-pwd")

    server = _server()
    adapter = OracleViewAdapter(admission_no=ADMISSION_NO, connector=server.connect)
    result = adapter.fetch()

    assert server.connect_calls[0] == {
        "dsn": "hisdb:1521/FEE",
        "user": "fee_ro",
        "password": "ro-pwd",
    }
    assert result.counts()["fee"] == 2


def test_missing_credential_reports_which_variable(monkeypatch) -> None:
    """缺哪一项就报哪一项，不给默认账号。"""
    for name in (ENV_DSN, ENV_USER, ENV_PASSWORD):
        monkeypatch.delenv(name, raising=False)
    adapter = OracleViewAdapter(admission_no=ADMISSION_NO)

    with pytest.raises(FeeError) as excinfo:
        adapter.fetch()
    assert excinfo.value.code == ErrorCode.DATA_SOURCE_UNAVAILABLE
    assert ENV_DSN in excinfo.value.message
    assert ENV_USER in excinfo.value.message
    assert excinfo.value.retryable is False


def test_password_never_appears_in_error_text(monkeypatch) -> None:
    """连接失败时，错误文本里不能出现密码。"""
    monkeypatch.setenv(ENV_DSN, "hisdb:1521/FEE")
    monkeypatch.setenv(ENV_USER, "fee_ro")
    monkeypatch.setenv(ENV_PASSWORD, "TopSecret123")

    server = _server(
        connect_error=oracledb.OperationalError("DPY-3002: ORA-12154: TNS 解析不了")
    )
    adapter = OracleViewAdapter(admission_no=ADMISSION_NO, connector=server.connect)

    with pytest.raises(FeeError) as excinfo:
        adapter.fetch()
    assert "TopSecret123" not in str(excinfo.value)
    assert "TopSecret123" not in excinfo.value.message


def test_default_connector_calls_real_oracledb_connect(monkeypatch) -> None:
    """默认连接器走的是真驱动签名，不是测试专用形状。"""
    calls: Dict[str, Any] = {}

    def fake_connect(**kwargs: Any) -> str:
        calls.update(kwargs)
        return "connection-object"

    monkeypatch.setattr(oracledb, "connect", fake_connect)
    assert default_connector(dsn="d", user="u", password="p") == "connection-object"
    assert calls == {"dsn": "d", "user": "u", "password": "p"}


# ---------------------------------------------------------------------------
# 失败路径一：连不上
# ---------------------------------------------------------------------------


def test_unreachable_instance_is_retryable_data_source_error() -> None:
    """连不上 = 等一等再来，属可重试。"""
    server = _server(
        connect_error=oracledb.OperationalError(
            "DPY-3002: ORA-12154: TNS:could not resolve the connect identifier"
        )
    )
    adapter = _adapter(server)

    with pytest.raises(FeeError) as excinfo:
        adapter.fetch()
    assert excinfo.value.code == ErrorCode.DATA_SOURCE_UNAVAILABLE
    assert excinfo.value.retryable is True
    assert "HIS_DB_DSN" in excinfo.value.message


# ---------------------------------------------------------------------------
# 失败路径二：只读账号无权限
# ---------------------------------------------------------------------------


def test_readonly_account_without_privileges_is_auth_failure() -> None:
    """只读账号没授权 = 不可重试，等也等不来，只能找信息科。"""
    server = _server(
        failures={
            "V_FEE_DETAIL": oracledb.DatabaseError(
                "ORA-01031: insufficient privileges or tablespace quota"
            )
        }
    )
    adapter = _adapter(server)

    with pytest.raises(AuthError) as excinfo:
        adapter.fetch()
    assert excinfo.value.code == ErrorCode.AUTH_FAILED
    assert excinfo.value.retryable is False
    assert "授权" in excinfo.value.message


# ---------------------------------------------------------------------------
# 失败路径三：列名漂移
# ---------------------------------------------------------------------------


def test_column_rename_aborts_and_reports_actual_columns() -> None:
    """视图列名改了 → 中止并报出**实际列名**，不返回空集。"""
    drifted = list(FEE_VIEW_COLUMNS)
    drifted[0] = "FEE_ID"
    server = _server(views={"V_FEE_DETAIL": view(drifted, FEE_VIEW_ROWS)})
    adapter = _adapter(server)

    with pytest.raises(ColumnDriftError) as excinfo:
        adapter.fetch()
    error = excinfo.value
    assert error.code == ErrorCode.COLUMN_DRIFT
    assert error.retryable is False
    # 实际列名与期望列名都要报出来
    assert "FEE_ID" in error.message
    assert "FEE_LINE_ID" in error.message
    assert error.actual_columns[0] == "FEE_ID"
    assert error.expected_columns[0] == "FEE_LINE_ID"
    assert error.actual_fingerprint != error.expected_fingerprint


def test_column_order_swap_is_also_detected() -> None:
    """列顺序换了同样算漂移 —— 按位置取数会取错列。"""
    swapped = list(FEE_VIEW_COLUMNS)
    swapped[2], swapped[3] = swapped[3], swapped[2]
    server = _server(views={"V_FEE_DETAIL": view(swapped, FEE_VIEW_ROWS)})
    adapter = _adapter(server)

    with pytest.raises(ColumnDriftError) as excinfo:
        adapter.fetch()
    assert excinfo.value.code == ErrorCode.COLUMN_DRIFT


def test_fingerprint_table_is_self_consistent() -> None:
    """指纹表与列约定必须自洽（改了列约定忘了改指纹要能查出来）。"""
    assert verify_fingerprints() == []
    for entity, spec in VIEW_SPECS.items():
        assert spec.fingerprint == EXPECTED_FINGERPRINTS[entity]


# ---------------------------------------------------------------------------
# 失败路径四：非 UTF-8 编码
# ---------------------------------------------------------------------------


def test_non_utf8_session_charset_raises_encoding_error() -> None:
    """会话字符集不是 UTF-8 家族 → 报错，不把乱码当数据算进归因。"""
    server = _server(charset="ZHS16GBK", alter_session_supported=False)
    adapter = _adapter(server)

    with pytest.raises(EncodingError) as excinfo:
        adapter.fetch()
    assert excinfo.value.code == ErrorCode.ENCODING_ERROR
    assert "ZHS16GBK" in excinfo.value.message
    assert "NLS_LANG" in excinfo.value.message


def test_utf8_session_charset_passes() -> None:
    server = _server(charset="AL32UTF8")
    adapter = _adapter(server)
    result = adapter.fetch()
    assert result.counts()["fee"] == 2


# ---------------------------------------------------------------------------
# 与投递文件逐字段相等（任务 17 conformance 的地基）
# ---------------------------------------------------------------------------


def test_view_route_matches_dropfile_route_field_by_field(tmp_path) -> None:
    """同源数据走视图路与走 xlsx 路，四类实体逐字段相等（含行号口径）。"""
    path = _write_xlsx(tmp_path / "same.xlsx")
    from_xlsx = read_sample_workbook(path)
    from_view = _adapter(_server()).fetch()

    assert from_view.counts() == from_xlsx.counts()
    for kind in ("fee", "order", "execution", "note"):
        left = from_xlsx.entities[kind]
        right = from_view.entities[kind]
        assert len(left) == len(right) > 0
        for one, two in zip(left, right):
            assert _signature(one) == _signature(two)


def test_row_reference_is_the_same_in_both_routes(tmp_path) -> None:
    """行号口径一致：两条路都给出「费用明细!2」，能逐行对照。"""
    path = _write_xlsx(tmp_path / "same.xlsx")
    from_xlsx = read_sample_workbook(path)
    from_view = _adapter(_server()).fetch()

    assert [fee.source_row_ref for fee in from_xlsx.fee_lines] == [
        fee.source_row_ref for fee in from_view.fee_lines
    ]
    assert from_view.fee_lines[0].source_row_ref == "费用明细!2"
    assert from_view.orders[0].source_row_ref == "医嘱!2"
    assert from_view.executions[0].source_row_ref == "护理执行!2"
    assert from_view.notes[0].source_row_ref == "病历文书!2"


def test_view_route_produces_entities_of_the_same_internal_structure() -> None:
    """视图路产出的也是同一个内部结构 ``AdapterResult``。"""
    result = _adapter(_server()).fetch()
    assert isinstance(result, AdapterResult)
    assert set(result.entities) == {"fee", "order", "execution", "note"}
    assert result.is_clean is True


# ---------------------------------------------------------------------------
# 脏行隔离与可选视图
# ---------------------------------------------------------------------------


def test_dirty_row_is_isolated_with_row_reference() -> None:
    """视图里金额为空的行 → 脏数据区，带 HIS 行号，不进实体列表。"""
    rows = list(FEE_VIEW_ROWS) + [
        (
            "F900",
            ADMISSION_NO,
            "0310001",
            "微量泵泵入",
            None,
            "按次",
            datetime(2026, 3, 14, 15, 0),
            "07",
            "O20260312011",
        )
    ]
    server = _server(views={"V_FEE_DETAIL": view(FEE_VIEW_COLUMNS, rows)})
    result = _adapter(server).fetch()

    assert len(result.fee_lines) == 2
    assert len(result.dirty_rows) == 1
    dirty = result.dirty_rows[0]
    assert dirty.source_row_ref == "费用明细!4"
    assert "金额为空" in dirty.reason
    assert all(fee.fee_line_id != "F900" for fee in result.fee_lines)


def test_missing_optional_note_view_does_not_abort_other_views() -> None:
    """病历文书视图没有 / 没权限 → 不中断其余三张表，但要说清楚。"""
    server = _server(
        failures={"V_EMR_NOTE": oracledb.DatabaseError("ORA-00942: table or view does not exist")}
    )
    result = _adapter(server).fetch()

    assert result.counts() == {"fee": 2, "order": 2, "execution": 2, "note": 0}
    assert any(note.issue == "视图不可用" for note in result.structural_notes)


# ---------------------------------------------------------------------------
# 查询构造：住院号、时间窗、视图名覆盖
# ---------------------------------------------------------------------------


def test_query_is_bound_by_admission_number() -> None:
    server = _server()
    _adapter(server).fetch()

    sql, params = server.executed[-1]
    assert "WHERE ADMISSION_NO = :admission_no" in sql
    assert params["admission_no"] == ADMISSION_NO


def test_time_window_is_bound_as_parameters() -> None:
    since = datetime(2026, 3, 12, 0, 0)
    until = datetime(2026, 3, 13, 23, 59)
    server = _server()
    _adapter(server, since=since, until=until).fetch()

    executed = {sql: params for sql, params in server.executed}
    fee_sql = next(sql for sql in executed if "FROM V_FEE_DETAIL" in sql)
    params = executed[fee_sql]
    assert "OCCURRED_AT >= :since" in fee_sql
    assert "OCCURRED_AT <= :until" in fee_sql
    assert params["since"] == since
    assert params["until"] == until


def test_view_name_can_be_overridden_by_environment(monkeypatch) -> None:
    """HIS 升级改了视图名 → 用环境变量指过去，不必改代码。"""
    monkeypatch.setenv("HIS_VIEW_FEE", "V_FEE_DETAIL_V2")
    server = _server(views={"V_FEE_DETAIL_V2": view(FEE_VIEW_COLUMNS, FEE_VIEW_ROWS)})
    adapter = _adapter(server)

    result = adapter.fetch()
    assert result.counts()["fee"] == 2
    assert any("FROM V_FEE_DETAIL_V2" in sql for sql, _ in server.executed)
