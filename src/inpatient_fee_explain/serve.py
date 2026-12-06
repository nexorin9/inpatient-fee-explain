"""常驻服务：把归因能力交给岗位。

``python -m inpatient_fee_explain.serve`` 起一个进程，浏览器打开即用；
SSE 事件流、业务端点与静态前端挂在**同一个进程**上（不拆前后端两个服务）。

**健康检查路径沿用参考实现的 ``/healthcheck``**（见 ``spec.md`` → 开源对照 →
「健康检查」行：``sec_filings/api/app.py`` 的 ``healthcheck``(L46) 与
``include_in_schema=False``(L45)），**不改**成 ``/healthz`` —— 院内运维脚本、
负载均衡与容器探针往往已经按这个名字配好了。

**CORS 默认不放行**：``ALLOWED_ORIGINS`` 没配就是空列表（不写死 ``*``），
同源部署本来就不需要跨域；配了才按配的名单放行。

**统一错误契约**：业务层只认错误码（``adapters.base.ErrorCode``），
本模块把错误码翻成 HTTP 状态 + 中文定性与处置提示，界面照抄处置提示即可。
"""

from __future__ import annotations

import asyncio
import functools
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import quote

from fastapi import APIRouter, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__
from .adapters.base import ErrorCode, FeeError, error_spec
from .audit.hmac import SALT_ENV
from .audit.ledger import AuditLedger
from .audit.policy import PolicyGate, load_policy_set
from .datasource import AdmissionDataProvider, DataSourceSettings
from .degrade import basis_notice
from .doctor import CheckStatus, run_doctor
from .index.bm25 import Bm25Recall
from .index.recall_category import CategoryRecall
from .index.recall_exact import ExactKeyRecall
from .index.store import IndexStore
from .outbound.client import OutboundClient
from .outbound.explanation import (
    FORMAT_CSV,
    FORMAT_HTML,
    ExplanationError,
    assemble_explanation,
    export_filename,
    render_csv,
    render_html,
)
from .outbound.masking import ExportGuard, ExportNotAllowedError
from .outbound.refund import RefundService, RefundStore
from .outbound.writeback import (
    ConfirmationStore,
    WritebackItem,
    WritebackReceiptStore,
    WritebackService,
)
from .web.sse import API_PREFIX, router as sse_router
from .web.viewmodel import build_workbench
from .workflow.events import EventBus
from .workflow.session import (
    SESSION_PENDING,
    AttributionSession,
    SessionConflictError,
    WorkflowStore,
)
from .workflow.steps import AttributionData

logger = logging.getLogger("inpatient_fee_explain.serve")

#: 存储工作线程：**所有** 碰 SQLite 存储的活都排到这一条线程上做。
#:
#: sqlite3 的一条连接不能被多个线程同时用（``check_same_thread=False`` 只是
#: 关掉检查，不等于变安全）。常驻服务里端点在事件循环线程、归因跑在后台
#: 线程，两边都要读写同一批库 —— 于是把「碰库」统一排到单线程执行器：
#: 连接只在这条线程上被使用，天然串行，不需要给每个存储类再加锁。
#: 事件库（``workflow.events.EventStore``）自带锁，不走这条线程。
_STORE_WORKER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="fee-store")


async def _in_store_thread(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """把碰库的活放到存储工作线程上跑，并等它跑完。"""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_STORE_WORKER, functools.partial(func, *args, **kwargs))


#: 存储工作线程自己的一条事件循环（出站写回是异步的，但必须跑在这条线程上，
#: 否则出站客户端的连接池会绑到一条已经关掉的事件循环上）
_STORE_LOOP: Optional[asyncio.AbstractEventLoop] = None


def _run_coroutine_sync(coroutine: Any) -> Any:
    """在存储工作线程里把一个协程跑完。"""
    global _STORE_LOOP
    if _STORE_LOOP is None or _STORE_LOOP.is_closed():
        _STORE_LOOP = asyncio.new_event_loop()
        asyncio.set_event_loop(_STORE_LOOP)
    return _STORE_LOOP.run_until_complete(coroutine)


def _shutdown_store_loop() -> None:  # pragma: no cover - 进程收尾
    """收尾：关掉存储工作线程的事件循环。"""
    global _STORE_LOOP
    loop = _STORE_LOOP
    _STORE_LOOP = None
    if loop is None or loop.is_closed():
        return
    try:
        loop.run_until_complete(loop.shutdown_asyncgens())
    except Exception:
        logger.warning("收尾存储事件循环失败", exc_info=True)
    finally:
        loop.close()

