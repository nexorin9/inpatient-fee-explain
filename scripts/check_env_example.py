#!/usr/bin/env python3
"""落地文件自检：.env.example 十项齐全且无真实凭据；两份规范文档覆盖必需内容。

任务 42 的验收脚本。检查三件事：

1. ``.env.example`` 里十项凭据位**都有定义**（`KEY=` 行），且**没有真实值** ——
   值必须为空，不能出现令牌、口令、盐值这类字面值（占位符写在注释里）；
2. ``docs/api-spec.md`` 覆盖四个出站端点路径、`Idempotency-Key` 语义、
   回执信封（`0` / `PARTIAL`）与 E2001–E2007 码表；
3. ``docs/DEPLOY.md`` 含 systemd unit（`[Unit]` / `[Service]` / `[Install]`）、
   Python 版本、目录权限与升级回滚步骤。

跑法::

    python3 scripts/check_env_example.py

退出码 0 = 全部通过；非 0 = 有缺项或疑似真实凭据，逐条打印原因。
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ENV_EXAMPLE = PROJECT_ROOT / ".env.example"
API_SPEC = PROJECT_ROOT / "docs" / "api-spec.md"
DEPLOY = PROJECT_ROOT / "docs" / "DEPLOY.md"

#: 必需凭据位（任务 42 的十项）
REQUIRED_KEYS: Sequence[str] = (
    "HIS_DB_DSN",
    "HIS_DB_USER",
    "HIS_DB_PASSWORD",
    "HIS_API_BASE_URL",
    "HIS_API_TOKEN",
    "MESSAGE_CENTER_BASE_URL",
    "MESSAGE_CENTER_TOKEN",
    "FEE_INDEX_SALT",
    "FEE_POLICY_FILE",
    "ALLOWED_ORIGINS",
)

#: 明显的真实凭据特征（命中即视为「写了真实值」）
SECRET_PATTERNS = (
    re.compile(r"^Bearer\s+\S+", re.IGNORECASE),
    re.compile(r"^[0-9a-fA-F]{32,}$"),  # 长十六进制串（令牌 / 盐）
    re.compile(r"^[A-Za-z0-9+/=_-]{40,}$"),  # 长 base64 / 随机串
    re.compile(r"^(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9!@#$%^&*._-]{12,}$"),  # 字母数字混合口令
    re.compile(r"^(?:10|172|192)\.\d{1,3}\.\d{1,3}\.\d{1,3}$"),  # 内网地址
)

#: 允许留空或写占位符的键
ALLOW_EMPTY = set(REQUIRED_KEYS)

#: 出站端点路径（api-spec 必须覆盖）
ENDPOINT_PATHS = (
    "/api/v1/fee/refund/apply",
    "/api/v1/fee/explanation/archive",
    "/api/v1/fee/remark",
    "/api/v1/notify",
)

#: 回执码（api-spec 必须逐个出现）
RECEIPT_CODES = tuple(f"E200{i}" for i in range(1, 8))


@dataclass
class CheckResult:
    errors: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    def fail(self, message: str) -> None:
        self.errors.append(message)

    def note(self, message: str) -> None:
        self.notes.append(message)


def parse_assignments(text: str) -> Dict[str, str]:
    """取未注释的 ``KEY=VALUE`` 行（注释里的示例不算定义）。"""
    assignments: Dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith(";"):
            continue
        if "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        assignments[key.strip()] = value.strip()
    return assignments


def check_env_example(result: CheckResult) -> None:
    if not ENV_EXAMPLE.exists():
        result.fail(".env.example 不存在")
        return
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assignments = parse_assignments(text)

    missing = [key for key in REQUIRED_KEYS if key not in assignments]
    if missing:
        result.fail(f".env.example 缺凭据位：{'、'.join(missing)}")

    extra_required = [
        key for key in assignments if key not in REQUIRED_KEYS and not key.startswith("FEE_")
    ]
    if extra_required:
        result.note(f".env.example 另有无注释键（允许但需确认）：{'、'.join(extra_required)}")

    for key, value in assignments.items():
        if not value:
            continue
        if any(pattern.match(value) for pattern in SECRET_PATTERNS):
            result.fail(f".env.example 的 {key} 疑似填了真实凭据（值不打印，请改成空值）")
        elif key == "ALLOWED_ORIGINS":
            # 白名单允许写示例域名，但不得是真实院内域名以外的场景
            if any(host in value for host in ("localhost", "127.0.0.1")):
                result.fail("ALLOWED_ORIGINS 放行了本地回环：生产环境不该这样配")
            else:
                result.note(f"ALLOWED_ORIGINS 给了示例值：{value}")
        else:
            result.fail(f".env.example 的 {key} 不是空值（凭据位只留空，真实值由院内填）")

    # 中文注释覆盖：每项都要写清用途与必填条件
    for key in REQUIRED_KEYS:
        block = _comment_block_before(text, key)
        if "必填" not in block:
            result.fail(f".env.example 的 {key} 上方注释没写「必填条件」")
    result.note(f".env.example 已定义 {len(assignments)} 个键，其中必需凭据位 {len(REQUIRED_KEYS)} 项")


def _comment_block_before(text: str, key: str) -> str:
    """取某个 KEY= 行之前连续的注释块。"""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.strip().startswith(f"{key}="):
            block: List[str] = []
            cursor = index - 1
            while cursor >= 0 and lines[cursor].strip().startswith("#"):
                block.append(lines[cursor])
                cursor -= 1
            return "\n".join(reversed(block))
    return ""


def check_api_spec(result: CheckResult) -> None:
    if not API_SPEC.exists():
        result.fail("docs/api-spec.md 不存在")
        return
    text = API_SPEC.read_text(encoding="utf-8")
    for path in ENDPOINT_PATHS:
        if path not in text:
            result.fail(f"docs/api-spec.md 未覆盖端点 {path}")
    for token in ("Idempotency-Key", "PARTIAL", "failedRows", "receiptNo"):
        if token not in text:
            result.fail(f"docs/api-spec.md 缺关键约定：{token}")
    for code in RECEIPT_CODES:
        if code not in text:
            result.fail(f"docs/api-spec.md 缺回执码 {code}")
    if "替身" not in text:
        result.fail("docs/api-spec.md 没有写测试替身与真实接口的边界")
    result.note("docs/api-spec.md 覆盖 4 个端点 / 幂等键 / 回执信封 / E2001–E2007")


def check_deploy(result: CheckResult) -> None:
    if not DEPLOY.exists():
        result.fail("docs/DEPLOY.md 不存在")
        return
    text = DEPLOY.read_text(encoding="utf-8")
    for marker in ("[Unit]", "[Service]", "[Install]", "Python", "回滚", "systemctl"):
        if marker not in text:
            result.fail(f"docs/DEPLOY.md 缺必需内容：{marker}")
    for marker in ("3.10", "chmod", "journalctl"):
        if marker not in text:
            result.fail(f"docs/DEPLOY.md 缺部署细节：{marker}")
    result.note("docs/DEPLOY.md 含 systemd unit / 权限 / 日志 / 升级 / 回滚")


def main() -> int:
    result = CheckResult()
    check_env_example(result)
    check_api_spec(result)
    check_deploy(result)

    for note in result.notes:
        print(f"[OK] {note}")
    for error in result.errors:
        print(f"[NO] {error}")
    if result.errors:
        print(f"\n自检不通过：{len(result.errors)} 项", file=sys.stderr)
        return 1
    print("\n自检通过：十项凭据位齐全且无真实值，两份规范文档覆盖必需内容")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
