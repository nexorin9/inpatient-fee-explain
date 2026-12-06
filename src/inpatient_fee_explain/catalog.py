"""项目目录类字典（最小基线）。

任务 1 只带最小可跑的一条：计费方式推断所需的「项目码 → 计费方式」目录。
任务 11 会把 14 类费用归集字典、项目内涵矩阵一并落到本模块的基线里；
任务 21 会补齐内涵类别召回所需的字典。

字典一律外置可更新：**未覆盖就是未覆盖**，不在这里猜。
"""

from __future__ import annotations

from typing import Dict, Optional

CHARGE_TYPE_PER_TIME = "按次"
CHARGE_TYPE_PER_DAY = "按日"
CHARGE_TYPE_PER_QUANTITY = "按量"

CHARGE_TYPES = (CHARGE_TYPE_PER_TIME, CHARGE_TYPE_PER_DAY, CHARGE_TYPE_PER_QUANTITY)

#: 项目码 → 计费方式（费用明细里「计费方式」列为空时按此推断，并在结论里标「推断」）
CHARGE_TYPE_BY_ITEM_CODE: Dict[str, str] = {
    "0306001": CHARGE_TYPE_PER_TIME,   # 雾化吸入
}

#: 医嘱内容 → 计费方式。显式「按量 / 按日 / 按次」优先，其次才用弱特征词。
_EXPLICIT_MARKERS = (
    (CHARGE_TYPE_PER_QUANTITY, ("按量",)),
    (CHARGE_TYPE_PER_DAY, ("按日",)),
    (CHARGE_TYPE_PER_TIME, ("按次",)),
)

_WEAK_MARKERS = (
    (CHARGE_TYPE_PER_QUANTITY, ("毫升", "ml", "克", "支", "瓶")),
    (CHARGE_TYPE_PER_DAY, ("每日",)),
)


def infer_charge_type_from_item_code(item_code: str) -> Optional[str]:
    """按项目码目录推断计费方式；目录未覆盖返回 None（不猜）。"""
    return CHARGE_TYPE_BY_ITEM_CODE.get(item_code)


def infer_charge_type_from_order_text(order_content: str) -> Optional[str]:
    """按医嘱内容推断医嘱的计费方式；判不出返回 None（不猜）。"""
    text = (order_content or "").strip()
    if not text:
        return None
    lowered = text.lower()
    for charge_type, markers in _EXPLICIT_MARKERS:
        if any(marker in lowered for marker in markers):
            return charge_type
    for charge_type, markers in _WEAK_MARKERS:
        if any(marker in lowered for marker in markers):
            return charge_type
    return None
