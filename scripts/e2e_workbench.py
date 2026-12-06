"""浏览器端到端自检：真起常驻服务、真开页面、真点一遍（任务 37）。

一条命令跑完主屏的整条主路径：

    输入住院号 → 查依据 → 五步进度 → 队列 → 点一行看依据卡四项 →
    勾选一条 → 填退费理由与组长授权 → 提交 → 拿到回执号

服务端是真的（``create_app`` 起 uvicorn），HIS 出站写回走
``tests/fake_his_writeback.py`` 的协议替身（httpx MockTransport，请求与回执
都是真的 JSON），**不联网络**。

用法::

    python3 scripts/e2e_workbench.py --out out/e2e

退出码 0 = 全流程通过；任何一步不通过即非 0，并打印卡在哪一步。
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))
sys.path.insert(0, str(PROJECT_ROOT / "tests"))

from fake_his_writeback import FakeWritebackServer  # noqa: E402

from inpatient_fee_explain.audit.ledger import AuditLedger  # noqa: E402
from inpatient_fee_explain.outbound.client import OutboundClient, OutboundConfig  # noqa: E402
from inpatient_fee_explain.outbound.refund import RefundService, RefundStore  # noqa: E402
from inpatient_fee_explain.outbound.writeback import (  # noqa: E402
    ConfirmationStore,
    WritebackReceiptStore,
    WritebackService,
)
from inpatient_fee_explain.serve import AppContext, Settings, create_app  # noqa: E402

ADMISSION_NO = "ZY20260312001"
ROLE = "信息科运维"
HIS_BASE_URL = "https://his.example.internal"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def build_app(data_dir: Path, drop_dir: Path) -> Any:
    env = {
        "FEE_INDEX_SALT": "e2e-workbench-salt",
        "FEE_DROP_DIR": str(drop_dir),
        "FEE_EXPORT_DEPARTMENTS": "心内科",
        "FEE_POLICY_FILE": str(
            PROJECT_ROOT / "src" / "inpatient_fee_explain" / "config" / "policy.json"
        ),
    }
    settings = Settings.from_env(env, data_dir=data_dir, drop_dir=drop_dir)
    fake = FakeWritebackServer()
    outbound = OutboundClient(
        OutboundConfig(base_url=HIS_BASE_URL, token="e2e-token"),
        transport=fake.transport(),
    )
    service = WritebackService(
        outbound,
        ConfirmationStore(":memory:"),
        receipts=WritebackReceiptStore(":memory:"),
        audit=AuditLedger(":memory:"),
        refund_service=RefundService(
            outbound, RefundStore(":memory:"), backoff_base=0.01, backoff_cap=0.05
        ),
    )
    context = AppContext(settings, writeback=service)
    app = create_app(settings=settings, context=context)
    app.state.e2e_fake = fake
    return app


def main() -> int:
    parser = argparse.ArgumentParser(description="主屏端到端自检")
    parser.add_argument("--out", default=str(PROJECT_ROOT / "out" / "e2e"), help="截图落盘目录")
    parser.add_argument("--admission-no", default=ADMISSION_NO)
    args = parser.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    drop_dir = PROJECT_ROOT / "tests" / "fixtures"
    data_dir = out_dir / "data"

    import uvicorn

    app = build_app(data_dir, drop_dir)
    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    deadline = time.monotonic() + 20
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.1)
    if not server.started:
        print("服务没有起来", file=sys.stderr)
        return 2

    base_url = f"http://127.0.0.1:{port}"
    steps: List[Dict[str, Any]] = []
    console_errors: List[str] = []

    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.on(
            "console",
            lambda message: console_errors.append(message.text)
            if message.type == "error"
            else None,
        )
        page.on("pageerror", lambda error: console_errors.append(str(error)))

        page.goto(base_url, wait_until="networkidle")
        steps.append({"step": "打开主屏", "ok": True})

        page.select_option("#role", ROLE)
        page.fill("#actor", "收费员张三")
        page.fill("#admission-no", args.admission_no)
        page.click("#btn-search")

        page.wait_for_selector(".fee-row", timeout=20000)
        row_count = page.locator(".fee-row").count()
        steps.append({"step": "队列渲染", "ok": row_count >= 10, "rows": row_count})

        step_items = page.locator("#step-progress .steps__item").count()
        steps.append({"step": "五步进度", "ok": step_items == 5, "items": step_items})

        page.locator(".fee-row").first.click()
        page.wait_for_selector("#evidence-card .evidence-item", timeout=10000)
        titles = page.locator("#evidence-card .evidence-item__title").all_inner_texts()
        refs = page.locator("#evidence-card a.rowref").all_inner_texts()
        refs = [text.strip() for text in refs if text.strip()]
        four_ok = all(
            title in " ".join(titles) for title in ("对应医嘱", "执行记录", "病历片段", "归因结论")
        )
        steps.append(
            {
                "step": "依据卡四项带出处",
                "ok": four_ok and len(refs) >= 3,
                "titles": titles,
                "row_refs": refs,
            }
        )
        page.screenshot(path=str(out_dir / "01-ready.png"), full_page=False)

        # 勾选第一条可勾选的条目（歧义行不可勾选，界面上是禁用态）
        enabled = page.locator("#selection-list input[type=checkbox]:not([disabled])")
        assert enabled.count() > 0, "没有任何可勾选条目"
        enabled.first.check()
        page.fill("#refund-reason", "重复收费")
        page.fill("#approver", "组长李四")
        page.click("#submit-refund")

        page.wait_for_function(
            "() => { const t = document.getElementById('toast-text');"
            " return t && t.textContent.indexOf('回执号') >= 0; }",
            timeout=20000,
        )
        toast_text = page.locator("#toast-text").inner_text()
        steps.append({"step": "提交拿到回执号", "ok": "回执号" in toast_text, "toast": toast_text})
        page.screenshot(path=str(out_dir / "02-submitted.png"), full_page=False)

        # 出站载荷只含勾选的那一条
        fake = app.state.e2e_fake
        refund_requests = [req for req in fake.requests if "refund" in req["path"]]
        sent_items = 0
        if refund_requests:
            body = refund_requests[-1]["body"]
            sent_items = len(body.get("items") or body.get("feeLines") or [])
        steps.append(
            {
                "step": "出站载荷只含勾选条目",
                "ok": sent_items == 1 and fake.record_count == 1,
                "sent_items": sent_items,
                "his_records": fake.record_count,
            }
        )

        browser.close()

    server.should_exit = True
    thread.join(timeout=10)

    failed = [item for item in steps if not item["ok"]]
    report = {
        "ok": not failed and not console_errors,
        "steps": steps,
        "console_errors": console_errors,
        "screenshots": sorted(str(path) for path in out_dir.glob("*.png")),
    }
    (out_dir / "e2e-report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
