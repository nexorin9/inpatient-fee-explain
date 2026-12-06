#!/usr/bin/env python3
"""真实运行截图采集（任务 14 · 收口第 1 段）。

截图分两类，全部是**真实运行画面**：

1. **界面六态 + 四档宽度**：复用任务 38 的 ``capture_states.py`` —— 真起 uvicorn、
   真开 Chromium、真点一遍主屏，状态由真实接口响应驱动（不是摆拍）；
2. **真实终端会话**：真跑 ``cli replay``，把它**实际输出**的文本按等宽字体渲染成图
   （文本是真的，渲染只是把它变成一张能放进文档的图）；
3. **真实导出报告片段**：真跑 ``render_explanation.py`` 产出 HTML 解释单，
   再用 Chromium 打开这个 HTML 截图。

前置条件：截图前全量回归必须全绿（任务 43 已跑：811 passed）。截一个没跑通的界面
放进 README，比不放更糟。

跑法::

    python3 scripts/capture_screenshots.py --out docs/screenshots

退出码 0 = 全部截图到位且界面四档不塌；非 0 = 有状态没截到 / 出现横向溢出。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
import time
from html import escape
from pathlib import Path
from typing import Any, Dict, List

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

ANSI = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]")

#: 截图清单（文件名 → 说明），README「概念 / 实测对照」按这张表逐张引用
CAPTIONS: Dict[str, str] = {
    "01-main-ready-1440.png": "主屏满数据：费用队列 + 依据卡四项 + 五步进度（1440 档）",
    "02-loading.png": "加载态：骨架屏 + 五步进度条",
    "03-empty-idle.png": "空态：刚打开页面，未查询",
    "04-error-datasource.png": "错态：数据源不可用（真实降级，不出结论）",
    "05-submit-success.png": "提交成功：带 HIS 回执号",
    "06-pending-red.png": "提交失败：待办队列标红（pending_writeback）",
    "07-width-1440.png": "1440 档整页（无横向溢出）",
    "07-width-1024.png": "1024 档整页（无横向溢出）",
    "07-width-768.png": "768 档整页（检索行折行，无横向溢出）",
    "07-width-390.png": "390 档整页（只读查看，无横向溢出）",
    "08-terminal-replay.png": "真实终端会话：cli replay 的实际输出",
    "09-explanation-sheet.png": "《住院费用解释单》真实导出片段（掩码）",
}

TERMINAL_TEMPLATE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>fee-explain · replay</title>
<style>
  :root {{ color-scheme: dark; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; background: #11161d; padding: 28px; font-family: "SF Mono", "Menlo", "Consolas", monospace; }}
  .window {{ background: #0b1017; border: 1px solid #263140; border-radius: 10px; overflow: hidden;
             box-shadow: 0 18px 40px rgba(0,0,0,.45); }}
  .titlebar {{ display: flex; align-items: center; gap: 8px; padding: 10px 14px; background: #151c26;
               border-bottom: 1px solid #263140; color: #8b9bb0; font-size: 12px; }}
  .dot {{ width: 10px; height: 10px; border-radius: 50%; display: inline-block; }}
  .dot--r {{ background: #ff5f57; }} .dot--y {{ background: #febc2e; }} .dot--g {{ background: #28c840; }}
  .title {{ margin-left: 8px; letter-spacing: .02em; }}
  pre {{ margin: 0; padding: 18px 20px 22px; color: #d7e2ef; font-size: 13px; line-height: 1.62;
         white-space: pre-wrap; word-break: break-all; }}
  .prompt {{ color: #7ee787; }} .dim {{ color: #6f8198; }}
</style></head>
<body><div class="window">
  <div class="titlebar"><span class="dot dot--r"></span><span class="dot dot--y"></span>
  <span class="dot dot--g"></span><span class="title">fee-explain replay — 真实运行输出（{stamp}）</span></div>
  <pre><span class="prompt">$</span> python -m inpatient_fee_explain.cli replay --sample tests/fixtures/
{body}</pre>
</div></body></html>
"""


