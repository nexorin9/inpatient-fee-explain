"""任务 36：审计台账 + 住院号 HMAC + 掩码导出（被拒绝的访问也记）。

三类任务书断言：
① **拒绝事件也入库**（越界查询 / 未授权导出 / 显式拒绝都留痕）；
② **审计里查不到明文住院号**（关联键一律加盐 HMAC）；
③ **明文不落盘**（落盘 sqlite 字节里也查不到）。

外加：按岗位 / 时间窗 / 住院号哈希检索、掩码导出、写入失败不静默（可重试）。
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from inpatient_fee_explain.adapters.base import ERROR_SPECS, ErrorCode  # noqa: E402
from inpatient_fee_explain.audit.hmac import (  # noqa: E402
    PlaintextAdmissionError,
    admission_hash,
    admission_prefixes,
    correlation_key,
    find_plaintext_admissions,
    looks_like_plaintext_admission,
    mask_plaintext_admissions,
)
from inpatient_fee_explain.audit.ledger import (  # noqa: E402
    ACTION_ACCESS_DENIED,
    ACTION_ACCESS_GRANTED,
    ACTION_EXPORT_DENIED,
    ACTION_EXPORT_GRANTED,
    ACTION_POLICY_DENIED,
    EXPORT_COLUMNS,
    EXPORT_HASH_PREFIX,
    RESULT_DENIED,
    RESULT_OK,
    AuditLedger,
    AuditWriteError,
)
from inpatient_fee_explain.audit.policy import (  # noqa: E402
    OP_ATTRIBUTION,
    PolicyDeniedError,
    PolicyGate,
    PolicyRequest,
    PolicySet,
    RolePolicy,
)

ADMISSION_NO = "ZY20260312001"
OTHER_ADMISSION_NO = "ZY20260315002"
ACTOR = "收费员张三"
LEADER = "收费组长李四"
CASHIER_ROLE = "住院收费处收费员"
LEADER_ROLE = "住院收费处组长"

BASE = datetime.fromisoformat("2026-03-12 09:00:00+08:00")


def at(minutes: int) -> str:
    return (BASE + timedelta(minutes=minutes)).isoformat(timespec="seconds")


@pytest.fixture()
def ledger() -> AuditLedger:
    return AuditLedger(":memory:")


def make_policy(role: str = CASHIER_ROLE, **overrides) -> PolicySet:
    fields = dict(
        role=role,
        allowed_operations=(OP_ATTRIBUTION,),
        allowed_depts=("心血管内科",),
        denied_depts=(),
        max_results=100,
        lookback_days=30,
        require_audit=True,
        admission_no_pattern=r"^ZY\d{11}$",
    )
    fields.update(overrides)
    policy = RolePolicy(**fields)
    return PolicySet(version="test", roles={role: policy}, source="test")


def make_request(**overrides) -> PolicyRequest:
    fields = dict(
        role=CASHIER_ROLE,
        operation=OP_ATTRIBUTION,
        admission_no=ADMISSION_NO,
        actor=ACTOR,
        dept="心血管内科",
        depts=("心血管内科",),
        occurred_at=BASE,
        result_count=10,
        now=BASE,
    )
    fields.update(overrides)
    return PolicyRequest(**fields)


# ---------------------------------------------------------------------------
# ① 拒绝事件也入库
# ---------------------------------------------------------------------------


def test_policy_denial_is_recorded(ledger: AuditLedger) -> None:
    """越界查询被拒 → 台账里有一条拒绝记录（被拒绝的访问也是访问）。"""
    gate = PolicyGate(make_policy(), ledger)
    with pytest.raises(PolicyDeniedError):
        gate.enforce(make_request(depts=("泌尿外科",)))

    events = ledger.events(action=ACTION_POLICY_DENIED)
    assert len(events) == 1
    assert events[0]["actor"] == ACTOR
    assert events[0]["role"] == CASHIER_ROLE
    assert events[0]["result"] == ErrorCode.POLICY_VIOLATION
    assert events[0]["admission_hash"] == admission_hash(ADMISSION_NO)


def test_allowed_access_is_recorded_too(ledger: AuditLedger) -> None:
    """放行的访问也记 —— 只记拒绝的台账等于只有半本账。"""
    gate = PolicyGate(make_policy(), ledger)
    gate.enforce(make_request())

    granted = ledger.events(action=ACTION_ACCESS_GRANTED)
    assert len(granted) == 1
    assert granted[0]["result"] == RESULT_OK
    assert granted[0]["role"] == CASHIER_ROLE
    assert granted[0]["detail_ref"].endswith("10条")
    assert ledger.count(action=ACTION_POLICY_DENIED) == 0


def test_explicit_denied_access_is_recorded(ledger: AuditLedger) -> None:
    """访问层显式拒绝（例：数据源不可用不出结论）也留痕。"""
    ledger.record_denied(
        admission_no=ADMISSION_NO,
        actor=ACTOR,
        role=CASHIER_ROLE,
        result=ErrorCode.DATA_SOURCE_UNAVAILABLE,
        detail_ref="费用明细!2",
    )
    events = ledger.events(action=ACTION_ACCESS_DENIED)
    assert len(events) == 1
    assert events[0]["result"] == ErrorCode.DATA_SOURCE_UNAVAILABLE
    assert events[0]["admission_hash"] == admission_hash(ADMISSION_NO)


def test_unauthorized_export_is_denied_and_recorded(ledger: AuditLedger, monkeypatch) -> None:
    """未授权科室导审计台账 → 拒绝，且这次拒绝本身也记一条。"""
    monkeypatch.delenv("FEE_EXPORT_DEPARTMENTS", raising=False)
    ledger.record(
        action=ACTION_ACCESS_GRANTED,
        actor=ACTOR,
        role=CASHIER_ROLE,
        admission_hash=admission_hash(ADMISSION_NO),
        result=RESULT_OK,
        detail_ref="费用明细!2",
    )
    with pytest.raises(PermissionError):
        ledger.export_csv(department="财务科", actor=ACTOR)

    denied = ledger.events(action=ACTION_EXPORT_DENIED)
    assert len(denied) == 1
    assert denied[0]["role"] == "财务科"
    assert ledger.count(action=ACTION_EXPORT_GRANTED) == 0
    assert ledger.denied_events()  # 汇总口径里能一眼看到被拒事件


def test_denied_events_collects_every_denial_kind(ledger: AuditLedger) -> None:
    """denied_events 把越界 / 访问被拒 / 导出被拒 / 写回被拒一并汇总。"""
    ledger.record(
        action=ACTION_POLICY_DENIED,
        actor=ACTOR,
        role=CASHIER_ROLE,
        admission_hash=admission_hash(ADMISSION_NO),
        result=ErrorCode.POLICY_VIOLATION,
        detail_ref="科室范围:泌尿外科",
    )
    ledger.record_denied(admission_no=ADMISSION_NO, actor=ACTOR, role=CASHIER_ROLE)
    ledger.record(
        action="writeback_rejected",
        actor=LEADER,
        role=LEADER_ROLE,
        admission_hash=admission_hash(ADMISSION_NO),
        result=ErrorCode.WRITEBACK_NOT_ALLOWED,
        detail_ref="费用明细!2",
    )
    assert len(ledger.denied_events()) == 3
    summary = ledger.summary()
    assert summary["total"] == 3
    assert summary["denied"] == 3
    assert summary["by_role"][CASHIER_ROLE] == 2


# ---------------------------------------------------------------------------
# ② 审计里查不到明文住院号
# ---------------------------------------------------------------------------


def test_audit_never_contains_plaintext_admission(ledger: AuditLedger) -> None:
    """台账里只有加盐 HMAC，明文住院号一处都查不到。"""
    ledger.record_access(
        admission_no=ADMISSION_NO,
        actor=ACTOR,
        role=CASHIER_ROLE,
        action=ACTION_ACCESS_GRANTED,
        result=RESULT_OK,
        detail_ref="费用明细!2",
    )
    blob = json.dumps(ledger.events(), ensure_ascii=False)
    assert ADMISSION_NO not in blob
    assert "ZY2026" not in blob
    assert ledger.events()[0]["admission_hash"] == admission_hash(ADMISSION_NO)
    assert ledger.events()[0]["admission_hash"] != ADMISSION_NO


def test_record_refuses_plaintext_admission_as_key(ledger: AuditLedger) -> None:
    """把明文住院号当关联键往台账里写 → 直接拦下（硬红线）。"""
    with pytest.raises(PlaintextAdmissionError):
        ledger.record(
            action=ACTION_ACCESS_GRANTED,
            actor=ACTOR,
            role=CASHIER_ROLE,
            admission_hash=ADMISSION_NO,
            result=RESULT_OK,
        )
    assert ledger.count() == 0  # 一条都没写进去


def test_plaintext_detection_does_not_flag_hashes() -> None:
    """识别口径不会把 HMAC 关联键误判成明文。"""
    digest = correlation_key(ADMISSION_NO)
    assert looks_like_plaintext_admission(ADMISSION_NO) is True
    assert looks_like_plaintext_admission(digest) is False
    assert find_plaintext_admissions(f"住院号 {ADMISSION_NO} 已核对") == (ADMISSION_NO,)
    assert find_plaintext_admissions("医嘱 O20260320001 费用明细!2") == ()
    assert ADMISSION_NO not in mask_plaintext_admissions(f"住院号 {ADMISSION_NO}")
    assert "ZY" in admission_prefixes()


def test_correlation_key_changes_with_salt() -> None:
    """换盐即换键 —— 同一住院号在不同部署下不可跨库比对。"""
    assert correlation_key(ADMISSION_NO, "salt-a") != correlation_key(ADMISSION_NO, "salt-b")
    assert correlation_key(ADMISSION_NO) == admission_hash(ADMISSION_NO)


def test_admission_prefixes_are_configurable(monkeypatch) -> None:
    """HIS 的住院号前缀不是 ZY 时可配（否则红线识别会漏）。"""
    monkeypatch.setenv("FEE_ADMISSION_PREFIXES", "IP,ZYH")
    assert admission_prefixes() == ("IP", "ZYH")
    assert looks_like_plaintext_admission("IP20260312001") is True
    assert looks_like_plaintext_admission("ZY20260312001") is False


# ---------------------------------------------------------------------------
# ③ 明文不落盘
# ---------------------------------------------------------------------------


def test_plaintext_admission_never_hits_disk(tmp_path: Path) -> None:
    """落盘的 sqlite 字节里查不到明文住院号。"""
    db_path = tmp_path / "audit.db"
    ledger = AuditLedger(str(db_path))
    ledger.record_access(
        admission_no=ADMISSION_NO,
        actor=ACTOR,
        role=CASHIER_ROLE,
        action=ACTION_ACCESS_GRANTED,
        result=RESULT_OK,
        detail_ref="费用明细!2",
    )
    ledger.record_denied(
        admission_no=OTHER_ADMISSION_NO,
        actor=LEADER,
        role=LEADER_ROLE,
        result=ErrorCode.POLICY_VIOLATION,
        detail_ref="条数上限",
    )
    ledger.close()

    raw = db_path.read_bytes()
    assert ADMISSION_NO.encode("utf-8") not in raw
    assert OTHER_ADMISSION_NO.encode("utf-8") not in raw
    assert admission_hash(ADMISSION_NO).encode("utf-8") in raw


def test_legacy_db_without_role_column_is_migrated(tmp_path: Path) -> None:
    """老库（无 role 列）打开即补列，不丢历史事件。"""
    db_path = tmp_path / "legacy.db"
    connection = sqlite3.connect(str(db_path))
    connection.execute(
        "CREATE TABLE audit_events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, "
        "actor TEXT NOT NULL, action TEXT NOT NULL, admission_hash TEXT NOT NULL, "
        "result TEXT NOT NULL, detail_ref TEXT NOT NULL)"
    )
    connection.execute(
        "INSERT INTO audit_events (ts, actor, action, admission_hash, result, detail_ref) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (at(0), ACTOR, ACTION_POLICY_DENIED, admission_hash(ADMISSION_NO), "X", "费用明细!2"),
    )
    connection.commit()
    connection.close()

    ledger = AuditLedger(str(db_path))
    assert ledger.count() == 1
    assert ledger.events()[0]["role"] == ""
    ledger.record(
        action=ACTION_ACCESS_GRANTED,
        actor=ACTOR,
        role=CASHIER_ROLE,
        admission_hash=admission_hash(ADMISSION_NO),
        result=RESULT_OK,
    )
    assert ledger.events(role=CASHIER_ROLE)[0]["actor"] == ACTOR
    ledger.close()


# ---------------------------------------------------------------------------
# 检索：岗位 / 时间窗 / 住院号哈希
# ---------------------------------------------------------------------------


def test_query_by_role_time_window_and_admission_hash(ledger: AuditLedger) -> None:
    """按岗位 / 时间窗 / 住院号哈希三把尺子都能检索。"""
    ledger.record(
        action=ACTION_ACCESS_GRANTED,
        actor=ACTOR,
        role=CASHIER_ROLE,
        admission_hash=admission_hash(ADMISSION_NO),
        result=RESULT_OK,
        detail_ref="费用明细!2",
        at=at(0),
    )
    ledger.record(
        action=ACTION_ACCESS_GRANTED,
        actor=LEADER,
        role=LEADER_ROLE,
        admission_hash=admission_hash(OTHER_ADMISSION_NO),
        result=RESULT_OK,
        detail_ref="费用明细!5",
        at=at(120),
    )
    ledger.record(
        action=ACTION_POLICY_DENIED,
        actor=ACTOR,
        role=CASHIER_ROLE,
        admission_hash=admission_hash(ADMISSION_NO),
        result=ErrorCode.POLICY_VIOLATION,
        detail_ref="时间窗",
        at=at(240),
    )

    assert ledger.count(role=CASHIER_ROLE) == 2
    assert ledger.count(role=LEADER_ROLE) == 1
    assert ledger.count(admission_hash=admission_hash(ADMISSION_NO)) == 2
    assert ledger.count(admission_hash=admission_hash(OTHER_ADMISSION_NO)) == 1

    window = ledger.events(since=at(60), until=at(180))
    assert [row["actor"] for row in window] == [LEADER]

    assert ledger.count(since=at(200)) == 1
    assert ledger.count(until=at(0)) == 1
    assert len(ledger.events(limit=2)) == 2

    # 时间窗也接受 datetime（不带时区按上海时区算）
    assert ledger.count(since=BASE + timedelta(minutes=60)) == 2


def test_summary_counts_actions_and_roles(ledger: AuditLedger) -> None:
    ledger.record_access(admission_no=ADMISSION_NO, actor=ACTOR, role=CASHIER_ROLE)
    ledger.record_denied(admission_no=ADMISSION_NO, actor=ACTOR, role=CASHIER_ROLE)
    summary = ledger.summary()
    assert summary["total"] == 2
    assert summary["by_action"][ACTION_ACCESS_GRANTED] == 1
    assert summary["by_action"][ACTION_ACCESS_DENIED] == 1
    assert summary["by_role"][CASHIER_ROLE] == 2
    assert summary["denied"] == 1
    assert summary["write_failures"] == 0


# ---------------------------------------------------------------------------
# 掩码导出
# ---------------------------------------------------------------------------


def test_export_masks_correlation_key_and_free_text(ledger: AuditLedger, monkeypatch) -> None:
    """导出物：关联键截断，自由文本里的明文住院号就地掩码。"""
    monkeypatch.setenv("FEE_EXPORT_DEPARTMENTS", "财务科,医保办")
    ledger.record(
        action=ACTION_ACCESS_GRANTED,
        actor=ACTOR,
        role=CASHIER_ROLE,
        admission_hash=admission_hash(ADMISSION_NO),
        result=RESULT_OK,
        detail_ref=f"费用明细!2（家属口述 {ADMISSION_NO}）",
    )
    text = ledger.export_csv(department="财务科", actor=ACTOR)
    assert ADMISSION_NO not in text
    digest = admission_hash(ADMISSION_NO)
    assert digest not in text  # 全量哈希不导出
    assert digest[:EXPORT_HASH_PREFIX] in text
    assert "ZY*********01" in text  # 自由文本里的明文已掩码

    rows = list(csv.DictReader(io.StringIO(text)))
    assert list(rows[0].keys()) == list(EXPORT_COLUMNS)
    assert rows[0]["操作人"] == ACTOR
    assert rows[0]["岗位"] == CASHIER_ROLE
    assert rows[0]["动作"] == ACTION_ACCESS_GRANTED


def test_export_writes_file_and_records_grant(ledger: AuditLedger, tmp_path: Path, monkeypatch) -> None:
    """授权科室导出 → 落盘 CSV，并记一条 export_granted。"""
    monkeypatch.setenv("FEE_EXPORT_DEPARTMENTS", "医保办")
    ledger.record_access(admission_no=ADMISSION_NO, actor=ACTOR, role=CASHIER_ROLE)
    out = tmp_path / "audit.csv"
    text = ledger.export_csv(department="医保办", actor=LEADER, path=out)

    assert out.read_text(encoding="utf-8") == text
    granted = ledger.events(action=ACTION_EXPORT_GRANTED)
    assert len(granted) == 1
    assert granted[0]["role"] == "医保办"
    assert granted[0]["detail_ref"] == "导出 1 条"


def test_export_rows_respect_query_filters(ledger: AuditLedger, monkeypatch) -> None:
    monkeypatch.setenv("FEE_EXPORT_DEPARTMENTS", "财务科")
    ledger.record_access(admission_no=ADMISSION_NO, actor=ACTOR, role=CASHIER_ROLE)
    ledger.record_access(admission_no=OTHER_ADMISSION_NO, actor=LEADER, role=LEADER_ROLE)
    text = ledger.export_csv(department="财务科", actor=LEADER, role=LEADER_ROLE)
    rows = list(csv.DictReader(io.StringIO(text)))
    assert len(rows) == 1
    assert rows[0]["操作人"] == LEADER


# ---------------------------------------------------------------------------
# 写入失败不静默 + 可重试
# ---------------------------------------------------------------------------


def test_write_failure_raises_instead_of_swallowing(tmp_path: Path) -> None:
    """审计写不进去必须报错（库已关闭属确定性失败，不重试）。"""
    ledger = AuditLedger(str(tmp_path / "audit.db"))
    ledger.close()
    with pytest.raises(sqlite3.Error) as excinfo:
        ledger.record(
            action=ACTION_ACCESS_GRANTED,
            actor=ACTOR,
            role=CASHIER_ROLE,
            admission_hash=admission_hash(ADMISSION_NO),
            result=RESULT_OK,
        )
    error = excinfo.value
    assert isinstance(error, AuditWriteError)
    assert error.attempts == 1
    assert error.retryable is False
    assert error.as_dict()["code"] == "AUDIT_WRITE_FAILED"


def test_transient_lock_is_retried_then_raises(monkeypatch, tmp_path: Path) -> None:
    """锁库 / 忙这类瞬时失败：退避重试，耗尽后抛可重试的错。"""
    monkeypatch.setenv("FEE_AUDIT_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("FEE_AUDIT_RETRY_BASE_MS", "0")
    ledger = AuditLedger(str(tmp_path / "audit.db"))

    calls = {"n": 0}
    real_execute = ledger._execute

    def flaky(sql, params=()):
        if sql.startswith("INSERT"):
            calls["n"] += 1
            raise sqlite3.OperationalError("database is locked")
        return real_execute(sql, params)

    monkeypatch.setattr(ledger, "_execute", flaky)
    with pytest.raises(AuditWriteError) as excinfo:
        ledger.record(
            action=ACTION_ACCESS_GRANTED,
            actor=ACTOR,
            role=CASHIER_ROLE,
            admission_hash=admission_hash(ADMISSION_NO),
            result=RESULT_OK,
        )
    assert calls["n"] == 3
    assert excinfo.value.attempts == 3
    assert excinfo.value.retryable is True
    assert ledger.retries == 2
    assert ledger.write_failures == 3


def test_transient_lock_recovers_on_retry(monkeypatch, tmp_path: Path) -> None:
    """第一次锁库、第二次成功 → 只写一条，不重复入库。"""
    monkeypatch.setenv("FEE_AUDIT_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("FEE_AUDIT_RETRY_BASE_MS", "0")
    ledger = AuditLedger(str(tmp_path / "audit.db"))

    calls = {"n": 0}
    real_execute = ledger._execute

    def flaky(sql, params=()):
        if sql.startswith("INSERT"):
            calls["n"] += 1
            if calls["n"] == 1:
                raise sqlite3.OperationalError("database is locked")
        return real_execute(sql, params)

    monkeypatch.setattr(ledger, "_execute", flaky)
    ledger.record(
        action=ACTION_ACCESS_GRANTED,
        actor=ACTOR,
        role=CASHIER_ROLE,
        admission_hash=admission_hash(ADMISSION_NO),
        result=RESULT_OK,
    )
    assert calls["n"] == 2
    assert ledger.count() == 1
    assert ledger.retries == 1


def test_retry_attempts_are_configurable(monkeypatch, tmp_path: Path) -> None:
    """重试次数可配；非法值回退默认，不抛异常。"""
    from inpatient_fee_explain.audit.ledger import _max_attempts, _retry_base_ms

    monkeypatch.setenv("FEE_AUDIT_MAX_ATTEMPTS", "5")
    assert _max_attempts() == 5
    monkeypatch.setenv("FEE_AUDIT_MAX_ATTEMPTS", "abc")
    assert _max_attempts() == 3
    monkeypatch.setenv("FEE_AUDIT_RETRY_BASE_MS", "not-a-number")
    assert _retry_base_ms() == 20


def test_new_error_codes_are_registered() -> None:
    """新增错误码登记进统一码表（业务层只认码，不认异常文本）。"""
    for code in (ErrorCode.AUDIT_WRITE_FAILED, ErrorCode.PLAINTEXT_ADMISSION):
        assert code in ERROR_SPECS
        assert ERROR_SPECS[code].remedy
    assert ERROR_SPECS[ErrorCode.AUDIT_WRITE_FAILED].retryable is True
    assert ERROR_SPECS[ErrorCode.PLAINTEXT_ADMISSION].retryable is False
