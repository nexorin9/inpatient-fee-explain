"""主屏灰度骨架的机检（任务 3）。

界面质量不能靠「看着还行」验收。这里把 `uis/UI_BASELINE.md` 与 `docs/DESIGN.md`
里对本骨架的硬约束落成可复核的断言：

1. 四个区域齐备：待解释费用队列 / 依据卡 / 勾选区 / 解释单抽屉；
2. 七态齐备：默认 / 悬停 / 按下 / 焦点可见 / 禁用 / 加载 / 空与错；
3. 令牌先行：业务样式里没有裸色值、没有 px 字号，颜色一律引用令牌；
4. 图标是内联 SVG，没有 emoji 当图标；
5. 表格规范：粘性表头、行悬停、金额右对齐 + tabular-nums、空态带下一步动作；
6. 响应式四档：1440 / 1024 / 768 / 390 断点在样式文件里可查；
7. 动效降级：`prefers-reduced-motion` 块存在。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

WEB_DIR = Path(__file__).resolve().parents[1] / "src" / "inpatient_fee_explain" / "web"
INDEX_HTML = WEB_DIR / "index.html"
STYLES_CSS = WEB_DIR / "styles.css"
APP_JS = WEB_DIR / "app.js"
TOKENS_CSS = Path(__file__).resolve().parents[1] / "design-system" / "default" / "tokens.css"

HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")
EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\U00002B00-\U00002BFF]"
)
PX_FONT_RE = re.compile(r"font-size\s*:\s*\d+px", re.I)


@pytest.fixture(scope="module")
def html() -> str:
    return INDEX_HTML.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def css() -> str:
    return STYLES_CSS.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def js() -> str:
    return APP_JS.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- 文件存在


def test_web_assets_exist() -> None:
    assert INDEX_HTML.is_file(), "主屏入口 index.html 缺失"
    assert STYLES_CSS.is_file(), "主屏样式 styles.css 缺失"
    assert APP_JS.is_file(), "主屏脚本 app.js 缺失"
    assert TOKENS_CSS.is_file(), "设计令牌 tokens.css 缺失"


# --------------------------------------------------------------------------- 一、四个区域


def test_four_zones_present(html: str) -> None:
    """待解释费用队列 / 依据卡 / 勾选区 / 解释单抽屉四区齐备。"""
    assert 'class="panel panel--queue"' in html, "缺待解释费用队列"
    assert 'id="evidence-card"' in html, "缺依据卡"
    assert 'class="selection"' in html, "缺勾选区"
    assert 'id="drawer"' in html, "缺解释单抽屉"


def test_single_primary_action(html: str) -> None:
    """一屏一个主角：全页只允许一个 primary 按钮。"""
    assert html.count("btn--primary") == 1, "primary 按钮必须唯一"


def test_evidence_card_has_four_evidence_items(html: str) -> None:
    """依据卡四段：对应医嘱 / 执行记录 / 病历片段 / 归因结论，各带出处行号。"""
    for title in ("对应医嘱", "执行记录", "病历片段", "归因结论"):
        assert title in html, f"依据卡缺 {title}"
    # 四段各自都有 HIS 行号出处
    assert html.count('class="rowref"') >= 5, "依据项缺 source_row_ref 出处链接"


def test_fee_table_shows_amount_and_state(html: str) -> None:
    """队列表格：金额列 + 状态标签。"""
    assert "<table" in html, "缺队列表格"
    assert "col-amount" in html, "缺金额列"
    assert "badge--warning" in html and "badge--success" in html, "缺状态标签"


# --------------------------------------------------------------------------- 二、七态


@pytest.mark.parametrize(
    "marker,label",
    [
        (":hover", "悬停态"),
        (":active", "按下态"),
        (":focus-visible", "焦点可见态"),
        (":disabled", "禁用态"),
        ("is-loading", "加载态"),
        ("state--empty", "空态"),
        ("state--error", "错态"),
    ],
)
def test_seven_states_present(css: str, marker: str, label: str) -> None:
    assert marker in css, f"缺{label}（{marker}）"


def test_loading_and_empty_and_error_blocks_in_html(html: str) -> None:
    """四个区域都要有加载 / 空 / 错三种状态，不是只有默认态。"""
    for view in ("ready", "loading", "empty", "error"):
        assert html.count(f'data-when="{view}"') >= 3, f"{view} 态在多个区域缺席"


def test_error_state_carries_error_code(html: str) -> None:
    """错态必须给出错误码与可执行提示，不出现裸栈信息。"""
    assert "DATA_SOURCE_UNAVAILABLE" in html, "错态缺错误码"
    assert "重试" in html, "错态缺重试动作"


def test_empty_state_offers_next_action(html: str) -> None:
    """空态给下一步动作，不给一张空白页。"""
    assert "重新拉取" in html or "回到队列" in html, "空态缺下一步动作"


def test_disabled_submit_when_nothing_selected(js: str) -> None:
    """没勾选条目时提交按钮禁用（禁用态真实生效，不只是样式）。"""
    assert "submitBtn.disabled = boxes.length === 0" in js, "勾选区未驱动提交按钮禁用态"


# --------------------------------------------------------------------------- 三、令牌先行


def test_no_bare_hex_in_business_styles() -> None:
    """业务样式与页面里不得出现裸色值。"""
    for path in (STYLES_CSS, INDEX_HTML, APP_JS):
        hits = HEX_RE.findall(path.read_text(encoding="utf-8"))
        assert not hits, f"{path.name} 里有裸色值 {hits[:5]}"


def test_no_px_font_size(css: str) -> None:
    """Web 端字号必须用 rem。"""
    assert not PX_FONT_RE.search(css), "styles.css 出现 px 字号"


def test_business_styles_reference_tokens(css: str) -> None:
    """业务样式通过 var(--token) 取值，不自带色板。"""
    assert css.count("var(--") >= 60, "业务样式没有真正走令牌"
    assert ":root" not in css, "业务样式里另开 :root 会造成第二份令牌"


def test_html_links_token_stylesheet(html: str) -> None:
    """页面引用令牌真源（相对路径，两种部署方式都指向同一份）。"""
    assert "design-system/default/tokens.css" in html, "页面未引用设计令牌"


def test_focus_ring_and_reduced_motion(css: str) -> None:
    """焦点环可见 + 动效降级块。"""
    assert "outline: var(--ring-width) solid var(--color-ring)" in css, "缺焦点环"
    assert "prefers-reduced-motion" in css, "缺动效降级块"


def test_no_outline_none_without_focus(css: str) -> None:
    """不得用 outline:none 代替焦点样式。"""
    assert "outline: none" not in css, "出现 outline:none"


# --------------------------------------------------------------------------- 四、图标


def test_icons_are_inline_svg(html: str) -> None:
    """图标走内联 SVG 精灵（Lucide 风格），不连 CDN。"""
    assert "<symbol" in html and "<use href=" in html, "缺内联 SVG 图标"
    # 院内网出不去：不得引用任何外部 http(s) 资源
    external = re.findall(r'(?:src|href)="https?://[^"]+"', html)
    assert not external, f"界面引用了外部资源 {external}"


def test_no_emoji_in_web_assets() -> None:
    """emoji 不得当图标。"""
    for path in (STYLES_CSS, INDEX_HTML, APP_JS):
        assert not EMOJI_RE.search(path.read_text(encoding="utf-8")), f"{path.name} 检出 emoji"


# --------------------------------------------------------------------------- 五、表格规范


def test_table_has_sticky_header_and_hover(css: str) -> None:
    """粘性表头 + 行悬停 + 选中态与悬停态可区分。"""
    assert "position: sticky" in css, "表头未粘性固定"
    assert ".fee-row:hover" in css, "缺行悬停"
    assert ".fee-row.is-selected" in css, "缺选中态"


def test_amount_column_right_aligned_with_tabular_nums(css: str) -> None:
    """金额列右对齐 + tabular-nums，数字不跳字。"""
    assert "font-variant-numeric: tabular-nums" in css, "缺 tabular-nums"
    assert "td.col-amount { text-align: right; }" in css, "金额列未右对齐"


def test_long_text_truncated(html: str, css: str) -> None:
    """长文本截断加 title，不撑破行高。"""
    assert "text-overflow: ellipsis" in css, "缺长文本截断"
    assert 'class="fee-row__name"' in html, "缺项目名截断容器"


# --------------------------------------------------------------------------- 六、响应式与降级


@pytest.mark.parametrize("width", ["1440", "1024", "768", "390"])
def test_four_responsive_breakpoints(css: str, width: str) -> None:
    """1440 / 1024 / 768 / 390 四档断点在样式文件里可查。"""
    assert f"{width}px" in css, f"缺 {width} 断点"


def test_narrow_viewport_keeps_single_primary(css: str) -> None:
    """窄屏（390）不得把 primary 按钮改成次级或换出第二个主角。"""
    narrow = css.split("@media (max-width: 390px)")[-1]
    assert "btn--primary" not in narrow, "窄屏引入了第二个 primary"


def test_print_stylesheet_present(css: str) -> None:
    """打印样式存在：解释单要能交到家属手上。"""
    assert "@media print" in css, "缺打印版式"