def run_cli_replay() -> str:
    """真跑一次 replay，取它实际打印的内容（去掉终端颜色控制符）。"""
    env = {"PYTHONPATH": str(PROJECT_ROOT / "src")}
    completed = subprocess.run(
        [sys.executable, "-m", "inpatient_fee_explain.cli", "replay", "--sample", "tests/fixtures/"],
        cwd=str(PROJECT_ROOT),
        env={**env, "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"},
        capture_output=True,
        text=True,
        timeout=120,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"replay 失败（退出码 {completed.returncode}）：{completed.stderr[-800:]}")
    return ANSI.sub("", completed.stdout).rstrip()


def capture_terminal(out_path: Path) -> Dict[str, Any]:
    from playwright.sync_api import sync_playwright

    text = run_cli_replay()
    stamp = time.strftime("%Y-%m-%d %H:%M")
    html = TERMINAL_TEMPLATE.format(stamp=stamp, body=escape(text))
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1180, "height": 900}, device_scale_factor=2)
        page.set_content(html, wait_until="load")
        page.screenshot(path=str(out_path), full_page=True)
        browser.close()
    return {
        "file": out_path.name,
        "ok": out_path.exists() and out_path.stat().st_size > 10_000,
        "source": "cli replay 实际输出",
        "chars": len(text),
    }


def render_explanation_html(workdir: Path) -> Path:
    """真跑一次解释单渲染（只要 HTML）。"""
    completed = subprocess.run(
        [
            sys.executable,
            "scripts/render_explanation.py",
            "--sample",
            "tests/fixtures/admission_A.xlsx",
            "--out",
            str(workdir),
            "--formats",
            "html",
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"解释单渲染失败：{completed.stderr[-800:]}")
    files = sorted(workdir.glob("*.html"), key=lambda path: path.stat().st_mtime, reverse=True)
    if not files:
        raise RuntimeError("解释单渲染没有产出 HTML")
    return files[0]


def capture_explanation(out_path: Path) -> Dict[str, Any]:
    from playwright.sync_api import sync_playwright

    with tempfile.TemporaryDirectory(prefix="fee-explanation-") as tmp:
        html_path = render_explanation_html(Path(tmp))
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={"width": 1180, "height": 1500}, device_scale_factor=2)
            page.goto(html_path.resolve().as_uri(), wait_until="load")
            page.screenshot(path=str(out_path), full_page=False)
            browser.close()
    return {
        "file": out_path.name,
        "ok": out_path.exists() and out_path.stat().st_size > 10_000,
        "source": "render_explanation.py 真实导出 HTML",
    }


def write_manifest(out_dir: Path) -> Dict[str, Any]:
    """截图清单：每张图对应哪个状态、哪个文件，README 照抄这张表。"""
    entries: List[Dict[str, Any]] = []
    for name, caption in CAPTIONS.items():
        path = out_dir / name
        if path.exists():
            entries.append(
                {
                    "file": name,
                    "caption": caption,
                    "bytes": path.stat().st_size,
                }
            )
    missing = [name for name in CAPTIONS if not (out_dir / name).exists()]
    manifest = {
        "generated_by": "scripts/capture_screenshots.py",
        "all_real_runs": True,
        "count": len(entries),
        "missing": missing,
        "screenshots": entries,
    }
    (out_dir / "screenshots-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description="真实运行截图采集（六态 + 四档 + 终端 + 解释单）")
    parser.add_argument("--out", default=str(PROJECT_ROOT / "docs" / "screenshots"))
    args = parser.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1) 界面六态 + 四档宽度：复用任务 38 的真实采集脚本
    import capture_states

    original_argv = sys.argv
    sys.argv = ["capture_states.py", "--out", str(out_dir)]
    try:
        states_rc = capture_states.main()
    finally:
        sys.argv = original_argv
    print(f"界面六态 + 四档采集退出码：{states_rc}")

    extra: List[Dict[str, Any]] = [
        capture_terminal(out_dir / "08-terminal-replay.png"),
        capture_explanation(out_dir / "09-explanation-sheet.png"),
    ]
    for item in extra:
        print(f"{item['file']}: {'ok' if item['ok'] else '未截到'}")

    manifest = write_manifest(out_dir)
    ok = states_rc == 0 and all(item["ok"] for item in extra) and not manifest["missing"]
    print(
        json.dumps(
            {"ok": ok, "count": manifest["count"], "missing": manifest["missing"]},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
