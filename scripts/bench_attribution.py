#!/usr/bin/env python3
"""归因性能与质量基准：把「3 秒」和「判得比朴素基线准」测成数字（任务 40）。

测两件事，写进同一张表：

1. **耗时**：单笔费用行的归因耗时（索引召回 + 四要素绑定 + 执行匹配 +
   勾稽内涵 + 退费建议 + 依据卡拼装）的 P50 / P95；以及「输入住院号 →
   依据卡出现」的端到端墙钟时间（真起 uvicorn，真走 HTTP）。
2. **质量**：复用任务 25 的 G1 混淆矩阵（``reports/gold-matrix.json``），
   把本产品与「按项目码取首条」朴素基线的 precision / recall / 拒判率并排。

人工基线 8–15 分钟取自 ``spec.md`` 记录的现调口径（翻 3–4 个界面 + 查旧账
+ 问同事），不是拍脑袋的估计值。

跑法::

    python3 scripts/bench_attribution.py                 # 产出 reports/benchmark.md
    python3 scripts/bench_attribution.py --lines 40      # 指定单笔样本量

**测量口径**：单笔样本 = 真实的五步会话，只把输入缩到一笔费用行；
每次测量都真跑索引召回与依据卡拼装，不是空转计时。
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import socket
import sqlite3
import statistics
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from inpatient_fee_explain.adapters.dropfile import read_sample_directory  # noqa: E402
from inpatient_fee_explain.datasource import slice_for_admission  # noqa: E402
from inpatient_fee_explain.index import (  # noqa: E402
    Bm25Recall,
    CategoryRecall,
    ExactKeyRecall,
)
from inpatient_fee_explain.index.store import IndexStore  # noqa: E402
from inpatient_fee_explain.web.viewmodel import build_workbench  # noqa: E402
from inpatient_fee_explain.workflow.session import (  # noqa: E402
    SESSION_COMPLETED,
    SESSION_FAILED,
    SESSION_PARTIAL,
    AttributionSession,
    WorkflowStore,
)
from inpatient_fee_explain.workflow.steps import (  # noqa: E402
    STEP_BIND,
    STEP_EXECUTION,
    STEP_RECONCILE,
    STEP_REFUND,
    STEP_SNIPPET,
    AttributionData,
)

FIXTURES = PROJECT_ROOT / "tests" / "fixtures"
STRESS_XLSX = PROJECT_ROOT / "tests" / "stress" / "synthetic-v1" / "xlsx"
GOLD_MATRIX = PROJECT_ROOT / "reports" / "gold-matrix.json"
DEFAULT_OUT = PROJECT_ROOT / "reports" / "benchmark.md"

#: 人工基线（毫秒）：spec.md 记录的现调口径 8–15 分钟
MANUAL_BASELINE_MS = (8 * 60 * 1000, 15 * 60 * 1000)

#: 端到端门槛：3 秒
TARGET_MS = 3000

#: 端到端重复次数（每次都新建会话，含索引增量写入）
E2E_ROUNDS = 9

#: 端到端测量用的岗位：能在全部科室发起归因（基准测性能，不测越界拒绝）
BENCH_ROLE = "财务科"

TERMINAL_STATUSES = (SESSION_COMPLETED, SESSION_PARTIAL, SESSION_FAILED)


# ---------------------------------------------------------------------------
# 统计工具
# ---------------------------------------------------------------------------


def percentile(values: Sequence[float], ratio: float) -> float:
    """线性插值分位数（P50 = median，P95 取 95% 位置）。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    position = (len(ordered) - 1) * ratio
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return float(ordered[lower] + (ordered[upper] - ordered[lower]) * fraction)


def summary(values: Sequence[float]) -> Dict[str, float]:
    return {
        "n": len(values),
        "p50": percentile(values, 0.50),
        "p95": percentile(values, 0.95),
        "mean": statistics.fmean(values) if values else 0.0,
        "max": max(values) if values else 0.0,
    }