#: 环境变量
ENV_ALLOWED_ORIGINS = "ALLOWED_ORIGINS"
ENV_DATA_DIR = "FEE_DATA_DIR"
ENV_HOST = "FEE_SERVE_HOST"
ENV_PORT = "FEE_SERVE_PORT"

#: 默认监听地址：只听本机（院内内网由反向代理或显式配 HOST 放开）
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080

#: 健康检查响应体 —— 与参考实现同形（运维脚本按这个字段判活）
HEALTHCHECK_BODY = {"healthcheck": "HEALTHCHECK STATUS: EVERYTHING OK!"}

#: 错误码 → HTTP 状态。未登记的码一律 500（不猜语义）
ERROR_STATUS: Dict[str, int] = {
    ErrorCode.SCHEMA_ERROR: 400,
    ErrorCode.DIRTY_ROW: 400,
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.POLICY_VIOLATION: 403,
    ErrorCode.POLICY_UNAVAILABLE: 403,
    ErrorCode.WRITEBACK_NOT_ALLOWED: 409,
    ErrorCode.DATA_SOURCE_UNAVAILABLE: 503,
    ErrorCode.OUTBOUND_MISCONFIGURED: 503,
    ErrorCode.AUDIT_WRITE_FAILED: 503,
    ErrorCode.TIMEOUT_RETRYABLE: 504,
    ErrorCode.COLUMN_DRIFT: 502,
    ErrorCode.AUTH_FAILED: 502,
    ErrorCode.ENCODING_ERROR: 502,
    ErrorCode.HIS_BUSINESS_ERROR: 502,
    ErrorCode.HIS_IDEMPOTENCY_VIOLATION: 502,
    ErrorCode.PARTIAL_SUCCESS: 502,
    ErrorCode.PLAINTEXT_ADMISSION: 500,
}


class ApiValidationError(Exception):
    """手工校验失败（与框架校验同一套响应体，点名具体字段）。"""

    def __init__(self, fields: List[Dict[str, str]], message: str = "请求参数不合法") -> None:
        super().__init__(message)
        self.fields = fields
        self.message = message


def _field_error(field_name: str, message: str) -> Dict[str, str]:
    return {"field": field_name, "message": message}


def _error_body(
    *,
    code: str,
    message: str,
    title: str = "",
    remedy: str = "",
    retryable: bool = False,
    source_row_ref: str = "",
    fields: Optional[List[Dict[str, str]]] = None,
) -> Dict[str, Any]:
    spec = error_spec(code)
    body: Dict[str, Any] = {
        "code": code,
        "title": title or spec.title,
        "message": message,
        "remedy": remedy or spec.remedy,
        "retryable": retryable,
        "source_row_ref": source_row_ref,
    }
    if fields:
        body["fields"] = fields
    return {"error": body}


def _status_for(code: str) -> int:
    return ERROR_STATUS.get(code, 500)


# ---------------------------------------------------------------------------
# 配置与上下文
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    """常驻服务的运行参数（全部来自环境变量）。"""

    allowed_origins: Tuple[str, ...] = ()
    data_dir: Path = Path("data")
    drop_dir: Optional[Path] = None
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    env: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def from_env(
        cls,
        env: Optional[Mapping[str, str]] = None,
        *,
        data_dir: Optional[Path] = None,
        drop_dir: Optional[Path] = None,
    ) -> "Settings":
        source: Mapping[str, str] = os.environ if env is None else env
        raw_origins = (source.get(ENV_ALLOWED_ORIGINS) or "").strip()
        origins = tuple(
            part.strip() for part in raw_origins.replace(";", ",").split(",") if part.strip()
        )
        raw_dir = (source.get(ENV_DATA_DIR) or "").strip()
        directory = Path(data_dir) if data_dir is not None else Path(raw_dir or "data")
        raw_drop = (source.get("FEE_DROP_DIR") or "").strip()
        drop = Path(drop_dir) if drop_dir is not None else (Path(raw_drop) if raw_drop else None)
        try:
            port = int((source.get(ENV_PORT) or "").strip() or DEFAULT_PORT)
        except ValueError:
            port = DEFAULT_PORT
        return cls(
            allowed_origins=origins,
            data_dir=directory,
            drop_dir=drop,
            host=(source.get(ENV_HOST) or "").strip() or DEFAULT_HOST,
            port=port,
            env=dict(source),
        )


