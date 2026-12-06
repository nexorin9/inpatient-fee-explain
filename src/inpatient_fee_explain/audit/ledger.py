"""审计台账：只记事件元数据与住院号 HMAC，不记患者明细文本。

审计存在的意义是**事后能说清「谁在什么时候看了哪一次住院的哪一行，依据是什么」**，
所以台账里只留四样东西：谁（actor）、什么岗位（role）、做了什么（action）、
结果如何（result），外加一个**指向原文行**的 ``detail_ref``（HIS 行号，如
``费用明细!2``）与住院号的加盐 HMAC。

**明文住院号不落台账**：关联键一律是 ``FEE_INDEX_SALT`` 加盐 HMAC；
**患者明细文本不入台账**：项目名、金额、医嘱内容都不记，台账记的是「行号」，
不是「内容」—— 行号能点回 HIS，内容一旦落进台账就等于复制了一份病历。

**被拒绝的访问也是访问**：越界查询、未授权导出、写回前置校验未过，
一律先记审计再拒绝 —— 只记成功路径的审计等于没审计。

**写入失败不静默吞掉**：审计写不进去就是审计断了，调用方必须知道。
本模块对「锁库 / 忙」这类**瞬时**失败自动退避重试（次数与退避可配），
对确定性失败（库已关闭、磁盘只读）立刻抛错；重试耗尽后抛
:class:`AuditWriteError`（继承 ``sqlite3.Error``，不改变既有调用方的异常契约），
并带上 ``attempts`` / ``retryable``，由调用方决定是重试还是拒绝出数。
"""

from __future__ import annotations

import csv
import io
import os
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..timezone import SHANGHAI_TZ
from .hmac import (
    admission_hash,
    assert_no_plaintext_admission,
    mask_plaintext_admissions,
)