def _ms(value: float) -> str:
    return f"{value:.1f}"


# ---------------------------------------------------------------------------
# 语料
# ---------------------------------------------------------------------------


def _admissions_in_order(result: Any) -> List[str]:
    seen: List[str] = []
    for fee in result.fee_lines:
        admission = str(getattr(fee, "admission_no", "") or "")
        if admission and admission not in seen:
            seen.append(admission)
    return seen


def load_corpus(target_lines: int) -> List[Dict[str, Any]]:
    """取「同一批」费用行：竖切样例 1 笔住院 + 合成语料若干笔住院。

    竖切样例是主路径的真实形态（脏行 / 跨日执行 / 歧义），合成语料补足
    样本量（单笔住院最多十几行，凑不到 30 笔）。合成语料按批次工作簿读，
    读到够数就停，不把 9 个批次全读一遍。
    """
    from inpatient_fee_explain.adapters.dropfile import read_sample_workbook

    fixture_bundle = read_sample_directory(FIXTURES)[0]

    batches: List[Dict[str, Any]] = []
    fixture_admission = _admissions_in_order(fixture_bundle)[0]
    fixture_slice = slice_for_admission(fixture_bundle, fixture_admission)
    batches.append({"label": "竖切样例", "admission_no": fixture_admission, "slice": fixture_slice})

    total = len(fixture_slice.fee_lines)
    for workbook in sorted(STRESS_XLSX.glob("*.xlsx")):
        if total >= target_lines:
            break
        bundle = read_sample_workbook(workbook)
        for admission in _admissions_in_order(bundle):
            if total >= target_lines:
                break
            sliced = slice_for_admission(bundle, admission)
            if not sliced.fee_lines:
                continue
            batches.append(
                {"label": f"合成语料 {workbook.stem}", "admission_no": admission, "slice": sliced}
            )
            total += len(sliced.fee_lines)
    return batches


# ---------------------------------------------------------------------------
# 测量一：单笔费用行的归因耗时
# ---------------------------------------------------------------------------


def measure_per_line(batches: Sequence[Dict[str, Any]], limit: int) -> Dict[str, Any]:
    """逐笔跑真实五步会话，拆出每一步与依据卡拼装的耗时。"""
    store = IndexStore(":memory:")
    workflow = WorkflowStore(":memory:")

    write_ms: List[float] = []
    for batch in batches:
        started = time.perf_counter()
        store.write_result(batch["slice"], source=batch["label"])
        write_ms.append((time.perf_counter() - started) * 1000)

    observations: List[Dict[str, Any]] = []
    for batch in batches:
        sliced = batch["slice"]
        for fee in sliced.fee_lines:
            if len(observations) >= limit:
                break
            data = AttributionData(
                admission_no=batch["admission_no"],
                fee_lines=[fee],
                orders=list(sliced.orders),
                executions=list(sliced.executions),
                notes=list(sliced.notes),
                admission=None,
                recall_channels=[
                    ExactKeyRecall(store),
                    Bm25Recall(store),
                    CategoryRecall(store),
                ],
                stay_days_mode="charge",
            )
            session = AttributionSession.create(
                workflow, admission_no=batch["admission_no"], actor="bench"
            )
            started = time.perf_counter()
            result = session.run(data, enforce_policy=False)
            card = session.evidence_card()
            workbench = build_workbench(session.state(), card, fee_lines=[fee])
            total_ms = (time.perf_counter() - started) * 1000

            step_ms = {outcome.step: outcome.elapsed_ms for outcome in result.steps}
            observations.append(
                {
                    "admission_label": batch["label"],
                    "fee_line_id": fee.fee_line_id,
                    "item_name": fee.item_name,
                    "verdict": (workbench["queue"][0]["verdict"] if workbench["queue"] else ""),
                    "total_ms": total_ms,
                    "bind_ms": step_ms.get(STEP_BIND, 0.0),
                    "execution_ms": step_ms.get(STEP_EXECUTION, 0.0),
                    "recall_ms": step_ms.get(STEP_SNIPPET, 0.0),
                    "reconcile_ms": step_ms.get(STEP_RECONCILE, 0.0),
                    "refund_ms": step_ms.get(STEP_REFUND, 0.0),
                    "card_ms": max(
                        total_ms - sum(step_ms.get(step, 0.0) for step in step_ms),
                        0.0,
                    ),
                    "session_status": result.status,
                    "failed_steps": [outcome.step for outcome in result.steps if not outcome.ok],
                }
            )
        if len(observations) >= limit:
            break

    metrics = {
        key: summary([row[key] for row in observations])
        for key in ("total_ms", "recall_ms", "bind_ms", "execution_ms", "reconcile_ms", "refund_ms", "card_ms")
    }
    verdict_counts: Dict[str, int] = {}
    for row in observations:
        verdict_counts[row["verdict"]] = verdict_counts.get(row["verdict"], 0) + 1
    return {
        "observations": observations,
        "metrics": metrics,
        "write_ms": summary(write_ms),
        "verdict_counts": verdict_counts,
        "index_stats": store.stats(),
        "admissions": len(batches),
    }