@dataclass
class SessionMemory:
    """一次会话在**内存里**的输入。

    明文住院号只活在这里（不落盘、不进日志）；服务重启后这一份就没了，
    界面据此提示「重新发起归因」，而不是拿旧数据接着出结论。
    """

    admission_no: str
    data: Optional[AttributionData] = None
    result: Any = None
    notice: Dict[str, Any] = field(default_factory=dict)
    attribution_state: str = ""


class AppContext:
    """应用上下文：存储、总线、策略闸门与取数装配。"""

    def __init__(
        self,
        settings: Settings,
        *,
        provider: Optional[AdmissionDataProvider] = None,
        index: Optional[IndexStore] = None,
        workflow: Optional[WorkflowStore] = None,
        bus: Optional[EventBus] = None,
        audit: Optional[AuditLedger] = None,
        policy: Optional[PolicyGate] = None,
        writeback: Optional[WritebackService] = None,
        export_guard: Optional[ExportGuard] = None,
    ) -> None:
        self.settings = settings
        directory = Path(settings.data_dir)
        directory.mkdir(parents=True, exist_ok=True)
        self.export_dir = directory / "exports"
        self.index = index if index is not None else IndexStore(str(directory / "index.sqlite3"))
        self.workflow = (
            workflow if workflow is not None else WorkflowStore(str(directory / "workflow.sqlite3"))
        )
        self.bus = bus if bus is not None else EventBus(db_path=str(directory / "events.sqlite3"))
        self.audit = audit if audit is not None else AuditLedger(str(directory / "audit.sqlite3"))
        self.policy = policy if policy is not None else PolicyGate(load_policy_set(), self.audit)
        self.provider = (
            provider
            if provider is not None
            else AdmissionDataProvider(
                DataSourceSettings.from_env(settings.env, drop_dir=settings.drop_dir)
            )
        )
        self.writeback = writeback
        self._writeback_has_client = writeback is not None
        self.export_guard = export_guard if export_guard is not None else ExportGuard.from_env(
            settings.env
        )
        self._sessions: Dict[str, SessionMemory] = {}
        self._lock = threading.Lock()
        self._pending: List[Any] = []

    # -- 后台任务 ------------------------------------------------------------

    def track(self, future: Any) -> None:
        """记下还在跑的归因任务（收尾前要等它们跑完，否则会碰到已关的库）。"""
        with self._lock:
            self._pending = [item for item in self._pending if not item.done()]
            self._pending.append(future)

    def drain(self, timeout: float = 30.0) -> None:
        """等后台归因跑完再关库。"""
        with self._lock:
            pending = list(self._pending)
            self._pending = []
        for future in pending:
            try:
                future.result(timeout=timeout)
            except Exception:  # noqa: BLE001 - 后台任务失败不该挡住收尾
                logger.warning("收尾时等待归因任务失败", exc_info=True)

    # -- 会话内存 ------------------------------------------------------------

    def remember(self, session_id: str, memory: SessionMemory) -> None:
        with self._lock:
            self._sessions[session_id] = memory

    def memory(self, session_id: str) -> Optional[SessionMemory]:
        with self._lock:
            return self._sessions.get(session_id)

    # -- 召回通道 ------------------------------------------------------------

    def recall_channels(self) -> List[Any]:
        """三路召回通道（精确键 / 中文 BM25 / 内涵类别），共用同一个索引。"""
        return [
            ExactKeyRecall(self.index),
            Bm25Recall(self.index),
            CategoryRecall(self.index),
        ]

    # -- 出站写回 ------------------------------------------------------------

    def writeback_service(self, *, need_client: bool = True) -> WritebackService:
        """出站写回服务。

        ``need_client=False`` 给「只落确认台账」的勾选 / 授权用：这两步不出站，
        不该因为还没配 HIS 出站凭据就做不了。真正出站的 ``submit`` 走
        ``need_client=True``，凭据位缺哪一项就明说缺哪一项（不塞默认地址）。
        """
        if self.writeback is not None and (self._writeback_has_client or not need_client):
            return self.writeback
        directory = Path(self.settings.data_dir)
        client = OutboundClient.from_env(env=self.settings.env) if need_client else None
        service = WritebackService(
            client=client,  # type: ignore[arg-type]
            confirmations=ConfirmationStore(str(directory / "confirmations.sqlite3")),
            receipts=WritebackReceiptStore(str(directory / "writeback.sqlite3")),
            audit=self.audit,
            refund_service=(
                RefundService.from_env(
                    client, RefundStore(str(directory / "refund.sqlite3")), env=self.settings.env
                )
                if client is not None
                else None
            ),
        )
        self.writeback = service
        self._writeback_has_client = client is not None
        return service

    def close(self) -> None:
        self.drain()
        for closable in (self.index, self.workflow, self.bus, self.audit):
            try:
                closable.close()
            except Exception:  # pragma: no cover - 收尾失败不该盖掉主流程
                logger.warning("关闭 %s 失败", type(closable).__name__, exc_info=True)


