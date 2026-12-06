"""岗位策略**强制执行**：条数上限 / 科室范围 / 时间窗，越界直接拒绝。

参考产品在这一层给的是**声明**，不是执行：``DataAccessPolicy``
（``agentmesh/query_engine.py`` L23-L32）里写着 ``allowed_collections`` /
``denied_collections`` / ``max_results_per_query`` / ``require_audit`` /
``require_identity``，但查询路径 ``_query``（L126-L182）**只校验身份是否可信**
（``verify_invoker``，L108-L124），压根没读这些字段 —— 声明了不等于执行了。
更别提审计记录里的 ``result_count`` 算的是「有没有结果」的布尔值（L176），
不是真实条数。

本产品把这一层改成**真的强制**：

* 策略模型：岗位 → 允许科室 / 单次结果条数上限 / 可查时间窗 / 允许操作 /
  住院号格式（外加「审计必须开着」这条硬约束）；
* 任何一项越界 → **拒绝出数**：返回明确错误码 + 记审计，**不返回截断后的
  半截结果** —— 半截结果会被收费员当成完整结果讲给家属，比查不到更糟；
* 策略文件缺失 / 读不懂 / 审计不可用 → 按**安全默认拒绝全部查询**，
  绝不「读不到就放行」；
* 条数上限的默认值沿用源实现的 ``max_results_per_query = 100``。

**为什么放 ``audit/`` 下**：策略拒绝与审计拒绝是一件事的两面 —— 被策略挡下的
访问同样要留痕，所以策略闸门与审计台账放在一起，被拒绝时顺手记一笔。

策略表从环境变量 ``FEE_POLICY_FILE`` 读（信息科维护，格式见
``config/policy.json``）；读不到就走**安全默认**：全部拒绝。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..adapters.base import ErrorCode, FeeError
from ..timezone import SHANGHAI_TZ
from .hmac import admission_hash
from .ledger import (
    ACTION_ACCESS_GRANTED,
    ACTION_POLICY_DENIED,
    RESULT_OK,
    AuditLedger,
)

# ---------------------------------------------------------------------------
# 策略来源与默认值
# ---------------------------------------------------------------------------

#: 岗位策略表的环境变量（信息科维护的院内文件）
POLICY_FILE_ENV = "FEE_POLICY_FILE"

#: 随包基线策略表（相对本文件，随包发布）
BASELINE_FILE = Path(__file__).resolve().parent.parent / "config" / "policy.json"

#: 单次结果条数上限的默认值：沿用源实现 ``DataAccessPolicy.max_results_per_query``
DEFAULT_MAX_RESULTS = 100

#: 住院号格式的默认校验（住院流水号 = 字母前缀 + 数字）
DEFAULT_ADMISSION_PATTERN = r"^ZY[0-9]{6,12}$"

#: 科室通配符：``"*"`` = 不限科室（信息科运维等跨科室岗位用）
ALL_DEPTS = "*"

# ---------------------------------------------------------------------------
# 允许的操作
# ---------------------------------------------------------------------------

OP_ATTRIBUTION = "attribution"                # 归因解释（查一笔费用）
OP_EXPLANATION_ARCHIVE = "explanation_archive"  # 解释单归档
OP_REFUND_APPLY = "refund_apply"              # 退费申请（收费员勾选后）
OP_REFUND_APPROVE = "refund_approve"          # 退费授权（组长）
OP_EXPORT = "export"                          # 导出 / 掩码导出
OP_DOCTOR = "doctor"                          # 运维自检

# ---------------------------------------------------------------------------
# 违规维度（说清是哪一条越界，收费员才知道该找谁）
# ---------------------------------------------------------------------------

VIOLATION_ROLE = "岗位"
VIOLATION_OPERATION = "允许操作"
VIOLATION_ADMISSION = "住院号格式"
VIOLATION_DEPT = "科室范围"
VIOLATION_WINDOW = "可查时间窗"
VIOLATION_COUNT = "结果条数"
VIOLATION_AUDIT = "审计台账"
VIOLATION_POLICY_UNAVAILABLE = "策略文件"


class PolicyDeniedError(FeeError):
    """岗位策略越界（未放行）。

    业务层只认 ``code``（``POLICY_VIOLATION`` / ``POLICY_UNAVAILABLE``），
    不认异常文本；``decision`` 里带着「哪一条越界、限值多少、实际多少」。
    """

    code: str = ErrorCode.POLICY_VIOLATION

    def __init__(self, decision: "PolicyDecision") -> None:
        super().__init__(decision.reason, code=decision.code)
        self.decision = decision

    @property
    def violation(self) -> str:
        """越界维度（科室范围 / 结果条数 / 可查时间窗 ……）。"""
        return self.decision.violation


# ---------------------------------------------------------------------------
# 策略模型
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RolePolicy:
    """一个岗位的可查范围。

    * ``allowed_depts`` —— 可查科室；``("*" ,)`` 表示不限，空元组表示**一个科室都不许查**；
    * ``denied_depts`` —— 禁查科室（优先级高于 allowed）；
    * ``max_results`` —— 单次结果条数上限（``0`` 表示一条都不许出）；
    * ``lookback_days`` —— 可查时间窗（只可查最近 N 天的住院，``0`` 表示不限）；
    * ``window_start`` / ``window_end`` —— 固定时间窗边界（``YYYY-MM-DD``，可空）；
    * ``allowed_operations`` —— 允许的操作（空元组 = 什么都不许做）；
    * ``admission_no_pattern`` —— 住院号格式校验（正则）；
    * ``require_audit`` —— 是否强制审计（默认开；审计不可用即拒绝出数）。
    """

    role: str
    allowed_depts: Tuple[str, ...] = ()
    denied_depts: Tuple[str, ...] = ()
    max_results: int = DEFAULT_MAX_RESULTS
    lookback_days: int = 0
    window_start: str = ""
    window_end: str = ""
    allowed_operations: Tuple[str, ...] = ()
    admission_no_pattern: str = DEFAULT_ADMISSION_PATTERN
    require_audit: bool = True

    def allows_dept(self, dept: str) -> bool:
        """这个科室在不在该岗位的可查范围内。"""
        name = str(dept or "").strip()
        if not name:
            return True
        if name in self.denied_depts:
            return False
        if ALL_DEPTS in self.allowed_depts:
            return True
        return name in self.allowed_depts

    def allows_operation(self, operation: str) -> bool:
        """这个操作在不在该岗位的允许清单里。"""
        return str(operation or "") in self.allowed_operations

    def as_dict(self) -> Dict[str, Any]:
        return {
            "role": self.role,
            "allowed_depts": list(self.allowed_depts),
            "denied_depts": list(self.denied_depts),
            "max_results": self.max_results,
            "lookback_days": self.lookback_days,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "allowed_operations": list(self.allowed_operations),
            "admission_no_pattern": self.admission_no_pattern,
            "require_audit": self.require_audit,
        }


@dataclass
class PolicySet:
    """一份岗位策略表。

    * ``available`` —— 策略表是否**可读可用**；
    * ``deny_all`` —— 安全默认：策略读不到时，**全部查询一律拒绝**。
    """

    version: str = ""
    roles: Dict[str, RolePolicy] = field(default_factory=dict)
    source: str = ""
    available: bool = True
    deny_all: bool = False
    reason: str = ""

    def role(self, name: str) -> Optional[RolePolicy]:
        """按岗位名取策略；岗位不在表里返回 None（调用方按越界处理）。"""
        return self.roles.get(str(name or "").strip())

    def as_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "source": self.source,
            "available": self.available,
            "deny_all": self.deny_all,
            "reason": self.reason,
            "roles": sorted(self.roles),
            "role_count": len(self.roles),
        }


@dataclass(frozen=True)
class PolicyRequest:
    """一次要放行的查询。

    * ``role`` —— 发起查询的岗位（对应策略表里的岗位名）；
    * ``operation`` —— 要做的操作（见 ``OP_*`` 常量）；
    * ``admission_no`` —— 住院号（明文只在内存里；落审计时换成加盐 HMAC）；
    * ``dept`` / ``depts`` —— 查询科室与本次数据涉及的科室；
    * ``since`` / ``until`` / ``occurred_at`` —— 本次数据的时间跨度；
    * ``result_count`` —— 本次要出的**真实**条数（不是调用方随口说的数）。
    """

    role: str
    operation: str = OP_ATTRIBUTION
    admission_no: str = ""
    actor: str = ""
    dept: str = ""
    depts: Tuple[str, ...] = ()
    since: Optional[datetime] = None
    until: Optional[datetime] = None
    occurred_at: Optional[datetime] = None
    result_count: int = 0
    require_admission: bool = True
    now: Optional[datetime] = None


@dataclass(frozen=True)
class PolicyDecision:
    """一次策略判定的结论。

    放行时 ``allowed=True`` 且 ``code`` 为空；拒绝时 ``code`` 是错误码，
    ``violation`` 说明是哪一条越界，``limit`` / ``actual`` 给出限值与实际值，
    ``reason`` 是一句能直接给收费员看的中文。
    """

    allowed: bool
    role: str = ""
    operation: str = ""
    code: str = ""
    violation: str = ""
    reason: str = ""
    limit: Any = None
    actual: Any = None

    @property
    def denied(self) -> bool:
        return not self.allowed

    def as_dict(self) -> Dict[str, Any]:
        return {
            "allowed": self.allowed,
            "role": self.role,
            "operation": self.operation,
            "code": self.code,
            "violation": self.violation,
            "reason": self.reason,
            "limit": self.limit,
            "actual": self.actual,
        }


# ---------------------------------------------------------------------------
# 策略表加载
# ---------------------------------------------------------------------------


def deny_all_policy(reason: str, source: str = "") -> PolicySet:
    """构造「全部拒绝」的安全默认策略。"""
    return PolicySet(
        version="",
        roles={},
        source=source,
        available=False,
        deny_all=True,
        reason=reason,
    )


def _as_tuple(value: Any) -> Tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        text = value.strip()
        return (text,) if text else ()
    if isinstance(value, (list, tuple, set)):
        return tuple(str(item).strip() for item in value if str(item).strip())
    return (str(value).strip(),)


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _role_from_dict(name: str, raw: Dict[str, Any]) -> RolePolicy:
    """一条岗位策略：逐字段容错，坏字段回落到安全默认（不放宽）。"""
    return RolePolicy(
        role=name,
        allowed_depts=_as_tuple(raw.get("allowed_depts")),
        denied_depts=_as_tuple(raw.get("denied_depts")),
        max_results=max(0, _as_int(raw.get("max_results"), DEFAULT_MAX_RESULTS)),
        lookback_days=max(0, _as_int(raw.get("lookback_days"), 0)),
        window_start=str(raw.get("window_start") or "").strip(),
        window_end=str(raw.get("window_end") or "").strip(),
        allowed_operations=_as_tuple(raw.get("allowed_operations")),
        admission_no_pattern=str(raw.get("admission_no_pattern") or "").strip()
        or DEFAULT_ADMISSION_PATTERN,
        require_audit=bool(raw.get("require_audit", True)),
    )


def load_policy_set(path: Optional[Any] = None) -> PolicySet:
    """读岗位策略表。

    优先级：显式路径 > 环境变量 ``FEE_POLICY_FILE`` > 随包基线
    ``config/policy.json``。

    **读不到 / 解析不了 / 不是对象** → 返回 ``deny_all=True`` 的安全默认：
    **拒绝全部查询**，而不是「读不到就放行」。策略表读不出来的时候放行，
    等于没有策略。
    """
    candidate: Path
    if path is not None:
        candidate = Path(path)
    elif os.environ.get(POLICY_FILE_ENV):
        candidate = Path(os.environ[POLICY_FILE_ENV])
    else:
        candidate = BASELINE_FILE

    try:
        text = candidate.read_text(encoding="utf-8")
    except OSError as exc:
        return deny_all_policy(
            f"岗位策略表读不到：{candidate}（{exc.strerror or exc}）", str(candidate)
        )
    except UnicodeDecodeError:
        return deny_all_policy(f"岗位策略表不是 UTF-8：{candidate}", str(candidate))

    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        return deny_all_policy(
            f"岗位策略表不是合法 JSON：{candidate}（第 {exc.lineno} 行）", str(candidate)
        )

    if not isinstance(raw, dict):
        return deny_all_policy(f"岗位策略表结构不对（应为对象）：{candidate}", str(candidate))

    roles_raw = raw.get("roles")
    if not isinstance(roles_raw, dict):
        return deny_all_policy(f"岗位策略表里没有 roles 段：{candidate}", str(candidate))

    roles: Dict[str, RolePolicy] = {}
    for name, value in roles_raw.items():
        key = str(name or "").strip()
        if not key:
            continue
        if not isinstance(value, dict):
            continue
        roles[key] = _role_from_dict(key, value)

    return PolicySet(
        version=str(raw.get("version") or ""),
        roles=roles,
        source=str(candidate),
        available=True,
        deny_all=False,
        reason="",
    )


# ---------------------------------------------------------------------------
# 策略闸门
# ---------------------------------------------------------------------------


def _parse_date(value: str) -> Optional[date]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return None


class PolicyGate:
    """岗位策略闸门：判定 + 强制 + 留痕。

    ``ledger`` 给了才能记审计；策略要求强制审计（``require_audit``，默认开）
    而台账没配时 → **拒绝出数**（审计断了就当没记录成功）。
    """

    def __init__(
        self,
        policies: Optional[PolicySet] = None,
        ledger: Optional[AuditLedger] = None,
    ) -> None:
        self.policies = policies if policies is not None else load_policy_set()
        self.ledger = ledger

    # -- 判定 ---------------------------------------------------------------

    def check(self, request: PolicyRequest) -> PolicyDecision:
        """只判定，不留痕、不抛错。越界时给出「哪一条 + 限值 + 实际值」。"""
        if self.policies.deny_all or not self.policies.available:
            return PolicyDecision(
                allowed=False,
                role=request.role,
                operation=request.operation,
                code=ErrorCode.POLICY_UNAVAILABLE,
                violation=VIOLATION_POLICY_UNAVAILABLE,
                reason=self.policies.reason
                or "岗位策略不可用，已按安全默认拒绝全部查询",
                limit="全部拒绝",
                actual=request.role,
            )

        policy = self.policies.role(request.role)
        if policy is None:
            return PolicyDecision(
                allowed=False,
                role=request.role,
                operation=request.operation,
                code=ErrorCode.POLICY_VIOLATION,
                violation=VIOLATION_ROLE,
                reason=f"岗位「{request.role or '（空）'}」不在岗位策略表里，无权查询",
                limit="策略表内的岗位",
                actual=request.role,
            )

        if not policy.allows_operation(request.operation):
            return PolicyDecision(
                allowed=False,
                role=request.role,
                operation=request.operation,
                code=ErrorCode.POLICY_VIOLATION,
                violation=VIOLATION_OPERATION,
                reason=(
                    f"岗位「{policy.role}」不允许做「{request.operation}」这个操作，"
                    "已拒绝出数"
                ),
                limit=list(policy.allowed_operations),
                actual=request.operation,
            )

        if request.require_admission:
            reason = _admission_problem(policy, request.admission_no)
            if reason:
                return PolicyDecision(
                    allowed=False,
                    role=request.role,
                    operation=request.operation,
                    code=ErrorCode.POLICY_VIOLATION,
                    violation=VIOLATION_ADMISSION,
                    reason=reason,
                    limit=policy.admission_no_pattern,
                    actual="（空）" if not request.admission_no else "格式不符",
                )

        dept = _dept_problem(policy, request)
        if dept is not None:
            violation, reason, limit, actual = dept
            return PolicyDecision(
                allowed=False,
                role=request.role,
                operation=request.operation,
                code=ErrorCode.POLICY_VIOLATION,
                violation=violation,
                reason=reason,
                limit=limit,
                actual=actual,
            )

        window = _window_problem(policy, request)
        if window is not None:
            violation, reason, limit, actual = window
            return PolicyDecision(
                allowed=False,
                role=request.role,
                operation=request.operation,
                code=ErrorCode.POLICY_VIOLATION,
                violation=violation,
                reason=reason,
                limit=limit,
                actual=actual,
            )

        if request.result_count > policy.max_results:
            return PolicyDecision(
                allowed=False,
                role=request.role,
                operation=request.operation,
                code=ErrorCode.POLICY_VIOLATION,
                violation=VIOLATION_COUNT,
                reason=(
                    f"本次要出 {request.result_count} 条，超过岗位「{policy.role}」"
                    f"单次 {policy.max_results} 条的上限，已按原样拒绝"
                    "（不截断成半截结果）"
                ),
                limit=policy.max_results,
                actual=request.result_count,
            )

        if policy.require_audit and self.ledger is None:
            return PolicyDecision(
                allowed=False,
                role=request.role,
                operation=request.operation,
                code=ErrorCode.POLICY_UNAVAILABLE,
                violation=VIOLATION_AUDIT,
                reason="该岗位要求强制审计，但审计台账不可用，已拒绝出数",
                limit="审计台账可用",
                actual="未配置",
            )

        return PolicyDecision(
            allowed=True,
            role=policy.role,
            operation=request.operation,
            limit=policy.max_results,
            actual=request.result_count,
        )

    # -- 强制 ---------------------------------------------------------------

    def enforce(
        self,
        request: PolicyRequest,
        *,
        items: Optional[Sequence[Any]] = None,
    ) -> PolicyDecision:
        """强制执行：放行则返回判定结论，越界则**记审计并抛错**。

        ``items`` 给出真实结果集时，条数按 ``len(items)`` 重算 ——
        条数上限看的是**实际要出的东西**，不是调用方自己报的数。
        """
        if items is not None:
            request = replace(request, result_count=len(items))
        decision = self.check(request)
        if decision.allowed:
            self._record_grant(request, decision)
            return decision
        self._record_denial(request, decision)
        raise PolicyDeniedError(decision)

    def enforce_items(
        self, request: PolicyRequest, items: Sequence[Any]
    ) -> List[Any]:
        """放行才把结果交出去；越界直接抛错，**不返回半截结果**。"""
        self.enforce(request, items=items)
        return list(items)

    # -- 留痕 ---------------------------------------------------------------

    def _record_grant(self, request: PolicyRequest, decision: PolicyDecision) -> None:
        """放行的访问也记审计（任务 36）：只记元数据与住院号哈希，不记明细。

        只记「谁、什么岗位、查了哪次住院（哈希）、出了多少条」——
        不记项目名与金额，台账不是病历副本。
        """
        if self.ledger is None:
            return
        self.ledger.record(
            action=ACTION_ACCESS_GRANTED,
            actor=request.actor or request.role or "（未署名）",
            role=request.role,
            admission_hash=admission_hash(request.admission_no),
            result=RESULT_OK,
            detail_ref=f"{request.operation}:{decision.actual}条",
        )

    def _record_denial(self, request: PolicyRequest, decision: PolicyDecision) -> None:
        """被拒绝的访问也记审计：只记元数据与住院号哈希，不记明细。"""
        if self.ledger is None:
            return
        self.ledger.record(
            action=ACTION_POLICY_DENIED,
            actor=request.actor or request.role or "（未署名）",
            role=request.role,
            admission_hash=admission_hash(request.admission_no),
            result=decision.code,
            detail_ref=_violation_detail(decision),
        )

    # -- 自述 ---------------------------------------------------------------

    def describe(self) -> Dict[str, Any]:
        """给 doctor / 界面看的策略摘要（不含任何患者数据）。"""
        payload = self.policies.as_dict()
        payload["audit_available"] = self.ledger is not None
        return payload


# ---------------------------------------------------------------------------
# 判定辅助
# ---------------------------------------------------------------------------


def _admission_problem(policy: RolePolicy, admission_no: str) -> str:
    """住院号格式校验：不合规给一句能直接读的中文。"""
    text = str(admission_no or "").strip()
    if not text:
        return "住院号为空，无法核对岗位可查范围，已拒绝出数"
    pattern = policy.admission_no_pattern or DEFAULT_ADMISSION_PATTERN
    try:
        matched = re.fullmatch(pattern, text) is not None
    except re.error:
        # 策略表里的正则写坏了 —— 按不合规处理（不放行）
        return "岗位策略表里的住院号格式规则有误，无法核对，已拒绝出数"
    if not matched:
        return (
            f"住院号格式与岗位「{policy.role}」的可查范围不符"
            f"（要求 {pattern}），已拒绝出数"
        )
    return ""


def _dept_problem(
    policy: RolePolicy, request: PolicyRequest
) -> Optional[Tuple[str, str, Any, Any]]:
    """科室范围核对：请求科室与本次数据涉及的科室都要在范围内。"""
    targets: List[str] = []
    for name in (request.dept, *request.depts):
        text = str(name or "").strip()
        if text and text not in targets:
            targets.append(text)
    if not targets:
        return None
    for dept in targets:
        if not policy.allows_dept(dept):
            return (
                VIOLATION_DEPT,
                f"科室「{dept}」不在岗位「{policy.role}」的可查范围内，已拒绝出数",
                list(policy.allowed_depts) or "（未授权任何科室）",
                dept,
            )
    return None


def _window_problem(
    policy: RolePolicy, request: PolicyRequest
) -> Optional[Tuple[str, str, Any, Any]]:
    """可查时间窗核对：太早的数据、超出固定边界的数据都拒绝。"""
    now = request.now or datetime.now(tz=SHANGHAI_TZ)
    start = request.since or request.occurred_at
    end = request.until or request.occurred_at

    fixed_start = _parse_date(policy.window_start)
    fixed_end = _parse_date(policy.window_end)

    if policy.lookback_days <= 0 and fixed_start is None and fixed_end is None:
        return None  # 该岗位没有时间窗约束

    if start is None and end is None:
        return (
            VIOLATION_WINDOW,
            "本次查询没有时间锚点，无法核对岗位的可查时间窗，已拒绝出数",
            policy.lookback_days or f"{policy.window_start}~{policy.window_end}",
            "（无时间锚点）",
        )

    if policy.lookback_days > 0 and start is not None:
        floor = now - timedelta(days=policy.lookback_days)
        if start < floor:
            return (
                VIOLATION_WINDOW,
                (
                    f"本次数据的时间早于岗位「{policy.role}」可查的最近 "
                    f"{policy.lookback_days} 天，已拒绝出数"
                ),
                f"最近 {policy.lookback_days} 天",
                start.date().isoformat(),
            )

    if fixed_start is not None and start is not None and start.date() < fixed_start:
        return (
            VIOLATION_WINDOW,
            f"本次数据的时间早于岗位「{policy.role}」可查时间窗的起点，已拒绝出数",
            fixed_start.isoformat(),
            start.date().isoformat(),
        )

    if fixed_end is not None and end is not None and end.date() > fixed_end:
        return (
            VIOLATION_WINDOW,
            f"本次数据的时间晚于岗位「{policy.role}」可查时间窗的终点，已拒绝出数",
            fixed_end.isoformat(),
            end.date().isoformat(),
        )

    return None


def _violation_detail(decision: PolicyDecision) -> str:
    """审计留痕用的简短说明：只写维度与数值，**不写明细、不写住院号**。"""
    if not decision.violation:
        return decision.code
    if decision.actual in (None, ""):
        return f"{decision.violation}:{decision.code}"
    return f"{decision.violation}:{decision.actual}（限 {decision.limit}）"


#: 进程内共享的默认闸门（读一次就够）
_DEFAULT_GATE: Optional[PolicyGate] = None


def default_policy_gate(ledger: Optional[AuditLedger] = None) -> PolicyGate:
    """取默认闸门：策略表读不到时是「全部拒绝」的闸门。"""
    global _DEFAULT_GATE
    if _DEFAULT_GATE is None:
        _DEFAULT_GATE = PolicyGate(load_policy_set(), ledger)
    return _DEFAULT_GATE


def reset_default_policy_gate() -> None:
    """重置默认闸门（改了 ``FEE_POLICY_FILE`` 后要重载时用）。"""
    global _DEFAULT_GATE
    _DEFAULT_GATE = None


__all__ = [
    "ALL_DEPTS",
    "BASELINE_FILE",
    "DEFAULT_ADMISSION_PATTERN",
    "DEFAULT_MAX_RESULTS",
    "OP_ATTRIBUTION",
    "OP_DOCTOR",
    "OP_EXPORT",
    "OP_EXPLANATION_ARCHIVE",
    "OP_REFUND_APPLY",
    "OP_REFUND_APPROVE",
    "POLICY_FILE_ENV",
    "VIOLATION_ADMISSION",
    "VIOLATION_AUDIT",
    "VIOLATION_COUNT",
    "VIOLATION_DEPT",
    "VIOLATION_OPERATION",
    "VIOLATION_POLICY_UNAVAILABLE",
    "VIOLATION_ROLE",
    "VIOLATION_WINDOW",
    "PolicyDeniedError",
    "PolicyDecision",
    "PolicyGate",
    "PolicyRequest",
    "PolicySet",
    "RolePolicy",
    "default_policy_gate",
    "deny_all_policy",
    "load_policy_set",
    "reset_default_policy_gate",
]