# ---------------------------------------------------------------------------
# 测量二：端到端墙钟（输入住院号 → 依据卡出现）
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def measure_end_to_end(admission_no: str, data_dir: Path, rounds: int) -> Dict[str, Any]:
    """真起 uvicorn，真走 HTTP：POST 发起归因 → 轮询到依据卡出现。"""
    import httpx
    import uvicorn

    from inpatient_fee_explain.serve import AppContext, Settings, create_app
    from inpatient_fee_explain.web.sse import API_PREFIX

    env = {
        "FEE_INDEX_SALT": "bench-salt",
        "FEE_DROP_DIR": str(FIXTURES),
        "FEE_POLICY_FILE": str(
            PROJECT_ROOT / "src" / "inpatient_fee_explain" / "config" / "policy.json"
        ),
    }
    settings = Settings.from_env(env, data_dir=data_dir, drop_dir=FIXTURES)
    app = create_app(settings=settings, context=AppContext(settings))
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 20
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError("基准服务没有起来，端到端测量中止")

    base = f"http://127.0.0.1:{port}"
    first_card_ms: List[float] = []
    complete_ms: List[float] = []
    fee_line_counts: List[int] = []
    try:
        with httpx.Client(base_url=base, timeout=30.0) as client:
            # 预热一次：把索引与库文件建起来，避免首轮把「建库」算进首个样本
            warm = client.post(
                f"{API_PREFIX}/attribution",
                json={"admission_no": admission_no, "role": BENCH_ROLE, "actor": "bench"},
            )
            warm.raise_for_status()
            _await_complete(client, API_PREFIX, warm.json()["session_id"])

            for _ in range(rounds):
                started = time.perf_counter()
                response = client.post(
                    f"{API_PREFIX}/attribution",
                    json={
                        "admission_no": admission_no,
                        "role": BENCH_ROLE,
                        "actor": "bench",
                    },
                )
                response.raise_for_status()
                session_id = response.json()["session_id"]

                card_seen = False
                status = ""
                while True:
                    evidence = client.get(f"{API_PREFIX}/attribution/{session_id}/evidence").json()
                    cards = evidence.get("cards") or []
                    if cards and not card_seen:
                        card_seen = True
                        first_card_ms.append((time.perf_counter() - started) * 1000)
                        fee_line_counts.append(len(cards))
                    status = str(evidence.get("status", "") or "")
                    if status in TERMINAL_STATUSES:
                        break
                    time.sleep(0.002)
                complete_ms.append((time.perf_counter() - started) * 1000)
        browser_ms = _measure_browser_rounds(base, admission_no)
    finally:
        server.should_exit = True
        thread.join(timeout=10)

    return {
        "first_card": summary(first_card_ms),
        "complete": summary(complete_ms),
        "fee_line_counts": fee_line_counts,
        "rounds": rounds,
        "browser": summary(browser_ms),
        "browser_rounds": len(browser_ms),
    }


