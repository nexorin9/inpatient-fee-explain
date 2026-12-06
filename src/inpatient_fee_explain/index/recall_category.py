"""召回器 ③：项目内涵类别字典召回。

三路召回里**唯一一路不靠词面**的通道。精确键那一路认主键（医嘱号 / 执行号），
中文 BM25 那一路认「说得像不像」；只有这一路认**结构化字典**：

    项目码 → 14 类归集类别 + 院内内涵类别

为什么必须有它：家属问「这笔钱是不是已经包在另一项里了」，
这个问题**问的不是措辞，是口径**。词面再像也不能回答「A 的内涵里
含不含 B」——那要靠院内项目内涵分组（字典）与归集类别（字典）说话。
R3（重复收费）/ R4（分解项目收费）的依据来源就在这一路。

**字典未覆盖即未覆盖**：项目码不在字典里就返回空集并标「字典未覆盖」，
**绝不猜一个类别**——猜出来的类别会顺着依据卡流到退费建议上，
带着错的出处比没有出处更糟。同理，本次住院里**字典没收录的项目码**
不进同类分组（它们可能同类也可能不同，判不了就明说）。

**字典文件读不到 / 解析不了**时这一路**缺席**（标「字典不可用」），
由融合层（任务 22 / 23）按剩余路数继续并在依据卡上标「基于 2/3 路」，
不静默当作三路用。

命中片段一律带 ``source_row_ref``（HIS 行号），依据卡据此点回原文行。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from ..adapters.base import ENTITY_FEE, ENTITY_ORDER
from ..config.category_dictionary import (
    STATUS_COVERED,
    STATUS_MISS,
    STATUS_UNAVAILABLE,
    CategoryDictionary,
    CategoryEntry,
    default_category_dictionary,
)
from .recall_base import RecallHit
from .store import IndexStore

#: 通道名（融合时按它加权）
CHANNEL = "category"

#: 通道中文名（界面显示用）
CHANNEL_NAME = "项目内涵类别"

#: 查一次时的默认返回条数上限
DEFAULT_LIMIT = 50

#: 一次扫描最多看多少条索引条目
DEFAULT_SCAN_LIMIT = 5000

#: 默认扫描哪几类实体（费用行 + 医嘱；执行记录与病历片段不是「项目」）
DEFAULT_ENTITIES = (ENTITY_FEE, ENTITY_ORDER)

#: 命中依据标签
MATCH_CONNOTATION = "同内涵类别"
MATCH_CATEGORY = "同归集类别"
MATCH_SELF = "查询项自身"

#: 两类命中的分值（内涵类别是强依据，归集类别是弱依据；供 RRF 融合排序）
SCORE_CONNOTATION = 1.0
SCORE_CATEGORY = 0.5


@dataclass
class CategoryRecallResult:
    """一次类别召回的结果（含字典口径状态）。

    ``search()`` 只返回命中片段（通道协议），但「字典未覆盖」这类状态
    **不能靠空集表达** —— 空集分不清「没有同类项目」和「字典查不到」，
    所以这里把状态、标签、备注都带出来。
    """

    hits: List[RecallHit] = field(default_factory=list)
    status: str = STATUS_COVERED
    label: str = ""
    item_code: str = ""
    category_14: str = ""
    category_name: str = ""
    connotation_class: str = ""
    notes: List[str] = field(default_factory=list)
    uncovered_items: int = 0
    dictionary_version: str = ""

    @property
    def dictionary_covered(self) -> bool:
        """字典是否覆盖了查询项目码。"""
        return self.status == STATUS_COVERED

    @property
    def available(self) -> bool:
        """这一路能不能用（字典不可用时为 False，融合层据此标「基于 2/3 路」）。"""
        return self.status != STATUS_UNAVAILABLE

    def as_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "label": self.label,
            "item_code": self.item_code,
            "category_14": self.category_14,
            "category_name": self.category_name,
            "connotation_class": self.connotation_class,
            "notes": list(self.notes),
            "uncovered_items": self.uncovered_items,
            "dictionary_version": self.dictionary_version,
            "hits": [hit.as_dict() for hit in self.hits],
        }


class CategoryRecall:
    """召回器 ③：项目内涵类别字典召回通道。"""

    channel = CHANNEL
    name = CHANNEL_NAME

    def __init__(
        self,
        store: IndexStore,
        *,
        dictionary: Optional[CategoryDictionary] = None,
        scan_limit: int = DEFAULT_SCAN_LIMIT,
    ) -> None:
        self.store = store
        self._dictionary = dictionary or default_category_dictionary()
        self._scan_limit = max(1, int(scan_limit))

    # -- 对外 ---------------------------------------------------------------

    @property
    def dictionary(self) -> CategoryDictionary:
        return self._dictionary

    def search(self, **kwargs: Any) -> List[RecallHit]:
        """通道协议入口：只返回命中片段（单路失败由调用方兜住）。"""
        return self.recall(**kwargs).hits

    def recall(
        self,
        *,
        item_code: str = "",
        fee_line_id: str = "",
        admission_hash: str = "",
        entity: str = "",
        limit: int = DEFAULT_LIMIT,
        include_self: bool = False,
        **_ignored: Any,
    ) -> CategoryRecallResult:
        """按项目码召回「同类项目」片段。

        ``item_code`` 不给时可用 ``fee_line_id`` 反查（归因主路径里
        拿到的是费用行，不一定拿着项目码）。
        """
        result = CategoryRecallResult()
        dictionary = self._dictionary

        # 1) 字典本身不可用 → 这一路缺席（不是「没查到」）
        if not dictionary.available:
            result.status = STATUS_UNAVAILABLE
            result.label = "字典不可用 · 该路缺席"
            result.notes.append(dictionary.degraded_reason or "字典不可用")
            result.dictionary_version = dictionary.version
            return result

        # 2) 解析查询项目码
        code = str(item_code or "").strip()
        if not code and fee_line_id:
            code = self._item_code_of(fee_line_id, admission_hash)
        if not code:
            result.status = STATUS_MISS
            result.label = "字典未覆盖 · 不猜类别"
            result.notes.append("没给项目码，也没法按费用行号反查到项目码")
            result.dictionary_version = dictionary.version
            return result

        # 3) 字典查项目码
        entry = dictionary.lookup(code)
        if entry is None:
            result.status = STATUS_MISS
            result.label = "字典未覆盖 · 不猜类别"
            result.item_code = code
            result.notes.append(f"字典未覆盖：项目码 {code} 未收录，不猜类别")
            result.dictionary_version = dictionary.version
            return result

        result.item_code = code
        result.category_14 = entry.category_14
        result.category_name = dictionary.category_name(entry.category_14)
        result.connotation_class = entry.connotation_class
        result.dictionary_version = dictionary.version

        # 4) 同类集合：同内涵类别（强）+ 同归集类别（弱）
        class_codes = set(dictionary.items_in_class(entry.connotation_class))
        category_codes = set(dictionary.items_in_category(entry.category_14))
        class_codes.discard(code)
        category_codes.discard(code)

        # 5) 在住院范围内扫索引条目
        entities: Sequence[str] = (entity,) if entity else DEFAULT_ENTITIES
        hits: List[RecallHit] = []
        for kind in entities:
            for item in self.store.entries(
                admission_hash=admission_hash, entity=kind, limit=self._scan_limit
            ):
                payload = item.payload or {}
                other_code = str(payload.get("item_code") or "").strip()
                if not other_code:
                    result.uncovered_items += 1
                    continue
                if other_code == code:
                    if not include_self:
                        continue
                    other_entry = entry
                    basis, score = MATCH_SELF, SCORE_CONNOTATION
                else:
                    other_entry = dictionary.lookup(other_code)
                    if other_entry is None:
                        # 字典没收录 → 判不了是不是同类，**不进分组**（不猜）
                        result.uncovered_items += 1
                        continue
                    if other_code in class_codes:
                        basis, score = MATCH_CONNOTATION, SCORE_CONNOTATION
                    elif other_code in category_codes:
                        basis, score = MATCH_CATEGORY, SCORE_CATEGORY
                    else:
                        continue
                hit = item.to_hit(channel=self.channel, score=score)
                hit.metadata.update(
                    {
                        "category_14": other_entry.category_14,
                        "category_name": dictionary.category_name(other_entry.category_14),
                        "connotation_class": other_entry.connotation_class,
                        "match_basis": basis,
                        "item_code": other_code,
                        "dictionary_status": STATUS_COVERED,
                        "dictionary_version": dictionary.version,
                    }
                )
                self._annotate_mismatch(hit, payload, other_entry, result)
                hits.append(hit)

        # 6) 排序（同内涵类别在前，同分按行号，保证结果可复现）+ 截断
        hits.sort(key=lambda hit: (-hit.score, hit.source_row_ref, hit.entity_key))
        result.hits = hits[: max(0, int(limit))]

        if result.hits:
            result.label = f"字典已覆盖 · 同类项目 {len(result.hits)} 条"
        else:
            result.label = "字典已覆盖 · 本次住院无同类项目"
        if result.uncovered_items:
            result.notes.append(
                f"本次住院有 {result.uncovered_items} 条记录的项目码不在字典里，未参与同类分组"
            )
        return result

    # -- 内部 ---------------------------------------------------------------

    def _item_code_of(self, fee_line_id: str, admission_hash: str) -> str:
        """按费用行号反查项目码（归因主路径只拿着费用行）。"""
        if not fee_line_id:
            return ""
        item = self.store.get(admission_hash, ENTITY_FEE, fee_line_id)
        if item is None:
            return ""
        return str((item.payload or {}).get("item_code") or "").strip()

    def _annotate_mismatch(
        self,
        hit: RecallHit,
        payload: Dict[str, Any],
        entry: CategoryEntry,
        result: CategoryRecallResult,
    ) -> None:
        """字典类别与 HIS 费用类别不一致时**明说**（不静默，也不改数）。

        这通常是院内字典与 HIS 口径漂了 —— 收费员看到的是「字典口径要更新」，
        而不是一条悄悄换掉口径的结论。
        """
        his_category = str(payload.get("category_14") or "").strip()
        if not his_category or his_category == entry.category_14:
            return
        hit.metadata["his_category_14"] = his_category
        hit.metadata["category_mismatch"] = True
        note = (
            f"项目码 {hit.metadata.get('item_code', '')} 的字典归集类别 "
            f"{entry.category_14} 与 HIS 费用类别 {his_category} 不一致（{hit.source_row_ref}）"
        )
        if note not in result.notes:
            result.notes.append(note)


def recall_category(
    store: IndexStore,
    *,
    item_code: str = "",
    fee_line_id: str = "",
    admission_hash: str = "",
    entity: str = "",
    limit: int = DEFAULT_LIMIT,
    include_self: bool = False,
    dictionary: Optional[CategoryDictionary] = None,
) -> CategoryRecallResult:
    """函数式入口：一次性做一次项目内涵类别召回。"""
    return CategoryRecall(store, dictionary=dictionary).recall(
        item_code=item_code,
        fee_line_id=fee_line_id,
        admission_hash=admission_hash,
        entity=entity,
        limit=limit,
        include_self=include_self,
    )


__all__ = [
    "CHANNEL",
    "CHANNEL_NAME",
    "DEFAULT_ENTITIES",
    "DEFAULT_LIMIT",
    "DEFAULT_SCAN_LIMIT",
    "MATCH_CATEGORY",
    "MATCH_CONNOTATION",
    "MATCH_SELF",
    "SCORE_CATEGORY",
    "SCORE_CONNOTATION",
    "CategoryRecall",
    "CategoryRecallResult",
    "recall_category",
]