# ---------------------------------------------------------------------------
# 请求体
# ---------------------------------------------------------------------------


class AttributionRequest(BaseModel):
    """发起一次归因。"""

    admission_no: str = Field(..., min_length=1, max_length=64, description="住院号")
    role: str = Field(..., min_length=1, max_length=64, description="发起岗位（策略表里的岗位键）")
    actor: str = Field("", max_length=64, description="操作人")
    stay_days_mode: str = Field("charge", description="住院天数口径：charge / calendar")


class SelectionItemModel(BaseModel):
    """一条待写回的费用行。"""

    fee_line_id: str = Field(..., min_length=1, max_length=64)
    basis_fingerprint: str = Field(..., min_length=1, max_length=128)
    item_code: str = Field("", max_length=64)
    item_name: str = Field("", max_length=128)
    amount: str = Field("", max_length=32)
    source_row_ref: str = Field("", max_length=64)
    occurred_at: str = Field("", max_length=64)
    charge_type: str = Field("", max_length=32)


class SelectionRequest(BaseModel):
    """勾选提交：勾选 / 组长授权 / 出站提交。"""

    action: str = Field(..., description="select / authorize / submit")
    actor: str = Field(..., min_length=1, max_length=64)
    items: List[SelectionItemModel] = Field(..., min_length=1)
    reason: str = Field("", max_length=200)
    approver: str = Field("", max_length=64)
    explanation_no: str = Field("", max_length=64)


def _to_writeback_item(model: SelectionItemModel) -> WritebackItem:
    amount: Optional[Decimal] = None
    if model.amount:
        try:
            amount = Decimal(model.amount)
        except InvalidOperation:
            raise ApiValidationError(
                [_field_error("items.amount", f"金额不是数字：{model.amount}")]
            ) from None
    return WritebackItem(
        fee_line_id=model.fee_line_id,
        basis_fingerprint=model.basis_fingerprint,
        item_code=model.item_code,
        item_name=model.item_name,
        amount=amount,
        source_row_ref=model.source_row_ref,
        occurred_at=model.occurred_at,
        charge_type=model.charge_type,
    )


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------

router = APIRouter(prefix=API_PREFIX, tags=["attribution"])


def _context(request: Request) -> AppContext:
    context = getattr(request.app.state, "context", None)
    if context is None:  # pragma: no cover - 工厂没挂上下文属于装配错误
        raise ApiValidationError([], "服务尚未装配完成")
    return context


def _load_session(context: AppContext, session_id: str) -> AttributionSession:
    try:
        return AttributionSession.load(
            context.workflow, session_id, bus=context.bus, policy=context.policy
        )
    except KeyError:
        raise FeeError(
            f"没有编号为 {session_id} 的归因会话",
            code=ErrorCode.NOT_FOUND,
            retryable=False,
        ) from None


@router.get("/health")
async def health_summary(request: Request) -> Dict[str, Any]:
    """健康摘要：版本 / 索引状态 / 数据源可达性 / 策略与盐。

    给信息科看的，不是给负载均衡看的（探针走 ``/healthcheck``）。
    """
    context = _context(request)
    return await _in_store_thread(_health_summary_sync, context)


def _health_summary_sync(context: AppContext) -> Dict[str, Any]:
    report = run_doctor(
        context.settings.env,
        drop_dir=context.settings.drop_dir,
        db_path=Path(context.settings.data_dir) / "doctor-probe.sqlite3",
    )
    checks = [check.as_dict() for check in report.checks]
    failed = [item for item in checks if item.get("status") == CheckStatus.FAIL]
    policies = context.policy.describe()
    return {
        "version": __version__,
        "status": "degraded" if failed else "ok",
        "index": context.index.stats(),
        "data_source": {
            "mode": context.provider.settings.mode,
            "describe": context.provider.describe(),
            "reachable": not failed,
            "failed_checks": [item.get("name", "") for item in failed],
        },
        "policy": {
            "available": bool(policies.get("available")),
            "deny_all": bool(policies.get("deny_all")),
            "roles": policies.get("roles", []),
        },
        "salt": {"is_default": not (context.settings.env.get(SALT_ENV) or "").strip()},
        "allowed_origins": list(context.settings.allowed_origins),
        "checks": checks,
    }


