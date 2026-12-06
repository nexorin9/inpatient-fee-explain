"""HIS Oracle 只读视图的**协议替身**（只出现在测试层）。

替的是**服务端**：把一个真实 Oracle 实例上的四张只读视图，换成内存里的行集。
**不替协议本身**：

* 异常类型用的是真的 ``oracledb.DatabaseError`` / ``oracledb.OperationalError``
  —— 错误分类逻辑（可重试 / 不可重试 / 授权失败）是在真异常上验证的；
* 游标接口与真驱动一致：``execute(sql, params)`` / ``fetchall()`` /
  ``fetchone()`` / ``description`` / ``close()``；
* 绑定参数用命名参数字典（``:admission_no``），与真驱动的命名绑定同形；
* **WHERE 条件真的会过滤**：``WHERE ADMISSION_NO = :admission_no`` 按绑定参数
  把不匹配的行剔掉（真 Oracle 也这么做）—— 不然「按住院号取数」在替身上
  永远是全表，任务 17 的逐住院比对就验不出东西。

**替身不是最终对接方式**：真实对接形态是 ``oracledb.connect(dsn=..., user=...,
password=...)`` 连院内 HIS 只读视图，凭据取自环境变量；替身只在
``tests/`` 里出现。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

import oracledb

#: WHERE 里的等值条件：``列名 = :参数名``
_WHERE_EQ = re.compile(r"([A-Za-z0-9_$#\.]+)\s*=\s*:([A-Za-z0-9_]+)")


@dataclass
class FakeView:
    """一张视图：列名（按顺序）+ 行。"""

    columns: List[str]
    rows: List[Tuple[Any, ...]] = field(default_factory=list)


class FakeOracleServer:
    """内存里的「HIS Oracle 实例」。"""

    def __init__(
        self,
        views: Optional[Dict[str, FakeView]] = None,
        *,
        charset: str = "AL32UTF8",
        failures: Optional[Dict[str, BaseException]] = None,
        alter_session_supported: bool = True,
        connect_error: Optional[BaseException] = None,
    ) -> None:
        self.views = {name.upper(): view for name, view in (views or {}).items()}
        self.charset = charset
        self.failures = {name.upper(): exc for name, exc in (failures or {}).items()}
        self.alter_session_supported = alter_session_supported
        self.connect_error = connect_error
        self.connect_calls: List[Dict[str, Any]] = []
        self.executed: List[Tuple[str, Dict[str, Any]]] = []
        self.closed = False

    # 与真驱动同形的连接入口
    def connect(self, **kwargs: Any) -> "FakeConnection":
        self.connect_calls.append(dict(kwargs))
        if self.connect_error is not None:
            raise self.connect_error
        return FakeConnection(self)


class FakeConnection:
    def __init__(self, server: FakeOracleServer) -> None:
        self.server = server
        self.closed = False

    def cursor(self) -> "FakeCursor":
        return FakeCursor(self)

    def close(self) -> None:
        self.closed = True
        self.server.closed = True


class FakeCursor:
    def __init__(self, connection: FakeConnection) -> None:
        self.connection = connection
        self._rows: List[Tuple[Any, ...]] = []
        self._description: Optional[List[Tuple[Any, ...]]] = None
        self.closed = False

    @property
    def description(self) -> Optional[List[Tuple[Any, ...]]]:
        return self._description

    def execute(self, sql: str, params: Any = None) -> "FakeCursor":
        server = self.connection.server
        server.executed.append((sql, dict(params or {})))
        upper = sql.upper()

        if upper.startswith("ALTER SESSION SET NLS_LANG"):
            if not server.alter_session_supported:
                raise oracledb.DatabaseError(
                    "ORA-02072: initialization failed (cannot set NLS_LANG)"
                )
            server.charset = "AL32UTF8"
            return self

        if "NLS_SESSION_PARAMETERS" in upper:
            self._rows = [(server.charset,)]
            self._description = [("VALUE", 1, None, None, None, None, None)]
            return self

        match = re.search(r"FROM\s+([A-Za-z0-9_$#\.]+)", sql, re.IGNORECASE)
        view_name = match.group(1).upper() if match else ""
        failure = server.failures.get(view_name)
        if failure is not None:
            raise failure
        view = server.views.get(view_name)
        if view is None:
            raise oracledb.DatabaseError(
                f"ORA-00942: table or view does not exist: {view_name}"
            )
        self._rows = _apply_where(view, sql, params or {})
        self._description = [
            (name, 1, None, None, None, None, None) for name in view.columns
        ]
        return self

    def fetchall(self) -> List[Tuple[Any, ...]]:
        return list(self._rows)

    def fetchone(self) -> Optional[Tuple[Any, ...]]:
        return self._rows[0] if self._rows else None

    def close(self) -> None:
        self.closed = True


def view(columns: Sequence[str], rows: Sequence[Sequence[Any]]) -> FakeView:
    """造一张视图。"""
    return FakeView(columns=list(columns), rows=[tuple(row) for row in rows])


def _apply_where(
    view: FakeView, sql: str, params: Dict[str, Any]
) -> List[Tuple[Any, ...]]:
    """按 ``WHERE 列 = :参数`` 过滤行（真 Oracle 也过滤）。

    只处理等值条件（适配层只发这一种）。列不在视图里就跳过该条件 ——
    真 Oracle 会报「无效标识符」，但替身不必替到那么细。
    """
    upper = sql.upper()
    if "WHERE" not in upper:
        return list(view.rows)
    where = sql[upper.index("WHERE") :]
    rows = list(view.rows)
    for column_name, param_name in _WHERE_EQ.findall(where):
        if param_name not in params:
            continue
        index = _column_index(view.columns, column_name)
        if index is None:
            continue
        wanted = params[param_name]
        rows = [
            row for row in rows if _same_value(row[index], wanted)
        ]
    return rows


def _column_index(columns: Sequence[str], name: str) -> Optional[int]:
    target = name.strip().upper()
    for index, column in enumerate(columns):
        if str(column).strip().upper() == target:
            return index
    return None


def _same_value(left: Any, right: Any) -> bool:
    """比较两边的值（两边都可能不是字符串：编号常是 int，住院号是 str）。"""
    if left is None:
        return right is None
    if right is None:
        return False
    if isinstance(left, str) or isinstance(right, str):
        return str(left).strip() == str(right).strip()
    return left == right


__all__ = [
    "FakeConnection",
    "FakeCursor",
    "FakeOracleServer",
    "FakeView",
    "view",
]
