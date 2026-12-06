#!/usr/bin/env python3
"""设计令牌自检：确认 tokens.css / tokens.json 自身成立且互相一致。

检查项：
  1. tokens.css 里每个 var(--x) 引用都能解析到已定义令牌（无悬空引用）
  2. 基线要求的必备令牌齐全（语义四色 / 动效四档 / 字号阶梯 / 间距 / 圆角 / 阴影 / 焦点环 / 中文字体栈）
  3. tokens.json 可解析，且其原始色板与 tokens.css 完全一致
  4. Web 端不用 px 字号（基线强制 rem）
  5. 焦点环、prefers-reduced-motion 降级、tabular-nums 三处落地
  6. 令牌文件里不出现 emoji（emoji 不得当图标）
  7. 对比度抽检：正文 / 主按钮 / 语义色文字达 WCAG 2.2 AA（4.5:1）

退出码 0 = 全部通过；非 0 = 有检查项失败，失败明细打到 stderr。
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOKENS_CSS = ROOT / "design-system" / "default" / "tokens.css"
TOKENS_JSON = ROOT / "design-system" / "default" / "tokens.json"

DEF_RE = re.compile(r"(--[a-z0-9-]+)\s*:")
REF_RE = re.compile(r"var\(\s*(--[a-z0-9-]+)\s*\)")
HEX_RE = re.compile(r"#[0-9A-Fa-f]{6}\b")
PX_FONT_RE = re.compile(r"font-size\s*:\s*\d+px", re.I)
EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\U00002B00-\U00002BFF]"
)

REQUIRED_TOKENS = [
    # 语义四色（基线强制，状态专用）
    "--color-success", "--color-warning", "--color-danger", "--color-info",
    # 背景与文字
    "--color-bg-page", "--color-bg-surface", "--color-border",
    "--color-text", "--color-text-secondary", "--color-text-tertiary",
    # 主色与焦点环
    "--color-primary", "--color-primary-hover", "--color-primary-active", "--color-ring",
    # 字号阶梯 8 档
    "--text-2xs", "--text-xs", "--text-sm", "--text-base",
    "--text-lg", "--text-xl", "--text-2xl", "--text-3xl",
    # 字体栈
    "--font-sans", "--font-mono",
    # 间距栅格
    "--space-1", "--space-2", "--space-3", "--space-4",
    "--space-5", "--space-6", "--space-8", "--space-10",
    # 圆角与阴影
    "--radius-sm", "--radius-md", "--radius-lg",
    "--shadow-1", "--shadow-2", "--shadow-3",
    # 动效四档
    "--dur-1", "--dur-2", "--dur-3", "--dur-4",
    "--ease-in", "--ease-out", "--ease-in-out",
    # 表格与布局
    "--size-row-default", "--size-header", "--layout-sidebar", "--layout-content-max",
]

# 语义色在浅底上的对比度下限（WCAG 2.2 AA 正文 4.5:1）
CONTRAST_PAIRS = [
    ("--color-text", "--color-bg-surface", 4.5),
    ("--color-text", "--color-bg-page", 4.5),
    ("--color-text-secondary", "--color-bg-surface", 4.5),
    ("--color-text-on-primary", "--color-primary", 4.5),
    ("--color-success", "--color-success-subtle", 4.5),
    ("--color-warning", "--color-warning-subtle", 4.5),
    ("--color-danger", "--color-danger-subtle", 4.5),
    ("--color-info", "--color-info-subtle", 4.5),
    ("--color-ring", "--color-bg-surface", 3.0),
]


def parse_css_vars(text: str) -> dict[str, str]:
    """把 :root 里的令牌声明解析成 {名字: 原始值}（不做层叠，只取首次定义）。"""
    out: dict[str, str] = {}
    for name, value in re.findall(r"(--[a-z0-9-]+)\s*:\s*([^;]+);", text):
        out.setdefault(name, value.strip())
    return out


def resolve(name: str, table: dict[str, str], depth: int = 0) -> str | None:
    """沿 var(--x) 引用链解析到最终字面值。"""
    if depth > 8:
        return None
    value = table.get(name)
    if value is None:
        return None
    match = REF_RE.fullmatch(value.strip())
    if match:
        return resolve(match.group(1), table, depth + 1)
    return value


def _channels(hex_color: str) -> tuple[float, float, float]:
    h = hex_color.lstrip("#")
    return tuple(int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))  # type: ignore[return-value]


def _linearize(c: float) -> float:
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def luminance(hex_color: str) -> float:
    r, g, b = (_linearize(c) for c in _channels(hex_color))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(fg: str, bg: str) -> float:
    l1, l2 = luminance(fg), luminance(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def main() -> int:
    failures: list[str] = []
    notes: list[str] = []

    if not TOKENS_CSS.exists():
        print(f"缺令牌文件：{TOKENS_CSS}", file=sys.stderr)
        return 2
    css = TOKENS_CSS.read_text(encoding="utf-8")
    table = parse_css_vars(css)

    # 1. 悬空引用
    for ref in sorted({m.group(1) for m in REF_RE.finditer(css)}):
        if ref not in table:
            failures.append(f"悬空引用：{ref} 在 tokens.css 中被引用但未定义")

    # 2. 必备令牌
    for name in REQUIRED_TOKENS:
        if name not in table:
            failures.append(f"缺必备令牌：{name}")

    # 3. tokens.json 一致性
    if not TOKENS_JSON.exists():
        failures.append(f"缺令牌文件：{TOKENS_JSON}")
    else:
        try:
            data = json.loads(TOKENS_JSON.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            failures.append(f"tokens.json 不是合法 JSON：{exc}")
            data = {}
        json_hex = {v.get("$value", "").upper() for v in data.get("color", {}).values()}
        css_hex = {h.upper() for h in HEX_RE.findall(css)}
        missing = css_hex - json_hex
        if missing:
            failures.append(f"tokens.css 的色值未同步进 tokens.json：{sorted(missing)}")
        notes.append(f"原始色板 {len(css_hex)} 个色值与 tokens.json 对齐")

    # 4. px 字号
    if PX_FONT_RE.search(css):
        failures.append("tokens.css 出现 px 字号，Web 端字号必须用 rem")

    # 5. 焦点环 / 降级 / 数字对齐
    if not re.search(r":focus-visible", css):
        failures.append("缺 :focus-visible 焦点环规则")
    if "prefers-reduced-motion" not in css:
        failures.append("缺 prefers-reduced-motion 降级块")
    if "tabular-nums" not in css:
        failures.append("缺 tabular-nums 数字对齐")

    # 6. emoji
    if EMOJI_RE.search(css):
        failures.append("令牌文件里出现 emoji（emoji 不得当图标）")

    # 7. 对比度抽检
    for fg_name, bg_name, floor in CONTRAST_PAIRS:
        fg_raw, bg_raw = resolve(fg_name, table), resolve(bg_name, table)
        if fg_raw is None or bg_raw is None:
            failures.append(f"对比度抽检无法解析：{fg_name} / {bg_name}")
            continue
        if not (HEX_RE.fullmatch(fg_raw) and HEX_RE.fullmatch(bg_raw)):
            failures.append(f"对比度抽检取到非字面色值：{fg_name}={fg_raw} / {bg_name}={bg_raw}")
            continue
        ratio = contrast(fg_raw, bg_raw)
        if ratio < floor:
            failures.append(
                f"对比度不足：{fg_name} {fg_raw} on {bg_name} {bg_raw} = {ratio:.2f}:1 < {floor}:1"
            )
        else:
            notes.append(f"{fg_name} on {bg_name} = {ratio:.2f}:1")

    for note in notes:
        print(f"  · {note}")
    if failures:
        for f in failures:
            print(f"  × {f}", file=sys.stderr)
        print(f"令牌自检未通过：{len(failures)} 项失败", file=sys.stderr)
        return 1

    print(f"令牌自检通过：{len(table)} 个令牌定义、{len(REQUIRED_TOKENS)} 项必备令牌齐全。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