@router.post("/attribution")
async def create_attribution(payload: AttributionRequest, request: Request) -> Dict[str, Any]:
    """发起一次归因：取数 → 策略闸门 → 占互斥槽 → 后台跑五步。

    * 取数失败 → 会话标「数据源不可用」，**不出结论**（不拿缓存顶替）；
    * 岗位策略越界 → 403，一步都不跑、一条明细都不出；
    * 同一住院号已有归因在跑 → 409，直接拒，不排队等死。
    """
    context = _context(request)
    return await _in_store_thread(_create_attribution_sync, context, payload)


def _create_attribution_sync(context: AppContext, payload: AttributionRequest) -> Dict[str, Any]:
    if payload.stay_days_mode not in ("charge", "calendar"):
        raise ApiValidationError(
            [_field_error("stay_days_mode", f"住院天数口径只认 charge / calendar：{payload.stay_days_mode}")]
        )
    outcome, result = context.provider.fetch(payload.admission_no)

    session = AttributionSession.create(
        context.workflow,
        admission_no=payload.admission_no,
        actor=payload.actor,
        bus=context.bus,
        policy=context.policy,
        role=payload.role,
    )
    session_id = session.record.session_id
    notice = basis_notice(outcome).as_dict()

    if not outcome.available or result is None:
        context.remember(
            session_id,
            SessionMemory(
                admission_no=payload.admission_no,
                data=None,
                result=None,
                notice=notice,
                attribution_state=outcome.attribution_state,
            ),
        )
        return {
            "session_id": session_id,
            "status": SESSION_PENDING,
            "attribution_state": outcome.attribution_state,
            "notice": notice,
            "fee_line_count": 0,
            "events_url": f"{API_PREFIX}/attribution/{session_id}/events",
            "evidence_url": f"{API_PREFIX}/attribution/{session_id}/evidence",
        }

    report = context.index.write_result(result, source=result.source)
    data = context.provider.attribution_data(
        payload.admission_no,
        result,
        recall_channels=context.recall_channels(),
        stay_days_mode=payload.stay_days_mode,
    )
    session.enforce_policy(data)
    context.workflow.acquire_lock(session.record.admission_hash, session_id)
    context.remember(
        session_id,
        SessionMemory(
            admission_no=payload.admission_no,
            data=data,
            result=result,
            notice=notice,
            attribution_state=outcome.attribution_state,
        ),
    )

    def _run() -> None:
        try:
            session.run(data, enforce_policy=False, acquire_lock=False)
        except Exception:  # noqa: BLE001 - 后台线程不许把进程带崩
            logger.exception("归因会话 %s 跑失败", session_id)

    context.track(_STORE_WORKER.submit(_run))

    return {
        "session_id": session_id,
        "status": SESSION_PENDING,
        "attribution_state": outcome.attribution_state,
        "notice": notice,
        "fee_line_count": len(result.fee_lines),
        "dirty_row_count": len(result.dirty_rows),
        "index": report.as_dict(),
        "events_url": f"{API_PREFIX}/attribution/{session_id}/events",
        "evidence_url": f"{API_PREFIX}/attribution/{session_id}/evidence",
    }


@router.get("/attribution/{session_id}")
async def attribution_state(session_id: str, request: Request) -> Dict[str, Any]:
    """会话快照（五步各自的状态与摘要）。"""
    context = _context(request)
    return await _in_store_thread(_attribution_state_sync, context, session_id)


def _attribution_state_sync(context: AppContext, session_id: str) -> Dict[str, Any]:
    session = _load_session(context, session_id)
    state = session.state()
    memory = context.memory(session_id)
    state["notice"] = memory.notice if memory else {}
    state["attribution_state"] = memory.attribution_state if memory else ""
    return state


@router.get("/attribution/{session_id}/evidence")
async def attribution_evidence(session_id: str, request: Request) -> Dict[str, Any]:
    """依据卡：每张卡四项依据（医嘱 / 执行 / 文书 / 判定），逐项带 HIS 行号。"""
    context = _context(request)
    return await _in_store_thread(_attribution_evidence_sync, context, session_id)