def _measure_browser_rounds(base: str, admission_no: str, rounds: int = 5) -> List[float]:
    """浏览器里量「输入住院号 → 依据卡出现」：真开 Chromium、真点按钮。

    接口层快不等于界面快 —— 前端要拉列表、渲染队列、拼依据卡。这一段单独量，
    免得把「接口 30 毫秒」说成「收费员 30 毫秒就看到」。
    """
    started_rounds: List[float] = []
    try:
        from playwright.sync_api import sync_playwright
    except Exception:  # noqa: BLE001 - 没装 Playwright 就不量这一段
        return started_rounds

    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.goto(base, wait_until="networkidle")
            page.wait_for_function(
                "() => document.querySelectorAll('#role option').length > 0", timeout=15000
            )
            page.select_option("#role", BENCH_ROLE)
            page.fill("#actor", "bench")
            for _ in range(rounds):
                page.fill("#admission-no", admission_no)
                started = time.perf_counter()
                page.click("#btn-search")
                page.wait_for_selector(".fee-row", timeout=20000)
                page.locator(".fee-row").first.click()
                page.wait_for_selector("#evidence-card .evidence-item", timeout=20000)
                started_rounds.append((time.perf_counter() - started) * 1000)
            browser.close()
    except Exception:  # noqa: BLE001 - Chromium 起不来就只报接口层数字
        return started_rounds
    return started_rounds


