"""三路一致性 conformance：同一份样例走三条取数路 → 同一内部结构。

三条取数形态（收费科投递文件 / HIS Oracle 只读视图 / HIS 正式接口）
必须产出**逐字段相等**的内部结构 —— 否则归因结论不可信：同一个住院号，
换一种取数方式就得出不一样的依据，收费员无从判断哪一路是对的。

本模块做三件事：

1. **归一**：把三路各自的 ``AdapterResult`` 转成同一份可比结构
   （四类实体按主键排序 + 落盘形态字段字典，住院号已是加盐哈希）；
2. **切片**：按住院号切出「一次住院」的数据（护理执行没有住院号，
   靠医嘱号挂到该住院的医嘱上）；
3. **比对**：逐字段比对，**差异定位到具体实体、具体字段、具体取值** ——
   只说「两路不一致」没有用，收费科要知道差在哪一行、差在哪一栏。

比对口径两条：

* **实体**：逐字段严格相等（含 ``source_row_ref`` 行号口径），
  字段用落盘形态（``model_dump``）比对 —— 住院号在落盘形态里是加盐哈希，
  明文不参与比对也不落盘；
* **脏行**：比 ``(实体, HIS 行号, 原因, 出错字段)``。两处**不比**：
  ``raw_snippet`` 是解析当时那一行的原样，三种形态的字段顺序天然不同
  （投递文件按「必需列 + 可选列」、视图按视图列序、接口按厂商字段序），
  字节级比对只会报出一堆假差异；``admission_hash`` 在执行类脏行上本就不齐 ——
  投递文件与只读视图的护理执行行不带住院号（哈希为空），而正式接口会把
  请求里的住院号补进去。

参考产品的差别：源实现在摄取层把结构化失败只 ``warnings.warn`` 放过、
各种 reader 各自返回形态不一的 Document 列表，没人比对过「三条路是不是
同一份东西」。本产品把「三路一致」做成**可执行的断言**。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..models import DirtyRow
from .base import (
    ENTITY_EXECUTION,
    ENTITY_FEE,
    ENTITY_NOTE,
    ENTITY_ORDER,
    AdapterResult,
)

#: 实体种类（与 ``adapters/base.py`` 的常量同值）
ENTITY_KINDS: Tuple[str, ...] = (
    ENTITY_FEE,
    ENTITY_ORDER,
    ENTITY_EXECUTION,
    ENTITY_NOTE,
)

#: 每类实体的主键字段（排序与定位差异用）
PRIMARY_KEYS: Dict[str, str] = {
    ENTITY_FEE: "fee_line_id",
    ENTITY_ORDER: "order_no",
    ENTITY_EXECUTION: "execution_no",
    ENTITY_NOTE: "note_id",
}

#: 实体种类的中文标签（给收费科看）
ENTITY_LABELS: Dict[str, str] = {
    ENTITY_FEE: "费用明细",
    ENTITY_ORDER: "医嘱",
    ENTITY_EXECUTION: "护理执行",
    ENTITY_NOTE: "病历文书",
}


# ---------------------------------------------------------------------------
# 差异
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FieldDifference:
    """一处差异：哪一路、哪一类实体、哪一行、哪一栏、两边各是什么值。"""

    route_a: str
    route_b: str
    entity: str
    key: str
    field: str
    value_a: str
    value_b: str

    def describe(self) -> str:
        label = ENTITY_LABELS.get(self.entity, self.entity)
        return (
            f"[{self.route_a} vs {self.route_b}] {label} {self.key} 的 "
            f"「{self.field}」不一致：{self.route_a}={self.value_a!r}，"
            f"{self.route_b}={self.value_b!r}"
        )


@dataclass
class ConformanceReport:
    """一次 conformance 比对的结论。"""

    admission_no: str = ""
    routes: Tuple[str, ...] = ()
    baseline: str = ""
    counts: Dict[str, Dict[str, int]] = field(default_factory=dict)
    dirty_counts: Dict[str, int] = field(default_factory=dict)
    differences: List[FieldDifference] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """三路逐字段相等（没有差异）才算过。"""
        return not self.differences

    @property
    def entity_counts(self) -> Dict[str, int]:
        """基准路的实体条数（按实体种类）。"""
        return dict(self.counts.get(self.baseline, {}))

    def describe_differences(self, limit: int = 20) -> str:
        """差异清单（人读）。"""
        if not self.differences:
            return "无差异"
        lines = [
            difference.describe() for difference in self.differences[:limit]
        ]
        if len(self.differences) > limit:
            lines.append(f"……另有 {len(self.differences) - limit} 处差异")
        return "\n".join(lines)

    def summary(self) -> str:
        """一行结论（给日志与 CLI 用）。"""
        scope = f"住院 {self.admission_no}" if self.admission_no else "全量"
        counts = " / ".join(
            f"{ENTITY_LABELS.get(kind, kind)} {count}"
            for kind, count in self.entity_counts.items()
        )
        if self.ok:
            return f"[{scope}] {len(self.routes)} 路一致：{counts}；脏行 " + " / ".join(
                f"{route} {count}" for route, count in self.dirty_counts.items()
            )
        return (
            f"[{scope}] {len(self.routes)} 路**不一致**：{len(self.differences)} 处差异\n"
            f"{self.describe_differences()}"
        )


# ---------------------------------------------------------------------------
# 归一
# ---------------------------------------------------------------------------


def entity_fields(entity: Any) -> Dict[str, Any]:
    """实体 → 落盘形态的字段字典（住院号已是加盐哈希）。"""
    return entity.model_dump()


def entity_key(entity: Any, kind: str) -> str:
    """实体的主键取值（找不到就退回行号，保证键稳定可比）。"""
    field_name = PRIMARY_KEYS.get(kind, "")
    value = getattr(entity, field_name, "") if field_name else ""
    return str(value or "") or str(getattr(entity, "source_row_ref", ""))


def normalize(result: AdapterResult) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """``AdapterResult`` → ``实体种类 → 主键 → 字段字典``。

    按主键排序，主键重复时用行号兜底 —— 排序稳定，两路才能逐字段对照。
    """
    normalized: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for kind in ENTITY_KINDS:
        buckets: Dict[str, Dict[str, Any]] = {}
        for entity in result.entities.get(kind, []):
            key = entity_key(entity, kind)
            suffix = 1
            unique = key
            while unique in buckets:
                suffix += 1
                unique = f"{key}#{suffix}"
            buckets[unique] = entity_fields(entity)
        normalized[kind] = dict(sorted(buckets.items()))
    return normalized


def normalize_dirty(
    dirty_rows: Iterable[DirtyRow],
) -> Dict[Tuple[str, str], Dict[str, str]]:
    """脏行 → ``(实体, HIS 行号) → 可比字段``。

    ``raw_snippet`` 与 ``admission_hash`` 不参与比对（理由见模块说明）。
    """
    buckets: Dict[Tuple[str, str], Dict[str, str]] = {}
    for row in dirty_rows:
        key = (row.entity, row.source_row_ref)
        buckets[key] = {
            "entity": row.entity,
            "source_row_ref": row.source_row_ref,
            "reason": row.reason,
            "field": row.field,
        }
    return dict(sorted(buckets.items()))


# ---------------------------------------------------------------------------
# 切片：一次住院的数据
# ---------------------------------------------------------------------------


def slice_by_admission(
    result: AdapterResult, admission_no: str
) -> Dict[str, List[Any]]:
    """切出「一次住院」的四类实体。

    护理执行记录本身不带住院号（它靠医嘱号挂到医嘱上），所以先取该住院的
    医嘱号集合，再按医嘱号挑执行记录 —— 与三条取数路的做法一致。
    """
    orders = [
        order for order in result.orders if str(order.admission_no) == admission_no
    ]
    order_numbers = {str(order.order_no) for order in orders}
    return {
        ENTITY_FEE: [
            fee for fee in result.fee_lines if str(fee.admission_no) == admission_no
        ],
        ENTITY_ORDER: orders,
        ENTITY_EXECUTION: [
            execution
            for execution in result.executions
            if str(execution.order_no) in order_numbers
        ],
        ENTITY_NOTE: [
            note for note in result.notes if str(note.admission_no) == admission_no
        ],
    }


def _result_of(result: AdapterResult, admission_no: str) -> AdapterResult:
    """按住院号切片后重新装回 ``AdapterResult``。

    脏行**不按住院切片** —— 护理执行类脏行不带住院号，无法可靠归到某一次住院；
    脏行的一致性按**全局**比对（三路必须判出同一批脏行、同一批原因）。
    """
    if not admission_no:
        return result
    sliced = slice_by_admission(result, admission_no)
    out = AdapterResult(source=result.source, source_path=result.source_path)
    out.fee_lines = list(sliced[ENTITY_FEE])
    out.orders = list(sliced[ENTITY_ORDER])
    out.executions = list(sliced[ENTITY_EXECUTION])
    out.notes = list(sliced[ENTITY_NOTE])
    out.dirty_rows = list(result.dirty_rows)
    out.structural_notes = list(result.structural_notes)
    out.meta = dict(result.meta)
    return out


# ---------------------------------------------------------------------------
# 比对
# ---------------------------------------------------------------------------


def _stringify(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def compare_entities(
    left: Mapping[str, Dict[str, Dict[str, Any]]],
    right: Mapping[str, Dict[str, Dict[str, Any]]],
    *,
    route_a: str,
    route_b: str,
) -> List[FieldDifference]:
    """两组归一后的实体逐字段比对。"""
    differences: List[FieldDifference] = []
    for kind in ENTITY_KINDS:
        left_bucket = left.get(kind, {})
        right_bucket = right.get(kind, {})
        for key in sorted(set(left_bucket) | set(right_bucket)):
            if key not in right_bucket:
                differences.append(
                    FieldDifference(
                        route_a,
                        route_b,
                        kind,
                        key,
                        "(整条缺失)",
                        "有",
                        "无",
                    )
                )
                continue
            if key not in left_bucket:
                differences.append(
                    FieldDifference(
                        route_a,
                        route_b,
                        kind,
                        key,
                        "(整条缺失)",
                        "无",
                        "有",
                    )
                )
                continue
            left_fields = left_bucket[key]
            right_fields = right_bucket[key]
            for name in sorted(set(left_fields) | set(right_fields)):
                left_value = left_fields.get(name)
                right_value = right_fields.get(name)
                if left_value != right_value:
                    differences.append(
                        FieldDifference(
                            route_a,
                            route_b,
                            kind,
                            key,
                            name,
                            _stringify(left_value),
                            _stringify(right_value),
                        )
                    )
    return differences


def compare_dirty_rows(
    left: Mapping[Tuple[str, str], Dict[str, str]],
    right: Mapping[Tuple[str, str], Dict[str, str]],
    *,
    route_a: str,
    route_b: str,
) -> List[FieldDifference]:
    """两组脏行逐字段比对（``raw_snippet`` 不参与，见模块说明）。"""
    differences: List[FieldDifference] = []
    for key in sorted(set(left) | set(right)):
        label = f"{key[0]}!{key[1]}"
        if key not in right:
            differences.append(
                FieldDifference(route_a, route_b, "dirty", label, "(整条缺失)", "有", "无")
            )
            continue
        if key not in left:
            differences.append(
                FieldDifference(route_a, route_b, "dirty", label, "(整条缺失)", "无", "有")
            )
            continue
        for name in sorted(set(left[key]) | set(right[key])):
            if left[key].get(name) != right[key].get(name):
                differences.append(
                    FieldDifference(
                        route_a,
                        route_b,
                        "dirty",
                        label,
                        name,
                        _stringify(left[key].get(name)),
                        _stringify(right[key].get(name)),
                    )
                )
    return differences


def compare_routes(
    routes: Mapping[str, AdapterResult],
    *,
    admission_no: str = "",
) -> ConformanceReport:
    """多路取数结果逐字段比对，出一份结论。

    第一路是**基准**；其余每一路都与基准比。差异定位到实体、字段与取值。
    """
    names = list(routes)
    report = ConformanceReport(
        admission_no=admission_no,
        routes=tuple(names),
        baseline=names[0] if names else "",
    )
    if len(names) < 2:
        return report

    normalized: Dict[str, Dict[str, Dict[str, Any]]] = {}
    dirty_maps: Dict[str, Dict[Tuple[str, str], Dict[str, str]]] = {}
    for name in names:
        scoped = _result_of(routes[name], admission_no)
        normalized[name] = normalize(scoped)
        dirty_maps[name] = normalize_dirty(scoped.dirty_rows)
        report.counts[name] = {
            kind: len(normalized[name].get(kind, {})) for kind in ENTITY_KINDS
        }
        report.dirty_counts[name] = len(dirty_maps[name])

    baseline = report.baseline
    for name in names[1:]:
        report.differences.extend(
            compare_entities(
                normalized[baseline],
                normalized[name],
                route_a=baseline,
                route_b=name,
            )
        )
        report.differences.extend(
            compare_dirty_rows(
                dirty_maps[baseline],
                dirty_maps[name],
                route_a=baseline,
                route_b=name,
            )
        )
    return report


__all__ = [
    "ENTITY_KINDS",
    "ENTITY_LABELS",
    "PRIMARY_KEYS",
    "ConformanceReport",
    "FieldDifference",
    "compare_dirty_rows",
    "compare_entities",
    "compare_routes",
    "entity_fields",
    "entity_key",
    "normalize",
    "normalize_dirty",
    "slice_by_admission",
]
