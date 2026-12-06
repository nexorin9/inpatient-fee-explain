"""项目内涵类别字典（外置，可更新）。

这一路召回（召回器 ③）回答的是家属追问里最扎心的一句：
**「这笔钱是不是已经包含在另一项里？」** 要回答它，靠的不是词面相似，
而是**结构化字典**——项目码 → 14 类归集类别 + 院内内涵类别。
有了这个映射，本次住院里的「同类项目」就能被结构化地捞出来，
作为 R3（重复收费）/ R4（分解项目收费）的依据来源。

为什么外置成配置而不是写死在代码里：项目目录与内涵分组**归医院管**，
信息科核对后改这一份文件即可生效，不必改代码、不必等发版。
与 ``db_views.py``（列名漂移）、``his_api.py``（回执码）是同一个病根：
**上游口径会变，唯一有效的做法是把它挪到可改的地方，而不是等着它变。**

**字典未覆盖即未覆盖**：查不到项目码就返回空集并标「字典未覆盖」，
**绝不猜一个类别**——猜出来的类别会顺着依据卡流到退费建议上，
比没有依据更糟。

**字典文件读不到 / 解析不了**时同样不抛异常：降级成「字典不可用」，
这一路缺席，由融合层（任务 22 / 23）按剩余路数继续，
并在依据卡上标注「基于 2/3 路」，不静默当作三路用。

加载优先级：显式传入的路径 > 环境变量 ``FEE_CATEGORY_DICT_FILE`` > 随包基线
``config/category_dictionary.json``。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

#: 随包基线字典（相对本文件，随包发布）
BASELINE_FILE = Path(__file__).with_name("category_dictionary.json")

#: 院内自定义字典的环境变量（**覆盖**基线，不是追加）
CATEGORY_DICT_ENV = "FEE_CATEGORY_DICT_FILE"

#: 字典口径状态
STATUS_COVERED = "字典已覆盖"
STATUS_MISS = "字典未覆盖"
STATUS_UNAVAILABLE = "字典不可用"


@dataclass(frozen=True)
class CategoryEntry:
    """一个项目码的字典条目。"""

    item_code: str
    category_14: str
    connotation_class: str
    item_name: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "item_code": self.item_code,
            "category_14": self.category_14,
            "connotation_class": self.connotation_class,
            "item_name": self.item_name,
        }


@dataclass
class CategoryDictionary:
    """项目内涵类别字典。

    * ``items`` —— 项目码 → 归集类别 + 内涵类别；
    * ``categories`` —— 归集类别代码 → 本院口径显示名；
    * ``available`` —— 字典是否**可读可用**。不可用时这一路召回缺席，
      由调用方按「该路不可用」处理，不静默当空集。
    """

    version: str = ""
    categories: Dict[str, str] = field(default_factory=dict)
    items: Dict[str, CategoryEntry] = field(default_factory=dict)
    source: str = ""
    available: bool = True
    degraded_reason: str = ""
    dropped_items: int = 0

    # -- 查询 ---------------------------------------------------------------

    def lookup(self, item_code: Any) -> Optional[CategoryEntry]:
        """按项目码查条目；字典未覆盖返回 None（不猜）。"""
        code = str(item_code or "").strip()
        if not code:
            return None
        return self.items.get(code)

    def covers(self, item_code: Any) -> bool:
        """这个项目码在字典里吗。"""
        return self.lookup(item_code) is not None

    def category_name(self, category_14: Any) -> str:
        """归集类别代码 → 显示名；未收录返回空串（界面显示代码本身）。"""
        return self.categories.get(str(category_14 or "").strip(), "")

    def items_in_class(self, connotation_class: str) -> List[str]:
        """同内涵类别的项目码列表。"""
        target = str(connotation_class or "").strip()
        if not target:
            return []
        return sorted(
            code
            for code, entry in self.items.items()
            if entry.connotation_class == target
        )

    def items_in_category(self, category_14: str) -> List[str]:
        """同归集类别的项目码列表。"""
        target = str(category_14 or "").strip()
        if not target:
            return []
        return sorted(
            code
            for code, entry in self.items.items()
            if entry.category_14 == target
        )

    @property
    def size(self) -> int:
        return len(self.items)

    def status(self) -> str:
        """字典口径状态（已覆盖 / 未覆盖 / 不可用）。"""
        if not self.available:
            return STATUS_UNAVAILABLE
        return STATUS_COVERED

    def as_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "source": self.source,
            "available": self.available,
            "status": self.status(),
            "degraded_reason": self.degraded_reason,
            "items": self.size,
            "categories": len(self.categories),
            "dropped_items": self.dropped_items,
        }


def _unavailable(reason: str, source: str = "") -> CategoryDictionary:
    """构造一个「不可用」的字典（读不到 / 解析不了都走这里）。"""
    return CategoryDictionary(
        version="",
        categories={},
        items={},
        source=source,
        available=False,
        degraded_reason=reason,
    )


def _parse(raw: Dict[str, Any], source: str) -> CategoryDictionary:
    """把字典 JSON 解析成内部结构；**逐条容错**，坏条目丢弃不炸整份字典。"""
    categories_raw = raw.get("categories")
    categories: Dict[str, str] = {}
    if isinstance(categories_raw, dict):
        for code, name in categories_raw.items():
            text = str(code or "").strip()
            label = str(name or "").strip()
            if text and label:
                categories[text] = label

    items_raw = raw.get("items")
    items: Dict[str, CategoryEntry] = {}
    dropped = 0
    if isinstance(items_raw, dict):
        for code, value in items_raw.items():
            text = str(code or "").strip()
            if not text or not isinstance(value, dict):
                dropped += 1
                continue
            category_14 = str(value.get("category_14") or "").strip()
            connotation_class = str(value.get("connotation_class") or "").strip()
            if not category_14 or not connotation_class:
                # 缺类别或缺内涵类别 = 没法参与同类分组 → 丢弃，不猜
                dropped += 1
                continue
            items[text] = CategoryEntry(
                item_code=text,
                category_14=category_14,
                connotation_class=connotation_class,
                item_name=str(value.get("item_name") or "").strip(),
            )

    return CategoryDictionary(
        version=str(raw.get("version") or ""),
        categories=categories,
        items=items,
        source=source,
        available=True,
        dropped_items=dropped,
    )


def load_category_dictionary(path: Optional[Any] = None) -> CategoryDictionary:
    """读字典。

    优先级：显式路径 > 环境变量 ``FEE_CATEGORY_DICT_FILE`` > 随包基线。
    **读不到 / 解析不了都不抛异常**：返回 ``available=False`` 的字典，
    由召回层标「字典不可用」，这一路缺席而不是硬崩。
    """
    candidate: Optional[Path] = None
    if path is not None:
        candidate = Path(path)
    elif os.environ.get(CATEGORY_DICT_ENV):
        candidate = Path(os.environ[CATEGORY_DICT_ENV])
    else:
        candidate = BASELINE_FILE

    try:
        text = candidate.read_text(encoding="utf-8")
    except OSError as exc:
        return _unavailable(f"字典文件读不到：{candidate}（{exc.strerror or exc}）", str(candidate))
    except UnicodeDecodeError:
        return _unavailable(f"字典文件不是 UTF-8：{candidate}", str(candidate))

    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        return _unavailable(f"字典文件不是合法 JSON：{candidate}（第 {exc.lineno} 行）", str(candidate))

    if not isinstance(raw, dict):
        return _unavailable(f"字典文件结构不对（应为对象）：{candidate}", str(candidate))

    return _parse(raw, str(candidate))


#: 进程内共享的默认字典（读一次就够）
_DEFAULT: Optional[CategoryDictionary] = None


def default_category_dictionary() -> CategoryDictionary:
    """取默认字典（读不到时是「不可用」字典，不抛异常）。"""
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = load_category_dictionary()
    return _DEFAULT


def reset_default_category_dictionary() -> None:
    """重置默认字典（改了 ``FEE_CATEGORY_DICT_FILE`` 后要重载时用）。"""
    global _DEFAULT
    _DEFAULT = None


__all__ = [
    "BASELINE_FILE",
    "CATEGORY_DICT_ENV",
    "STATUS_COVERED",
    "STATUS_MISS",
    "STATUS_UNAVAILABLE",
    "CategoryDictionary",
    "CategoryEntry",
    "default_category_dictionary",
    "load_category_dictionary",
    "reset_default_category_dictionary",
]
