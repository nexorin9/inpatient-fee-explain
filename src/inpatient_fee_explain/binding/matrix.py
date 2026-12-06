"""项目内涵矩阵（已包含闭包）与 14 类费用归集字典。

这两个资产回答的是家属追问里**最扎心的两句**：

* 「这笔钱是不是已经包在另一项里了？」→ 项目内涵矩阵（R3 重复收费 / R4 分解项目收费）
* 「这笔钱在结算清单里算哪一类？」→ 14 类费用归集字典（R10）

**为什么必须结构化、不能靠词面**：BM25 能回答「说得像不像」，回答不了
「A 的内涵里含不含 B」——那是**院内口径**，只能靠字典说话。

**字典未覆盖即未覆盖**：项目码查不到就返回「未覆盖 / 字典未覆盖」，
**绝不猜一个类别**。猜出来的类别会顺着依据卡流到退费建议上，
带着错的出处比没有出处更糟（承 spec.md §3 判不了清单：R3 / R4 / R9 为半判定）。

**矩阵文件读不到**时矩阵整体标「矩阵不可用」，判定一律走「未覆盖」，
不抛异常打断归因——但**绝不静默当成空矩阵**（空矩阵和没加载是两回事）。

**一致性校验在加载时做**：不得出现 A 包含 A；传递闭包不得成环。
成环即抛 :class:`MatrixIntegrityError` 并**报出成环路径**，不静默跑——
闭包算错会让 R3 / R4 给出方向相反的结论，比判不了更糟。

加载优先级（两个资产一致）：显式路径 > 环境变量 > 随包基线。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

#: 官方 14 类费用名称与顺序（依据《医疗保障基金结算清单填写规范》医疗收费信息 98 项）
CATEGORY_14_ORDER: Tuple[str, ...] = (
    "床位",
    "诊察",
    "检查",
    "化验",
    "治疗",
    "手术",
    "护理",
    "卫生材料",
    "西药",
    "中药饮片",
    "中成药",
    "一般诊疗",
    "挂号",
    "其他",
)

#: 14 类口径的依据出处
CATEGORY_14_SOURCE = (
    "《医疗保障基金结算清单填写规范》医疗收费信息 98 项"
    "（domain/dictionaries/医保结算清单字段规范.md §1 数据指标分区）"
)

#: 随包基线：14 类费用归集字典
CATEGORY14_BASELINE_FILE = (
    Path(__file__).resolve().parents[1] / "config" / "category14_official.json"
)

#: 随包基线：项目内涵矩阵
MATRIX_BASELINE_FILE = (
    Path(__file__).resolve().parents[1] / "config" / "connotation_matrix.json"
)

#: 环境变量：院内自定义的 14 类归集字典（**覆盖**基线，不是追加）
CATEGORY14_ENV = "FEE_CATEGORY14_FILE"

#: 环境变量：院内自定义的项目内涵矩阵（**覆盖**基线，不是追加）
MATRIX_ENV = "FEE_CONNOTATION_MATRIX_FILE"

# 字典 / 矩阵口径状态
STATUS_COVERED = "字典已覆盖"
STATUS_MISS = "字典未覆盖"
STATUS_UNAVAILABLE = "字典不可用"

MATRIX_COVERED = "已覆盖"
MATRIX_MISS = "未覆盖"
MATRIX_UNAVAILABLE = "矩阵不可用"

#: 包含关系
RELATION_DIRECT = "直接包含"
RELATION_TRANSITIVE = "传递包含"

#: 矩阵未覆盖时的统一说法（R3 / R4 半判定口径）
NOTE_UNCOVERED = "矩阵未覆盖，需人工核实"

#: 一致性校验的问题类型
INTEGRITY_SELF_INCLUSION = "self_inclusion"
INTEGRITY_CYCLE = "cycle"


class MatrixIntegrityError(ValueError):
    """项目内涵矩阵一致性校验失败。

    * ``kind`` —— ``self_inclusion``（A 包含 A）/ ``cycle``（传递闭包成环）；
    * ``path`` —— 出问题的项目码路径（成环时首尾同码）。
    """

    def __init__(self, message: str, *, kind: str, path: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.kind = kind
        self.path: Tuple[str, ...] = tuple(path)


# ---------------------------------------------------------------------------
# 14 类费用归集字典
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Category14Class:
    """14 类费用里的一个类别。"""

    seq: int
    code: str
    name: str

    def as_dict(self) -> Dict[str, Any]:
        return {"seq": self.seq, "code": self.code, "name": self.name}


@dataclass(frozen=True)
class Category14Match:
    """一次 14 类归集查询的结果。

    ``status`` 为「字典未覆盖」时，``seq`` / ``code`` / ``name`` **一律留空**
    —— 没查到就是没查到，不能编一个类别出来。
    """

    item_code: str
    status: str
    seq: Optional[int] = None
    code: Optional[str] = None
    name: Optional[str] = None
    note: str = ""

    @property
    def covered(self) -> bool:
        return self.status == STATUS_COVERED

    @property
    def label(self) -> str:
        """界面显示用的短标签：``治疗（05）``；未覆盖时就是「字典未覆盖」。"""
        if not self.covered or not self.name:
            return self.status
        return f"{self.name}（{self.code}）" if self.code else self.name

    def as_dict(self) -> Dict[str, Any]:
        return {
            "item_code": self.item_code,
            "status": self.status,
            "covered": self.covered,
            "seq": self.seq,
            "code": self.code,
            "name": self.name,
            "label": self.label,
            "note": self.note,
        }


class Category14Dictionary:
    """14 类费用归集字典（项目码 → 官方 14 类）。

    * ``classes`` —— 官方 14 类（名称与顺序见 :data:`CATEGORY_14_ORDER`）；
    * ``items`` —— 项目码 → 官方类别序号；
    * ``available`` —— 字典是否可读可用（读不到时为 False，判定走「字典不可用」）。
    """

    def __init__(
        self,
        classes: Optional[Mapping[int, Category14Class]] = None,
        items: Optional[Mapping[str, int]] = None,
        version: str = "",
        basis: Optional[Mapping[str, Any]] = None,
        source: str = "",
        available: bool = True,
        degraded_reason: str = "",
        pending: Optional[Mapping[str, str]] = None,
        issues: Sequence[str] = (),
        dropped_items: int = 0,
    ) -> None:
        self.classes: Dict[int, Category14Class] = dict(classes or {})
        self.items: Dict[str, int] = dict(items or {})
        self.version = version
        self.basis: Dict[str, Any] = dict(basis or {})
        self.source = source
        self.available = available
        self.degraded_reason = degraded_reason
        self.pending: Dict[str, str] = dict(pending or {})
        self.issues: Tuple[str, ...] = tuple(issues)
        self.dropped_items = dropped_items

    # -- 查询 ---------------------------------------------------------------

    def lookup(self, item_code: Any) -> Category14Match:
        """按项目码查 14 类归集；**查不到就是「字典未覆盖」**（不猜）。"""
        code = str(item_code or "").strip()
        if not self.available:
            return Category14Match(
                item_code=code,
                status=STATUS_UNAVAILABLE,
                note=f"字典不可用：{self.degraded_reason}" if self.degraded_reason else "字典不可用",
            )
        if not code:
            return Category14Match(item_code=code, status=STATUS_MISS, note="项目码为空")
        seq = self.items.get(code)
        if seq is None:
            note = self.pending.get(code)
            if note:
                note = f"口径待确认：{note}"
            return Category14Match(item_code=code, status=STATUS_MISS, note=note)
        klass = self.classes.get(seq)
        if klass is None:
            return Category14Match(
                item_code=code,
                status=STATUS_MISS,
                note=f"类别序号 {seq} 不在 14 类字典里",
            )
        return Category14Match(
            item_code=code,
            status=STATUS_COVERED,
            seq=klass.seq,
            code=klass.code,
            name=klass.name,
        )

    def lookup_many(self, item_codes: Iterable[Any]) -> List[Category14Match]:
        return [self.lookup(code) for code in item_codes]

    def coverage(self, item_codes: Iterable[Any]) -> Dict[str, Any]:
        """一批项目码的字典覆盖率（未覆盖的码列出来，方便补字典）。"""
        matches = self.lookup_many(item_codes)
        uncovered = [m.item_code for m in matches if not m.covered]
        return {
            "total": len(matches),
            "covered": len(matches) - len(uncovered),
            "uncovered": len(uncovered),
            "uncovered_codes": uncovered,
        }

    @property
    def size(self) -> int:
        return len(self.items)

    def status(self) -> str:
        if not self.available:
            return STATUS_UNAVAILABLE
        return STATUS_COVERED

    def order_matches_official(self) -> bool:
        """类别名称与顺序是否与官方 14 类完全一致（口径漂移要看得见）。"""
        if len(self.classes) != len(CATEGORY_14_ORDER):
            return False
        for seq, name in enumerate(CATEGORY_14_ORDER, start=1):
            klass = self.classes.get(seq)
            if klass is None or klass.name != name:
                return False
        return True

    def as_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "source": self.source,
            "available": self.available,
            "status": self.status(),
            "degraded_reason": self.degraded_reason,
            "items": self.size,
            "classes": len(self.classes),
            "pending": len(self.pending),
            "dropped_items": self.dropped_items,
            "order_matches_official": self.order_matches_official(),
            "issues": list(self.issues),
        }


def _parse_category14(raw: Mapping[str, Any], source: str) -> Category14Dictionary:
    """把 14 类字典 JSON 解析成内部结构；**坏条目丢弃不炸整份字典**。"""
    issues: List[str] = []

    classes: Dict[int, Category14Class] = {}
    classes_raw = raw.get("classes")
    if isinstance(classes_raw, list):
        for value in classes_raw:
            if not isinstance(value, Mapping):
                continue
            try:
                seq = int(value.get("seq"))
            except (TypeError, ValueError):
                issues.append("类别条目缺 seq，已跳过")
                continue
            code = str(value.get("code") or "").strip()
            name = str(value.get("name") or "").strip()
            if not name:
                issues.append(f"类别序号 {seq} 缺名称，已跳过")
                continue
            classes[seq] = Category14Class(seq=seq, code=code or f"{seq:02d}", name=name)
    else:
        issues.append("classes 不是列表，14 类字典为空")

    items: Dict[str, int] = {}
    dropped = 0
    items_raw = raw.get("items")
    if isinstance(items_raw, Mapping):
        for code, value in items_raw.items():
            text = str(code or "").strip()
            if not text or not isinstance(value, Mapping):
                dropped += 1
                continue
            try:
                seq = int(value.get("official_seq"))
            except (TypeError, ValueError):
                dropped += 1
                continue
            if seq not in classes:
                # 指向不存在的类别 = 口径错，不猜（丢掉并留痕）
                dropped += 1
                issues.append(f"项目码 {text} 指向不存在的类别序号 {seq}，已丢弃")
                continue
            items[text] = seq
    else:
        issues.append("items 不是字典，14 类映射为空")

    pending: Dict[str, str] = {}
    pending_raw = raw.get("pending")
    if isinstance(pending_raw, list):
        for value in pending_raw:
            if not isinstance(value, Mapping):
                continue
            code = str(value.get("item_code") or "").strip()
            reason = str(value.get("reason") or "").strip()
            if code:
                pending[code] = reason or "口径待确认"

    dictionary = Category14Dictionary(
        classes=classes,
        items=items,
        version=str(raw.get("version") or ""),
        basis=raw.get("basis") if isinstance(raw.get("basis"), Mapping) else {},
        source=source,
        pending=pending,
        issues=issues,
        dropped_items=dropped,
    )
    if dictionary.available and not dictionary.order_matches_official():
        dictionary.issues.append(
            "14 类名称或顺序与官方口径不一致（"
            + CATEGORY_14_SOURCE
            + "），请核对 classes 表"
        )
    return dictionary


def load_category14_dictionary(path: Optional[Any] = None) -> Category14Dictionary:
    """读 14 类归集字典。

    优先级：显式路径 > 环境变量 ``FEE_CATEGORY14_FILE`` > 随包基线。
    读不到 / 解析不了**不抛异常**：返回 ``available=False`` 的字典，
    判定走「字典不可用」，不静默当空集。
    """
    candidate = _resolve_path(path, CATEGORY14_ENV, CATEGORY14_BASELINE_FILE)
    try:
        text = candidate.read_text(encoding="utf-8")
    except OSError as exc:
        return Category14Dictionary(
            source=str(candidate),
            available=False,
            degraded_reason=f"字典文件读不到：{candidate}（{exc.strerror or exc}）",
        )
    except UnicodeDecodeError:
        return Category14Dictionary(
            source=str(candidate),
            available=False,
            degraded_reason=f"字典文件不是 UTF-8：{candidate}",
        )

    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        return Category14Dictionary(
            source=str(candidate),
            available=False,
            degraded_reason=f"字典文件不是合法 JSON：{candidate}（第 {exc.lineno} 行）",
        )

    if not isinstance(raw, Mapping):
        return Category14Dictionary(
            source=str(candidate),
            available=False,
            degraded_reason=f"字典文件结构不对（应为对象）：{candidate}",
        )

    return _parse_category14(raw, str(candidate))


# ---------------------------------------------------------------------------
# 项目内涵矩阵
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ConnotationEdge:
    """一条「已包含」关系。

    * ``parent`` —— 已收取的**主项**；
    * ``child`` —— 该主项内涵里**已包含**的项目（再单独收即为重复 / 分解收费）；
    * ``confirmed`` —— 院内物价科是否已确认这一对项目的口径。
    """

    parent: str
    child: str
    basis_type: str = ""
    basis: str = ""
    rule_ref: str = ""
    confirmed: bool = False
    note: str = ""

    def as_dict(self) -> Dict[str, Any]:
        return {
            "parent": self.parent,
            "child": self.child,
            "basis_type": self.basis_type,
            "basis": self.basis,
            "rule_ref": self.rule_ref,
            "confirmed": self.confirmed,
            "note": self.note,
        }


@dataclass(frozen=True)
class ConnotationVerdict:
    """一次「A 是否已包含 B」的判定。"""

    status: str
    relation: Optional[str] = None
    path: Tuple[str, ...] = ()
    basis: str = ""
    basis_type: str = ""
    confirmed: bool = False
    note: str = ""

    @property
    def covered(self) -> bool:
        return self.status == MATRIX_COVERED

    @property
    def undecidable(self) -> bool:
        """需要人工核实的（未覆盖 / 矩阵不可用）。"""
        return self.status in (MATRIX_MISS, MATRIX_UNAVAILABLE)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "covered": self.covered,
            "relation": self.relation,
            "path": list(self.path),
            "basis": self.basis,
            "basis_type": self.basis_type,
            "confirmed": self.confirmed,
            "note": self.note,
        }


class ConnotationMatrix:
    """项目内涵矩阵（直接包含 + 传递闭包）。

    * ``edges`` —— 直接包含关系（主项 → 已包含项）；
    * ``items`` —— 项目码 → 项目名（显示用）；
    * ``available`` —— 矩阵文件是否可读可用。
    """

    def __init__(
        self,
        edges: Optional[Sequence[ConnotationEdge]] = None,
        items: Optional[Mapping[str, str]] = None,
        version: str = "",
        basis: Optional[Mapping[str, Any]] = None,
        source: str = "",
        available: bool = True,
        degraded_reason: str = "",
        issues: Sequence[str] = (),
        dropped_edges: int = 0,
    ) -> None:
        self.edges: List[ConnotationEdge] = list(edges or [])
        self.items: Dict[str, str] = {str(k): str(v) for k, v in dict(items or {}).items()}
        self.version = version
        self.basis: Dict[str, Any] = dict(basis or {})
        self.source = source
        self.available = available
        self.degraded_reason = degraded_reason
        self.issues: Tuple[str, ...] = tuple(issues)
        self.dropped_edges = dropped_edges

        self._edge_map: Dict[Tuple[str, str], ConnotationEdge] = {}
        self._children: Dict[str, List[str]] = {}
        self._parents: Dict[str, List[str]] = {}
        for edge in self.edges:
            self._edge_map.setdefault((edge.parent, edge.child), edge)
            self._children.setdefault(edge.parent, []).append(edge.child)
            self._parents.setdefault(edge.child, []).append(edge.parent)
        for mapping in (self._children, self._parents):
            for key in mapping:
                mapping[key] = sorted(set(mapping[key]))

    # -- 一致性校验 ---------------------------------------------------------

    def check_integrity(self) -> None:
        """校验矩阵一致性；**有问题就抛异常并报出路径**。

        * 不得出现 A 包含 A；
        * 传递闭包不得成环。
        """
        for edge in self.edges:
            if edge.parent == edge.child:
                raise MatrixIntegrityError(
                    f"项目内涵矩阵出现自含：{edge.parent} 包含自身",
                    kind=INTEGRITY_SELF_INCLUSION,
                    path=(edge.parent, edge.parent),
                )

        cycle = self._find_cycle()
        if cycle:
            raise MatrixIntegrityError(
                "项目内涵矩阵传递闭包成环：" + " → ".join(cycle),
                kind=INTEGRITY_CYCLE,
                path=cycle,
            )

    def _find_cycle(self) -> Optional[Tuple[str, ...]]:
        """在直接包含图里找一条环（返回首尾同码的路径）；无环返回 None。"""
        white, gray, black = 0, 1, 2
        nodes: Set[str] = set(self._children) | set(self._parents)
        color: Dict[str, int] = {node: white for node in nodes}

        for start in sorted(nodes):
            if color[start] != white:
                continue
            color[start] = gray
            stack_path = [start]
            stack: List[Tuple[str, Any]] = [(start, iter(self._children.get(start, ())))]
            while stack:
                node, children = stack[-1]
                advanced = False
                for child in children:
                    state = color.get(child, white)
                    if state == gray:
                        index = stack_path.index(child)
                        return tuple(stack_path[index:] + [child])
                    if state == white:
                        color[child] = gray
                        stack_path.append(child)
                        stack.append((child, iter(self._children.get(child, ()))))
                        advanced = True
                        break
                if not advanced:
                    color[node] = black
                    stack.pop()
                    stack_path.pop()
        return None

    # -- 查询 ---------------------------------------------------------------

    def direct_children(self, item_code: Any) -> List[str]:
        """直接包含的项目码（已排序）。"""
        return list(self._children.get(str(item_code or "").strip(), ()))

    def direct_parents(self, item_code: Any) -> List[str]:
        """直接被哪些主项包含（反查，已排序）。"""
        return list(self._parents.get(str(item_code or "").strip(), ()))

    def closure(self, item_code: Any) -> List[str]:
        """传递闭包：这个主项的内涵里**全部**已包含的项目码（已排序）。"""
        code = str(item_code or "").strip()
        seen: Set[str] = set()
        stack: List[str] = list(self._children.get(code, ()))
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            stack.extend(self._children.get(node, ()))
        return sorted(seen)

    def ancestors(self, item_code: Any) -> List[str]:
        """传递反查：哪些主项（直接或间接）已包含这个项目码（已排序）。"""
        code = str(item_code or "").strip()
        seen: Set[str] = set()
        stack: List[str] = list(self._parents.get(code, ()))
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            stack.extend(self._parents.get(node, ()))
        return sorted(seen)

    def _find_path(self, parent: str, child: str) -> Optional[List[str]]:
        """从 parent 到 child 的一条包含路径（BFS，短路径优先）。"""
        if parent == child:
            return None
        queue: List[Tuple[str, List[str]]] = [(parent, [parent])]
        seen: Set[str] = {parent}
        head = 0
        while head < len(queue):
            node, path = queue[head]
            head += 1
            for nxt in self._children.get(node, ()):
                if nxt == child:
                    return path + [nxt]
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append((nxt, path + [nxt]))
        return None

    def verdict(self, parent: Any, child: Any) -> ConnotationVerdict:
        """判定「主项 parent 的内涵里是否已包含 child」。

        * 直接命中 → ``已覆盖`` / ``直接包含``；
        * 传递命中 → ``已覆盖`` / ``传递包含``（给证据链 path）；
        * 没命中 → ``未覆盖`` + 「矩阵未覆盖，需人工核实」（**不猜**）。
        """
        p = str(parent or "").strip()
        c = str(child or "").strip()

        if not self.available:
            return ConnotationVerdict(
                status=MATRIX_UNAVAILABLE,
                note=f"矩阵不可用：{self.degraded_reason}" if self.degraded_reason else "矩阵不可用",
            )
        if not p or not c:
            return ConnotationVerdict(status=MATRIX_MISS, note="项目码缺失，无法查矩阵")
        if p == c:
            return ConnotationVerdict(status=MATRIX_MISS, note="同一项目不构成包含关系")

        edge = self._edge_map.get((p, c))
        if edge is not None:
            return ConnotationVerdict(
                status=MATRIX_COVERED,
                relation=RELATION_DIRECT,
                path=(p, c),
                basis=edge.basis,
                basis_type=edge.basis_type,
                confirmed=edge.confirmed,
                note=edge.note,
            )

        path = self._find_path(p, c)
        if path:
            last = self._edge_map.get((path[-2], path[-1]), ConnotationEdge(p, c))
            return ConnotationVerdict(
                status=MATRIX_COVERED,
                relation=RELATION_TRANSITIVE,
                path=tuple(path),
                basis=last.basis,
                basis_type=last.basis_type,
                confirmed=last.confirmed,
                note=last.note,
            )

        return ConnotationVerdict(status=MATRIX_MISS, note=NOTE_UNCOVERED)

    def item_name(self, item_code: Any) -> str:
        return self.items.get(str(item_code or "").strip(), "")

    def covered_items(self) -> Set[str]:
        """矩阵里出现过的全部项目码。"""
        return set(self._children) | set(self._parents)

    def coverage(self, item_codes: Iterable[Any]) -> Dict[str, Any]:
        """一批项目码的矩阵覆盖率（未覆盖的码列出来，方便补矩阵）。"""
        codes = [str(code or "").strip() for code in item_codes]
        codes = [code for code in codes if code]
        uncovered = [code for code in codes if code not in self.covered_items()]
        return {
            "total": len(codes),
            "covered": len(codes) - len(uncovered),
            "uncovered": len(uncovered),
            "uncovered_codes": uncovered,
        }

    @property
    def size(self) -> int:
        return len(self.edges)

    @property
    def unconfirmed_edges(self) -> int:
        return sum(1 for edge in self.edges if not edge.confirmed)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "source": self.source,
            "available": self.available,
            "degraded_reason": self.degraded_reason,
            "edges": self.size,
            "items": len(self.items),
            "unconfirmed_edges": self.unconfirmed_edges,
            "dropped_edges": self.dropped_edges,
            "issues": list(self.issues),
        }


def _parse_matrix(raw: Mapping[str, Any], source: str) -> ConnotationMatrix:
    """把矩阵 JSON 解析成内部结构；**坏条目丢弃不炸整份矩阵**。"""
    issues: List[str] = []

    items: Dict[str, str] = {}
    items_raw = raw.get("items")
    if isinstance(items_raw, Mapping):
        for code, name in items_raw.items():
            text = str(code or "").strip()
            label = str(name or "").strip()
            if text and label:
                items[text] = label

    edges: List[ConnotationEdge] = []
    dropped = 0
    edges_raw = raw.get("edges")
    if isinstance(edges_raw, list):
        for value in edges_raw:
            if not isinstance(value, Mapping):
                dropped += 1
                continue
            parent = str(value.get("parent") or "").strip()
            child = str(value.get("child") or "").strip()
            if not parent or not child:
                dropped += 1
                continue
            edges.append(
                ConnotationEdge(
                    parent=parent,
                    child=child,
                    basis_type=str(value.get("basis_type") or "").strip(),
                    basis=str(value.get("basis") or "").strip(),
                    rule_ref=str(value.get("rule_ref") or "").strip(),
                    confirmed=bool(value.get("confirmed", False)),
                    note=str(value.get("note") or "").strip(),
                )
            )
    else:
        issues.append("edges 不是列表，矩阵为空")

    return ConnotationMatrix(
        edges=edges,
        items=items,
        version=str(raw.get("version") or ""),
        basis=raw.get("basis") if isinstance(raw.get("basis"), Mapping) else {},
        source=source,
        issues=issues,
        dropped_edges=dropped,
    )


def load_connotation_matrix(path: Optional[Any] = None, validate: bool = True) -> ConnotationMatrix:
    """读项目内涵矩阵。

    优先级：显式路径 > 环境变量 ``FEE_CONNOTATION_MATRIX_FILE`` > 随包基线。

    * 文件读不到 / 解析不了 → 返回 ``available=False`` 的矩阵（判定走「未覆盖」），
      **不抛异常打断归因**；
    * 文件能读但**一致性校验不过**（自含 / 成环）→ 抛
      :class:`MatrixIntegrityError`，**报出成环路径**。
    """
    candidate = _resolve_path(path, MATRIX_ENV, MATRIX_BASELINE_FILE)
    try:
        text = candidate.read_text(encoding="utf-8")
    except OSError as exc:
        return ConnotationMatrix(
            source=str(candidate),
            available=False,
            degraded_reason=f"矩阵文件读不到：{candidate}（{exc.strerror or exc}）",
        )
    except UnicodeDecodeError:
        return ConnotationMatrix(
            source=str(candidate),
            available=False,
            degraded_reason=f"矩阵文件不是 UTF-8：{candidate}",
        )

    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        return ConnotationMatrix(
            source=str(candidate),
            available=False,
            degraded_reason=f"矩阵文件不是合法 JSON：{candidate}（第 {exc.lineno} 行）",
        )

    if not isinstance(raw, Mapping):
        return ConnotationMatrix(
            source=str(candidate),
            available=False,
            degraded_reason=f"矩阵文件结构不对（应为对象）：{candidate}",
        )

    matrix = _parse_matrix(raw, str(candidate))
    if validate:
        matrix.check_integrity()
    return matrix


# ---------------------------------------------------------------------------
# 内部工具
# ---------------------------------------------------------------------------


def _resolve_path(path: Optional[Any], env_name: str, baseline: Path) -> Path:
    """定路径：显式路径 > 环境变量 > 随包基线。"""
    if path is not None:
        return Path(path)
    if os.environ.get(env_name):
        return Path(os.environ[env_name])
    return baseline


__all__ = [
    "CATEGORY_14_ORDER",
    "CATEGORY_14_SOURCE",
    "CATEGORY14_BASELINE_FILE",
    "CATEGORY14_ENV",
    "INTEGRITY_CYCLE",
    "INTEGRITY_SELF_INCLUSION",
    "MATRIX_BASELINE_FILE",
    "MATRIX_COVERED",
    "MATRIX_ENV",
    "MATRIX_MISS",
    "MATRIX_UNAVAILABLE",
    "NOTE_UNCOVERED",
    "RELATION_DIRECT",
    "RELATION_TRANSITIVE",
    "STATUS_COVERED",
    "STATUS_MISS",
    "STATUS_UNAVAILABLE",
    "Category14Class",
    "Category14Dictionary",
    "Category14Match",
    "ConnotationEdge",
    "ConnotationMatrix",
    "ConnotationVerdict",
    "MatrixIntegrityError",
    "load_category14_dictionary",
    "load_connotation_matrix",
]
