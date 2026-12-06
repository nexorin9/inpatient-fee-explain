"""五步归因会话状态机的验收测试。

覆盖任务书要求的三组断言 + 跨重启恢复：

1. **五步顺序与状态推进** —— 五步按「绑定 → 执行匹配 → 片段召回 → 勾稽内涵
   → 退费建议」的固定顺序跑完，每步有状态迁移，每步的结果落库，依据卡的
   四项依据都带 HIS 行号；
2. **单步异常不中断** —— 某一步抛异常或返回结构不符时，**其余步骤照常产出**，
   失败的步标出来、后续步标降级，会话状态落 ``partial``；
3. **并发互斥** —— 同一住院号同时只允许一次归因在跑，第二个请求**直接被拒**
   （不排队等死），换个住院号则互不影响；
4. **跨重启可恢复** —— 会话状态落 SQLite，服务重启后按会话号恢复，
   已成功的步**可重入**（复用上次结果，不重算）。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from inpatient_fee_explain.adapters.dropfile import read_sample_workbook
from inpatient_fee_explain.audit.hmac import admission_hash
from inpatient_fee_explain.index.bm25 import Bm25Recall
from inpatient_fee_explain.index.recall_category import CategoryRecall
from inpatient_fee_explain.index.recall_exact import ExactKeyRecall
from inpatient_fee_explain.index.store import IndexStore
from inpatient_fee_explain.workflow.session import (
    SESSION_COMPLETED,
    SESSION_PARTIAL,
    STEP_FAILED,
    STEP_SUCCEEDED,
    AttributionSession,
    SessionConflictError,
    WorkflowStore,
)
from inpatient_fee_explain.workflow.steps import (
    STEP_BIND,
    STEP_EXECUTION,
    STEP_RECONCILE,
    STEP_REFUND,
    STEP_SEQUENCE,
    STEP_SNIPPET,
    TOOL_BIND,
    TOOL_EXECUTION,
    TOOL_REFUND,
    TOOL_RECONCILE,
    TOOL_SNIPPET,
    AttributionData,
    build_default_catalog,
)
from inpatient_fee_explain.workflow.tools import (
    ERR_TOOL_NOT_FOUND,
    ERR_TOOL_SHAPE_MISMATCH,
    RESERVED_TOOL_NAMES,
    DuplicateToolError,
    ReservedToolNameError,
    ToolCatalog,
    ToolShapeError,
)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "admission_A.xlsx"
ADMISSION_NO = "ZY20260312001"


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture()
def bundle():
    """真实形态的投递文件（费用明细 / 医嘱 / 护理执行三个 sheet，含脏行）。"""
    return read_sample_workbook(FIXTURE)


@pytest.fixture()
def data(bundle):
    """一次归因需要的输入。"""
    return AttributionData(
        admission_no=ADMISSION_NO,
        fee_lines=list(bundle.fee_lines),
        orders=list(bundle.orders),
        executions=list(bundle.executions),
        notes=list(bundle.notes),
        admission=None,
    )


@pytest.fixture()
def recalled_data(bundle, tmp_path):
    """接入三路召回通道的输入（索引从真实投递文件建起来）。"""
    store = IndexStore(str(tmp_path / "index.sqlite3"))
    store.write(bundle.entities, source="fixture")
    channels = [ExactKeyRecall(store), Bm25Recall(store), CategoryRecall(store)]
    yield AttributionData(
        admission_no=ADMISSION_NO,
        fee_lines=list(bundle.fee_lines),
        orders=list(bundle.orders),
        executions=list(bundle.executions),
        notes=list(bundle.notes),
        admission=None,
        recall_channels=channels,
    )
    store.close()


# ---------------------------------------------------------------------------
# 一 · 工具目录：保留名 / 重名 / 形状 / 单步异常
# ---------------------------------------------------------------------------


def test_catalog_rejects_reserved_tool_names():
    """保留名直接拒注册 —— 会话框架自己要用这些词。"""
    catalog = ToolCatalog()
    for name in sorted(RESERVED_TOOL_NAMES):
        with pytest.raises(ReservedToolNameError) as excinfo:
            catalog.register_tool(name, "绑定", lambda payload: {"summary": "x"})
        assert name in str(excinfo.value)


def test_catalog_rejects_duplicate_tool_names():
    """同一个名字注册两次 → 后注册的会顶掉先注册的，不能放行。"""
    catalog = ToolCatalog()
    catalog.register_tool("demo_tool", "绑定", lambda payload: {"summary": "x"})
    with pytest.raises(DuplicateToolError):
        catalog.register_tool("demo_tool", "绑定", lambda payload: {"summary": "y"})


def test_catalog_rejects_tool_returning_wrong_shape():
    """返回结构不符的工具在目录里就被挑出来，不给跑到那一步才炸。"""
    catalog = ToolCatalog()
    catalog.register_tool(
        "bad_shape", "绑定", lambda payload: {"summary": "少字段"}, required_fields=("items",)
    )
    outcome = catalog.run("bad_shape", {})
    assert outcome.is_error is True
    assert outcome.error_type == ERR_TOOL_SHAPE_MISMATCH
    assert "items" in outcome.error_message


def test_catalog_rejects_tool_returning_non_mapping():
    """返回的不是字典 → 形状错误。"""
    catalog = ToolCatalog()
    catalog.register_tool("bad_type", "绑定", lambda payload: ["不是字典"])
    outcome = catalog.run("bad_type", {})
    assert outcome.is_error is True
    assert outcome.error_type == ERR_TOOL_SHAPE_MISMATCH


def test_catalog_converts_tool_exception_into_error_output():
    """工具内抛异常 → 转成 is_error 的结果，不往上抛（源实现同语义）。"""
    catalog = ToolCatalog()

    def boom(payload):
        raise RuntimeError("召回通道炸了")

    catalog.register_tool("boom_tool", "片段召回", boom)
    outcome = catalog.run("boom_tool", {})
    assert outcome.is_error is True
    assert outcome.ok is False
    assert outcome.error_type == "RuntimeError"
    assert "召回通道炸了" in outcome.error_message
    assert outcome.content == "召回通道炸了"


def test_catalog_unknown_tool_is_reported_not_raised():
    """按名字找不到工具 → 错误输出，不抛。"""
    catalog = ToolCatalog()
    outcome = catalog.run("never_registered", {})
    assert outcome.is_error is True
    assert outcome.error_type == ERR_TOOL_NOT_FOUND


def test_default_catalog_has_five_steps_in_order():
    """默认目录：五步齐全、顺序固定。"""
    catalog = build_default_catalog()
    assert catalog.steps() == list(STEP_SEQUENCE)
    assert catalog.names() == [
        TOOL_BIND,
        TOOL_EXECUTION,
        TOOL_SNIPPET,
        TOOL_RECONCILE,
        TOOL_REFUND,
    ]


# ---------------------------------------------------------------------------
# 二 · 五步顺序与状态推进
# ---------------------------------------------------------------------------


def test_five_steps_run_in_fixed_order(tmp_path, data):
    """五步按固定顺序跑完，每步状态推进到 succeeded，会话状态 completed。"""
    store = WorkflowStore(str(tmp_path / "session.sqlite3"))
    session = AttributionSession.create(store, admission_no=ADMISSION_NO, actor="收费员张三")
    result = session.run(data)

    assert [item.step for item in result.steps] == list(STEP_SEQUENCE)
    assert all(item.status == STEP_SUCCEEDED for item in result.steps)
    assert all(item.ok for item in result.steps)
    assert result.status == SESSION_COMPLETED
    assert result.failed_steps == []
    store.close()


def test_each_step_persists_its_result(tmp_path, data):
    """每一步的结果都落库（跨重启要靠它）。"""
    store = WorkflowStore(str(tmp_path / "session.sqlite3"))
    session = AttributionSession.create(store, admission_no=ADMISSION_NO, actor="收费员张三")
    session.run(data)

    records = store.load_steps(session.record.session_id)
    assert [record.step for record in records] == list(STEP_SEQUENCE)
    for record in records:
        assert record.status == STEP_SUCCEEDED
        assert record.summary
        json.dumps(record.result, ensure_ascii=False)  # 必须可 JSON 序列化
    store.close()


def test_bind_step_produces_bound_and_ambiguous_counts(tmp_path, data):
    """第一步的结论定性：已绑定 / 歧义待指定 / 拒判，条数对得上。"""
    store = WorkflowStore(str(tmp_path / "session.sqlite3"))
    session = AttributionSession.create(store, admission_no=ADMISSION_NO)
    result = session.run(data)

    bind = result.step(STEP_BIND)
    assert bind is not None
    counts = bind.result["counts"]
    assert counts["bound"] == 9
    assert counts["ambiguous"] == 1
    assert counts["rejected"] == 0
    assert len(bind.result["items"]) == 10
    store.close()


def test_execution_step_resolves_execution_evidence(tmp_path, data):
    """第二步给出执行时间 / 执行人 / 执行科室，每项带 HIS 行号。"""
    store = WorkflowStore(str(tmp_path / "session.sqlite3"))
    session = AttributionSession.create(store, admission_no=ADMISSION_NO)
    result = session.run(data)

    execution = result.step(STEP_EXECUTION)
    assert execution is not None
    items = execution.result["items"]
    assert len(items) == 10
    matched = [item for item in items if item["status"] == "已匹配"]
    assert matched, "至少应有一条匹配到护理执行记录"
    first = matched[0]
    assert first["exec_time"]
    assert first["execution_source_row_ref"].startswith("护理执行!")
    assert first["order_source_row_ref"].startswith("医嘱!")
    assert first["fee_source_row_ref"].startswith("费用明细!")
    store.close()


def test_snippet_step_uses_recall_channels(tmp_path, recalled_data):
    """第三步走三路召回 + fan-in 融合，每条片段带出处。"""
    store = WorkflowStore(str(tmp_path / "session.sqlite3"))
    session = AttributionSession.create(store, admission_no=ADMISSION_NO)
    result = session.run(recalled_data)

    snippet = result.step(STEP_SNIPPET)
    assert snippet is not None
    assert snippet.result["total_channels"] == 3
    assert snippet.result["label"].startswith("基于 ")
    snippets = [
        item
        for entry in snippet.result["items"]
        for item in entry["snippets"]
    ]
    assert snippets, "接了召回通道就应召回得到片段"
    for item in snippets:
        assert item["source_row_ref"]
    store.close()


def test_snippet_step_says_so_when_no_recall_channel(tmp_path, data):
    """没接召回通道就明说「未接入召回通道」，不拿别的东西凑数。"""
    store = WorkflowStore(str(tmp_path / "session.sqlite3"))
    session = AttributionSession.create(store, admission_no=ADMISSION_NO)
    result = session.run(data)

    snippet = result.step(STEP_SNIPPET)
    assert snippet is not None
    assert snippet.result["label"] == "未接入召回通道"
    assert snippet.result["degraded"] is True
    store.close()


def test_reconcile_step_runs_medical_insurance_operators(tmp_path, data):
    """第四步跑医保算子：判定带依据（文件 + 文号 + 条款）与出处。"""
    store = WorkflowStore(str(tmp_path / "session.sqlite3"))
    session = AttributionSession.create(store, admission_no=ADMISSION_NO)
    result = session.run(data)

    reconcile = result.step(STEP_RECONCILE)
    assert reconcile is not None
    items = reconcile.result["items"]
    rule_ids = {item["rule_id"] for item in items}
    assert {"R1", "R2", "R5", "R3", "R4"} <= rule_ids
    for item in items:
        evidence = item.get("evidence") or {}
        assert evidence.get("文件"), f"{item['rule_id']} 的依据要带文件"
        assert evidence.get("文号"), f"{item['rule_id']} 的依据要带文号"
        assert evidence.get("条款"), f"{item['rule_id']} 的依据要带条款"
    assert reconcile.result["category_rows"], "14 类归集口径行也要给出来"
    store.close()


def test_refund_step_only_suggests_and_never_writes_back(tmp_path, data):
    """第五步只给建议，不动资金状态。"""
    store = WorkflowStore(str(tmp_path / "session.sqlite3"))
    session = AttributionSession.create(store, admission_no=ADMISSION_NO)
    result = session.run(data)

    refund = result.step(STEP_REFUND)
    assert refund is not None
    counts = refund.result["counts"]
    assert sum(counts.values()) == 10
    assert set(counts) == {"suggest_refund", "keep", "manual_review"}
    for item in refund.result["items"]:
        assert item["recommendation_label"] in {"建议退费", "建议保留", "需人工核实"}
    store.close()


def test_evidence_card_carries_four_sources_with_row_refs(tmp_path, data):
    """依据卡：对应医嘱 / 执行时间 / 执行人 / 病历片段，每项都带 HIS 行号。"""
    store = WorkflowStore(str(tmp_path / "session.sqlite3"))
    session = AttributionSession.create(store, admission_no=ADMISSION_NO)
    session.run(data)

    card = session.evidence_card()
    assert card["cards"], "依据卡不能是空的"
    bound_cards = [
        item
        for item in card["cards"]
        if item["verdict"] == "bound" and item["basis"]["execution"]["ref"]
    ]
    assert bound_cards
    for item in bound_cards:
        assert item["basis"]["order"]["ref"].startswith("医嘱!")
        assert item["basis"]["execution"]["ref"].startswith("护理执行!")
        assert item["fee_source_row_ref"].startswith("费用明细!")
    store.close()


def test_session_state_snapshot_is_json_safe(tmp_path, data):
    """会话快照可 JSON 序列化，且不含明文住院号。"""
    store = WorkflowStore(str(tmp_path / "session.sqlite3"))
    session = AttributionSession.create(store, admission_no=ADMISSION_NO)
    session.run(data)

    snapshot = session.state()
    text = json.dumps(snapshot, ensure_ascii=False)
    assert ADMISSION_NO not in text
    assert admission_hash(ADMISSION_NO) in text
    store.close()


# ---------------------------------------------------------------------------
# 三 · 单步异常不中断
# ---------------------------------------------------------------------------


def test_step_exception_does_not_stop_the_other_steps(tmp_path, data):
    """某一步抛异常 → 该步失败，其余步骤照常产出，会话状态 partial。"""

    def boom(payload):
        raise RuntimeError("片段召回通道炸了")

    catalog = build_default_catalog(overrides={STEP_SNIPPET: boom})
    store = WorkflowStore(str(tmp_path / "session.sqlite3"))
    session = AttributionSession.create(store, admission_no=ADMISSION_NO, catalog=catalog)
    result = session.run(data)

    statuses = {item.step: item for item in result.steps}
    assert statuses[STEP_SNIPPET].status == STEP_FAILED
    assert statuses[STEP_SNIPPET].is_error is True
    assert statuses[STEP_SNIPPET].error_type == "RuntimeError"
    assert "片段召回通道炸了" in statuses[STEP_SNIPPET].error_message

    # 其余四步照常产出
    for step in (STEP_BIND, STEP_EXECUTION, STEP_RECONCILE, STEP_REFUND):
        assert statuses[step].status == STEP_SUCCEEDED, f"{step} 不该被中断"

    assert result.status == SESSION_PARTIAL
    assert result.failed_steps == [STEP_SNIPPET]
    store.close()


def test_step_with_wrong_shape_is_isolated(tmp_path, data):
    """返回结构不符的工具 → 同样是这一步失败，其余步骤不受影响。"""

    def bad_shape(payload):
        return {"summary": "少字段"}

    catalog = build_default_catalog(overrides={STEP_SNIPPET: bad_shape})
    store = WorkflowStore(str(tmp_path / "session.sqlite3"))
    session = AttributionSession.create(store, admission_no=ADMISSION_NO, catalog=catalog)
    result = session.run(data)

    statuses = {item.step: item for item in result.steps}
    assert statuses[STEP_SNIPPET].status == STEP_FAILED
    assert statuses[STEP_SNIPPET].error_type == ERR_TOOL_SHAPE_MISMATCH
    assert statuses[STEP_RECONCILE].status == STEP_SUCCEEDED
    assert statuses[STEP_REFUND].status == STEP_SUCCEEDED
    store.close()


def test_steps_after_a_failed_step_are_marked_degraded(tmp_path, data):
    """上一步失败 → 后续步骤照跑，但标「降级」，不装作一切正常。"""

    def boom(payload):
        raise RuntimeError("勾稽这一步挂了")

    catalog = build_default_catalog(overrides={STEP_RECONCILE: boom})
    store = WorkflowStore(str(tmp_path / "session.sqlite3"))
    session = AttributionSession.create(store, admission_no=ADMISSION_NO, catalog=catalog)
    result = session.run(data)

    statuses = {item.step: item for item in result.steps}
    assert statuses[STEP_RECONCILE].status == STEP_FAILED
    assert statuses[STEP_REFUND].status == STEP_SUCCEEDED
    assert statuses[STEP_REFUND].degraded is True
    assert STEP_RECONCILE in statuses[STEP_REFUND].degraded_reason
    store.close()


def test_failed_step_can_be_retried(tmp_path, data):
    """失败的步可以重试；重试成功后会话转为 completed。"""
    attempts = {"count": 0}

    def flaky(payload):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise RuntimeError("第一次挂了")
        return {"summary": "第二次好了", "items": [], "label": "基于 0/3 路"}

    catalog = build_default_catalog(overrides={STEP_SNIPPET: flaky})
    store = WorkflowStore(str(tmp_path / "session.sqlite3"))
    session = AttributionSession.create(store, admission_no=ADMISSION_NO, catalog=catalog)

    first = session.run(data)
    assert first.step(STEP_SNIPPET).status == STEP_FAILED
    assert first.status == SESSION_PARTIAL

    second = session.run(data)
    assert second.step(STEP_SNIPPET).status == STEP_SUCCEEDED
    assert second.status == SESSION_COMPLETED
    store.close()


# ---------------------------------------------------------------------------
# 四 · 并发互斥
# ---------------------------------------------------------------------------


def test_same_admission_second_request_is_rejected_not_queued(tmp_path, data):
    """同一住院号已有归因在跑 → 第二个请求直接被拒，不排队等死。"""
    store = WorkflowStore(str(tmp_path / "session.sqlite3"))
    hashed = admission_hash(ADMISSION_NO)
    store.acquire_lock(hashed, "占用中的会话")

    session = AttributionSession.create(store, admission_no=ADMISSION_NO)
    started = time.perf_counter()
    with pytest.raises(SessionConflictError) as excinfo:
        session.run(data)
    elapsed = time.perf_counter() - started

    assert elapsed < 1.0, "冲突必须立刻拒绝，不能等"
    assert "占用中的会话" in str(excinfo.value)
    assert excinfo.value.holder == "占用中的会话"
    store.close()


def test_different_admission_is_not_blocked(tmp_path, data):
    """换个住院号，互不影响。"""
    store = WorkflowStore(str(tmp_path / "session.sqlite3"))
    store.acquire_lock(admission_hash(ADMISSION_NO), "占用中的会话")

    other = AttributionSession.create(store, admission_no="ZY20260312002")
    result = other.run(data)
    assert result.status == SESSION_COMPLETED
    store.close()


def test_lock_is_released_after_run(tmp_path, data):
    """跑完释放互斥槽，同一次住院可以再归因。"""
    store = WorkflowStore(str(tmp_path / "session.sqlite3"))
    session = AttributionSession.create(store, admission_no=ADMISSION_NO)
    session.run(data)

    assert store.lock_holder(admission_hash(ADMISSION_NO)) == ""

    again = AttributionSession.create(store, admission_no=ADMISSION_NO)
    result = again.run(data)
    assert result.status == SESSION_COMPLETED
    store.close()


def test_conflict_does_not_release_the_other_holders_lock(tmp_path, data):
    """被拒的请求不能把占用方的锁放掉。"""
    store = WorkflowStore(str(tmp_path / "session.sqlite3"))
    hashed = admission_hash(ADMISSION_NO)
    store.acquire_lock(hashed, "占用中的会话")

    session = AttributionSession.create(store, admission_no=ADMISSION_NO)
    with pytest.raises(SessionConflictError):
        session.run(data)

    assert store.lock_holder(hashed) == "占用中的会话"
    store.close()


# ---------------------------------------------------------------------------
# 五 · 跨重启可恢复
# ---------------------------------------------------------------------------


def test_session_state_survives_process_restart(tmp_path, data):
    """会话状态落库：换一个 store 实例（模拟进程重启）仍能读回。"""
    db_path = str(tmp_path / "session.sqlite3")

    store = WorkflowStore(db_path)
    session = AttributionSession.create(store, admission_no=ADMISSION_NO, actor="收费员张三")
    session.run(data)
    session_id = session.record.session_id
    store.close()

    # 换一个进程（新的连接）读回
    reopened = WorkflowStore(db_path)
    restored = AttributionSession.load(reopened, session_id)
    snapshot = restored.state()
    assert snapshot["status"] == SESSION_COMPLETED
    assert [item["step"] for item in snapshot["steps"]] == list(STEP_SEQUENCE)
    assert snapshot["admission_hash"] == admission_hash(ADMISSION_NO)
    reopened.close()


def test_resume_reuses_succeeded_steps_instead_of_recomputing(tmp_path, data):
    """恢复后重跑：已成功的步**可重入**（复用上次结果，不重算）。"""
    db_path = str(tmp_path / "session.sqlite3")

    store = WorkflowStore(db_path)
    session = AttributionSession.create(store, admission_no=ADMISSION_NO)
    session.run(data)
    session_id = session.record.session_id
    store.close()

    reopened = WorkflowStore(db_path)
    restored = AttributionSession.load(reopened, session_id)
    result = restored.run(data)

    assert all(item.reused is True for item in result.steps)
    assert result.status == SESSION_COMPLETED
    reopened.close()


def test_missing_session_cannot_be_restored(tmp_path):
    """按不存在的会话号恢复 → 明确报错，不静默新建。"""
    store = WorkflowStore(str(tmp_path / "session.sqlite3"))
    with pytest.raises(KeyError):
        AttributionSession.load(store, "attr-不存在的会话")
    store.close()


def test_plaintext_admission_number_never_reaches_disk(tmp_path, data):
    """明文住院号不落库：会话库文件里查不到。"""
    db_path = str(tmp_path / "session.sqlite3")
    store = WorkflowStore(db_path)
    session = AttributionSession.create(store, admission_no=ADMISSION_NO, actor="收费员张三")
    session.run(data)
    store.close()

    raw = Path(db_path).read_bytes()
    assert ADMISSION_NO.encode("utf-8") not in raw
    assert admission_hash(ADMISSION_NO).encode("utf-8") in raw
