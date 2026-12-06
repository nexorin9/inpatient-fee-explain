"""取数形态二：HIS Oracle 只读视图。

院内拿得到的最接近权威源的形态就是这个：收费科每天对着的那几张只读视图。
本模块把它接成端口 ``FeeDataAdapter`` 的第二个实现，产出的内部结构与
投递文件那条路逐字段相等（任务 17 三路 conformance 的其中一路）。

三个真实世界的硬要求，都落在这一个文件里：

1. 凭据只从环境变量读（``HIS_DB_DSN`` / ``HIS_DB_USER`` / ``HIS_DB_PASSWORD``），
   缺哪一项就报哪一项，不写死、不进代码；
2. 列名指纹校验：视图列名随 HIS 版本漂移是真实故障源。取数前先比对视图
   实际列名与指纹表，漂移即中止并报出实际列名，绝不静默返回空集；
3. 失败语义分清：连不上（可重试）/ 只读账号无权限（不可重试，靠信息科授权）/
   会话字符集不是 UTF-8（编码错，中文与生僻字会乱码）。

行号口径：视图没有表头行，本产品统一按「表内数据行序号 + 1」记
（把第 1 行留给表头），与投递文件的 sheet 行号同口径，
这样同一条费用在两条取数路上拿到同一个 ``source_row_ref``，能逐行对照。
"""

from __future__ import annotations

import os
import socket
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ..config.db_views import (
    EXPECTED_FINGERPRINTS,
    ROLE_FILTER,
    VIEW_ORDER,
    VIEW_SPECS,
    ViewSpec,
    verify_fingerprints,
)
from ..models import StructuralNote
from .base import (
    EXEC_SPEC,
    FEE_SPEC,
    NOTE_SPEC,
    ORDER_SPEC,
    AdapterResult,
    EncodingError,
    ErrorCode,
    FeeDataAdapter,
    FeeError,
    TableSpec,
    build_entity_from_row,
    clean_text,
    row_values,
)

#: 凭据位：全部环境变量，无硬编码
ENV_DSN = "HIS_DB_DSN"
ENV_USER = "HIS_DB_USER"
ENV_PASSWORD = "HIS_DB_PASSWORD"

#: 视图名可按院覆盖（HIS 升级后视图名常变），前缀统一
ENV_VIEW_PREFIX = "HIS_VIEW_"

#: 实体种类 → 表列约定（内部规范列名）
TABLE_SPECS: Dict[str, TableSpec] = {
    "fee": FEE_SPEC,
    "order": ORDER_SPEC,
    "execution": EXEC_SPEC,
    "note": NOTE_SPEC,
}

#: 会话字符集白名单（Unicode 系）：这些才保证中文与生僻字不乱码
UNICODE_CHARSETS = frozenset(
    {"AL32UTF8", "AL16UTF16", "AL16UTF32", "UTF8", "UTF-8"}
)

#: 目标字符集：先尝试把会话切到它，再核对实际生效值
TARGET_CHARSET = "SIMPLIFIED CHINESE_CHINA.AL32UTF8"

#: ORA 错误码 → 是否可重试（可重试 = 网络/实例侧问题，等一等再来）
_ORA_AUTH = ("ORA-01031", "ORA-00942", "ORA-01017")
_ORA_RETRYABLE = (
    "ORA-12154",
    "ORA-12162",
    "ORA-12505",
    "ORA-12514",
    "ORA-12541",
    "ORA-12545",
    "ORA-03113",
    "ORA-01013",
)


