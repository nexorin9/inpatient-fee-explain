"""启动自检（doctor）：凭据位、视图指纹、投递目录、SQLite 可写性。

**为什么数据源不可用就不出结论**：收费窗口里最怕的不是「报错」，
是「界面显示没有这笔费用」—— 收费员会以为患者没消费，转头去跟家属解释，
把一个 HIS 连接故障说成业务事实。所以本产品把「取不到」和「确实没有」
分成两种状态：取不到就明说取不到，**绝不拿旧缓存冒充新数据**。

doctor 在服务启动前跑一遍，逐项自检并给**中文处置建议**：

============================  ==========================================
检查项                          查什么
============================  ==========================================
凭据位 · HIS 只读视图           HIS_DB_DSN / HIS_DB_USER / HIS_DB_PASSWORD
凭据位 · HIS 正式接口           HIS_API_BASE_URL / HIS_API_TOKEN
凭据位 · 院内消息中心           MESSAGE_CENTER_BASE_URL / MESSAGE_CENTER_TOKEN
凭据位 · 出站写回               HIS_API_BASE_URL / HIS_API_TOKEN 且**不得指向本地回环**
凭据位 · 加盐盐值               FEE_INDEX_SALT（生产不得用开发态默认盐）
跨域放开范围                   ALLOWED_ORIGINS（默认空 = 不放开跨域）
视图列名指纹自洽               列约定与指纹表是否同步（改了列忘了改指纹）
视图实际列名                   实际视图列名是否与指纹一致（探测时）
投递目录可读性                 收费科投递目录在不在、读不读得动
SQLite 可写性                  本地库目录能不能写
============================  ==========================================

任一项 FAIL → ``exit_code`` 非 0，运维通道据此拒绝「一切正常」的假象。
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence
from urllib.parse import urlparse

from .adapters.base import ErrorCode, FeeError, error_spec
from .adapters.db_oracle import ENV_DSN, ENV_PASSWORD, ENV_USER, OracleViewAdapter
from .adapters.his_api import ENV_BASE_URL, ENV_TOKEN
from .audit.hmac import DEV_SALT, SALT_ENV
from .config.db_views import VIEW_SPECS, verify_fingerprints
from .config.outbound import (
    CREDENTIAL_ENV,
    ENV_HIS_BASE_URL,
    ENV_HIS_TOKEN,
    ENV_MESSAGE_BASE_URL,
    ENV_MESSAGE_TOKEN,
    TARGET_HIS,
    TARGET_MESSAGE_CENTER,
)

#: 出站写回地址允许指向本地回环的环境变量（仅联调 / 测试；生产不配）
ENV_ALLOW_LOOPBACK = "FEE_ALLOW_LOOPBACK"

#: 本地回环主机名（默认启动路径不得指向这些）
LOOPBACK_HOSTS = frozenset(
    {"localhost", "127.0.0.1", "0.0.0.0", "::1", "0:0:0:0:0:0:0:1"}
)

#: 跨域放开范围
ENV_ALLOWED_ORIGINS = "ALLOWED_ORIGINS"

#: 默认投递目录（运维通道可用 --drop-dir 覆盖）
DEFAULT_DROP_DIR = "data/drop"

#: 默认本地库路径（SQLite 可写性检查的目标目录）
DEFAULT_DB_PATH = "data/fee.db"


class CheckStatus:
    """自检结论的三档 + 一档「本次未检查」。"""

    OK = "ok"
    WARN = "warn"
    FAIL = "fail"
    SKIP = "skip"


#: 状态 → 中文标签（CLI 与报告都读这张表，界面里不写死中文）
STATUS_LABEL: Dict[str, str] = {
    CheckStatus.OK: "正常",
    CheckStatus.WARN: "警告",
    CheckStatus.FAIL: "不通过",
    CheckStatus.SKIP: "本次未检查",
}


@dataclass(frozen=True)
class CheckResult:
    """一项自检的结论。"""

    name: str
    status: str
    detail: str = ""
    remedy: str = ""
    code: str = ""

    @property
    def label(self) -> str:
        return STATUS_LABEL.get(self.status, self.status)

    @property
    def failed(self) -> bool:
        return self.status == CheckStatus.FAIL

    def as_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "label": self.label,
            "detail": self.detail,
            "remedy": self.remedy,
            "code": self.code,
        }


@dataclass
class DoctorReport:
    """一次自检的完整报告。"""

    checks: List[CheckResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """没有 FAIL 项就算通过（WARN 不挡启动，但会出现在报告里）。"""
        return not any(check.failed for check in self.checks)

    @property
    def exit_code(self) -> int:
        """运维通道据此退出：有不通过项就非 0。"""
        return 0 if self.ok else 1

    def failures(self) -> List[CheckResult]:
        return [check for check in self.checks if check.failed]

    def warnings(self) -> List[CheckResult]:
        return [check for check in self.checks if check.status == CheckStatus.WARN]

    def get(self, name: str) -> Optional[CheckResult]:
        for check in self.checks:
            if check.name == name:
                return check
        return None

    def as_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "exit_code": self.exit_code,
            "checks": [check.as_dict() for check in self.checks],
        }

    def render(self) -> str:
        """给终端看的纯文本报告（CLI 打印用）。"""
        lines: List[str] = []
        for check in self.checks:
            lines.append(
                f"[{check.label}] {check.name}"
                + (f" —— {check.detail}" if check.detail else "")
            )
            if check.remedy and check.failed:
                lines.append(f"    处置建议：{check.remedy}")
        summary = "自检通过" if self.ok else "自检不通过"
        lines.append(f"{summary}：{len(self.checks)} 项检查，{len(self.failures())} 项不通过")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# 各项检查
# ---------------------------------------------------------------------------


def _check_credentials(
    name: str,
    required: Sequence[str],
    env: Mapping[str, str],
    *,
    optional: bool = False,
) -> CheckResult:
    """凭据位存在性检查：**只报缺哪一项，不打印任何值**。"""
    missing = [key for key in required if not (env.get(key) or "").strip()]
    if not missing:
        return CheckResult(
            name=name,
            status=CheckStatus.OK,
            detail=f"{len(required)} 项凭据位均已配置",
        )
    if optional:
        return CheckResult(
            name=name,
            status=CheckStatus.WARN,
            detail=f"未配置：{'、'.join(missing)}",
            remedy=(
                f"请在环境变量里配置 {'、'.join(missing)}；"
                "未配置时该写回通道不可用，其余功能不受影响。"
            ),
        )
    return CheckResult(
        name=name,
        status=CheckStatus.FAIL,
        detail=f"未配置：{'、'.join(missing)}",
        remedy=(
            f"请在环境变量里配置 {'、'.join(missing)}"
            "（本产品不提供默认账号与默认地址，配好之前取不到数）。"
        ),
    )


def _check_outbound(env: Mapping[str, str]) -> CheckResult:
    """出站写回通道：凭据位齐不齐 + 地址是不是指向本地替身。

    出站是**唯一会改变院内资金状态**的一侧，所以这一项比取数侧更严：

    * HIS 写回凭据位缺任一项 → FAIL（退费申请 / 解释单归档 / 收费备注都靠它）；
    * 地址指向本地回环 → FAIL（默认启动路径不得指向本地替身，替身只允许
      出现在测试层；确为联调环境请显式设 ``FEE_ALLOW_LOOPBACK=1``）；
    * 院内消息中心是**可选**通道，没配只提示，不挡启动。
    """
    name = "凭据位 · 出站写回（HIS 退费 / 归档 / 备注）"
    base_key, token_key = CREDENTIAL_ENV[TARGET_HIS]
    missing = [
        key for key in (base_key, token_key) if not (env.get(key) or "").strip()
    ]
    if missing:
        return CheckResult(
            name=name,
            status=CheckStatus.FAIL,
            detail=f"未配置：{'、'.join(missing)}",
            remedy=(
                f"请在环境变量里配置 {'、'.join(missing)}："
                "退费申请 / 解释单归档 / 收费备注三处写回都靠它。"
                "本产品不提供默认地址与默认令牌。"
            ),
        )
    base_url = (env.get(base_key) or "").strip()
    host = (urlparse(base_url).hostname or "").strip().lower()
    allow_loopback = (env.get(ENV_ALLOW_LOOPBACK) or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    if host in LOOPBACK_HOSTS and not allow_loopback:
        return CheckResult(
            name=name,
            status=CheckStatus.FAIL,
            detail=f"{base_key} 指向本地回环地址（{host}）",
            remedy=(
                "默认启动路径不得指向本地替身 —— 替身只允许出现在测试层。"
                f"请把 {base_key} 指向院内真实 HIS 接口；确为联调环境请显式设置 "
                f"{ENV_ALLOW_LOOPBACK}=1。"
            ),
        )
    message_missing = [
        key
        for key in (ENV_MESSAGE_BASE_URL, ENV_MESSAGE_TOKEN)
        if not (env.get(key) or "").strip()
    ]
    detail = "HIS 写回凭据位均已配置"
    if message_missing:
        detail += (
            f"；院内消息中心未配置：{'、'.join(message_missing)}"
            "（该推送通道不可用，其余功能不受影响）"
        )
    return CheckResult(name=name, status=CheckStatus.OK, detail=detail)


def _check_salt(env: Mapping[str, str]) -> CheckResult:
    """加盐盐值：生产必须覆盖开发态默认盐。"""
    salt = (env.get(SALT_ENV) or "").strip()
    if salt and salt != DEV_SALT:
        return CheckResult(
            name="凭据位 · 加盐盐值",
            status=CheckStatus.OK,
            detail=f"{SALT_ENV} 已配置",
        )
    return CheckResult(
        name="凭据位 · 加盐盐值",
        status=CheckStatus.FAIL,
        detail=(
            f"{SALT_ENV} 未配置"
            if not salt
            else f"{SALT_ENV} 仍是开发态默认盐"
        ),
        remedy=(
            f"请给 {SALT_ENV} 配一个院内自定的高强度盐值（进 .env 或 systemd 环境文件，"
            "不要进仓库）；住院号在索引与审计里只以加盐 HMAC 出现，盐一改历史哈希就对不上。"
        ),
    )


def _check_allowed_origins(env: Mapping[str, str]) -> CheckResult:
    """跨域放开范围：默认空 = 不放开（本机工作台场景这是对的）。"""
    raw = (env.get(ENV_ALLOWED_ORIGINS) or "").strip()
    if not raw:
        return CheckResult(
            name="跨域放开范围",
            status=CheckStatus.OK,
            detail=f"{ENV_ALLOWED_ORIGINS} 为空：默认不放开跨域（本机工作台是对的）",
        )
    origins = [item.strip() for item in raw.split(",") if item.strip()]
    if origins == ["*"]:
        return CheckResult(
            name="跨域放开范围",
            status=CheckStatus.WARN,
            detail=f"{ENV_ALLOWED_ORIGINS}=*：全放开",
            remedy=(
                "本产品常驻在院内机房里，不必全放开；"
                "请改成实际访问来源（如 http://127.0.0.1:8848）的白名单。"
            ),
        )
    return CheckResult(
        name="跨域放开范围",
        status=CheckStatus.OK,
        detail=f"{ENV_ALLOWED_ORIGINS} 白名单 {len(origins)} 项",
    )


def _check_fingerprint_table() -> CheckResult:
    """列约定与指纹表是否自洽（改了列约定忘了改指纹，这里报出来）。"""
    problems = verify_fingerprints()
    if not problems:
        return CheckResult(
            name="视图列名指纹自洽",
            status=CheckStatus.OK,
            detail=f"{len(VIEW_SPECS)} 张视图的列约定与指纹表一致",
        )
    return CheckResult(
        name="视图列名指纹自洽",
        status=CheckStatus.FAIL,
        detail="；".join(problems),
        remedy=(
            "请同步更新 config/db_views.py 的 EXPECTED_FINGERPRINTS；"
            "指纹表与列约定不一致时，真实漂移会被这层自相矛盾盖住。"
        ),
    )


def _check_view_columns(
    env: Mapping[str, str], connector: Optional[Any] = None
) -> CheckResult:
    """实际连视图比对列名（只在凭据位齐备时做；连不上按数据源不可用报）。"""
    adapter = OracleViewAdapter(env=dict(env), connector=connector)
    try:
        columns = adapter.probe_columns()
    except FeeError as exc:
        return CheckResult(
            name="视图实际列名",
            status=CheckStatus.FAIL,
            detail=exc.message,
            remedy=exc.remedy,
            code=exc.code,
        )
    except Exception as exc:  # noqa: BLE001 - 自检不该把异常抛给调用方
        return CheckResult(
            name="视图实际列名",
            status=CheckStatus.FAIL,
            detail=f"{exc.__class__.__name__}: {exc}",
            remedy=error_spec(ErrorCode.DATA_SOURCE_UNAVAILABLE).remedy,
            code=ErrorCode.DATA_SOURCE_UNAVAILABLE,
        )
    described = "、".join(
        f"{spec.label} {len(columns.get(entity, ()))} 列" for entity, spec in VIEW_SPECS.items()
    )
    return CheckResult(
        name="视图实际列名",
        status=CheckStatus.OK,
        detail=f"实际列名与指纹一致：{described}",
    )


def _check_drop_dir(drop_dir: Optional[Path]) -> CheckResult:
    """投递目录可读性：目录不在只是「还没投递」，目录在却读不动才是故障。"""
    if drop_dir is None:
        return CheckResult(
            name="投递目录可读性",
            status=CheckStatus.SKIP,
            detail="本次未指定投递目录",
        )
    path = Path(drop_dir)
    if not path.exists():
        return CheckResult(
            name="投递目录可读性",
            status=CheckStatus.WARN,
            detail=f"投递目录不存在：{path}",
            remedy=(
                "还没有投递文件时这是正常的；收费科投递后重跑自检即可。"
                "若本院改走 HIS 正式接口，可忽略本项。"
            ),
        )
    if not path.is_dir():
        return CheckResult(
            name="投递目录可读性",
            status=CheckStatus.FAIL,
            detail=f"投递目录路径不是目录：{path}",
            remedy="请把投递目录指向收费科投递 xlsx / csv 的那个目录。",
        )
    if not os.access(path, os.R_OK | os.X_OK):
        return CheckResult(
            name="投递目录可读性",
            status=CheckStatus.FAIL,
            detail=f"投递目录读不了：{path}",
            remedy=(
                "请给运行账号对该目录的读与进入权限（chmod a+rx 或调整属主），"
                "否则读不到投递文件。"
            ),
        )
    try:
        files = [item for item in path.iterdir() if item.is_file()]
    except OSError as exc:
        return CheckResult(
            name="投递目录可读性",
            status=CheckStatus.FAIL,
            detail=f"投递目录列不出来：{exc}",
            remedy="请给运行账号对该目录的读与进入权限。",
        )
    return CheckResult(
        name="投递目录可读性",
        status=CheckStatus.OK,
        detail=f"可读：{path}（{len(files)} 个文件）",
    )


def _check_sqlite(db_path: Optional[Path]) -> CheckResult:
    """SQLite 可写性：真建一次库再删掉 —— 只看权限位不算数。"""
    if db_path is None:
        return CheckResult(
            name="SQLite 可写性",
            status=CheckStatus.SKIP,
            detail="本次未指定本地库路径",
        )
    path = Path(db_path)
    parent = path.parent if str(path.parent) else Path(".")
    if not parent.exists():
        try:
            parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return CheckResult(
                name="SQLite 可写性",
                status=CheckStatus.FAIL,
                detail=f"本地库目录建不出来：{parent}（{exc}）",
                remedy="请给运行账号在本地库路径上的建目录权限，或换到可写目录。",
            )
    probe = parent / f".doctor-probe-{os.getpid()}.db"
    try:
        connection = sqlite3.connect(str(probe))
        try:
            connection.execute("CREATE TABLE doctor_probe (id INTEGER PRIMARY KEY)")
            connection.execute("INSERT INTO doctor_probe (id) VALUES (1)")
            connection.commit()
        finally:
            connection.close()
    except sqlite3.Error as exc:
        return CheckResult(
            name="SQLite 可写性",
            status=CheckStatus.FAIL,
            detail=f"本地库写不了：{exc}",
            remedy=(
                f"请给运行账号在 {parent} 上的写权限，或把本地库挪到可写目录"
                "（改 FEE_DB_PATH 或部署配置）。"
            ),
        )
    finally:
        for suffix in ("", "-journal", "-wal", "-shm"):
            leftover = Path(str(probe) + suffix)
            if leftover.exists():
                try:
                    leftover.unlink()
                except OSError:  # pragma: no cover - 清理失败不影响结论
                    pass
    return CheckResult(
        name="SQLite 可写性",
        status=CheckStatus.OK,
        detail=f"可写：{path}",
    )


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def run_doctor(
    env: Optional[Mapping[str, str]] = None,
    *,
    drop_dir: Optional[Path] = None,
    db_path: Optional[Path] = None,
    probe: bool = False,
    connector: Optional[Any] = None,
) -> DoctorReport:
    """跑一遍自检，返回报告。

    ``probe=True`` 时会真的连一次 HIS 只读视图比对列名（慢一点，但能提前
    发现 HIS 升级改了视图）。默认不探测 —— 启动自检不该拖慢服务起来。

    ``connector`` 只给测试用：注入协议替身，避免自检去连真库。
    """
    source: Mapping[str, str] = os.environ if env is None else env
    report = DoctorReport()

    report.checks.append(
        _check_credentials(
            "凭据位 · HIS 只读视图", (ENV_DSN, ENV_USER, ENV_PASSWORD), source
        )
    )
    report.checks.append(
        _check_credentials(
            "凭据位 · HIS 正式接口", (ENV_BASE_URL, ENV_TOKEN), source
        )
    )
    report.checks.append(
        _check_credentials(
            "凭据位 · 院内消息中心",
            (ENV_MESSAGE_BASE_URL, ENV_MESSAGE_TOKEN),
            source,
            optional=True,
        )
    )
    report.checks.append(_check_outbound(source))
    report.checks.append(_check_salt(source))
    report.checks.append(_check_allowed_origins(source))
    report.checks.append(_check_fingerprint_table())

    if probe:
        db_ready = all(
            (source.get(key) or "").strip() for key in (ENV_DSN, ENV_USER, ENV_PASSWORD)
        )
        if db_ready:
            report.checks.append(_check_view_columns(source, connector))
        else:
            report.checks.append(
                CheckResult(
                    name="视图实际列名",
                    status=CheckStatus.SKIP,
                    detail="HIS 只读视图凭据位未配置齐，跳过实际列名比对",
                )
            )
    else:
        report.checks.append(
            CheckResult(
                name="视图实际列名",
                status=CheckStatus.SKIP,
                detail="本次未开启探测（开启后会真的连一次视图比对列名）",
            )
        )

    report.checks.append(_check_drop_dir(drop_dir))
    report.checks.append(_check_sqlite(db_path))
    return report


__all__ = [
    "DEFAULT_DB_PATH",
    "DEFAULT_DROP_DIR",
    "ENV_ALLOWED_ORIGINS",
    "ENV_ALLOW_LOOPBACK",
    "ENV_MESSAGE_BASE_URL",
    "ENV_MESSAGE_TOKEN",
    "LOOPBACK_HOSTS",
    "STATUS_LABEL",
    "CheckResult",
    "CheckStatus",
    "DoctorReport",
    "run_doctor",
]