def _attribution_evidence_sync(context: AppContext, session_id: str) -> Dict[str, Any]:
    """依据卡 + 主屏视图模型（队列 / 五步进度 / 能不能勾选）。

    ``cards`` 在原有字段上**只增不改**：界面要的项目码、发生时间、计费方式
    （含「按目录推断」标记）、候选清单与依据指纹都补在这里，
    原有四项依据与 HIS 行号出处一个都不动。
    """
    session = _load_session(context, session_id)
    card = session.evidence_card()
    memory = context.memory(session_id)
    fee_lines: Any = ()
    if memory is not None and memory.data is not None:
        fee_lines = memory.data.fee_lines
    workbench = build_workbench(session.state(), card, fee_lines=fee_lines)
    card["cards"] = workbench["cards"]
    card["queue"] = workbench["queue"]
    card["steps"] = workbench["steps"]
    card["overall_rules"] = workbench["overall_rules"]
    card["counts"] = workbench["counts"]
    card["fee_line_count"] = workbench["fee_line_count"]
    card["suggested_refund_total"] = workbench["suggested_refund_total"]
    card["notice"] = memory.notice if memory else {}
    card["attribution_state"] = memory.attribution_state if memory else ""
    return card


@router.get("/attribution/{session_id}/pending")
async def attribution_pending(session_id: str, request: Request) -> Dict[str, Any]:
    """本次住院的 ``pending_writeback`` 待办队列（界面标红的那份数据）。

    只读：读落盘的待办表，不出站、不改状态；住院号按加盐 HMAC 过滤，
    明文住院号不进响应。
    """
    context = _context(request)
    return await _in_store_thread(_attribution_pending_sync, context, session_id)


def _attribution_pending_sync(context: AppContext, session_id: str) -> Dict[str, Any]:
    session = _load_session(context, session_id)
    memory = context.memory(session_id)
    admission_hash_value = session.record.admission_hash

    # 注入的写回服务（测试与内嵌部署）优先：待办就落在它自己的库里；
    # 默认部署态读 data_dir/refund.sqlite3 —— 与提交时写的是同一个库。
    injected = getattr(context.writeback_service(need_client=False), "refund_service", None)
    if injected is not None:
        rows = injected.pending_queue(admission_hash_value=admission_hash_value)
    else:
        store = RefundStore(str(Path(context.settings.data_dir) / "refund.sqlite3"))
        try:
            service = RefundService(client=None, store=store)  # type: ignore[arg-type]
            rows = service.pending_queue(admission_hash_value=admission_hash_value)
        finally:
            store.close()
    return {
        "session_id": session_id,
        "admission_hash": admission_hash_value,
        "pending": rows,
        "count": len(rows),
        "attribution_state": memory.attribution_state if memory else "",
    }


@router.post("/attribution/{session_id}/selection")
async def submit_selection(
    session_id: str, payload: SelectionRequest, request: Request
) -> Dict[str, Any]:
    """勾选提交：勾选 → 组长授权 → 出站（**未经确认不出站**）。

    * ``select`` —— 收费员勾选（落确认台账 + 审计）；
    * ``authorize`` —— 组长授权（退费必须经这一道）；
    * ``submit`` —— 出站提交退费申请，拿到回执号；重复提交不产生第二张单。
    """
    context = _context(request)
    if payload.action not in ("select", "authorize", "submit"):
        raise ApiValidationError(
            [_field_error("action", f"不认识的提交动作：{payload.action}（select / authorize / submit）")]
        )
    if payload.action == "submit" and not payload.reason.strip():
        raise ApiValidationError([_field_error("reason", "退费申请必须写明理由")])
    return await _in_store_thread(_submit_selection_sync, context, session_id, payload)