class ColumnDriftError(FeeError):
    """视图列名 / 列顺序与指纹表不一致（HIS 升级改了视图结构）。"""

    code: str = ErrorCode.COLUMN_DRIFT

    def __init__(
        self,
        message: str,
        *,
        view: str = "",
        actual_columns: Sequence[str] = (),
        expected_columns: Sequence[str] = (),
        expected_fingerprint: str = "",
        actual_fingerprint: str = "",
    ) -> None:
        super().__init__(message, code=ErrorCode.COLUMN_DRIFT, retryable=False)
        self.view = view
        self.actual_columns = tuple(actual_columns)
        self.expected_columns = tuple(expected_columns)
        self.expected_fingerprint = expected_fingerprint
        self.actual_fingerprint = actual_fingerprint

    def as_dict(self) -> Dict[str, Any]:
        data = super().as_dict()
        data.update(
            {
                "view": self.view,
                "actual_columns": list(self.actual_columns),
                "expected_columns": list(self.expected_columns),
                "expected_fingerprint": self.expected_fingerprint,
                "actual_fingerprint": self.actual_fingerprint,
            }
        )
        return data


class AuthError(FeeError):
    """只读账号没有视图的 SELECT 权限（或视图不存在）。"""

    code: str = ErrorCode.AUTH_FAILED

    def __init__(self, message: str, *, view: str = "") -> None:
        super().__init__(message, code=ErrorCode.AUTH_FAILED, retryable=False)
        self.view = view


@dataclass(frozen=True)
class DbConfig:
    """只读视图的连接参数（全部来自环境变量）。"""

    dsn: str
    user: str
    password: str
    connect_timeout: int = 5

    @classmethod
    def from_env(cls, env: Optional[Dict[str, str]] = None) -> "DbConfig":
        """从环境变量读凭据位；缺哪一项就报哪一项（不写死默认值）。"""
        source = os.environ if env is None else env
        dsn = (source.get(ENV_DSN) or "").strip()
        user = (source.get(ENV_USER) or "").strip()
        password = source.get(ENV_PASSWORD) or ""
        missing = [
            name
            for name, value in (
                (ENV_DSN, dsn),
                (ENV_USER, user),
                (ENV_PASSWORD, password),
            )
            if not value.strip()
        ]
        if missing:
            raise FeeError(
                f"缺少 HIS 只读视图凭据位：{'、'.join(missing)}"
                f"（请在环境变量里配置后重试；本产品不提供默认账号）",
                code=ErrorCode.DATA_SOURCE_UNAVAILABLE,
                retryable=False,
            )
        return cls(dsn=dsn, user=user, password=password)


def default_connector(**kwargs: Any) -> Any:
    """默认连接器：真的 ``python-oracledb`` 驱动。

    驱动**延迟导入** —— 没装驱动的部署（只用投递文件那条路）不受影响；
    真要用视图这条路而没装驱动，报明确的处置提示，不报 ImportError。
    """
    try:
        import oracledb  # noqa: PLC0415 - 延迟导入是刻意的
    except ImportError as exc:  # pragma: no cover - 取决于部署环境
        raise FeeError(
            "未安装 Oracle 驱动，无法访问 HIS 只读视图"
            "（请先执行 pip install oracledb）",
            code=ErrorCode.DATA_SOURCE_UNAVAILABLE,
            retryable=False,
        ) from exc
    return oracledb.connect(**kwargs)


def classify_db_error(exc: BaseException) -> Tuple[str, bool]:
    """把驱动异常归到 (错误码, 是否可重试)。

    只看 **ORA 错误码与异常类型**，不看异常文本措辞 —— 业务层认错误码，
    不认异常文本。
    """
    text = str(exc).upper()
    for code in _ORA_AUTH:
        if code in text:
            return ErrorCode.AUTH_FAILED, False
    for code in _ORA_RETRYABLE:
        if code in text:
            return ErrorCode.DATA_SOURCE_UNAVAILABLE, True
    if isinstance(exc, (socket.timeout, TimeoutError, ConnectionError, OSError)):
        return ErrorCode.DATA_SOURCE_UNAVAILABLE, True
    return ErrorCode.DATA_SOURCE_UNAVAILABLE, False


