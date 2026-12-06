"""任务 18：取数错误码分级与降级策略 + doctor 启动自检。

覆盖六个要点：

* **统一错误码表**：六类码（数据源不可用 / 列名漂移 / 授权失败 / 超时 /
  部分成功 / 编码错误）各有中文定性与处置提示；
* **可重试与不可重试分类正确** —— 超时与数据源不可用可重试，
  列名漂移 / 授权失败 / 编码错误不可重试（重试多少次都没用）；
* **业务层只认错误码不认异常文本** —— 同一码换一句文案，处置建议不变；
* **doctor 自检**：凭据位、视图列名指纹、投递目录可读性、SQLite 可写性
  逐项检查，缺哪一项就**点名哪一项**，且退出码非 0；
* **数据源不可用就不出结论** —— 归因会话置「数据源不可用」，
  依据卡标「本次无数据」，不拿缓存冒充新数据；
* **缓存必带抓取时刻** —— 缓存出现时界面标明它是哪一刻抓的。

替身说明：Oracle 侧由 ``tests/fake_oracle.py`` 顶替（只出现在测试层）；
**协议不替** —— 列名指纹校验、字符集校验走的是真代码路径。
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_oracle import FakeOracleServer, view  # noqa: E402

from inpatient_fee_explain.adapters.base import (  # noqa: E402
    ERROR_SPECS,
    SEVERITY_ERROR,
    SEVERITY_WARNING,
    EncodingError,
    ErrorCode,
    FeeError,
    error_spec,
)
from inpatient_fee_explain.adapters.db_oracle import (  # noqa: E402
    ENV_DSN,
    ENV_PASSWORD,
    ENV_USER,
    OracleViewAdapter,
)
from inpatient_fee_explain.adapters.his_api import (  # noqa: E402
    ENV_BASE_URL,
    ENV_TOKEN,
    HisApiAdapter,
)
from inpatient_fee_explain.audit.hmac import DEV_SALT, SALT_ENV  # noqa: E402
from inpatient_fee_explain.config.db_views import VIEW_SPECS  # noqa: E402
from inpatient_fee_explain.degrade import (  # noqa: E402
    DATA_STATUS_OK,
    DATA_STATUS_UNAVAILABLE,
    NOTICE_FRESH,
    NOTICE_NO_DATA,
    SourceCache,
    basis_notice,
    fetch_with_degrade,
)
from inpatient_fee_explain.doctor import (  # noqa: E402
    CheckStatus,
    run_doctor,
)
from inpatient_fee_explain.models import SHANGHAI_TZ  # noqa: E402

#: 六类必须登记在案的错误码
CORE_CODES = (
    ErrorCode.DATA_SOURCE_UNAVAILABLE,
    ErrorCode.COLUMN_DRIFT,
    ErrorCode.AUTH_FAILED,
    ErrorCode.TIMEOUT_RETRYABLE,
    ErrorCode.PARTIAL_SUCCESS,
    ErrorCode.ENCODING_ERROR,
)

#: 一份配置齐了的院内环境（不含真实值，只是占位）
FULL_ENV: Dict[str, str] = {
    ENV_DSN: "his-db.internal:1521/ORCL",
    ENV_USER: "fee_readonly",
    ENV_PASSWORD: "placeholder-password",
    ENV_BASE_URL: "https://his-interface.internal",
    ENV_TOKEN: "placeholder-token",
    "MESSAGE_CENTER_BASE_URL": "https://message-center.internal",
    "MESSAGE_CENTER_TOKEN": "placeholder-message-token",
    SALT_ENV: "院内自定盐-placeholder",
    "ALLOWED_ORIGINS": "",
}


def _fake_oracle(columns_override: Optional[Dict[str, List[str]]] = None) -> FakeOracleServer:
    """按列约定造一个内存 HIS 只读视图实例（列名对得上 = 指纹一致）。"""
    views: Dict[str, Any] = {}
    for entity, spec in VIEW_SPECS.items():
        columns = (columns_override or {}).get(entity, list(spec.column_names))
        views[spec.view_name] = view(columns, [])
    return FakeOracleServer(views=views)


class _StubAdapter:
    """取数替身：按剧本成功或抛错。"""

    name = "stub"

    def __init__(self, error: Optional[FeeError] = None) -> None:
        self.error = error

    def describe(self) -> str:
        return "测试替身"

    def fetch(self):
        if self.error is not None:
            raise self.error
        from inpatient_fee_explain.adapters.base import AdapterResult

        return AdapterResult(source="stub")


# ---------------------------------------------------------------------------
# 一、统一错误码表
# ---------------------------------------------------------------------------


def test_six_core_codes_are_registered_with_chinese_guidance() -> None:
    """六类码都在码表里，且各有中文定性与处置提示。"""
    for code in CORE_CODES:
        spec = error_spec(code)
        assert spec.code == code
        assert spec.title.strip(), f"{code} 缺中文定性"
        assert spec.remedy.strip(), f"{code} 缺处置提示"
        assert code in ERROR_SPECS


def test_retryable_classification_is_correct() -> None:
    """可重试 / 不可重试分类正确。"""
    retryable = {
        ErrorCode.DATA_SOURCE_UNAVAILABLE,
        ErrorCode.TIMEOUT_RETRYABLE,
    }
    not_retryable = {
        ErrorCode.COLUMN_DRIFT,
        ErrorCode.AUTH_FAILED,
        ErrorCode.ENCODING_ERROR,
        ErrorCode.PARTIAL_SUCCESS,
    }
    for code in retryable:
        assert error_spec(code).retryable is True, f"{code} 应可重试"
    for code in not_retryable:
        assert error_spec(code).retryable is False, f"{code} 不该可重试"


def test_partial_success_is_a_warning_not_a_blocker() -> None:
    """部分成功不是错误 —— 成功行照常入库，只是失败行要人核对。"""
    assert error_spec(ErrorCode.PARTIAL_SUCCESS).severity == SEVERITY_WARNING
    for code in CORE_CODES:
        if code is ErrorCode.PARTIAL_SUCCESS:
            continue
        assert error_spec(code).severity == SEVERITY_ERROR


def test_business_layer_reads_code_not_exception_text() -> None:
    """业务层只认错误码：同一码换一句文案，处置建议一模一样。"""
    first = FeeError("ORA-12154: TNS could not resolve", code=ErrorCode.DATA_SOURCE_UNAVAILABLE)
    second = FeeError("连不上 HIS 只读视图", code=ErrorCode.DATA_SOURCE_UNAVAILABLE)
    assert first.title == second.title
    assert first.remedy == second.remedy
    other = FeeError("视图列名对不上", code=ErrorCode.COLUMN_DRIFT)
    assert other.remedy != first.remedy


def test_unknown_code_is_not_guessed() -> None:
    """未登记的码不猜语义 —— 只说「未登记」并把码带出去。"""
    spec = error_spec("E_NOT_IN_TABLE")
    assert spec.title == "未登记的错误码"
    assert "E_NOT_IN_TABLE" in spec.remedy


# ---------------------------------------------------------------------------
# 二、错误契约
# ---------------------------------------------------------------------------


def test_fee_error_carries_the_four_contract_fields() -> None:
    """每个 adapter 抛的 FeeError 都有 code / message / source_row_ref / retryable。"""
    error = FeeError(
        "视图列名对不上",
        code=ErrorCode.COLUMN_DRIFT,
        source_row_ref="费用明细!7",
        retryable=False,
    )
    data = error.as_dict()
    assert data["code"] == ErrorCode.COLUMN_DRIFT
    assert data["message"] == "视图列名对不上"
    assert data["source_row_ref"] == "费用明细!7"
    assert data["retryable"] is False
    assert error.title == error_spec(ErrorCode.COLUMN_DRIFT).title
    assert error.remedy == error_spec(ErrorCode.COLUMN_DRIFT).remedy


def test_adapters_only_raise_registered_error_codes() -> None:
    """三条取数路抛出的错误码都登记在案（漏登记会让 doctor 说不清）。"""
    seen = set()

    # 缺凭据（Oracle 路）
    with pytest.raises(FeeError) as excinfo:
        OracleViewAdapter(env={}).fetch()
    seen.add(excinfo.value.code)

    # 缺凭据（正式接口路）
    with pytest.raises(FeeError) as excinfo:
        HisApiAdapter(env={}).fetch()
    seen.add(excinfo.value.code)

    # 编码解不开（投递文件路）
    with pytest.raises(EncodingError) as excinfo:
        raise EncodingError("编码解不开")
    seen.add(excinfo.value.code)

    for code in seen:
        assert code in ERROR_SPECS, f"错误码 {code} 没登记进码表"


def test_missing_credentials_are_not_retryable_even_though_code_is() -> None:
    """码表默认可重试，但「缺凭据」是配置问题 —— 实例显式覆盖为不可重试。"""
    assert error_spec(ErrorCode.DATA_SOURCE_UNAVAILABLE).retryable is True
    with pytest.raises(FeeError) as excinfo:
        OracleViewAdapter(env={}).fetch()
    assert excinfo.value.code == ErrorCode.DATA_SOURCE_UNAVAILABLE
    assert excinfo.value.retryable is False
    assert ENV_DSN in excinfo.value.message


# ---------------------------------------------------------------------------
# 三、doctor 自检
# ---------------------------------------------------------------------------


def test_doctor_reports_missing_credential_by_name_and_exits_nonzero() -> None:
    """缺凭据要点名缺哪一项，且退出码非 0。"""
    report = run_doctor({}, drop_dir=None, db_path=None)
    assert report.ok is False
    assert report.exit_code != 0

    db_check = report.get("凭据位 · HIS 只读视图")
    assert db_check is not None
    assert db_check.status == CheckStatus.FAIL
    assert ENV_DSN in db_check.detail
    assert ENV_USER in db_check.detail
    assert ENV_PASSWORD in db_check.detail
    assert db_check.remedy.strip()

    api_check = report.get("凭据位 · HIS 正式接口")
    assert api_check is not None
    assert api_check.status == CheckStatus.FAIL
    assert ENV_BASE_URL in api_check.detail
    assert ENV_TOKEN in api_check.detail


def test_doctor_passes_when_everything_is_configured(tmp_path: Path) -> None:
    """凭据位齐备、投递目录可读、本地库可写 → 自检通过，退出码 0。"""
    drop_dir = tmp_path / "drop"
    drop_dir.mkdir()
    (drop_dir / "admission_A.xlsx").write_bytes(b"stub")

    report = run_doctor(
        FULL_ENV, drop_dir=drop_dir, db_path=tmp_path / "data" / "fee.db"
    )
    assert report.ok is True, report.render()
    assert report.exit_code == 0
    assert report.get("凭据位 · HIS 只读视图").status == CheckStatus.OK
    assert report.get("凭据位 · HIS 正式接口").status == CheckStatus.OK
    assert report.get("凭据位 · 加盐盐值").status == CheckStatus.OK
    assert report.get("视图列名指纹自洽").status == CheckStatus.OK
    assert report.get("投递目录可读性").status == CheckStatus.OK
    assert report.get("SQLite 可写性").status == CheckStatus.OK


def test_doctor_flags_development_default_salt() -> None:
    """开发态默认盐不能上生产 —— 自检要拦下来。"""
    env = dict(FULL_ENV)
    env[SALT_ENV] = DEV_SALT
    report = run_doctor(env)
    check = report.get("凭据位 · 加盐盐值")
    assert check.status == CheckStatus.FAIL
    assert report.exit_code != 0


def test_doctor_flags_fingerprint_table_out_of_sync(monkeypatch) -> None:
    """改了列约定忘了改指纹 —— 自检要报出不一致的那一张。"""
    from inpatient_fee_explain.config import db_views

    broken = dict(db_views.EXPECTED_FINGERPRINTS)
    broken["fee"] = "0" * 64
    monkeypatch.setattr(db_views, "EXPECTED_FINGERPRINTS", broken)

    report = run_doctor(FULL_ENV)
    check = report.get("视图列名指纹自洽")
    assert check.status == CheckStatus.FAIL
    assert "费用明细" in check.detail
    assert report.exit_code != 0


def test_doctor_drop_dir_missing_is_warning_not_failure(tmp_path: Path) -> None:
    """还没投递文件时，投递目录不存在只是警告 —— 不该挡住服务起来。"""
    report = run_doctor(FULL_ENV, drop_dir=tmp_path / "not-yet")
    check = report.get("投递目录可读性")
    assert check.status == CheckStatus.WARN
    assert report.ok is True


def test_doctor_drop_dir_pointing_at_a_file_fails(tmp_path: Path) -> None:
    """投递目录指到文件上 —— 直接判不通过。"""
    target = tmp_path / "not-a-dir"
    target.write_text("x", encoding="utf-8")
    report = run_doctor(FULL_ENV, drop_dir=target)
    check = report.get("投递目录可读性")
    assert check.status == CheckStatus.FAIL
    assert report.exit_code != 0


@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root 能读任何目录"
)
def test_doctor_unreadable_drop_dir_fails(tmp_path: Path) -> None:
    """目录在但读不动 —— 判不通过并给权限处置建议。"""
    drop_dir = tmp_path / "locked"
    drop_dir.mkdir()
    os.chmod(drop_dir, 0o000)
    try:
        report = run_doctor(FULL_ENV, drop_dir=drop_dir)
        check = report.get("投递目录可读性")
        assert check.status == CheckStatus.FAIL
        assert "权限" in check.remedy
        assert report.exit_code != 0
    finally:
        os.chmod(drop_dir, 0o755)


def test_doctor_sqlite_check_writes_and_cleans_up(tmp_path: Path) -> None:
    """SQLite 可写性是真建一次库 —— 探针文件不留残。"""
    db_path = tmp_path / "data" / "fee.db"
    report = run_doctor(FULL_ENV, db_path=db_path)
    check = report.get("SQLite 可写性")
    assert check.status == CheckStatus.OK
    assert not list((tmp_path / "data").glob(".doctor-probe*"))


def test_doctor_probe_detects_column_drift() -> None:
    """真连一次视图：HIS 升级改了列名，自检要报出实际列名。"""
    server = _fake_oracle(columns_override={"fee": ["FEE_ID", "ADMISSION_NO"]})
    report = run_doctor(FULL_ENV, probe=True, connector=server.connect)
    check = report.get("视图实际列名")
    assert check.status == CheckStatus.FAIL
    assert check.code == ErrorCode.COLUMN_DRIFT
    assert "FEE_ID" in check.detail
    assert report.exit_code != 0


def test_doctor_probe_passes_when_columns_match() -> None:
    """列名与指纹一致 → 探测通过。"""
    server = _fake_oracle()
    report = run_doctor(FULL_ENV, probe=True, connector=server.connect)
    check = report.get("视图实际列名")
    assert check.status == CheckStatus.OK
    assert report.ok is True


def test_doctor_report_render_lists_remedy_for_failures() -> None:
    """报告文本里要带处置建议，不能只说「不通过」。"""
    report = run_doctor({})
    text = report.render()
    assert "处置建议" in text
    assert ENV_DSN in text
    assert "自检不通过" in text


# ---------------------------------------------------------------------------
# 四、降级策略：数据源不可用就不出结论
# ---------------------------------------------------------------------------


def test_successful_fetch_is_available_and_marked_fresh() -> None:
    """取到了 → 数据可用、标「本次取数」、带抓取时刻、不算缓存。"""
    outcome = fetch_with_degrade(_StubAdapter())
    assert outcome.status == DATA_STATUS_OK
    assert outcome.available is True
    assert outcome.has_data is True
    assert outcome.notice == NOTICE_FRESH
    assert outcome.fetched_at
    assert outcome.is_cached is False
    assert outcome.result is not None


def test_unavailable_source_marks_no_data_and_gives_no_conclusion() -> None:
    """数据源不可用 → 会话置「数据源不可用」、依据卡标「本次无数据」、不出结论。"""
    failure = FeeError(
        "连不上 HIS 只读视图",
        code=ErrorCode.DATA_SOURCE_UNAVAILABLE,
        retryable=True,
    )
    outcome = fetch_with_degrade(_StubAdapter(failure))
    assert outcome.status == DATA_STATUS_UNAVAILABLE
    assert outcome.attribution_state == "数据源不可用"
    assert outcome.notice == NOTICE_NO_DATA
    assert outcome.available is False
    assert outcome.has_data is False
    assert outcome.result is None
    assert outcome.error_code == ErrorCode.DATA_SOURCE_UNAVAILABLE
    assert outcome.retryable is True
    assert outcome.remedy.strip()

    notice = basis_notice(outcome)
    assert notice.title == NOTICE_NO_DATA
    assert notice.tone == "error"


def test_cache_fallback_carries_fetch_time_and_is_flagged_as_cached() -> None:
    """缓存兜底：必须带**当时的**抓取时刻，界面据此标明不是本次数据。"""
    cache = SourceCache(ttl_seconds=1800)
    captured_at = datetime.now(tz=SHANGHAI_TZ) - timedelta(minutes=3)
    fetch_with_degrade(_StubAdapter(), cache=cache, now=captured_at)
    assert cache.get() is not None
    assert cache.get().fetched_at == captured_at.isoformat()

    later = captured_at + timedelta(minutes=3)
    failure = FeeError("接口超时", code=ErrorCode.TIMEOUT_RETRYABLE, retryable=True)
    outcome = fetch_with_degrade(_StubAdapter(failure), cache=cache, now=later)

    assert outcome.status == DATA_STATUS_UNAVAILABLE
    assert outcome.notice == NOTICE_NO_DATA
    assert outcome.result is None
    assert outcome.is_cached is True
    assert outcome.cache_fetched_at == captured_at.isoformat()
    # 缓存时刻是**当时**抓的，不是现在 —— 界面据此标明不是新数据
    assert outcome.cache_fetched_at != later.isoformat()

    notice = basis_notice(outcome)
    assert notice.title == NOTICE_NO_DATA
    assert notice.is_cached is True
    assert captured_at.isoformat() in notice.cache_notice
    assert "缓存" in notice.cache_notice


def test_expired_cache_is_not_used_as_fresh_data() -> None:
    """缓存过期就当没有 —— 宁可不出结论，也不给半小时前的数据。"""
    cache = SourceCache(ttl_seconds=60)
    captured_at = datetime.now(tz=SHANGHAI_TZ) - timedelta(minutes=30)
    fetch_with_degrade(_StubAdapter(), cache=cache, now=captured_at)

    later = captured_at + timedelta(minutes=30)
    assert cache.get(later) is None

    failure = FeeError("连不上", code=ErrorCode.DATA_SOURCE_UNAVAILABLE)
    outcome = fetch_with_degrade(_StubAdapter(failure), cache=cache, now=later)
    assert outcome.is_cached is False
    assert outcome.cached is None
    assert outcome.notice == NOTICE_NO_DATA


def test_cache_is_written_only_on_success() -> None:
    """失败不写缓存 —— 否则一次故障就把坏状态存下来。"""
    cache = SourceCache()
    failure = FeeError("连不上", code=ErrorCode.DATA_SOURCE_UNAVAILABLE)
    fetch_with_degrade(_StubAdapter(failure), cache=cache)
    assert cache.get() is None


def test_non_fee_error_still_degrades_instead_of_crashing() -> None:
    """适配器抛了非契约异常，也不许把收费窗口带崩。"""

    class _Boom:
        name = "boom"

        def fetch(self):
            raise RuntimeError("视图连接池炸了")

    outcome = fetch_with_degrade(_Boom())
    assert outcome.status == DATA_STATUS_UNAVAILABLE
    assert outcome.notice == NOTICE_NO_DATA
    assert outcome.error_code == ErrorCode.DATA_SOURCE_UNAVAILABLE
    assert "视图连接池炸了" in outcome.error_message
