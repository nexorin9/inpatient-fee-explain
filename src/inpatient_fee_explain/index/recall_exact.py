"""召回器 ①精确键：按医嘱号 / 执行号 / 费用行号精确命中。

三路召回里**最稳的一路**：HIS 里的医嘱号、执行号、费用行号都是主键，
命中就是命中，不存在"像不像"的问题。它的作用有两个：

1. **兜底**：另两路（中文 BM25、项目内涵类别）都可能召回不上，
   精确键这一路永远能给出"这条费用行到底对应哪条医嘱"的硬证据；
2. **锚点**：融合排序时，精确键命中的片段权重最高 —— 依据卡上
   "对应医嘱"这一项必须是主键级证据，不能靠词面相似度蒙出来。

命中片段一律带 ``source_row_ref``（HIS 行号），依据卡据此点回原文行。
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence

from ..adapters.base import ENTITY_EXECUTION, ENTITY_FEE, ENTITY_NOTE, ENTITY_ORDER
from .recall_base import RecallHit
from .store import IndexStore

#: 通道名（融合时按它加权）
CHANNEL = "exact"

#: 通道中文名（界面显示用）
CHANNEL_NAME = "精确键"

#: 各键 → 实体种类
KEY_ENTITY: Dict[str, str] = {
    "fee_line_id": ENTITY_FEE,
    "order_no": ENTITY_ORDER,
    "execution_no": ENTITY_EXECUTION,
    "note_id": ENTITY_NOTE,
}

#: 查一次时的默认返回条数上限
DEFAULT_LIMIT = 50


class ExactKeyRecall:
    """精确键召回通道。"""

    channel = CHANNEL
    name = CHANNEL_NAME

    def __init__(self, store: IndexStore) -> None:
        self.store = store

    def search(
        self,
        *,
        admission_hash: str = "",
        fee_line_id: str = "",
        order_no: str = "",
        execution_no: str = "",
        note_id: str = "",
        limit: int = DEFAULT_LIMIT,
        **_ignored: Any,
    ) -> List[RecallHit]:
        """按主键召回片段。

        ``admission_hash`` 给了就限定住院范围（住院号明文不出内存，
        这里用的是加盐 HMAC）；不给则按主键全局命中。
        """
        hits: List[RecallHit] = []
        seen = set()
        queries = (
            (ENTITY_FEE, fee_line_id),
            (ENTITY_ORDER, order_no),
            (ENTITY_EXECUTION, execution_no),
            (ENTITY_NOTE, note_id),
        )
        for entity, entity_key in queries:
            if not entity_key:
                continue
            entry = self.store.get(admission_hash, entity, entity_key)
            if entry is None:
                continue
            hit = entry.to_hit(channel=self.channel)
            if hit.key in seen:
                continue
            seen.add(hit.key)
            hits.append(hit)
            if len(hits) >= limit:
                break
        return hits

    def search_many(
        self,
        keys: Iterable[str],
        *,
        entity: str = ENTITY_ORDER,
        admission_hash: str = "",
        limit: int = DEFAULT_LIMIT,
    ) -> List[RecallHit]:
        """按一批主键召回（一次医嘱号列表 → 一批医嘱片段）。"""
        hits: List[RecallHit] = []
        seen = set()
        for entity_key in keys:
            if not entity_key:
                continue
            entry = self.store.get(admission_hash, entity, entity_key)
            if entry is None:
                continue
            hit = entry.to_hit(channel=self.channel)
            if hit.key in seen:
                continue
            seen.add(hit.key)
            hits.append(hit)
            if len(hits) >= limit:
                break
        return hits


def recall_exact(
    store: IndexStore,
    *,
    admission_hash: str = "",
    fee_line_id: str = "",
    order_no: str = "",
    execution_no: str = "",
    note_id: str = "",
    limit: int = DEFAULT_LIMIT,
) -> List[RecallHit]:
    """函数式入口：一次性按主键召回（供归因主路径直接调用）。"""
    return ExactKeyRecall(store).search(
        admission_hash=admission_hash,
        fee_line_id=fee_line_id,
        order_no=order_no,
        execution_no=execution_no,
        note_id=note_id,
        limit=limit,
    )


__all__ = [
    "CHANNEL",
    "CHANNEL_NAME",
    "DEFAULT_LIMIT",
    "KEY_ENTITY",
    "ExactKeyRecall",
    "recall_exact",
]