def _submit_selection_sync(
    context: AppContext, session_id: str, payload: SelectionRequest
) -> Dict[str, Any]:
    _load_session(context, session_id)
    memory = context.memory(session_id)
    if memory is None:
        raise FeeError(
            "本次会话的输入已不在内存里（服务重启过），请重新发起归因再提交。",
            code=ErrorCode.DATA_SOURCE_UNAVAILABLE,
            retryable=False,
        )

    items = [_to_writeback_item(model) for model in payload.items]
    service = context.writeback_service(need_client=payload.action == "submit")

    if payload.action == "select":
        rows = [
            service.select(admission_no=memory.admission_no, item=item, actor=payload.actor)
            for item in items
        ]
        return {"action": "select", "recorded": len(rows), "rows": rows}

    if payload.action == "authorize":
        rows = [
            service.authorize(admission_no=memory.admission_no, item=item, actor=payload.actor)
            for item in items
        ]
        return {"action": "authorize", "recorded": len(rows), "rows": rows}

    outcome = _run_coroutine_sync(
        service.submit_refund(
            admission_no=memory.admission_no,
            items=items,
            reason=payload.reason,
            operator=payload.actor,
            approver=payload.approver,
            explanation_no=payload.explanation_no,
        )
    )
    return {"action": "submit", "outcome": outcome.as_dict()}


@router.get("/attribution/{session_id}/explanation")
async def export_explanation_endpoint(
    session_id: str,
    request: Request,
    fee_line_id: str = Query(..., min_length=1, description="要解释的费用行号"),
    fmt: str = Query(FORMAT_HTML, description="导出格式：html / csv"),
    dept: str = Query("", description="导出科室（用于导出授权校验）"),
) -> Response:
    """导出《住院费用解释单》（掩码；明文住院号不进导出物）。"""
    context = _context(request)
    return await _in_store_thread(
        _export_explanation_sync, context, session_id, fee_line_id, fmt, dept
    )


def _export_explanation_sync(
    context: AppContext, session_id: str, fee_line_id: str, fmt: str, dept: str
) -> Response:
    session = _load_session(context, session_id)
    memory = context.memory(session_id)
    if memory is None or memory.data is None:
        raise FeeError(
            "本次会话的输入已不在内存里（服务重启过），请重新发起归因再导出。",
            code=ErrorCode.DATA_SOURCE_UNAVAILABLE,
            retryable=False,
        )
    if fmt not in (FORMAT_HTML, FORMAT_CSV):
        raise ApiValidationError(
            [_field_error("format", f"不支持的导出格式：{fmt}（可选 html、csv）")]
        )

    fee_line = next(
        (fee for fee in memory.data.fee_lines if fee.fee_line_id == fee_line_id), None
    )
    if fee_line is None:
        raise FeeError(
            f"本次住院里没有费用行 {fee_line_id}",
            code=ErrorCode.NOT_FOUND,
            retryable=False,
        )

    context.export_guard.check(dept)
    card = next(
        (
            item
            for item in session.evidence_card().get("cards", [])
            if item.get("fee_line_id") == fee_line_id
        ),
        {},
    )
    sheet = assemble_explanation(
        admission_no=memory.admission_no,
        fee_line=fee_line,
        card=card,
        dept=dept,
        issuer=session.record.actor,
    )
    try:
        content = render_html(sheet) if fmt == FORMAT_HTML else render_csv(sheet)
    except ExplanationError as exc:
        # 必填项缺失就不出具单据（R6：如实出具），点名缺哪一项
        raise FeeError(str(exc), code=ErrorCode.SCHEMA_ERROR, retryable=False) from exc
    media = "text/html; charset=utf-8" if fmt == FORMAT_HTML else "text/csv; charset=utf-8"
    filename = export_filename(sheet, fmt)
    # HTTP 头只能放 latin-1：中文文件名走 RFC 5987 的 filename*，另给一个纯 ASCII 兜底名
    ascii_name = f"explanation-{sheet.admission_hash[:8] or 'nohash'}.{fmt}"
    return Response(
        content=content,
        media_type=media,
        headers={
            "Content-Disposition": (
                f'attachment; filename="{ascii_name}"; '
                f"filename*=UTF-8''{quote(filename)}"
            )
        },
    )


# ---------------------------------------------------------------------------
# 应用工厂
# ---------------------------------------------------------------------------


