"""界面三态与四档响应式的真实运行截图（任务 38）。

这些截图是**真跑出来的**：真起 uvicorn、真开 Chromium、真点一遍主屏。
HIS 出站写回由 ``tests/fake_his_writeback.py`` 顶替（内存台账），协议不替 ——
请求走 httpx 自己的协议栈，头与体都是真的 JSON；页面上的每一个状态都由真实
接口响应驱动，不是摆拍。

抓的六张：

1. ``01-main-ready-1440.png``   主屏满数据（队列 + 依据卡四项 + 五步进度）
2. ``02-loading.png``           加载态（骨架屏 + 进度条；把归因响应延迟 1.5 秒抓的）
3. ``03-empty-idle.png``        空态 · 未查询（刚打开页面）
4. ``04-error-datasource.png``  错态 · 数据源不可用（投递目录不存在，真实降级）
5. ``05-submit-success.png``    提交成功反馈（带回收执号）
6. ``06-pending-red.png``       提交失败 → 待办队列标红（HIS 一直 401）

另外四档宽度（1440 / 1024 / 768 / 390）各截一张并断言没有横向溢出。

用法::

    python3 scripts/capture_states.py --out docs/screenshots

退出码 0 = 全部状态都截到且四档不塌；非 0 = 有状态没截到或出现横向溢出。
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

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
WIDTHS = (1440, 1024, 768, 390)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def build_app(
    data_dir: Path,
    drop_dir: Path,
    *,
    fake: Optional[FakeWritebackServer] = None,
) -> Any:
    env = {
        "FEE_INDEX_SALT": "capture-states-salt",
        "FEE_DROP_DIR": str(drop_dir),
        "FEE_EXPORT_DEPARTMENTS": "心内科",
        "FEE_POLICY_FILE": str(
            PROJECT_ROOT / "src" / "inpatient_fee_explain" / "config" / "policy.json"
        ),
    }
    settings = Settings.from_env(env, data_dir=data_dir, drop_dir=drop_dir)
    fake = fake or FakeWritebackServer()
    outbound = OutboundClient(
        OutboundConfig(base_url=HIS_BASE_URL, token="capture-token"),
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
    app.state.capture_fake = fake
    return app


class RunningServer:
    """起一台真的 uvicorn，用完关掉。"""

    def __init__(self, app: Any) -> None:
        import uvicorn

        self.port = _free_port()
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="warning")
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def __enter__(self) -> "RunningServer":
        self.thread.start()
        deadline = time.monotonic() + 20
        while not self.server.started and time.monotonic() < deadline:
            time.sleep(0.1)
        if not self.server.started:
            raise RuntimeError("服务没有起来")
        return self

    def __exit__(self, *exc: Any) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


def main() -> int:
    parser = argparse.ArgumentParser(description="界面三态与四档响应式真实截图")
    parser.add_argument("--out", default=str(PROJECT_ROOT / "docs" / "screenshots"))
    args = parser.parse_args()

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    drop_dir = PROJECT_ROOT / "tests" / "fixtures"
    steps: List[Dict[str, Any]] = []
    console_errors: List[str] = []

    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()

        def new_page(width: int = 1440, height: int = 900) -> Any:
            page = browser.new_page(viewport={"width": width, "height": height})
            page.on(
                "console",
                lambda message: console_errors.append(message.text)
                if message.type == "error"
                else None,
            )
            page.on("pageerror", lambda error: console_errors.append(str(error)))
            return page

        # ---- 服务一：正常数据源 -------------------------------------------
        with RunningServer(build_app(out_dir / "data", drop_dir)) as server:
            page = new_page()
            page.goto(server.base_url, wait_until="networkidle")

            # 1) 空态 · 未查询：刚打开页面，什么都没查
            page.screenshot(path=str(out_dir / "03-empty-idle.png"), full_page=False)
            steps.append(
                {
                    "step": "空态 · 未查询",
                    "ok": page.locator('[data-empty-when="idle"]').first.is_visible(),
                    "file": "03-empty-idle.png",
                }
            )

            page.select_option("#role", ROLE)
            page.fill("#actor", "收费员张三")
            page.fill("#admission-no", ADMISSION_NO)

            # 2) 加载态：把归因响应压慢 2 秒，在窗口里先断言再截图
            page.route(
                "**/api/v1/attribution",
                lambda route: (time.sleep(2.0), route.continue_()),
            )
            page.click("#btn-search")
            page.wait_for_selector(".skeleton-row", timeout=5000)
            loading_ok = page.locator(".skeleton-row").first.is_visible() and page.locator(
                "#step-meter"
            ).is_visible()
            page.screenshot(path=str(out_dir / "02-loading.png"), full_page=False)
            steps.append({"step": "加载态", "ok": bool(loading_ok), "file": "02-loading.png"})
            page.unroute("**/api/v1/attribution")

            # 1) 主屏满数据
            page.wait_for_selector(".fee-row", timeout=30000)
            page.locator(".fee-row").first.click()
            page.wait_for_selector("#evidence-card .evidence-item", timeout=10000)
            rows = page.locator(".fee-row").count()
            page.screenshot(path=str(out_dir / "01-main-ready-1440.png"), full_page=False)
            steps.append(
                {"step": "主屏满数据", "ok": rows >= 10, "rows": rows, "file": "01-main-ready-1440.png"}
            )

            # 5) 提交成功反馈（带回收执号）
            enabled = page.locator("#selection-list input[type=checkbox]:not([disabled])")
            enabled.first.check()
            page.fill("#refund-reason", "重复收费")
            page.fill("#approver", "组长李四")
            page.click("#submit-refund")
            page.wait_for_selector("#submit-success:not([hidden])", timeout=30000)
            receipt = page.locator("#submit-receipt").inner_text().strip()
            page.screenshot(path=str(out_dir / "05-submit-success.png"), full_page=False)
            steps.append(
                {
                    "step": "提交成功反馈",
                    "ok": bool(receipt) and receipt != "—",
                    "receipt": receipt,
                    "file": "05-submit-success.png",
                }
            )

            # 四档宽度：不横向溢出
            for width in WIDTHS:
                page.set_viewport_size({"width": width, "height": 900})
                page.wait_for_timeout(250)
                overflow = page.evaluate(
                    "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
                )
                steps.append(
                    {
                        "step": f"{width} 档不塌",
                        "ok": overflow <= 1,
                        "horizontal_overflow_px": overflow,
                        "file": f"07-width-{width}.png",
                    }
                )
                page.screenshot(path=str(out_dir / f"07-width-{width}.png"), full_page=False)
            page.close()

        # ---- 服务二：数据源不可用（投递目录不存在，真实降级） -------------
        broken_drop = out_dir / "missing-drop-dir"
        with RunningServer(build_app(out_dir / "data-broken", broken_drop)) as server:
            page = new_page()
            page.goto(server.base_url, wait_until="networkidle")
            page.select_option("#role", ROLE)
            page.fill("#admission-no", ADMISSION_NO)
            page.click("#btn-search")
            page.wait_for_selector('[data-error-when="datasource"]', state="visible", timeout=20000)
            code = page.locator("#queue-error-code").inner_text().strip()
            page.screenshot(path=str(out_dir / "04-error-datasource.png"), full_page=False)
            steps.append(
                {
                    "step": "错态 · 数据源不可用",
                    "ok": bool(code),
                    "error_code": code,
                    "file": "04-error-datasource.png",
                }
            )
            page.close()

        # ---- 服务三：HIS 一直 401 → 提交失败落待办队列标红 ----------------
        with RunningServer(
            build_app(out_dir / "data-fail", drop_dir, fake=FakeWritebackServer(http_status=401))
        ) as server:
            page = new_page()
            page.goto(server.base_url, wait_until="networkidle")
            page.select_option("#role", ROLE)
            page.fill("#actor", "收费员张三")
            page.fill("#admission-no", ADMISSION_NO)
            page.click("#btn-search")
            page.wait_for_selector(".fee-row", timeout=30000)
            enabled = page.locator("#selection-list input[type=checkbox]:not([disabled])")
            enabled.first.check()
            page.fill("#refund-reason", "重复收费")
            page.fill("#approver", "组长李四")
            page.click("#submit-refund")
            page.wait_for_selector("#submit-error:not([hidden])", timeout=30000)
            page.wait_for_selector(".pending__item", timeout=10000)
            error_code = page.locator("#submit-error-code").inner_text().strip()
            # 待办队列在勾选区里、默认在首屏之下：滚进视口再截，截到的才是标红的那条
            page.locator(".pending__item").first.scroll_into_view_if_needed()
            page.wait_for_timeout(200)
            # toast 浮层不许盖住唯一 primary（提交退费申请）与两个必填输入框
            overlap = page.evaluate(
                """() => {
                  const toast = document.getElementById('toast');
                  const submit = document.getElementById('submit-refund');
                  if (!toast || !submit || toast.hidden) { return 0; }
                  const t = toast.getBoundingClientRect();
                  const s = submit.getBoundingClientRect();
                  const overlapY = Math.min(t.bottom, s.bottom) - Math.max(t.top, s.top);
                  const overlapX = Math.min(t.right, s.right) - Math.max(t.left, s.left);
                  return overlapX > 0 && overlapY > 0 ? Math.round(Math.min(overlapX, overlapY)) : 0;
                }"""
            )
            page.screenshot(path=str(out_dir / "06-pending-red.png"), full_page=False)
            steps.append(
                {
                    "step": "提交失败 → 待办标红",
                    "ok": bool(error_code)
                    and page.locator(".pending__item").count() >= 1
                    and overlap == 0,
                    "error_code": error_code,
                    "pending_items": page.locator(".pending__item").count(),
                    "toast_overlaps_submit_px": overlap,
                    "file": "06-pending-red.png",
                }
            )
            page.close()

        browser.close()

    failed = [item for item in steps if not item["ok"]]
    report = {
        "ok": not failed and not console_errors,
        "steps": steps,
        "console_errors": console_errors,
        "screenshots": sorted(path.name for path in out_dir.glob("*.png")),
    }
    (out_dir / "capture-report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