#: 台账表的建表语句（幂等）
SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    admission_hash TEXT NOT NULL,
    result TEXT NOT NULL,
    detail_ref TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT ''
);
"""

#: 索引单独建：老库（无 ``role`` 列）要先补列再建索引，否则建索引就会报「no such column」
INDEXES = """
CREATE INDEX IF NOT EXISTS ix_audit_events_action ON audit_events (action);
CREATE INDEX IF NOT EXISTS ix_audit_events_admission ON audit_events (admission_hash);
CREATE INDEX IF NOT EXISTS ix_audit_events_role ON audit_events (role);
CREATE INDEX IF NOT EXISTS ix_audit_events_ts ON audit_events (ts);
"""

#: 审计动作常量（与归因决策层的结论一一对应）
ACTION_MANUAL_SELECTION = "manual_selection"      # 人工指定候选医嘱
ACTION_ATTRIBUTION_REJECTED = "attribution_rejected"  # 归因拒判
ACTION_ATTRIBUTION_AMBIGUOUS = "attribution_ambiguous"  # 归因歧义，待人工指定

# 写回确认闭环（任务 34 引入）：勾选 → 授权 → 提交；被拒也记
ACTION_WRITEBACK_SELECTED = "writeback_selected"      # 收费员勾选
ACTION_WRITEBACK_AUTHORIZED = "writeback_authorized"  # 组长授权
ACTION_WRITEBACK_SUBMITTED = "writeback_submitted"    # 写回成功（拿到回执号）
ACTION_WRITEBACK_PARTIAL = "writeback_partial"        # 部分成功：失败条目逐条留档
ACTION_WRITEBACK_REJECTED = "writeback_rejected"      # 前置校验未过 / 写回失败，不出站

# 岗位策略（任务 35 引入）：越界被拒也要留痕 —— 被拒绝的访问同样是访问
ACTION_POLICY_DENIED = "policy_denied"                # 超出岗位可查范围，已拒绝出数

# 访问层（任务 36 引入）：放行与拒绝都记；导出被拒也记
ACTION_ACCESS_GRANTED = "access_granted"              # 查询放行（出数）
ACTION_ACCESS_DENIED = "access_denied"                # 查询被拒（不出数）
ACTION_EXPORT_GRANTED = "export_granted"              # 审计导出放行
ACTION_EXPORT_DENIED = "export_denied"                # 审计导出被拒（科室未授权）

#: 结果常量：拒绝类事件的 result 一律以这两个开头，便于按结果聚合
RESULT_DENIED = "DENIED"
RESULT_OK = "OK"

#: 重试配置的环境变量
MAX_ATTEMPTS_ENV = "FEE_AUDIT_MAX_ATTEMPTS"
RETRY_BASE_MS_ENV = "FEE_AUDIT_RETRY_BASE_MS"

#: 默认重试次数与退避基数（毫秒）。只对「锁库 / 忙」这类瞬时失败重试。
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_RETRY_BASE_MS = 20

#: 导出时关联键保留的位数（截断后无法直接与索引层全量哈希比对）
EXPORT_HASH_PREFIX = 12

#: 导出列（中文表头，给财务科 / 医保办 / 内审看）
EXPORT_COLUMNS: Tuple[str, ...] = (
    "时间",
    "操作人",
    "岗位",
    "动作",
    "住院关联键（截断）",
    "结果",
    "出处",
)


class AuditWriteError(sqlite3.Error):
    """审计写入失败（重试耗尽后抛出）。

    继承 ``sqlite3.Error``：既有调用方按 ``sqlite3.Error`` 捕获的契约不变，
    但多出 ``attempts`` / ``retryable`` / ``code`` 供上层决定处置方式。
    """

    code = "AUDIT_WRITE_FAILED"

    def __init__(
        self,
        message: str,
        *,
        attempts: int = 1,
        retryable: bool = False,
        original: Optional[BaseException] = None,
    ) -> None:
        super().__init__(message)
        self.attempts = attempts
        self.retryable = retryable
        self.original = original

    def as_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "message": str(self),
            "attempts": self.attempts,
            "retryable": self.retryable,
        }


def _now_iso() -> str:
    return datetime.now(tz=SHANGHAI_TZ).isoformat(timespec="seconds")


def _canonical_ts(value: Any) -> str:
    """把时间统一成 ``YYYY-MM-DDTHH:MM:SS+08:00``，保证字符串比较即时间比较。"""
    if value is None or value == "":
        return _now_iso()
    if isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=SHANGHAI_TZ)
        return moment.astimezone(SHANGHAI_TZ).isoformat(timespec="seconds")
    text = str(value).strip()
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return text  # 非 ISO 文本原样留档（不猜格式，也不因此丢审计）
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=SHANGHAI_TZ)
    return parsed.astimezone(SHANGHAI_TZ).isoformat(timespec="seconds")


def _max_attempts() -> int:
    raw = str(os.environ.get(MAX_ATTEMPTS_ENV, "") or "").strip()
    if not raw:
        return DEFAULT_MAX_ATTEMPTS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_ATTEMPTS
    return max(1, value)


def _retry_base_ms() -> int:
    raw = str(os.environ.get(RETRY_BASE_MS_ENV, "") or "").strip()
    if not raw:
        return DEFAULT_RETRY_BASE_MS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_RETRY_BASE_MS
    return max(0, value)


def _is_transient(error: BaseException) -> bool:
    """是不是「等一下再试就能过」的失败（锁库 / 忙）。"""
    if not isinstance(error, sqlite3.OperationalError):
        return False
    text = str(error).lower()
    return "locked" in text or "busy" in text


class AuditLedger:
    """审计台账（SQLite ``audit_events`` 表）。

    默认落在内存库（``:memory:``）；传路径即落盘。
    """

    def __init__(self, db_path: Any = ":memory:") -> None:
        self.db_path = str(db_path)
        self._connection = sqlite3.connect(self.db_path, check_same_thread=False)
        self._connection.row_factory = sqlite3.Row
        self._connection.executescript(SCHEMA)
        self._migrate()
        self._connection.executescript(INDEXES)
        self._connection.commit()
        #: 累计写入失败次数与重试次数（doctor / 自检用）
        self.write_failures = 0
        self.retries = 0

    # -- 建表与迁移 ---------------------------------------------------------

    def _migrate(self) -> None:
        """老库补列：``role``（岗位）是任务 36 新增的检索维度。"""
        columns = {
            str(row["name"])
            for row in self._connection.execute("PRAGMA table_info(audit_events)")
        }
        if "role" not in columns:
            self._connection.execute(
                "ALTER TABLE audit_events ADD COLUMN role TEXT NOT NULL DEFAULT ''"
            )

    # -- 底层执行（单独成方法，便于自检与故障注入） -------------------------

    def _execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        return self._connection.execute(sql, tuple(params))

    def _commit(self) -> None:
        self._connection.commit()

    def _rollback(self) -> None:
        self._connection.rollback()

    # -- 写入 ---------------------------------------------------------------

    def record(
        self,
        *,
        action: str,
        actor: str,
        admission_hash: str,
        result: str,
        detail_ref: str = "",
        role: str = "",
        at: Optional[Any] = None,
    ) -> int:
        """记一条审计事件，返回事件 id。

        ``detail_ref`` 放 HIS 行号（``费用明细!2``）这类**指向**，
        不放项目名、金额、医嘱内容这类**内容** —— 台账不是病历副本。

        * ``admission_hash`` 必须是加盐 HMAC；传明文住院号会被
          :class:`PlaintextAdmissionError` 拦下（明文不落盘是硬红线）；
        * 写入失败**不静默**：瞬时失败退避重试，重试耗尽抛
          :class:`AuditWriteError`。
        """
        assert_no_plaintext_admission(admission_hash, where="admission_hash")
        params = (
            _canonical_ts(at),
            actor or "",
            action,
            admission_hash or "",
            result,
            detail_ref or "",
            role or "",
        )
        return self._write_with_retry(
            "INSERT INTO audit_events "
            "(ts, actor, action, admission_hash, result, detail_ref, role) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            params,
        )

    def record_access(
        self,
        *,
        admission_no: Any = "",
        hashed: str = "",
        actor: str = "",
        role: str = "",
        action: str = ACTION_ACCESS_GRANTED,
        result: str = RESULT_OK,
        detail_ref: str = "",
        at: Optional[Any] = None,
    ) -> int:
        """访问层入口：**明文住院号在这里就地变成 HMAC**，调用方不必自己哈希。

        ``admission_no``（明文）只在本次调用内存活；也可以直接传 ``hashed``。
        """
        key = hashed or admission_hash(admission_no)
        return self.record(
            action=action,
            actor=actor,
            role=role,
            admission_hash=key,
            result=result,
            detail_ref=detail_ref,
            at=at,
        )

    def record_denied(
        self,
        *,
        admission_no: Any = "",
        hashed: str = "",
        actor: str = "",
        role: str = "",
        result: str = RESULT_DENIED,
        detail_ref: str = "",
        action: str = ACTION_ACCESS_DENIED,
        at: Optional[Any] = None,
    ) -> int:
        """被拒绝的访问也记 —— 拒绝理由（越界项 / 错误码）放 ``result``。"""
        return self.record_access(
            admission_no=admission_no,
            hashed=hashed,
            actor=actor,
            role=role,
            action=action,
            result=result or RESULT_DENIED,
            detail_ref=detail_ref,
            at=at,
        )

    def _write_with_retry(self, sql: str, params: Sequence[Any]) -> int:
        attempts = 0
        limit = _max_attempts()
        base_ms = _retry_base_ms()
        last: Optional[BaseException] = None
        while attempts < limit:
            attempts += 1
            try:
                cursor = self._execute(sql, params)
                self._commit()
                return int(cursor.lastrowid or 0)
            except sqlite3.Error as error:  # 审计断了必须让调用方知道
                last = error
                try:
                    self._rollback()
                except sqlite3.Error:  # pragma: no cover - 回滚失败不掩盖原始错误
                    pass
                self.write_failures += 1
                if not _is_transient(error) or attempts >= limit:
                    break
                self.retries += 1
                if base_ms:
                    time.sleep(base_ms * (2 ** (attempts - 1)) / 1000.0)
        retryable = bool(last is not None and _is_transient(last))
        raise AuditWriteError(
            f"审计写入失败（已尝试 {attempts} 次）：{last}",
            attempts=attempts,
            retryable=retryable,
            original=last,
        ) from last

    # -- 查询 ---------------------------------------------------------------

    @staticmethod
    def _where(
        *,
        action: str = "",
        actor: str = "",
        role: str = "",
        admission_hash: str = "",
        result: str = "",
        since: Optional[Any] = None,
        until: Optional[Any] = None,
    ) -> Tuple[str, List[Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if action:
            clauses.append("action = ?")
            params.append(action)
        if actor:
            clauses.append("actor = ?")
            params.append(actor)
        if role:
            clauses.append("role = ?")
            params.append(role)
        if admission_hash:
            clauses.append("admission_hash = ?")
            params.append(admission_hash)
        if result:
            clauses.append("result = ?")
            params.append(result)
        if since is not None and str(since) != "":
            clauses.append("ts >= ?")
            params.append(_canonical_ts(since))
        if until is not None and str(until) != "":
            clauses.append("ts <= ?")
            params.append(_canonical_ts(until))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        return where, params

    def count(
        self,
        *,
        action: str = "",
        actor: str = "",
        role: str = "",
        admission_hash: str = "",
        result: str = "",
        since: Optional[Any] = None,
        until: Optional[Any] = None,
    ) -> int:
        """按动作 / 操作人 / 岗位 / 住院号哈希 / 结果 / 时间窗统计条数。"""
        where, params = self._where(
            action=action,
            actor=actor,
            role=role,
            admission_hash=admission_hash,
            result=result,
            since=since,
            until=until,
        )
        cursor = self._connection.execute(
            f"SELECT COUNT(*) FROM audit_events{where}", params
        )
        return int(cursor.fetchone()[0])

    def events(
        self,
        *,
        action: str = "",
        actor: str = "",
        role: str = "",
        admission_hash: str = "",
        result: str = "",
        since: Optional[Any] = None,
        until: Optional[Any] = None,
        limit: int = 0,
    ) -> List[Dict[str, Any]]:
        """按动作 / 操作人 / 岗位 / 住院号哈希 / 结果 / 时间窗检索审计事件。"""
        where, params = self._where(
            action=action,
            actor=actor,
            role=role,
            admission_hash=admission_hash,
            result=result,
            since=since,
            until=until,
        )
        sql = (
            "SELECT id, ts, actor, action, admission_hash, result, detail_ref, role "
            f"FROM audit_events{where} ORDER BY id"
        )
        if limit and limit > 0:
            sql += " LIMIT ?"
            params = list(params) + [int(limit)]
        cursor = self._connection.execute(sql, params)
        return [dict(row) for row in cursor.fetchall()]

    def denied_events(self, **filters: Any) -> List[Dict[str, Any]]:
        """只取被拒绝的事件（越界 / 未授权导出 / 前置校验未过）。"""
        denied_actions = (
            ACTION_POLICY_DENIED,
            ACTION_ACCESS_DENIED,
            ACTION_EXPORT_DENIED,
            ACTION_WRITEBACK_REJECTED,
        )
        rows: List[Dict[str, Any]] = []
        for action in denied_actions:
            rows.extend(self.events(action=action, **filters))
        rows.sort(key=lambda row: int(row.get("id") or 0))
        return rows

    def summary(self, **filters: Any) -> Dict[str, Any]:
        """审计摘要：总条数 / 各动作条数 / 各岗位条数 / 被拒条数。"""
        rows = self.events(**filters)
        by_action: Dict[str, int] = {}
        by_role: Dict[str, int] = {}
        for row in rows:
            by_action[str(row["action"])] = by_action.get(str(row["action"]), 0) + 1
            role = str(row.get("role") or "") or "（未标岗位）"
            by_role[role] = by_role.get(role, 0) + 1
        return {
            "total": len(rows),
            "by_action": by_action,
            "by_role": by_role,
            "denied": len(self.denied_events(**filters)),
            "write_failures": self.write_failures,
            "retries": self.retries,
        }

    # -- 导出（掩码） -------------------------------------------------------

    def export_rows(self, **filters: Any) -> List[Dict[str, Any]]:
        """导出用行：**关联键截断**、自由文本里的明文住院号就地掩码。

        截断关联键是为了让导出物不能被拿去和索引层全量哈希逐一比对还原；
        掩码自由文本是为了兜住「有人把住院号写进 detail_ref / actor」这种手滑。
        """
        rows: List[Dict[str, Any]] = []
        for event in self.events(**filters):
            digest = str(event.get("admission_hash") or "")
            rows.append(
                {
                    "时间": str(event.get("ts") or ""),
                    "操作人": mask_plaintext_admissions(event.get("actor")),
                    "岗位": mask_plaintext_admissions(event.get("role")),
                    "动作": str(event.get("action") or ""),
                    "住院关联键（截断）": (
                        f"{digest[:EXPORT_HASH_PREFIX]}…" if digest else ""
                    ),
                    "结果": mask_plaintext_admissions(event.get("result")),
                    "出处": mask_plaintext_admissions(event.get("detail_ref")),
                }
            )
        return rows

    def export_csv(
        self,
        *,
        department: str = "",
        actor: str = "",
        path: Any = None,
        **filters: Any,
    ) -> str:
        """导出审计台账为 CSV（中文表头，已掩码）。

        * **先授权再导出**：科室不在 ``FEE_EXPORT_DEPARTMENTS`` 授权名单里直接拒，
          且这次拒绝本身也记一条审计（``export_denied``）；
        * 返回 CSV 文本；给了 ``path`` 就同时落盘。
        """
        from ..outbound.masking import ExportGuard  # 延迟导入：避免包初始化成环

        guard = ExportGuard.from_env()
        try:
            guard.check(department, kind="审计台账导出")
        except Exception as error:  # 未授权导出：先留痕，再拒绝
            self.record_denied(
                actor=actor,
                role=department,
                action=ACTION_EXPORT_DENIED,
                result=getattr(error, "code", RESULT_DENIED),
                detail_ref="审计台账导出",
            )
            raise

        rows = self.export_rows(**filters)
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=list(EXPORT_COLUMNS), lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
        text = buffer.getvalue()

        self.record(
            action=ACTION_EXPORT_GRANTED,
            actor=actor,
            role=department,
            admission_hash="",
            result=RESULT_OK,
            detail_ref=f"导出 {len(rows)} 条",
        )
        if path is not None:
            Path(path).write_text(text, encoding="utf-8")
        return text

    # -- 生命周期 -----------------------------------------------------------

    def close(self) -> None:
        try:
            self._connection.close()
        except Exception:  # pragma: no cover - 关闭失败不该盖掉主流程
            pass

    def __enter__(self) -> "AuditLedger":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def ledger_db_path(explicit: Any = "") -> Path:
    """审计台账落盘路径：显式路径优先，其次环境变量 ``FEE_AUDIT_DB``。"""
    if explicit:
        return Path(explicit)
    import os as _os

    return Path(_os.environ.get("FEE_AUDIT_DB") or ":memory:")


__all__ = [
    "ACTION_ACCESS_DENIED",
    "ACTION_ACCESS_GRANTED",
    "ACTION_ATTRIBUTION_AMBIGUOUS",
    "ACTION_ATTRIBUTION_REJECTED",
    "ACTION_EXPORT_DENIED",
    "ACTION_EXPORT_GRANTED",
    "ACTION_MANUAL_SELECTION",
    "ACTION_POLICY_DENIED",
    "ACTION_WRITEBACK_AUTHORIZED",
    "ACTION_WRITEBACK_PARTIAL",
    "ACTION_WRITEBACK_REJECTED",
    "ACTION_WRITEBACK_SELECTED",
    "ACTION_WRITEBACK_SUBMITTED",
    "EXPORT_COLUMNS",
    "EXPORT_HASH_PREFIX",
    "MAX_ATTEMPTS_ENV",
    "RESULT_DENIED",
    "RESULT_OK",
    "RETRY_BASE_MS_ENV",
    "SCHEMA",
    "AuditLedger",
    "AuditWriteError",
    "ledger_db_path",
]
