"""工具目录：五步归因的每一步是一个确定性工具。

沿用参考产品的事件驱动多步骨架（见 ``spec.md`` → ``开源对照``）：源实现把多步
挂成 ``@step`` 链，每一步调用的工具在 ``_call_tool`` 里被兜住 —— 工具内部抛异常
不会掐断整条流程，而是转成 ``ToolOutput(is_error=True)`` 继续往下走；工具目录
在 ``validate_tools`` 里校验，保留名直接拒绝注册。

本产品按同一语义重写（**不 import 源包**）：

* **工具目录**：五步各一个工具，注册阶段就把问题挑出来 —— 保留名拒绝、
  重名拒绝、返回结构缺字段拒绝。别等跑到那一步才炸。
* **形状校验**：工具必须返回带约定字段的字典；返回的不是字典、或缺了约定
  字段，都算形状错误，同样转成错误输出而不是往上抛。
* **单步异常不中断**：工具体内抛任何异常都被兜住，转成 ``is_error`` 的结果，
  其余步骤照常跑完。**单步失败不静默**：错误类型、错误文本、可重试与否都带
  出来，界面与审计都能引用（与适配层错误契约一致：业务层只认错误码，不认
  异常文本）。

工具返回的每一份结果都必须**可 JSON 序列化** —— 会话状态要落 SQLite，
跨重启还要能恢复，存不下就等于没存。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from ..adapters.base import FeeError

#: 保留工具名：这些名字归会话框架自己用，工具占了会跟状态机抢词
RESERVED_TOOL_NAMES: frozenset = frozenset(
    {
        "handoff",   # 源实现保留名（见 base_agent.py validate_tools）
        "session",   # 会话对象
        "state",     # 跨步骤状态
        "step",      # 步骤本身
        "event",     # 步骤事件
        "stop",      # 终止信号
    }
)

#: 错误类型：工具没注册
ERR_TOOL_NOT_FOUND = "TOOL_NOT_FOUND"
#: 错误类型：工具返回结构不符
ERR_TOOL_SHAPE_MISMATCH = "TOOL_SHAPE_MISMATCH"
#: 错误类型：工具体内抛出的异常
ERR_TOOL_RAISED = "TOOL_RAISED"


class ToolError(Exception):
    """工具目录相关错误的基类。"""


class ReservedToolNameError(ToolError):
    """工具用了保留名 —— 会跟会话框架抢词，不能放行。"""


class DuplicateToolError(ToolError):
    """同一个工具名注册了两次 —— 后注册的会顶掉先注册的，不能放行。"""


class ToolNotFoundError(ToolError):
    """按名字找不到工具。"""


class ToolShapeError(ToolError):
    """工具返回的结构与约定不符（不是字典 / 缺约定字段）。"""


@dataclass(frozen=True)
class ToolSpec:
    """一个工具的登记信息。"""

    name: str
    step: str
    handler: Callable[[Mapping[str, Any]], Mapping[str, Any]]
    required_fields: Tuple[str, ...] = ()
    description: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "step": self.step,
            "required_fields": list(self.required_fields),
            "description": self.description,
        }


@dataclass
class ToolOutcome:
    """一次工具调用的结果。

    字段与源实现的 ``ToolOutput`` 对齐：``content`` / ``raw_input`` /
    ``raw_output`` / ``is_error``，另加本产品需要的 ``error_type`` 与
    ``retryable``（界面据此提示「可重试」还是「要人工处理」）。
    """

    tool_name: str
    step: str
    ok: bool = True
    content: str = ""
    result: Dict[str, Any] = field(default_factory=dict)
    is_error: bool = False
    error_type: str = ""
    error_message: str = ""
    retryable: bool = False
    elapsed_ms: float = 0.0
    raw_input: Dict[str, Any] = field(default_factory=dict)
    raw_output: Any = None
    exception: Optional[BaseException] = None

    @property
    def summary(self) -> str:
        """工具自己给的一句话摘要（成功时来自结果里的 ``summary``）。"""
        if self.ok:
            return str(self.result.get("summary", "") or self.content)
        return self.error_message

    def as_dict(self) -> Dict[str, Any]:
        """可 JSON 化的形态（会话状态要落库）。"""
        return {
            "tool_name": self.tool_name,
            "step": self.step,
            "ok": self.ok,
            "content": self.content,
            "result": dict(self.result),
            "is_error": self.is_error,
            "error_type": self.error_type,
            "error_message": self.error_message,
            "retryable": self.retryable,
            "elapsed_ms": round(self.elapsed_ms, 3),
        }


def _check_json_safe(value: Any, *, where: str) -> None:
    """工具结果必须能落库：JSON 序列化不过就当场报错，别等写库时炸。"""
    try:
        json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ToolShapeError(f"{where} 不是可 JSON 序列化的结构：{exc}") from exc


class ToolCatalog:
    """工具目录：注册、查、跑。

    注册阶段守住三道门（保留名 / 重名 / 返回结构），运行阶段守住第四道
    （单步异常转错误输出，不掐断整条流程）。
    """

    def __init__(self) -> None:
        self._specs: Dict[str, ToolSpec] = {}
        self._order: List[str] = []

    # -- 注册 ---------------------------------------------------------------

    def register(self, spec: ToolSpec) -> ToolSpec:
        """登记一个工具。名字非法就当场拒，不给「先注册上去再说」的机会。"""
        name = (spec.name or "").strip()
        if not name:
            raise ToolError("工具名字不能为空")
        if name in RESERVED_TOOL_NAMES:
            raise ReservedToolNameError(
                f"工具名 {name} 是保留名（会话框架自己要用），换一个"
            )
        if name in self._specs:
            raise DuplicateToolError(f"工具 {name} 已经注册过了")
        if not callable(spec.handler):
            raise ToolError(f"工具 {name} 的处理函数不可调用")
        stored = ToolSpec(
            name=name,
            step=spec.step,
            handler=spec.handler,
            required_fields=tuple(spec.required_fields),
            description=spec.description,
        )
        self._specs[name] = stored
        self._order.append(name)
        return stored

    def register_tool(
        self,
        name: str,
        step: str,
        handler: Callable[[Mapping[str, Any]], Mapping[str, Any]],
        *,
        required_fields: Sequence[str] = (),
        description: str = "",
    ) -> ToolSpec:
        """便捷登记（省得每次构造 :class:`ToolSpec`）。"""
        return self.register(
            ToolSpec(
                name=name,
                step=step,
                handler=handler,
                required_fields=tuple(required_fields),
                description=description,
            )
        )

    # -- 查询 ---------------------------------------------------------------

    def get(self, name: str) -> ToolSpec:
        spec = self._specs.get((name or "").strip())
        if spec is None:
            raise ToolNotFoundError(f"没有名为 {name} 的工具")
        return spec

    def names(self) -> List[str]:
        """按注册顺序给出工具名。"""
        return list(self._order)

    def steps(self) -> List[str]:
        """按注册顺序给出工具所属的步骤。"""
        return [self._specs[name].step for name in self._order]

    def tool_for_step(self, step: str) -> ToolSpec:
        """按步骤取工具。五步各一个工具，取不到就是目录没配好。"""
        for name in self._order:
            spec = self._specs[name]
            if spec.step == step:
                return spec
        raise ToolNotFoundError(f"步骤 {step} 没有对应的工具")

    def describe(self) -> List[Dict[str, Any]]:
        """目录清单（给 doctor 自检与文档用）。"""
        return [self._specs[name].as_dict() for name in self._order]

    # -- 运行 ---------------------------------------------------------------

    def run(self, name: str, payload: Mapping[str, Any]) -> ToolOutcome:
        """跑一个工具。**任何异常都在这里兜住**，不往上抛。

        这样单步失败只是这一步的结果变成 ``is_error``，其余步骤照常跑 ——
        依据卡宁可少一项，也不能整张卡都出不来。
        """
        try:
            spec = self.get(name)
        except ToolNotFoundError as exc:
            return ToolOutcome(
                tool_name=name,
                step="",
                ok=False,
                content=str(exc),
                is_error=True,
                error_type=ERR_TOOL_NOT_FOUND,
                error_message=str(exc),
                retryable=False,
                raw_input=dict(payload or {}),
            )

        started = time.perf_counter()
        try:
            raw = spec.handler(dict(payload or {}))
        except Exception as exc:  # noqa: BLE001 - 单步失败不掐断整条归因
            elapsed = (time.perf_counter() - started) * 1000.0
            return ToolOutcome(
                tool_name=spec.name,
                step=spec.step,
                ok=False,
                content=str(exc),
                is_error=True,
                error_type=_error_type(exc),
                error_message=_error_message(exc),
                retryable=_retryable(exc),
                elapsed_ms=elapsed,
                raw_input=dict(payload or {}),
                raw_output=str(exc),
                exception=exc,
            )

        elapsed = (time.perf_counter() - started) * 1000.0
        try:
            result = _check_shape(spec, raw)
            _check_json_safe(result, where=f"工具 {spec.name} 的返回结果")
        except ToolShapeError as exc:
            return ToolOutcome(
                tool_name=spec.name,
                step=spec.step,
                ok=False,
                content=str(exc),
                is_error=True,
                error_type=ERR_TOOL_SHAPE_MISMATCH,
                error_message=str(exc),
                retryable=False,
                elapsed_ms=elapsed,
                raw_input=dict(payload or {}),
                raw_output=raw,
                exception=exc,
            )

        return ToolOutcome(
            tool_name=spec.name,
            step=spec.step,
            ok=True,
            content=str(result.get("summary", "") or ""),
            result=result,
            is_error=False,
            elapsed_ms=elapsed,
            raw_input=dict(payload or {}),
            raw_output=result,
        )


def _check_shape(spec: ToolSpec, raw: Any) -> Dict[str, Any]:
    """形状校验：必须是字典，且带齐约定字段。"""
    if not isinstance(raw, Mapping):
        raise ToolShapeError(
            f"工具 {spec.name} 返回的不是字典（实际是 {type(raw).__name__}）"
        )
    missing = [field for field in spec.required_fields if field not in raw]
    if missing:
        raise ToolShapeError(
            f"工具 {spec.name} 返回结构不符：缺 {'、'.join(missing)}"
        )
    return dict(raw)


def _error_type(exc: BaseException) -> str:
    """错误类型：适配层错误取错误码，其余取异常类名。"""
    code = str(getattr(exc, "code", "") or "").strip()
    return code or type(exc).__name__


def _error_message(exc: BaseException) -> str:
    message = str(getattr(exc, "message", "") or "").strip()
    return message or str(exc) or type(exc).__name__


def _retryable(exc: BaseException) -> bool:
    """可重试与否：只认错误契约里的标志，不猜。"""
    return bool(getattr(exc, "retryable", False))


__all__ = [
    "ERR_TOOL_NOT_FOUND",
    "ERR_TOOL_RAISED",
    "ERR_TOOL_SHAPE_MISMATCH",
    "RESERVED_TOOL_NAMES",
    "DuplicateToolError",
    "ReservedToolNameError",
    "ToolCatalog",
    "ToolError",
    "ToolNotFoundError",
    "ToolOutcome",
    "ToolShapeError",
    "ToolSpec",
]