def create_app(
    *,
    settings: Optional[Settings] = None,
    context: Optional[AppContext] = None,
) -> FastAPI:
    """应用工厂：健康检查 + CORS + SSE + 业务端点 + 静态前端。"""
    resolved_settings = settings if settings is not None else Settings.from_env()
    resolved_context = context if context is not None else AppContext(resolved_settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
        yield
        if context is None:
            resolved_context.close()
        _shutdown_store_loop()

    app = FastAPI(
        title="住院费用解释系统",
        version=__version__,
        description="HIS 住院费用明细的逐项回溯与解释工作台",
        lifespan=lifespan,
    )
    app.state.context = resolved_context
    app.state.event_bus = resolved_context.bus
    # 不挂 session_lookup：它要在事件循环线程上直接查会话库，而会话库只在
    # 存储工作线程上被使用 —— 跨线程用同一条连接不安全。未知会话因此不会
    # 404，客户端连上后由事件流自己说话（任务 37 的界面据此提示）。

    # CORS：默认空列表 = 不放开跨域；配了才按名单放行（不写死通配符）
    if resolved_settings.allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(resolved_settings.allowed_origins),
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Content-Type", "Last-Event-ID", "Idempotency-Key"],
        )

    @app.get("/healthcheck", include_in_schema=False)
    def healthcheck() -> Dict[str, str]:
        """探活（不进 OpenAPI）：路径沿用参考实现，不改成 /healthz。"""
        return dict(HEALTHCHECK_BODY)

    @app.exception_handler(ApiValidationError)
    async def _handle_api_validation(_: Request, exc: ApiValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content=_error_body(
                code=ErrorCode.SCHEMA_ERROR,
                message=exc.message,
                title="请求参数不合法",
                fields=exc.fields,
            ),
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_request_validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        fields: List[Dict[str, str]] = []
        for error in exc.errors():
            location = [str(part) for part in error.get("loc", ())]
            # 去掉 body / query / path 这类位置前缀，只留字段名本身
            if location and location[0] in ("body", "query", "path", "header"):
                location = location[1:]
            fields.append(_field_error(".".join(location) or "(未知名)", str(error.get("msg", ""))))
        return JSONResponse(
            status_code=400,
            content=_error_body(
                code=ErrorCode.SCHEMA_ERROR,
                message="请求参数不合法，请按提示修正后重试",
                title="请求参数不合法",
                fields=fields,
            ),
        )

    @app.exception_handler(ExportNotAllowedError)
    async def _handle_export_denied(_: Request, exc: ExportNotAllowedError) -> JSONResponse:
        return JSONResponse(
            status_code=403,
            content=_error_body(
                code=ErrorCode.POLICY_VIOLATION,
                message=str(exc),
                title="导出未获授权",
                remedy="请让信息科把导出科室加进 FEE_EXPORT_DEPARTMENTS 后重试。",
            ),
        )

    @app.exception_handler(SessionConflictError)
    async def _handle_conflict(_: Request, exc: SessionConflictError) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content=_error_body(
                code=ErrorCode.WRITEBACK_NOT_ALLOWED,
                message=exc.message,
                title="本次住院正在归因中",
                remedy="等占用方跑完再发起，或直接打开占用会话的进度。",
            ),
        )

    @app.exception_handler(FeeError)
    async def _handle_fee_error(_: Request, exc: FeeError) -> JSONResponse:
        return JSONResponse(
            status_code=_status_for(exc.code),
            content=_error_body(
                code=exc.code,
                message=exc.message,
                title=exc.title,
                remedy=exc.remedy,
                retryable=exc.retryable,
                source_row_ref=exc.source_row_ref,
            ),
        )

    app.include_router(sse_router)
    app.include_router(router)

    web_dir = Path(__file__).resolve().parent / "web"
    design_dir = Path(__file__).resolve().parents[2] / "design-system"
    if design_dir.is_dir():
        app.mount("/design-system", StaticFiles(directory=str(design_dir)), name="design-system")
    if web_dir.is_dir():
        app.mount("/", StaticFiles(directory=str(web_dir), html=True), name="web")

    return app


def main() -> None:  # pragma: no cover - 起进程入口
    """``python -m inpatient_fee_explain.serve`` 起常驻服务。"""
    import uvicorn

    settings = Settings.from_env()
    logging.basicConfig(level=logging.INFO)
    logger.info("住院费用解释系统 %s 起在 http://%s:%s", __version__, settings.host, settings.port)
    uvicorn.run(create_app(settings=settings), host=settings.host, port=settings.port)


if __name__ == "__main__":  # pragma: no cover
    main()


__all__ = [
    "API_PREFIX",
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "ENV_ALLOWED_ORIGINS",
    "ENV_DATA_DIR",
    "ERROR_STATUS",
    "HEALTHCHECK_BODY",
    "ApiValidationError",
    "AppContext",
    "AttributionRequest",
    "SelectionItemModel",
    "SelectionRequest",
    "SessionMemory",
    "Settings",
    "create_app",
    "main",
    "router",
]