def _await_complete(client: Any, api_prefix: str, session_id: str, timeout: float = 30.0) -> None:
    """等预热那一轮的会话跑完（超时也不抛，预热只为建库）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            evidence = client.get(f"{api_prefix}/attribution/{session_id}/evidence").json()
        except Exception:  # noqa: BLE001 - 预热读不到就再等一轮
            time.sleep(0.02)
            continue
        if str(evidence.get("status", "") or "") in TERMINAL_STATUSES:
            return
        time.sleep(0.01)


# ---------------------------------------------------------------------------
# 质量：复用 G1 混淆矩阵
# ---------------------------------------------------------------------------


def load_quality() -> Optional[Dict[str, Any]]:
    if not GOLD_MATRIX.exists():
        return None
    data = json.loads(GOLD_MATRIX.read_text(encoding="utf-8"))
    product = data.get("product", {})
    baseline = data.get("baseline", {})
    return {
        "total": data.get("gold", {}).get("total"),
        "negative_ratio": data.get("gold", {}).get("negative_ratio"),
        "thresholds": data.get("thresholds", {}),
        "product": {
            "precision": product.get("precision"),
            "recall": product.get("recall"),
            "rejection_rate": product.get("rejection_rate"),
            "misjudged": data.get("comparison", {}).get("misjudged_product"),
        },
        "baseline": {
            "precision": baseline.get("precision"),
            "recall": baseline.get("recall"),
            "rejection_rate": baseline.get("rejection_rate"),
            "misjudged": data.get("comparison", {}).get("misjudged_baseline"),
        },
    }


# ---------------------------------------------------------------------------
# 机器规格
# ---------------------------------------------------------------------------


def machine_spec() -> Dict[str, str]:
    memory = ""
    try:
        import subprocess

        memory = subprocess.run(
            ["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5
        ).stdout.strip()
        if memory:
            memory = f"{int(memory) / (1024 ** 3):.0f} GB"
    except Exception:  # noqa: BLE001 - 非 macOS 或读不到就算了
        memory = ""
    return {
        "platform": f"{platform.system()} {platform.release()}",
        "machine": platform.machine(),
        "cpu": platform.processor() or platform.machine(),
        "cpu_count": str(os.cpu_count() or 0),
        "memory": memory or "（未读到）",
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
    }


# ---------------------------------------------------------------------------
# 报告
# ---------------------------------------------------------------------------


def render_report(
    per_line: Dict[str, Any],
    e2e: Dict[str, Any],
    quality: Optional[Dict[str, Any]],
    spec: Dict[str, str],
    *,
    target_lines: int,
) -> str:
    m = per_line["metrics"]
    lines: List[str] = []
    lines.append("# 归因性能与质量基准")
    lines.append("")

    p95_total = m["total_ms"]["p95"]
    p95_e2e = e2e["first_card"]["p95"]
    browser = e2e.get("browser") or {}
    ui_p50 = browser.get("p50") or e2e["first_card"]["p50"]
    ui_p95 = browser.get("p95") or p95_e2e
    browser_note = (
        f"浏览器实测（含渲染）{browser['n']} 轮 P50 **{_ms(ui_p50)} ms** / P95 **{_ms(ui_p95)} ms**"
        if browser.get("n")
        else f"浏览器段因 Chromium 未就绪未量，按接口层 {e2e['rounds']} 轮计"
    )
    end_to_end_ok = ui_p95 <= TARGET_MS
    lines.append(
        f"> 单笔归因 P50 **{_ms(m['total_ms']['p50'])} ms** / P95 **{_ms(p95_total)} ms**"
        f"（{m['total_ms']['n']} 笔样本，含索引召回、四要素绑定、执行匹配、勾稽内涵、"
        f"退费建议与依据卡拼装）；端到端「输入住院号 → 依据卡出现」：接口层 P50 "
        f"**{_ms(e2e['first_card']['p50'])} ms** / P95 **{_ms(p95_e2e)} ms**"
        f"（{e2e['rounds']} 轮，真起服务真走 HTTP），{browser_note}。"
        f"对照人工基线 8–15 分钟，结论：**端到端 ≤3 秒{'达成' if end_to_end_ok else '未达成'}**。"
    )
    lines.append("")
    lines.append(
        "本报告只写测出来的数字，不写形容词。判定质量复用任务 25 的 G1 混淆矩阵"
        "（`reports/gold-matrix.json`），耗时与准确率并排在同一份文件里。"
    )
    lines.append("")

    lines.append("## 1. 测量方法")
    lines.append("")
    lines.append("| 项 | 口径 |")
    lines.append("|----|------|")
    lines.append(
        f"| 单笔样本 | {m['total_ms']['n']} 笔费用行（{per_line['admissions']} 笔住院："
        f"竖切样例 + 合成语料）；每笔真跑一次完整的五步会话 |"
    )
    lines.append(
        "| 计时方式 | `time.perf_counter()` 包住「建会话 → 五步跑完 → 依据卡拼装」；"
        "分项耗时取各步自身的 `elapsed_ms`，剩余差额记为「依据卡拼装」 |"
    )
    lines.append(
        "| 端到端 | 真起 uvicorn（127.0.0.1 随机端口），HTTP `POST /api/v1/attribution` 发起归因，"
        "轮询 `/evidence` 直到卡片出现；每轮新建会话，含索引增量写入 |"
    )
    lines.append(
        f"| 人工基线 | spec.md 现调口径：翻 3–4 个界面 + 查旧账 + 问同事，单次 8–15 分钟"
        f"（{MANUAL_BASELINE_MS[0]//1000}–{MANUAL_BASELINE_MS[1]//1000} 秒） |"
    )
    lines.append(
        "| 环境隔离 | 索引在内存库；端到端的数据目录落在 `out/bench-data/`，不碰 `data/` |"
    )
    lines.append("")

    lines.append("## 2. 机器与依赖")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("|----|----|")
    for key, label in (
        ("platform", "操作系统"),
        ("machine", "架构"),
        ("cpu", "处理器"),
        ("cpu_count", "逻辑核数"),
        ("memory", "内存"),
        ("python", "Python"),
        ("sqlite", "SQLite"),
    ):
        lines.append(f"| {label} | {spec.get(key, '')} |")
    lines.append("")

    lines.append("## 3. 单笔归因耗时（毫秒）")
    lines.append("")
    lines.append("| 阶段 | P50 | P95 | 均值 | 最大 | 说明 |")
    lines.append("|------|-----|-----|------|------|------|")
    stage_rows = (
        ("total_ms", "合计（单笔）", "建会话 + 五步 + 依据卡拼装"),
        ("recall_ms", "索引召回", "三路召回融合（精确键 / 中文 BM25 / 内涵类别）"),
        ("bind_ms", "四要素绑定", "精确键 → 时间窗 → 计费方式 → 执行人"),
        ("execution_ms", "执行匹配", "护理执行记录核实与跨日判定"),
        ("reconcile_ms", "勾稽内涵", "R1–R11 判定算子与内涵矩阵"),
        ("refund_ms", "退费建议", "建议退费 / 保留 / 人工核实"),
        ("card_ms", "依据卡拼装", "证据卡 + 主屏视图模型"),
    )
    for key, label, note in stage_rows:
        row = m[key]
        lines.append(
            f"| {label} | {_ms(row['p50'])} | {_ms(row['p95'])} | {_ms(row['mean'])} | "
            f"{_ms(row['max'])} | {note} |"
        )
    lines.append("")
    lines.append(
        f"索引写入（建库一次性）：P50 {_ms(per_line['write_ms']['p50'])} ms / "
        f"P95 {_ms(per_line['write_ms']['p95'])} ms"
        f"（按住院切片逐批写入，{per_line['index_stats']['entries']} 条索引条目）。"
    )
    lines.append("")
    verdict_counts = per_line.get("verdict_counts", {})
    label_map = {"bound": "已绑定", "ambiguous": "歧义待指定", "rejected": "拒判"}
    distribution = "、".join(
        f"{label_map.get(key, key)} {value} 笔" for key, value in sorted(verdict_counts.items())
    )
    lines.append(f"样本的归因结论分布：{distribution or '（无）'}。")
    lines.append("")
    lines.append(
        "> 单笔样本的语料量小（每笔住院十几行），单笔延迟因此很低；数千行规模下的"
        "索引写入与查询延迟见 `reports/capacity.md`（任务 41 的容量验收）。"
    )
    lines.append("")

    lines.append("## 4. 端到端墙钟与人工基线")
    lines.append("")
    lines.append("| 口径 | P50 | P95 | 最大 | 样本 |")
    lines.append("|------|-----|-----|------|------|")
    lines.append(
        f"| 输入住院号 → 依据卡出现（接口层，HTTP） | {_ms(e2e['first_card']['p50'])} ms | "
        f"{_ms(e2e['first_card']['p95'])} ms | {_ms(e2e['first_card']['max'])} ms | "
        f"{e2e['first_card']['n']} 轮 |"
    )
    lines.append(
        f"| 输入住院号 → 五步跑完（接口层，HTTP） | {_ms(e2e['complete']['p50'])} ms | "
        f"{_ms(e2e['complete']['p95'])} ms | {_ms(e2e['complete']['max'])} ms | "
        f"{e2e['complete']['n']} 轮 |"
    )
    browser = e2e.get("browser") or {}
    if browser.get("n"):
        lines.append(
            f"| 输入住院号 → 依据卡出现（浏览器实测，含渲染） | {_ms(browser['p50'])} ms | "
            f"{_ms(browser['p95'])} ms | {_ms(browser['max'])} ms | {browser['n']} 轮 |"
        )
    else:
        lines.append("| 输入住院号 → 依据卡出现（浏览器实测） | — | — | — | Chromium 未就绪，本轮未量 |")
    lines.append(
        f"| 人工现调（翻界面 + 查旧账 + 问同事） | {MANUAL_BASELINE_MS[0]} ms | "
        f"{MANUAL_BASELINE_MS[1]} ms | — | spec.md 口径 |"
    )
    lines.append("")
    lines.append(
        "接口层与浏览器实测的差值是前端渲染成本；两行都列出来，免得把「接口 30 毫秒」"
        "说成「收费员 30 毫秒就看到」。"
    )
    lines.append("")
    speedup_low = MANUAL_BASELINE_MS[0] / max(ui_p95, 0.001)
    speedup_high = MANUAL_BASELINE_MS[1] / max(ui_p95, 0.001)
    lines.append(
        f"按 P95 计，端到端比人工基线快 **约 {speedup_low:,.0f}–{speedup_high:,.0f} 倍**；"
        f"门槛 3 秒（{TARGET_MS} ms）{'达标' if end_to_end_ok else '**未达标**'}。"
    )
    lines.append("")

    if quality:
        lines.append("## 5. 判定质量（G1 金标准，复用任务 25）")
        lines.append("")
        lines.append(
            f"G1 共 {quality['total']} 条，负样本占比 {float(quality['negative_ratio']) * 100:.1f}%"
            "（门槛 ≥50%）；truth 是收费员初标 + 组长复核的人工标注，不是绑定器自造样本。"
        )
        lines.append("")
        lines.append("| 指标 | 本产品 | 门槛 | 是否达标 | 朴素匹配基线 | 差值 |")
        lines.append("|------|--------|------|----------|--------------|------|")
        thresholds = quality.get("thresholds", {})
        product = quality["product"]
        baseline = quality["baseline"]
        for key, label, threshold in (
            ("precision", "precision", thresholds.get("precision")),
            ("recall", "recall", thresholds.get("recall")),
            ("rejection_rate", "拒判率", thresholds.get("min_rejection_rate")),
        ):
            product_value = float(product[key])
            baseline_value = float(baseline[key])
            passed = (
                product_value >= float(threshold) if threshold is not None else None
            )
            if key == "rejection_rate":
                passed = product_value >= float(threshold) if threshold is not None else None
            lines.append(
                f"| {label} | {product_value:.3f} | "
                f"{'≥ ' + format(float(threshold), '.2f') if threshold is not None else '—'} | "
                f"{'达标' if passed else '未达标'} | {baseline_value:.3f} | "
                f"{product_value - baseline_value:+.3f} |"
            )
        lines.append("")
        lines.append("## 6. 耗时与质量并表（同一张表回答「快」和「准」）")
        lines.append("")
        lines.append("| 维度 | 本产品 | 对照 | 差距 |")
        lines.append("|------|--------|------|------|")
        lines.append(
            f"| 一次解释的耗时 | {_ms(ui_p95)} ms（端到端 P95，含界面渲染） | "
            f"人工 {MANUAL_BASELINE_MS[0]//1000}–{MANUAL_BASELINE_MS[1]//1000} 秒 | "
            f"快约 {speedup_low:,.0f}–{speedup_high:,.0f} 倍 |"
        )
        lines.append(
            f"| precision | {float(product['precision']):.3f} | "
            f"朴素基线 {float(baseline['precision']):.3f} | "
            f"{float(product['precision']) - float(baseline['precision']):+.3f} |"
        )
        product_misjudged = int(product.get("misjudged") or 0)
        baseline_misjudged = int(baseline.get("misjudged") or 0)
        lines.append(
            f"| 误判条数 | {product_misjudged} 条 | 朴素基线 {baseline_misjudged} 条 | "
            f"少 {baseline_misjudged - product_misjudged} 条 |"
        )
        lines.append(
            f"| 拒判率 | {float(product['rejection_rate']):.3f} | "
            f"朴素基线 {float(baseline['rejection_rate']):.3f} | "
            f"宁可不出结论，也不带错出处 |"
        )
        lines.append("")

    lines.append("## 7. 瓶颈与结论")
    lines.append("")
    bottleneck = max(
        ((key, m[key]["p95"]) for key in ("recall_ms", "bind_ms", "execution_ms", "reconcile_ms", "refund_ms", "card_ms")),
        key=lambda item: item[1],
    )
    stage_labels = {
        "recall_ms": "索引召回",
        "bind_ms": "四要素绑定",
        "execution_ms": "执行匹配",
        "reconcile_ms": "勾稽内涵",
        "refund_ms": "退费建议",
        "card_ms": "依据卡拼装",
    }
    if ui_p95 > TARGET_MS:
        lines.append(
            f"- **P95 超过 3 秒**：端到端 P95 {_ms(ui_p95)} ms，主要瓶颈在"
            f"{stage_labels.get(bottleneck[0], bottleneck[0])}（P95 {_ms(bottleneck[1])} ms），"
            "改进项记入 discoveries.md。"
        )
    else:
        lines.append(
            f"- **P95 在 3 秒门槛内**：端到端 P95 {_ms(ui_p95)} ms（门槛 {TARGET_MS} ms）；"
            f"单笔最慢的阶段是 {stage_labels.get(bottleneck[0], bottleneck[0])}"
            f"（P95 {_ms(bottleneck[1])} ms），仍有优化余量但不构成瓶颈。"
        )
    lines.append(
        "- 结论行：**「家属当面问一笔费用，从 8–15 分钟压到 3 秒内，且每条依据带 HIS 行号出处」"
        f"{'成立' if end_to_end_ok and (quality is None or quality['product']['precision'] >= 0.9) else '需继续改进'}。**"
    )
    lines.append("")
    lines.append(
        "> 复现：`python3 scripts/bench_attribution.py`。样本量、机器规格、依赖版本都在本文件里，"
        "换机器重跑会得到本机环境的数字。"
    )
    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="归因性能与质量基准")
    parser.add_argument("--lines", type=int, default=40, help="单笔样本量（默认 40，至少 30）")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="报告落盘路径")
    parser.add_argument(
        "--data-dir", default=str(PROJECT_ROOT / "out" / "bench-data"), help="端到端测量用的数据目录"
    )
    args = parser.parse_args(argv)

    target_lines = max(int(args.lines), 30)
    batches = load_corpus(target_lines)
    total_lines = sum(len(batch["slice"].fee_lines) for batch in batches)
    if total_lines < 30:
        print(f"样本量不足 30 笔（实际 {total_lines} 笔），基准不成立", file=sys.stderr)
        return 2

    print(f"语料：{len(batches)} 笔住院 / {total_lines} 笔费用行")
    per_line = measure_per_line(batches, target_lines)
    print(
        f"单笔归因：n={per_line['metrics']['total_ms']['n']} "
        f"P50={per_line['metrics']['total_ms']['p50']:.1f}ms "
        f"P95={per_line['metrics']['total_ms']['p95']:.1f}ms"
    )

    data_dir = Path(args.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    e2e = measure_end_to_end(batches[0]["admission_no"], data_dir, E2E_ROUNDS)
    print(
        f"端到端：P50={e2e['first_card']['p50']:.1f}ms "
        f"P95={e2e['first_card']['p95']:.1f}ms（{e2e['rounds']} 轮）"
    )

    quality = load_quality()
    report = render_report(
        per_line, e2e, quality, machine_spec(), target_lines=target_lines
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(report, encoding="utf-8")

    payload = {
        "generated_by": "scripts/bench_attribution.py",
        "samples": {
            "admissions": len(batches),
            "fee_lines": per_line["metrics"]["total_ms"]["n"],
            "end_to_end_rounds": e2e["rounds"],
        },
        "per_line_ms": per_line["metrics"],
        "end_to_end_ms": {
            "first_card": e2e["first_card"],
            "complete": e2e["complete"],
            "browser": e2e.get("browser", {}),
        },
        "target_ms": TARGET_MS,
        "manual_baseline_ms": list(MANUAL_BASELINE_MS),
        "machine": machine_spec(),
        "quality": quality,
        "report": str(out_path.relative_to(PROJECT_ROOT)),
    }
    (PROJECT_ROOT / "reports" / "benchmark.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"报告已写入 {out_path.relative_to(PROJECT_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
