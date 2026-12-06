"""岗位策略强制执行（任务 35）。

这一层守的是**「谁能看到什么」**：收费窗口前站着的人能查哪些科室、一次能查
多少条、能查多早的数据 —— 这些不该靠人自觉。

参考产品在这一层给的是**声明**：`DataAccessPolicy` 里写着
``allowed_collections`` / ``denied_collections`` / ``max_results_per_query`` /
``require_audit`` / ``require_identity``（``agentmesh/query_engine.py`` L23-L32），
可查询路径 ``_query``（L126-L182）**只校验身份是否可信**，压根没读这些字段。
本产品把它改成**真的强制**，断言主线四条：

* **四类越界各被拒**：科室越界 / 条数超限 / 时间窗越界 / 缺策略文件；
* **拒绝就是拒绝出数**：越界时**不返回截断后的半截结果** —— 半截结果会被
  收费员当成完整结果讲给家属，比查不到更糟；
* **被拒绝的访问也记审计**：审计台账里有一条 ``policy_denied``，且**查不到
  明文住院号**；
* **策略文件读不到 → 默认拒绝全部查询**，不是「读不到就放行」。

另有一条真实调用点的断言：归因会话跑五步之前先过策略闸门，越界时**一步都
不跑**，会话库里不留半截结果。

源机制对照（adapt）：参考实现声明的 5 个字段逐个对着一条越界用例，
确认「声明了的必须被执行」，而不是只写在数据类里好看。
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from inpatient_fee_explain.adapters.base import (  # noqa: E402
    ERROR_SPECS,
    ErrorCode,
    error_spec,
)
from inpatient_fee_explain.adapters.dropfile import read_sample_workbook  # noqa: E402
from inpatient_fee_explain.audit.hmac import admission_hash  # noqa: E402
from inpatient_fee_explain.audit.ledger import (  # noqa: E402
    ACTION_POLICY_DENIED,
    AuditLedger,
)
from inpatient_fee_explain.audit.policy import (  # noqa: E402
    ALL_DEPTS,
    BASELINE_FILE,
    DEFAULT_MAX_RESULTS,
    OP_ATTRIBUTION,
    OP_EXPORT,
    OP_REFUND_APPLY,
    POLICY_FILE_ENV,
    VIOLATION_ADMISSION,
    VIOLATION_AUDIT,
    VIOLATION_COUNT,
    VIOLATION_DEPT,
    VIOLATION_OPERATION,
    VIOLATION_POLICY_UNAVAILABLE,
    VIOLATION_ROLE,
    VIOLATION_WINDOW,
    PolicyDeniedError,
    PolicyGate,
    PolicyRequest,
    PolicySet,
    RolePolicy,
    load_policy_set,
)
from inpatient_fee_explain.workflow.session import (  # noqa: E402
    STEP_SEQUENCE,
    AttributionSession,
    WorkflowStore,
)
from inpatient_fee_explain.workflow.steps import AttributionData  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "admission_A.xlsx"
ADMISSION_NO = "ZY20260312001"

#: 基准时刻（测试里固定住，免得「今天」跑动导致越界判定漂移）
NOW = datetime(2026, 3, 20, 10, 0, tzinfo=__import__("zoneinfo").ZoneInfo("Asia/Shanghai"))


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


def make_policy(
    role: str = "住院收费处收费员",
    *,
    allowed_depts=("呼吸内科", "检验科", "泌尿外科"),
    denied_depts=(),
    max_results: int = 100,
    lookback_days: int = 0,
    window_start: str = "",
    window_end: str = "",
    allowed_operations=(OP_ATTRIBUTION,),
    admission_no_pattern: str = r"^ZY[0-9]{6,12}$",
    require_audit: bool = True,
) -> PolicySet:
    """造一份只含一个岗位的策略表。"""
    policy = RolePolicy(
        role=role,
        allowed_depts=tuple(allowed_depts),
        denied_depts=tuple(denied_depts),
        max_results=max_results,
        lookback_days=lookback_days,
        window_start=window_start,
        window_end=window_end,
        allowed_operations=tuple(allowed_operations),
        admission_no_pattern=admission_no_pattern,
        require_audit=require_audit,
    )
    return PolicySet(version="test", roles={role: policy}, source="test")


def make_request(**kwargs) -> PolicyRequest:
    """一次在范围内的查询请求（各用例只改自己关心的那一项）。"""
    payload = {
        "role": "住院收费处收费员",
        "operation": OP_ATTRIBUTION,
        "admission_no": ADMISSION_NO,
        "actor": "收费员张三",
        "dept": "呼吸内科",
        "depts": ("呼吸内科",),
        "occurred_at": NOW - timedelta(days=1),
        "result_count": 3,
        "now": NOW,
    }
    payload.update(kwargs)
    return PolicyRequest(**payload)


@pytest.fixture()
def ledger() -> AuditLedger:
    return AuditLedger(":memory:")


@pytest.fixture()
def bundle():
    """真实形态的投递文件（费用明细 / 医嘱 / 护理执行三个 sheet）。"""
    return read_sample_workbook(FIXTURE)


@pytest.fixture()
def data(bundle) -> AttributionData:
    """一次归因需要的输入（10 条费用行，涉及 呼吸内科 / 检验科 / 泌尿外科）。"""
    return AttributionData(
        admission_no=ADMISSION_NO,
        fee_lines=list(bundle.fee_lines),
        orders=list(bundle.orders),
        executions=list(bundle.executions),
        notes=list(bundle.notes),
        admission=None,
    )


# ---------------------------------------------------------------------------
# 一 · 策略表加载与安全默认
# ---------------------------------------------------------------------------


def test_baseline_policy_file_is_readable_and_narrow():
    """随包基线策略表读得出来，且每个岗位的口径都写明（不放宽成默认全开）。"""
    policies = load_policy_set()
    assert policies.available is True
    assert policies.deny_all is False
    assert policies.roles, "基线策略表里一个岗位都没有"
    for name, policy in policies.roles.items():
        assert policy.allowed_depts, f"岗位 {name} 没写可查科室"
        assert policy.max_results > 0, f"岗位 {name} 的条数上限必须为正"
        assert policy.allowed_operations, f"岗位 {name} 没写允许操作"


def test_default_max_results_matches_source_implementation():
    """源实现 ``DataAccessPolicy.max_results_per_query`` 默认 100 —— 沿用同一个数。

    参考实现只声明不执行；本产品把它落成**真会拦**的上限。
    """
    assert DEFAULT_MAX_RESULTS == 100
    policy = RolePolicy(role="x")
    assert policy.max_results == DEFAULT_MAX_RESULTS


def test_missing_policy_file_denies_every_query(monkeypatch, tmp_path):
    """策略文件读不到 → **默认拒绝全部查询**，不是放行。"""
    monkeypatch.setenv(POLICY_FILE_ENV, str(tmp_path / "不存在.json"))
    policies = load_policy_set()
    assert policies.deny_all is True
    assert policies.available is False
    assert policies.reason

    gate = PolicyGate(policies, AuditLedger(":memory:"))
    decision = gate.check(make_request())
    assert decision.allowed is False
    assert decision.code == ErrorCode.POLICY_UNAVAILABLE
    assert decision.violation == VIOLATION_POLICY_UNAVAILABLE


def test_broken_policy_file_denies_every_query(tmp_path):
    """策略表不是合法 JSON → 同样按安全默认拒绝（不猜语义、不放行）。"""
    bad = tmp_path / "policy.json"
    bad.write_text("{ 这不是 JSON", encoding="utf-8")
    policies = load_policy_set(bad)
    assert policies.deny_all is True
    assert policies.available is False


def test_policy_env_var_is_honoured(monkeypatch, tmp_path):
    """环境变量 ``FEE_POLICY_FILE`` 指向的文件生效（不是只读随包基线）。"""
    target = tmp_path / "policy.json"
    target.write_text(
        json.dumps(
            {
                "version": "t",
                "roles": {
                    "财务科": {
                        "allowed_depts": [ALL_DEPTS],
                        "max_results": 999,
                        "allowed_operations": ["attribution"],
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(POLICY_FILE_ENV, str(target))
    policies = load_policy_set()
    assert policies.source == str(target)
    assert policies.role("财务科") is not None
    assert policies.role("财务科").max_results == 999


# ---------------------------------------------------------------------------
# 二 · 四类越界：拒绝出数，且不截断
# ---------------------------------------------------------------------------


def test_dept_out_of_scope_is_denied(ledger):
    """科室越界 → 拒绝出数，并记一条拒绝审计。"""
    gate = PolicyGate(make_policy(allowed_depts=("呼吸内科",)), ledger)
    decision = gate.check(make_request(depts=("泌尿外科",)))
    assert decision.allowed is False
    assert decision.code == ErrorCode.POLICY_VIOLATION
    assert decision.violation == VIOLATION_DEPT
    assert "泌尿外科" in decision.reason

    with pytest.raises(PolicyDeniedError) as excinfo:
        gate.enforce(make_request(depts=("泌尿外科",)))
    assert excinfo.value.code == ErrorCode.POLICY_VIOLATION
    assert excinfo.value.violation == VIOLATION_DEPT

    events = ledger.events(action=ACTION_POLICY_DENIED)
    assert len(events) == 1
    assert events[0]["result"] == ErrorCode.POLICY_VIOLATION


def test_result_count_over_limit_is_denied_not_truncated(ledger):
    """条数超限 → **按原样拒绝**，不返回截断后的半截结果。"""
    gate = PolicyGate(make_policy(max_results=2), ledger)
    items = [{"fee_line_id": f"F{index}"} for index in range(5)]
    with pytest.raises(PolicyDeniedError) as excinfo:
        gate.enforce_items(make_request(result_count=99), items)
    assert excinfo.value.code == ErrorCode.POLICY_VIOLATION
    assert excinfo.value.violation == VIOLATION_COUNT
    assert excinfo.value.decision.limit == 2
    assert excinfo.value.decision.actual == 5  # 按**真实条数**重算，不看调用方报的数

    events = ledger.events(action=ACTION_POLICY_DENIED)
    assert len(events) == 1


def test_time_window_out_of_scope_is_denied(ledger):
    """时间窗越界（数据太老）→ 拒绝出数。"""
    gate = PolicyGate(make_policy(lookback_days=30), ledger)
    old = NOW - timedelta(days=200)
    decision = gate.check(make_request(occurred_at=old))
    assert decision.allowed is False
    assert decision.violation == VIOLATION_WINDOW
    assert decision.code == ErrorCode.POLICY_VIOLATION
    assert ledger.count(action=ACTION_POLICY_DENIED) == 0  # check() 不留痕，enforce() 才留


def test_fixed_window_boundaries_are_enforced(ledger):
    """固定时间窗的起点与终点都拦。"""
    gate = PolicyGate(
        make_policy(window_start="2026-01-01", window_end="2026-03-31"), ledger
    )
    too_early = gate.check(
        make_request(occurred_at=datetime(2025, 12, 31, 9, 0, tzinfo=NOW.tzinfo))
    )
    assert too_early.allowed is False
    assert too_early.violation == VIOLATION_WINDOW

    too_late = gate.check(
        make_request(
            since=datetime(2026, 1, 5, 9, 0, tzinfo=NOW.tzinfo),
            until=datetime(2026, 6, 1, 9, 0, tzinfo=NOW.tzinfo),
        )
    )
    assert too_late.allowed is False
    assert too_late.violation == VIOLATION_WINDOW


def test_admission_no_format_is_validated(ledger):
    """住院号格式不符 → 拒绝出数。"""
    gate = PolicyGate(make_policy(admission_no_pattern=r"^ZY[0-9]{8}$"), ledger)
    decision = gate.check(make_request(admission_no="ABC-123"))
    assert decision.allowed is False
    assert decision.violation == VIOLATION_ADMISSION
    assert decision.code == ErrorCode.POLICY_VIOLATION


def test_unknown_role_and_forbidden_operation_are_denied(ledger):
    """岗位不在策略表 / 操作不在允许清单 → 都拒绝。"""
    gate = PolicyGate(make_policy(), ledger)
    unknown = gate.check(make_request(role="实习生"))
    assert unknown.allowed is False
    assert unknown.violation == VIOLATION_ROLE

    forbidden = gate.check(make_request(operation=OP_REFUND_APPLY))
    assert forbidden.allowed is False
    assert forbidden.violation == VIOLATION_OPERATION


def test_denied_collections_win_over_allowed(ledger):
    """禁查科室优先于可查科室（参考实现的 denied 语义，本产品真的执行）。"""
    gate = PolicyGate(
        make_policy(allowed_depts=(ALL_DEPTS,), denied_depts=("检验科",)), ledger
    )
    decision = gate.check(make_request(depts=("检验科",)))
    assert decision.allowed is False
    assert decision.violation == VIOLATION_DEPT


# ---------------------------------------------------------------------------
# 三 · 审计：被拒绝的访问也记，且查不到明文住院号
# ---------------------------------------------------------------------------


def test_denied_request_is_audited_without_plaintext_admission(ledger, tmp_path):
    """拒绝事件入库；台账落盘字节里查不到明文住院号。"""
    db_path = tmp_path / "audit.sqlite3"
    ledger = AuditLedger(str(db_path))
    gate = PolicyGate(make_policy(allowed_depts=("呼吸内科",)), ledger)
    with pytest.raises(PolicyDeniedError):
        gate.enforce(make_request(depts=("泌尿外科",)))

    events = ledger.events(action=ACTION_POLICY_DENIED)
    assert len(events) == 1
    event = events[0]
    assert event["actor"] == "收费员张三"
    assert event["admission_hash"] == admission_hash(ADMISSION_NO)
    assert ADMISSION_NO not in event["admission_hash"]
    assert VIOLATION_DEPT in event["detail_ref"]

    raw = db_path.read_bytes()
    assert ADMISSION_NO.encode("utf-8") not in raw


def test_allowed_request_leaves_no_denial_record(ledger):
    """放行的请求不记拒绝事件（台账里只留拒绝与后续业务事件）。"""
    gate = PolicyGate(make_policy(), ledger)
    decision = gate.enforce(make_request())
    assert decision.allowed is True
    assert ledger.count(action=ACTION_POLICY_DENIED) == 0


def test_missing_audit_ledger_denies_when_audit_is_required():
    """岗位要求强制审计而台账不可用 → 拒绝出数（审计断了就当没写成功）。"""
    gate = PolicyGate(make_policy(require_audit=True), ledger=None)
    decision = gate.check(make_request())
    assert decision.allowed is False
    assert decision.code == ErrorCode.POLICY_UNAVAILABLE
    assert decision.violation == VIOLATION_AUDIT


def test_policy_error_codes_are_registered():
    """两个策略错误码都登记进码表，带中文定性与处置提示，且不可重试。"""
    for code in (ErrorCode.POLICY_VIOLATION, ErrorCode.POLICY_UNAVAILABLE):
        assert code in ERROR_SPECS
        spec = error_spec(code)
        assert spec.retryable is False
        assert spec.title
        assert spec.remedy


# ---------------------------------------------------------------------------
# 四 · 真实调用点：归因会话跑五步之前先过闸门
# ---------------------------------------------------------------------------


def test_session_run_rejects_out_of_scope_query(data, ledger):
    """越界时**一步都不跑**，会话库里不留半截结果。"""
    store = WorkflowStore(":memory:")
    gate = PolicyGate(make_policy(allowed_depts=("心内科",)), ledger)
    session = AttributionSession.create(
        store,
        admission_no=ADMISSION_NO,
        actor="收费员张三",
        policy=gate,
        role="住院收费处收费员",
    )
    with pytest.raises(PolicyDeniedError) as excinfo:
        session.run(data)
    assert excinfo.value.code == ErrorCode.POLICY_VIOLATION
    assert store.load_steps(session.record.session_id) == []
    assert ledger.count(action=ACTION_POLICY_DENIED) == 1
    store.close()


def test_session_run_passes_when_within_scope(data, ledger):
    """在范围内照常跑完五步（策略不是摆设）。"""
    store = WorkflowStore(":memory:")
    gate = PolicyGate(make_policy(), ledger)
    session = AttributionSession.create(
        store,
        admission_no=ADMISSION_NO,
        actor="收费员张三",
        policy=gate,
        role="住院收费处收费员",
    )
    result = session.run(data)
    assert len(result.steps) == len(STEP_SEQUENCE)
    assert len(store.load_steps(session.record.session_id)) == len(STEP_SEQUENCE)
    assert ledger.count(action=ACTION_POLICY_DENIED) == 0
    store.close()


def test_session_without_gate_is_not_blocked(data):
    """没接闸门（内部回放 / 运维通道）不拦 —— 闸门是显式接上的。"""
    store = WorkflowStore(":memory:")
    session = AttributionSession.create(
        store, admission_no=ADMISSION_NO, actor="运维", role="信息科运维"
    )
    result = session.run(data)
    assert len(result.steps) == len(STEP_SEQUENCE)
    store.close()


# ---------------------------------------------------------------------------
# 五 · 源机制对照：参考实现「声明未强制」的字段，逐个确认本产品会执行
# ---------------------------------------------------------------------------


def test_source_declared_policy_fields_are_all_enforced(ledger):
    """参考实现 ``DataAccessPolicy`` 声明的每个字段，本产品都有对应的越界用例。

    源实现声明了却不执行（``_query`` 只查身份）；本产品逐条落地：

    * ``allowed_collections`` → 可查科室范围；
    * ``denied_collections`` → 禁查科室；
    * ``max_results_per_query`` → 单次结果条数上限；
    * ``require_audit`` → 审计不可用即拒绝；
    * ``require_identity`` → 岗位不在策略表即拒绝（身份 = 岗位 + 策略表条目）。
    """
    gate = PolicyGate(make_policy(allowed_depts=("呼吸内科",)), ledger)

    allowed_scope = gate.check(make_request(depts=("呼吸内科",)))
    assert allowed_scope.allowed is True

    denied_scope = gate.check(make_request(depts=("泌尿外科",)))
    assert denied_scope.allowed is False

    denied_list = PolicyGate(
        make_policy(allowed_depts=(ALL_DEPTS,), denied_depts=("检验科",)), ledger
    ).check(make_request(depts=("检验科",)))
    assert denied_list.allowed is False

    over_limit = PolicyGate(make_policy(max_results=1), ledger).check(
        make_request(result_count=2)
    )
    assert over_limit.allowed is False

    no_audit = PolicyGate(make_policy(require_audit=True), None).check(make_request())
    assert no_audit.allowed is False

    no_identity = gate.check(make_request(role=""))
    assert no_identity.allowed is False


def test_wildcard_dept_allows_any_department(ledger):
    """``"*"`` 表示不限科室（信息科运维跨科室查询）。"""
    gate = PolicyGate(make_policy(allowed_depts=(ALL_DEPTS,)), ledger)
    decision = gate.check(make_request(depts=("心血管内科", "血液科")))
    assert decision.allowed is True


def test_export_operation_is_separate_from_refund(ledger):
    """允许操作逐个独立：能导出 ≠ 能退费（退费还得组长授权）。"""
    gate = PolicyGate(make_policy(allowed_operations=(OP_ATTRIBUTION, OP_EXPORT)), ledger)
    assert gate.check(make_request(operation=OP_EXPORT)).allowed is True
    assert gate.check(make_request(operation=OP_REFUND_APPLY)).allowed is False
