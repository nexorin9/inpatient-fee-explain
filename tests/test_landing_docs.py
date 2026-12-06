"""落地文件回归：凭据位清单与两份规范文档（任务 42）。

守住三件事，任何一件破了都直接失败：

1. `.env.example` 十项凭据位齐全，且**没有一项填了真实值**（只有空值 + 注释里的占位符）；
2. 凭据位清单与代码实际读取的变量名一致（改名不改清单 = 部署时静默缺配置）；
3. `docs/api-spec.md` / `docs/DEPLOY.md` 存在且覆盖必需的端点、回执码与部署步骤。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ENV_EXAMPLE = PROJECT_ROOT / ".env.example"


def _load_checker():
    """按路径加载 scripts/check_env_example.py（scripts 不是包）。"""
    path = PROJECT_ROOT / "scripts" / "check_env_example.py"
    spec = importlib.util.spec_from_file_location("check_env_example", path)
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    assert spec and spec.loader
    sys.modules[spec.name] = module  # dataclass 需要能在 sys.modules 里找到自己
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def test_env_example_has_the_ten_credential_slots() -> None:
    checker = _load_checker()
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assignments = checker.parse_assignments(text)
    assert set(checker.REQUIRED_KEYS) <= set(assignments), "十项凭据位必须全部定义"
    for key, value in assignments.items():
        assert value == "", f"{key} 必须是空值（真实值由院内填，仓库里只留凭据位）"


def test_env_example_keys_match_code_env_vars() -> None:
    """清单里的十项必须真的被代码读（改名不改清单 = 部署时静默缺配置）。"""
    checker = _load_checker()
    assignments = set(checker.parse_assignments(ENV_EXAMPLE.read_text(encoding="utf-8")))
    code = "\n".join(
        path.read_text(encoding="utf-8") for path in (PROJECT_ROOT / "src").rglob("*.py")
    )
    unused = [key for key in checker.REQUIRED_KEYS if key not in assignments]
    assert not unused, f"清单缺项：{unused}"
    not_referenced = [
        key
        for key in checker.REQUIRED_KEYS
        if f'"{key}"' not in code and f"'{key}'" not in code
    ]
    assert not not_referenced, f"清单里有、代码里没读的凭据位：{not_referenced}"


def test_env_and_docs_self_check_passes() -> None:
    checker = _load_checker()
    assert checker.main() == 0
