"""工作流层：五步归因的会话状态机、工具目录与步骤实现。

* :mod:`~inpatient_fee_explain.workflow.steps` —— 五步（绑定 → 执行匹配 →
  片段召回 → 勾稽内涵 → 退费建议）；
* :mod:`~inpatient_fee_explain.workflow.tools` —— 工具目录 + 形状校验 +
  单步异常不中断；
* :mod:`~inpatient_fee_explain.workflow.session` —— 会话状态机（SQLite 持久化、
  跨重启可恢复、同住院号并发互斥）。
"""

from .session import (
    AttributionSession,
    SessionConflictError,
    SessionResult,
    StepOutcome,
    StepRecord,
    WorkflowStore,
)
from .steps import (
    STEP_SEQUENCE,
    AttributionData,
    build_default_catalog,
)
from .tools import (
    ReservedToolNameError,
    ToolCatalog,
    ToolNotFoundError,
    ToolOutcome,
    ToolShapeError,
    ToolSpec,
)

__all__ = [
    "STEP_SEQUENCE",
    "AttributionData",
    "AttributionSession",
    "ReservedToolNameError",
    "SessionConflictError",
    "SessionResult",
    "StepOutcome",
    "StepRecord",
    "ToolCatalog",
    "ToolNotFoundError",
    "ToolOutcome",
    "ToolShapeError",
    "ToolSpec",
    "WorkflowStore",
    "build_default_catalog",
]