class OracleViewAdapter:
    """HIS Oracle 只读视图适配器 —— 端口 ``FeeDataAdapter`` 的实现。

    归因主路径只认端口，不认形态：换数据源时业务代码一行不改。
    """

    name = "db_oracle"

    def __init__(
        self,
        *,
        admission_no: str = "",
        config: Optional[DbConfig] = None,
        connector: Optional[Callable[..., Any]] = None,
        since: Optional[datetime] = None,
        until: Optional[datetime] = None,
        view_names: Optional[Dict[str, str]] = None,
        env: Optional[Dict[str, str]] = None,
    ) -> None:
        self.admission_no = admission_no
        self._config = config
        self._connector = connector
        self._since = since
        self._until = until
        self._view_names = dict(view_names or {})
        self._env = env

    # -- 端口 ---------------------------------------------------------------

    def describe(self) -> str:
        """一句话说明这个适配器连的是什么（给 doctor 与日志用）。"""
        dsn = self._config.dsn if self._config else self._peek_env(ENV_DSN)
        return f"HIS Oracle 只读视图：{dsn or f'{ENV_DSN} 未配置'}"

    def fetch(self) -> AdapterResult:
        """取数并归一成内部结构；失败抛 ``FeeError``，不返回半截结果。"""
        config = self._resolve_config()
        result = AdapterResult(source=f"oracle:{config.dsn}")
        connection = self._connect(config)
        try:
            self._assert_session_charset(connection, result)
            for entity in VIEW_ORDER:
                spec = self._view_spec(entity)
                try:
                    self._load_view(connection, spec, result)
                except FeeError as exc:
                    if spec.optional and exc.code in (
                        ErrorCode.AUTH_FAILED,
                        ErrorCode.DATA_SOURCE_UNAVAILABLE,
                    ):
                        # 病历文书视图缺失 / 无权限：不中断其余三张表，但要说清楚
                        result.add_note(
                            StructuralNote(
                                sheet=spec.label,
                                issue="视图不可用",
                                detail=f"{exc.message}（本次不召回{spec.label}）",
                            )
                        )
                        continue
                    raise
        finally:
            self._close(connection)
        return result

    # -- 探测（doctor 自检用） ---------------------------------------------

    def probe_columns(self) -> Dict[str, Tuple[str, ...]]:
        """只探列名、**不取数**：逐视图连上并读一次游标描述。

        给 doctor 自检用 —— 启动前就知道「HIS 升级把视图列改了」，
        比等收费窗口里报「查无数据」强。列名与指纹不一致时照常抛
        ``ColumnDriftError``，与真实取数走的是同一套校验。
        """
        config = self._resolve_config()
        connection = self._connect(config)
        try:
            result = AdapterResult(source="probe")
            self._assert_session_charset(connection, result)
            columns: Dict[str, Tuple[str, ...]] = {}
            for entity in VIEW_ORDER:
                spec = self._view_spec(entity)
                cursor = connection.cursor()
                try:
                    # WHERE 1 = 0：只取列结构，不落任何一行数据
                    cursor.execute(f"SELECT * FROM {spec.view_name} WHERE 1 = 0")
                    actual = self._actual_columns(cursor)
                except FeeError:
                    raise
                except Exception as exc:
                    code, retryable = classify_db_error(exc)
                    raise self._wrap(exc, code, retryable) from exc
                finally:
                    try:
                        cursor.close()
                    except Exception:  # pragma: no cover
                        pass
                self._check_fingerprint(spec, actual)
                columns[entity] = actual
            return columns
        finally:
            self._close(connection)

    # -- 连接 ---------------------------------------------------------------

    def _resolve_config(self) -> DbConfig:
        if self._config is not None:
            return self._config
        source = self._env
        if source is None:
            return DbConfig.from_env()
        return DbConfig.from_env(source)

    def _connect(self, config: DbConfig) -> Any:
        connector = self._connector or default_connector
        try:
            return connector(
                dsn=config.dsn,
                user=config.user,
                password=config.password,
            )
        except FeeError:
            raise
        except Exception as exc:
            code, retryable = classify_db_error(exc)
            raise self._wrap(exc, code, retryable) from exc

    @staticmethod
    def _close(connection: Any) -> None:
        try:
            connection.close()
        except Exception:  # pragma: no cover - 关闭失败不该盖掉主流程异常
            pass

    def _wrap(self, exc: BaseException, code: str, retryable: bool) -> FeeError:
        """把驱动异常翻译成带处置建议的中文错误。"""
        detail = clean_text(str(exc)) or exc.__class__.__name__
        if code == ErrorCode.AUTH_FAILED:
            return AuthError(
                f"HIS 只读视图账号无权访问（{detail}）："
                "请信息科给该只读账号补上对应视图的 SELECT 授权，或把视图名配到 .env",
                view="",
            )
        hint = (
            "请检查 HIS_DB_DSN 指向的实例是否可达、网络与防火墙是否放行"
            if retryable
            else "请信息科核对 HIS_DB_DSN / HIS_DB_USER 配置与实例状态"
        )
        return FeeError(
            f"连不上 HIS 只读视图（{detail}）：{hint}",
            code=code,
            retryable=retryable,
        )

    # -- 字符集 -------------------------------------------------------------

    def _assert_session_charset(self, connection: Any, result: AdapterResult) -> None:
        """会话字符集必须是 UTF-8 家族，否则中文与生僻字会乱码。

        真实坑：老 HIS 的 Oracle 实例常用 ``ZHS16GBK``，客户端没做转换时
        捞回来的中文全是乱码 —— 与其把乱码当数据算进归因，不如当场报错。
        """
        cursor = connection.cursor()
        try:
            try:
                cursor.execute(
                    f"ALTER SESSION SET NLS_LANG = '{TARGET_CHARSET}'"
                )
            except Exception as exc:
                result.add_note(
                    StructuralNote(
                        sheet="会话",
                        issue="字符集设置未生效",
                        detail=clean_text(str(exc))[:200],
                    )
                )
            cursor.execute(
                "SELECT VALUE FROM NLS_SESSION_PARAMETERS "
                "WHERE PARAMETER = 'NLS_CHARACTERSET'"
            )
            row = cursor.fetchone()
        except FeeError:
            raise
        except Exception as exc:
            code, retryable = classify_db_error(exc)
            raise self._wrap(exc, code, retryable) from exc
        finally:
            try:
                cursor.close()
            except Exception:  # pragma: no cover
                pass

        charset = ""
        if row:
            charset = clean_text(row[0]).upper()
        if charset not in UNICODE_CHARSETS:
            raise EncodingError(
                f"HIS 会话字符集是 {charset or '（未取到）'}，不是 UTF-8 家族，"
                f"中文与生僻字会乱码；请信息科把 NLS_LANG 设为 {TARGET_CHARSET} 后重试"
            )

    # -- 取一张视图 ---------------------------------------------------------

    def _view_spec(self, entity: str) -> ViewSpec:
        spec = VIEW_SPECS[entity]
        override = self._view_names.get(entity) or self._peek_env(
            f"{ENV_VIEW_PREFIX}{entity.upper()}"
        )
        if not override:
            return spec
        return ViewSpec(
            entity=spec.entity,
            label=spec.label,
            view_name=override.strip().upper(),
            columns=spec.columns,
            filter_column=spec.filter_column,
            time_column=spec.time_column,
            optional=spec.optional,
        )

    def _peek_env(self, name: str) -> str:
        source = self._env if self._env is not None else os.environ
        return clean_text(source.get(name, ""))

    def _build_sql(self, spec: ViewSpec) -> Tuple[str, Dict[str, Any]]:
        sql = f"SELECT * FROM {spec.view_name}"
        params: Dict[str, Any] = {}
        clauses: List[str] = []
        if self.admission_no:
            clauses.append(f"{spec.filter_column} = :admission_no")
            params["admission_no"] = self.admission_no
        if spec.time_column:
            if self._since is not None:
                clauses.append(f"{spec.time_column} >= :since")
                params["since"] = self._since
            if self._until is not None:
                clauses.append(f"{spec.time_column} <= :until")
                params["until"] = self._until
        if clauses:
            sql = sql + " WHERE " + " AND ".join(clauses)
        return sql, params

    def _load_view(
        self, connection: Any, spec: ViewSpec, result: AdapterResult
    ) -> None:
        sql, params = self._build_sql(spec)
        cursor = connection.cursor()
        try:
            cursor.execute(sql, params)
            actual = self._actual_columns(cursor)
            self._check_fingerprint(spec, actual)
            rows = cursor.fetchall()
        except FeeError:
            raise
        except Exception as exc:
            code, retryable = classify_db_error(exc)
            raise self._wrap(exc, code, retryable) from exc
        finally:
            try:
                cursor.close()
            except Exception:  # pragma: no cover
                pass

        table_spec = TABLE_SPECS[spec.entity]
        columns = spec.field_index
        for offset, row in enumerate(rows, start=1):
            # 行号口径与投递文件一致：第 1 行留给表头，数据行从 2 起算
            ref = f"{spec.label}!{offset + 1}"
            values = row_values(row, columns)
            entity_obj, dirty = build_entity_from_row(table_spec, values, ref)
            if entity_obj is not None:
                result.add_entity(spec.entity, entity_obj)
            elif dirty is not None:
                result.add_dirty(dirty)
        result.add_note(
            StructuralNote(
                sheet=spec.label,
                issue="视图已读取",
                detail=f"{spec.view_name} 读取 {len(rows)} 行（行号 {spec.label}!2 起算）",
            )
        )

    @staticmethod
    def _actual_columns(cursor: Any) -> Tuple[str, ...]:
        """游标实际返回的列名（大写）。

        驱动返回的 ``description`` 元素可能是元组，也可能是带 ``name``
        属性的 ``FetchInfo`` —— 两种都认。
        """
        description = getattr(cursor, "description", None) or []
        names: List[str] = []
        for column in description:
            if isinstance(column, (tuple, list)):
                name = column[0] if column else ""
            else:
                name = getattr(column, "name", "")
            names.append(clean_text(name).upper())
        return tuple(names)

    def _check_fingerprint(
        self, spec: ViewSpec, actual: Tuple[str, ...]
    ) -> None:
        """列名 / 列顺序与指纹表不一致即中止。

        **绝不静默返回空集** —— 界面看到「没有费用行」和「视图改版了」
        是两回事，前者会让收费员误判成患者没消费。
        """
        expected = spec.column_names
        if actual == tuple(expected):
            return
        actual_fp = derive(actual)
        expected_fp = EXPECTED_FINGERPRINTS.get(spec.entity, "")
        raise ColumnDriftError(
            f"HIS 视图 {spec.view_name} 的列结构与指纹表不一致，已中止取数"
            f"（不会返回空集糊弄界面）。"
            f"实际列 = [{'、'.join(actual) or '（空）'}]；"
            f"期望列 = [{'、'.join(expected) or '（空）'}]。"
            f"多半是 HIS 升级改了视图结构：请核对后更新 "
            f"src/inpatient_fee_explain/config/db_views.py 里的列约定与指纹表。",
            view=spec.view_name,
            actual_columns=actual,
            expected_columns=expected,
            expected_fingerprint=expected_fp,
            actual_fingerprint=actual_fp,
        )


def derive(columns: Sequence[str]) -> str:
    """列名序列 → 指纹（与配置表的算法一致）。"""
    from ..config.db_views import derive_fingerprint

    return derive_fingerprint(columns)


__all__ = [
    "ENV_DSN",
    "ENV_PASSWORD",
    "ENV_USER",
    "ENV_VIEW_PREFIX",
    "TARGET_CHARSET",
    "UNICODE_CHARSETS",
    "AuthError",
    "ColumnDriftError",
    "DbConfig",
    "OracleViewAdapter",
    "classify_db_error",
    "default_connector",
    "verify_fingerprints",
]
