"""本机 Web 工作台的静态资源目录。

主屏（费用队列 + 依据卡 + 勾选区 + 解释单抽屉）是一组**不依赖构建链**的
原生静态文件：``index.html`` + ``styles.css`` + ``app.js``，直接由常驻服务
（任务 13 的 :mod:`inpatient_fee_explain.serve`）挂载。

设计令牌不在本目录另存一份 —— 真源始终是 ``design-system/default/tokens.css``。
页面里的令牌 ``<link>`` 用的是相对路径 ``../../../design-system/default/``：

* 本地直开（``file://``）时，相对本文件向上三级正好落到项目内的
  ``design-system/default/tokens.css``；
* 常驻服务把本目录挂到 ``/``、把 ``design-system`` 挂到 ``/design-system`` 时，
  浏览器把 ``..`` 收敛到根路径，解析结果同为 ``/design-system/default/tokens.css``。

两条路径指向同一份令牌文件，因此样式改动不会出现「两份令牌各说各话」。
"""

from __future__ import annotations

from pathlib import Path

#: 静态资源目录（index.html / styles.css / app.js）
WEB_DIR = Path(__file__).resolve().parent

#: 项目根（src/ 的上一级）
PROJECT_ROOT = WEB_DIR.parents[2]

#: 设计令牌目录：真源，不复制
TOKENS_DIR = PROJECT_ROOT / "design-system" / "default"

#: 令牌样式表
TOKENS_CSS = TOKENS_DIR / "tokens.css"

#: 主屏入口
INDEX_HTML = WEB_DIR / "index.html"

#: 主屏样式与脚本
STYLES_CSS = WEB_DIR / "styles.css"
APP_JS = WEB_DIR / "app.js"


def asset_path(name: str) -> Path:
    """按文件名取静态资源路径；文件缺失直接报错，不返回空路径。

    常驻服务挂载静态目录前用它做一次自检，避免服务起来了页面却是 404。
    """
    path = WEB_DIR / name
    if not path.is_file():
        raise FileNotFoundError(f"静态资源缺失：{path}")
    return path


def tokens_path() -> Path:
    """取设计令牌样式表路径；缺失直接报错。"""
    if not TOKENS_CSS.is_file():
        raise FileNotFoundError(f"设计令牌缺失：{TOKENS_CSS}")
    return TOKENS_CSS


__all__ = [
    "APP_JS",
    "INDEX_HTML",
    "PROJECT_ROOT",
    "STYLES_CSS",
    "TOKENS_CSS",
    "TOKENS_DIR",
    "WEB_DIR",
    "asset_path",
    "tokens_path",
]
