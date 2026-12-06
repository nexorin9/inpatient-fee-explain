"""CLI 运维通道。

日常业务在 Web 工作台（``python -m inpatient_fee_explain.serve``）；CLI 只做
运维与排障：起停服务、自检、重建索引、离线回放一份投递文件、导出台账。

形态沿用参考产品的 click 命令组 + 主题化控制台输出（见 spec.md「开源对照」）：
``--data-root`` 取代源实现的 ``--repo-root``，``--debug`` 保留。

五个子命令：

============  ==============================================================
子命令        干什么
============  ==============================================================
``serve``     起常驻服务（本机 Web 工作台）；``--preflight`` 先自检再起
``doctor``    凭据位 / 视图列名指纹 / 投递目录 / SQLite 可写性自检，有不通过项即非 0 退出
``index``     把投递文件写进索引（默认增量 upsert，``--rebuild`` 全量重建）
``replay``    离线回放一份投递文件，跑最窄一条归因主路径并落盘结论
``export``    导出审计台账与退费单据 / 待办队列（掩码 CSV，未授权科室直接拒）
============  ==============================================================

**导出必须先授权**：科室不在 ``FEE_EXPORT_DEPARTMENTS`` 名单里就拒绝，
不导出任何文件 —— 费用明细外流是国务院令第 735 号第十六条的红线。
"""

from __future__ import annotations

import csv
import dataclasses
import io
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

import click
from rich.console import Console
from rich.text import Text
from rich.theme import Theme

from . import __version__
from .adapters.dropfile import (
    DropFileFormatError,
    SampleBundle,
    read_sample_directory,
    read_sample_workbook,
)
from .audit.hmac import admission_hash
from .binding.binder import BindingResult, bind_fee_lines
from .models import VERDICT_AMBIGUOUS, VERDICT_BOUND, VERDICT_UNBOUND

FEE_THEME = Theme(
    {
        "fee.ok": "green",
        "fee.warn": "magenta",
        "fee.err": "bold red",
        "fee.muted": "dim cyan",
        "fee.ref": "cyan",
        "fee.head": "bold",
    }
)

_VERDICT_STYLE = {
    VERDICT_BOUND: "fee.ok",
    VERDICT_AMBIGUOUS: "fee.warn",
    VERDICT_UNBOUND: "fee.err",
}

_VERDICT_LABEL = {
    VERDICT_BOUND: "已绑定",
    VERDICT_AMBIGUOUS: "歧义·待人工指定",
    VERDICT_UNBOUND: "未找到依据",
}


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(version=__version__, prog_name="fee-explain")
@click.option("--data-root", default=".", help="数据根目录，默认为当前目录")
@click.option("--debug", is_flag=True, help="输出调试信息")
@click.pass_context
def cli(ctx: click.Context, data_root: str, debug: bool) -> None:
    """住院费用解释系统 · 运维通道。"""
    ctx.obj = {
        "console": Console(theme=FEE_THEME, soft_wrap=True),
        "data_root": Path(data_root).resolve(),
        "debug": debug,
    }


@cli.command()
@click.option(
    "--sample",
    default="tests/fixtures/",
    help="投递文件目录或单个 xlsx 文件",
)
@click.option(
    "--out",
    default="out/verdicts.jsonl",
    help="结论落盘路径（每行一条 JSON）",
)
@click.pass_context
def replay(ctx: click.Context, sample: str, out: str) -> None:
    """离线回放一份投递文件，跑最窄一条归因主路径并落盘结论。"""
    console: Console = ctx.obj["console"]
    debug: bool = ctx.obj["debug"]

    sample_path = Path(sample)
    if not sample_path.exists():
        raise click.ClickException(f"投递文件不存在：{sample_path}")

    try:
        bundles = (
            read_sample_workbook(sample_path)
            if sample_path.is_file()
            else read_sample_directory(sample_path)
        )
    except DropFileFormatError as exc:
        raise click.ClickException(str(exc)) from exc

    if not bundles:
        raise click.ClickException(f"目录里没有可回放的 xlsx 投递文件：{sample_path}")

    out_path = Path(out)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    records: List[Dict[str, Any]] = []
    for bundle in bundles:
        console.print(f"[fee.head]投递文件[/fee.head] {bundle.source_path.name}")
        console.print(
            f"  载入：费用行 {len(bundle.fee_lines)} 条 / 医嘱 {len(bundle.orders)} 条 / "
            f"执行记录 {len(bundle.executions)} 条 / 文书片段 {len(bundle.notes)} 条 / "
            f"脏数据 {len(bundle.dirty_rows)} 行"
        )
        for note in bundle.structural_notes:
            console.print(f"  [fee.muted]结构说明[/fee.muted] {note.sheet}：{note.issue}（{note.detail}）")
        for dirty in bundle.dirty_rows:
            console.print(f"  [fee.err]脏数据隔离[/fee.err] {dirty.source_row_ref}：{dirty.reason}")

        results = bind_fee_lines(bundle.fee_lines, bundle.orders, bundle.executions)
        _print_results(console, results)
        records.extend(_record(result) for result in results)

    with out_path.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")

    bound = sum(1 for r in records if r["verdict"] == VERDICT_BOUND)
    ambiguous = sum(1 for r in records if r["verdict"] == VERDICT_AMBIGUOUS)
    unbound = sum(1 for r in records if r["verdict"] == VERDICT_UNBOUND)
    console.print(
        f"[fee.head]归因完成[/fee.head] 已绑定 {bound} 条 / 歧义待指定 {ambiguous} 条 / "
        f"未找到依据 {unbound} 条；结论已写入 {out_path}"
    )
    if debug:
        console.print(f"[fee.muted]住院号只以 HMAC 形式落盘，盐来自 FEE_INDEX_SALT[/fee.muted]")


@cli.command()
@click.option("--host", default=None, help="监听地址（默认读 FEE_HOST，未配则 127.0.0.1）")
@click.option("--port", type=int, default=None, help="监听端口（默认读 FEE_PORT，未配则 8848）")
@click.option("--data-dir", default=None, help="本地库与导出物目录（默认读 FEE_DATA_DIR，未配则 data）")
@click.option("--drop-dir", default=None, help="收费科投递目录（默认读 FEE_DROP_DIR）")
@click.option(
    "--preflight/--no-preflight",
    default=False,
    help="起服务前先跑一遍 doctor，有不通过项就不起（默认不跑，免得拖慢起服务）",
)
@click.pass_context
def serve(
    ctx: click.Context,
    host: Optional[str],
    port: Optional[int],
    data_dir: Optional[str],
    drop_dir: Optional[str],
    preflight: bool,
) -> None:
    """起常驻服务（本机 Web 工作台）。日常业务在浏览器里做，CLI 只管起停。"""
    console: Console = ctx.obj["console"]

    # 延迟导入：fastapi / uvicorn 只在真起服务时才加载，`--help` 要快
    import importlib

    serve_module = importlib.import_module("inpatient_fee_explain.serve")
    settings = serve_module.Settings.from_env(
        data_dir=Path(data_dir) if data_dir else None,
        drop_dir=Path(drop_dir) if drop_dir else None,
    )
    overrides: Dict[str, Any] = {}
    if host:
        overrides["host"] = host
    if port:
        overrides["port"] = int(port)
    if overrides:
        # Settings 是冻结 dataclass，命令行覆盖只能整体换一份
        settings = dataclasses.replace(settings, **overrides)

    if preflight:
        from .doctor import run_doctor

        report = run_doctor(
            drop_dir=settings.drop_dir, db_path=Path(settings.data_dir) / "fee.db"
        )
        _print_doctor(console, report)
        if report.exit_code:
            console.print(
                "[fee.err]自检有不通过项，服务未启动[/fee.err]"
                "（修好上面点名的那几项再起，或去掉 --preflight 强行起）"
            )
            raise click.exceptions.Exit(report.exit_code)

    console.print(
        f"[fee.head]住院费用解释系统[/fee.head] {__version__} 起在 "
        f"http://{settings.host}:{settings.port}"
    )
    console.print("[fee.muted]Ctrl+C 停止；自检用 fee-explain doctor[/fee.muted]")

    import uvicorn

    uvicorn.run(
        serve_module.create_app(settings=settings),
        host=settings.host,
        port=settings.port,
    )


@cli.command()
@click.option("--drop-dir", default=None, help="收费科投递目录（默认读 FEE_DROP_DIR，未配则 <data-root>/data/drop）")
@click.option("--db-path", default=None, help="本地库路径（默认 <data-root>/data/fee.db）")
@click.option(
    "--probe",
    is_flag=True,
    help="真的连一次 HIS 只读视图比对列名（慢一点，但能提前发现 HIS 升级改了视图）",
)
@click.option("--json", "as_json", is_flag=True, help="输出 JSON（给监控 / 自动化用）")
@click.pass_context
def doctor(
    ctx: click.Context,
    drop_dir: Optional[str],
    db_path: Optional[str],
    probe: bool,
    as_json: bool,
) -> None:
    """环境与数据源自检：凭据位、视图列名指纹、投递目录、SQLite 可写性。

    有不通过项就以非 0 退出码收场 —— 运维通道不许在缺凭据时假装「一切正常」。
    """
    console: Console = ctx.obj["console"]
    from .doctor import DEFAULT_DB_PATH, DEFAULT_DROP_DIR, run_doctor

    root: Path = ctx.obj["data_root"]
    if drop_dir:
        drop = Path(drop_dir)
    else:
        raw = (os.environ.get("FEE_DROP_DIR") or "").strip()
        drop = Path(raw) if raw else root / DEFAULT_DROP_DIR
    db = Path(db_path) if db_path else root / DEFAULT_DB_PATH

    report = run_doctor(drop_dir=drop, db_path=db, probe=probe)
    if as_json:
        console.print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
    else:
        _print_doctor(console, report)
    ctx.exit(report.exit_code)


def _print_doctor(console: Console, report: Any) -> None:
    """把自检报告打到终端：不通过项带处置建议，一眼看出该先修哪一项。"""
    style = {"ok": "fee.ok", "warn": "fee.warn", "fail": "fee.err", "skip": "fee.muted"}
    for check in report.checks:
        console.print(
            Text.assemble(
                (f"[{check.label}] ", style.get(check.status, "")),
                (check.name, "fee.head"),
                (f" —— {check.detail}" if check.detail else "", ""),
            )
        )
        if check.remedy and check.failed:
            console.print(Text.assemble(("    处置建议：", "fee.muted"), (check.remedy, "")))
    summary = "自检通过" if report.ok else "自检不通过"
    console.print(
        Text.assemble(
            (summary, "fee.ok" if report.ok else "fee.err"),
            (
                f"：{len(report.checks)} 项检查，{len(report.failures())} 项不通过"
                f"，{len(report.warnings())} 项警告",
                "",
            ),
        )
    )


@cli.command()
@click.option("--source", default="tests/fixtures/", help="投递文件目录或单个 xlsx 文件")
@click.option("--db", "db_path", default=None, help="索引库路径（默认 <data-root>/data/index.sqlite3）")
@click.option("--dirty-db", default=None, help="脏行台账库路径（默认与索引库同目录的 dirty.sqlite3）")
@click.option("--dirty-csv", default=None, help="把脏行台账导出成 CSV 给收费科核对")
@click.option(
    "--rebuild",
    is_flag=True,
    help="先删掉旧索引库再全量重建（默认按 (住院号, 实体, 键) 增量 upsert，不重复写）",
)
@click.pass_context
def index(
    ctx: click.Context,
    source: str,
    db_path: Optional[str],
    dirty_db: Optional[str],
    dirty_csv: Optional[str],
    rebuild: bool,
) -> None:
    """把投递文件写进索引（增量 upsert；脏行只留档、不进索引）。"""
    console: Console = ctx.obj["console"]
    from .adapters.dirty_ledger import DirtyRowLedger
    from .index.store import IndexStore

    source_path = Path(source)
    if not source_path.exists():
        raise click.ClickException(f"投递来源不存在：{source_path}")

    try:
        bundles = (
            read_sample_workbook(source_path)
            if source_path.is_file()
            else read_sample_directory(source_path)
        )
    except DropFileFormatError as exc:
        raise click.ClickException(str(exc)) from exc
    if not bundles:
        raise click.ClickException(f"目录里没有可索引的投递文件：{source_path}")

    root: Path = ctx.obj["data_root"]
    db = Path(db_path) if db_path else root / "data" / "index.sqlite3"
    db.parent.mkdir(parents=True, exist_ok=True)

    if rebuild:
        removed = []
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(db) + suffix)
            if candidate.exists():
                candidate.unlink()
                removed.append(candidate.name)
        console.print(
            f"[fee.warn]全量重建[/fee.warn] 已删除旧索引库：{'、'.join(removed) or '（无旧库）'}"
        )

    dirty_path = Path(dirty_db) if dirty_db else db.with_name("dirty.sqlite3")
    dirty_path.parent.mkdir(parents=True, exist_ok=True)

    ledger = DirtyRowLedger(str(dirty_path))
    store = IndexStore(str(db), dirty_ledger=ledger)
    try:
        totals = {"inserted": 0, "updated": 0, "unchanged": 0, "skipped_dirty": 0, "unresolved": 0}
        for bundle in bundles:
            report = store.write_result(bundle)
            for key in totals:
                totals[key] += int(getattr(report, key))
            console.print(
                f"[fee.head]{Path(str(bundle.source)).name}[/fee.head] "
                f"新增 {report.inserted} / 更新 {report.updated} / 未变 {report.unchanged} / "
                f"脏行剔除 {report.skipped_dirty} / 未归属住院 {report.unresolved} "
                f"（{report.elapsed_ms:.1f} ms）"
            )
            for ref in report.dirty_row_refs:
                console.print(f"  [fee.err]脏行不进索引[/fee.err] {ref}")
            for ref in report.unresolved_refs:
                console.print(f"  [fee.warn]找不到所属住院[/fee.warn] {ref}")

        stats = store.stats()
        console.print(
            f"[fee.head]索引完成[/fee.head] 库内 {stats['entries']} 条 "
            f"（{'、'.join(f'{k} {v}' for k, v in sorted(stats['entries_by_entity'].items()))}）"
            f"；本次新增 {totals['inserted']} / 更新 {totals['updated']} / 未变 {totals['unchanged']}"
            f"；写入 {stats['total_write_ms']:.1f} ms → {db}"
        )
        if stats.get("tokenizer_degraded"):
            console.print("[fee.warn]分词器处于降级切分（词典未加载），召回质量会下降[/fee.warn]")
        console.print(
            f"[fee.muted]脏行台账累计 {ledger.count()} 条（含历次导入）→ {dirty_path}[/fee.muted]"
        )

        if dirty_csv:
            target = ledger.export_csv(dirty_csv)
            console.print(f"[fee.ok]脏行台账已导出[/fee.ok] {target}")
    finally:
        store.close()
        ledger.close()


@cli.command()
@click.option(
    "--what",
    type=click.Choice(["audit", "refund", "pending", "all"]),
    default="all",
    help="导出哪一份：审计台账 / 退费单据 / 待办队列 / 全部",
)
@click.option("--data-dir", default=None, help="服务数据目录（默认读 FEE_DATA_DIR，未配则 <data-root>/data）")
@click.option("--out-dir", default="out/export", help="导出物目录")
@click.option(
    "--department",
    default="",
    help="导出科室：必须在 FEE_EXPORT_DEPARTMENTS 授权名单内，否则拒绝导出",
)
@click.option("--actor", default="", help="操作人（记进审计台账）")
@click.pass_context
def export(
    ctx: click.Context,
    what: str,
    data_dir: Optional[str],
    out_dir: str,
    department: str,
    actor: str,
) -> None:
    """导出审计台账与退费单据（掩码 CSV）。未授权科室直接拒绝，一个文件都不落。"""
    console: Console = ctx.obj["console"]
    from .audit.hmac import find_plaintext_admissions
    from .audit.ledger import ACTION_EXPORT_DENIED, AuditLedger
    from .outbound.masking import ExportGuard, ExportNotAllowedError
    from .outbound.refund import RefundStore

    root: Path = ctx.obj["data_root"]
    if data_dir:
        directory = Path(data_dir)
    else:
        raw = (os.environ.get("FEE_DATA_DIR") or "").strip()
        directory = Path(raw) if raw else root / "data"

    out = Path(out_dir)
    wanted = ("audit", "refund", "pending") if what == "all" else (what,)

    audit_db = directory / "audit.sqlite3"
    refund_db = directory / "refund.sqlite3"
    ledger = AuditLedger(str(audit_db)) if audit_db.exists() else None
    guard = ExportGuard.from_env()
    labels = {"audit": "审计台账导出", "refund": "退费单据导出", "pending": "待办队列导出"}

    try:
        # **先授权，再谈导出** —— 哪怕本次一份数据都没有，未授权科室也直接拒，
        # 不给「没数据所以放行」的错觉；拒绝本身记一条审计。
        for kind in wanted:
            try:
                guard.check(department, kind=labels[kind])
            except ExportNotAllowedError as exc:
                if ledger is not None:
                    ledger.record_denied(
                        actor=actor,
                        role=department,
                        action=ACTION_EXPORT_DENIED,
                        result=getattr(exc, "code", "EXPORT_NOT_ALLOWED"),
                        detail_ref=labels[kind],
                    )
                raise click.ClickException(str(exc)) from exc

        for kind in wanted:
            if kind == "audit":
                if ledger is None:
                    console.print(f"[fee.muted]无审计台账（{audit_db} 不存在），跳过[/fee.muted]")
                    continue
                target = out / "audit-ledger.csv"
                target.parent.mkdir(parents=True, exist_ok=True)
                # 授权已过；export_csv 内部再核一次并记 export_granted
                ledger.export_csv(department=department, actor=actor, path=target)
                _announce(console, "审计台账", target, find_plaintext_admissions)
                continue

            if not refund_db.exists():
                console.print(f"[fee.muted]无退费库（{refund_db} 不存在），跳过 {kind}[/fee.muted]")
                continue

            store = RefundStore(str(refund_db))
            try:
                if kind == "refund":
                    rows_out = _refund_rows(store.list_documents())
                    target = out / "refund-documents.csv"
                    title = "退费单据"
                else:
                    rows_out = _pending_rows(store.list_pending(status=""))
                    target = out / "pending-writeback.csv"
                    title = "待办队列"
            finally:
                store.close()
            _write_masked_csv(target, rows_out, find_plaintext_admissions)
            _announce(console, title, target, find_plaintext_admissions)
    finally:
        if ledger is not None:
            ledger.close()


def _refund_rows(documents: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """退费单据 → 导出行：住院关联键截断、自由文本里的明文住院号就地掩码。"""
    from .audit.hmac import mask_plaintext_admissions

    rows: List[Dict[str, Any]] = []
    for doc in documents:
        digest = str(doc.get("admission_hash") or "")
        rows.append(
            {
                "创建时间": str(doc.get("created_at") or ""),
                "端点": str(doc.get("endpoint_key") or ""),
                "幂等键（前 16 位）": _short(str(doc.get("idempotency_key") or ""), 16),
                "住院关联键（截断）": f"{digest[:12]}…" if digest else "",
                "状态": str(doc.get("status") or ""),
                "回执号": str(doc.get("receipt_no") or ""),
                "条目数": str(doc.get("item_count") or 0),
                "金额合计": str(doc.get("amount_total") or ""),
                "出站次数": str(doc.get("attempts") or 0),
                "最后错误码": mask_plaintext_admissions(doc.get("last_error_code")),
                "操作人": mask_plaintext_admissions(doc.get("actor")),
                "授权人": mask_plaintext_admissions(doc.get("approver")),
                "更新时间": str(doc.get("updated_at") or ""),
            }
        )
    return rows


def _pending_rows(items: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """待办队列 → 导出行。"""
    from .audit.hmac import mask_plaintext_admissions

    rows: List[Dict[str, Any]] = []
    for item in items:
        digest = str(item.get("admission_hash") or "")
        rows.append(
            {
                "创建时间": str(item.get("created_at") or ""),
                "端点": str(item.get("endpoint_key") or ""),
                "幂等键（前 16 位）": _short(str(item.get("idempotency_key") or ""), 16),
                "住院关联键（截断）": f"{digest[:12]}…" if digest else "",
                "住院号（掩码）": str(item.get("masked_admission") or ""),
                "状态": str(item.get("status") or ""),
                "严重度": str(item.get("severity") or ""),
                "可重试": "是" if item.get("retryable") else "否",
                "出站次数": str(item.get("attempts") or 0),
                "原因码": str(item.get("reason_code") or ""),
                "原因": mask_plaintext_admissions(item.get("reason_text")),
                "下一步": mask_plaintext_admissions(item.get("next_action")),
                "回执号": str(item.get("receipt_no") or ""),
                "操作人": mask_plaintext_admissions(item.get("actor")),
            }
        )
    return rows


def _short(value: str, width: int) -> str:
    text = str(value or "")
    return f"{text[:width]}…" if len(text) > width else text


def _write_masked_csv(target: Path, rows: Sequence[Mapping[str, Any]], leak_finder: Any) -> None:
    """写 CSV（utf-8-sig，Excel 双击不乱码）；**发现明文住院号就不落盘**。"""
    buffer = io.StringIO()
    fieldnames = list(rows[0].keys()) if rows else ["（无记录）"]
    writer = csv.DictWriter(buffer, fieldnames=fieldnames, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow(row)
    text = buffer.getvalue()

    hits = leak_finder(text)
    if hits:
        raise click.ClickException(
            f"导出物里检出明文住院号（{len(hits)} 处），已中止落盘：{target}"
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8-sig")


def _announce(console: Console, title: str, target: Path, leak_finder: Any) -> None:
    """导出完成的提示 + 落盘后自检（文件里不许有明文住院号）。"""
    if not target.exists():
        raise click.ClickException(f"{title}导出物没有落盘：{target}")
    text = target.read_text(encoding="utf-8-sig")
    hits = leak_finder(text)
    if hits:
        target.unlink(missing_ok=True)
        raise click.ClickException(f"{title}导出物里检出明文住院号，已删除：{target}")
    rows = max(0, len(text.splitlines()) - 1)
    console.print(f"[fee.ok]{title}已导出[/fee.ok] {rows} 行 → {target}")


def _print_results(console: Console, results: List[BindingResult]) -> None:
    """逐条打印归因结论。

    收费窗口的屏幕窄、终端也窄，所以不用宽表格：一行一条，每条都把
    「费用行 / 医嘱 / 执行」三处 HIS 行号出处摆出来 —— 这是本产品的核心承诺。
    """
    console.print(Text.assemble(("费用逐项归因", "fee.head"), (f" 共 {len(results)} 条费用行", "")))
    for index, result in enumerate(results, start=1):
        fee = result.fee_line
        top = result.top
        head = Text.assemble(
            (f"{index:>2}. ", "fee.head"),
            (fee.source_row_ref, "fee.ref"),
            ("  ", ""),
            (fee.item_name, ""),
            (f"  {fee.amount:.2f} 元  ", ""),
            (_VERDICT_LABEL[result.verdict], _VERDICT_STYLE[result.verdict]),
        )
        if fee.charge_type_inferred:
            head.append("  （计费方式按项目码目录推断）", "fee.muted")
        console.print(head)

        if result.verdict == VERDICT_AMBIGUOUS:
            console.print(
                Text.assemble(
                    ("    候选  ", "fee.muted"),
                    (
                        "  /  ".join(
                            f"医嘱 {c.order.order_no}（{c.order.source_row_ref}）"
                            for c in result.candidates
                        ),
                        "",
                    ),
                )
            )
        elif top is not None:
            console.print(
                Text.assemble(
                    (f"    医嘱 {top.order_no}（{top.order.source_row_ref}）  ", ""),
                    (
                        f"执行 {top.execution_no or '—'}"
                        f"（{top.execution.source_row_ref if top.execution else '—'}）",
                        "",
                    ),
                    ("  跨自然日执行", "fee.warn") if top.cross_day else ("", ""),
                )
            )
        console.print(
            Text.assemble(
                ("    匹配层 ", "fee.muted"),
                (" → ".join(top.matched_layers) if top else "—", ""),
            )
        )

    for result in results:
        if result.verdict != VERDICT_BOUND:
            continue
        top = result.top
        assert top is not None
        refs = top.refs
        console.print(
            Text.assemble(
                ("示例结论", "fee.head"),
                (f" {result.fee_line.source_row_ref} ", "fee.ref"),
                (f"{result.fee_line.item_name} ", ""),
                (f"{result.fee_line.amount:.2f} 元", ""),
            )
        )
        console.print(Text.assemble((f"  对应医嘱：{top.order.order_content}（{top.order_no}）", "")))
        if top.execution:
            console.print(
                Text.assemble(
                    (f"  执行时间：{top.execution.exec_time:%Y-%m-%d %H:%M}", ""),
                    (f"　执行人：{top.execution.exec_nurse}", ""),
                    (f"　执行科室：{top.execution.exec_dept}", ""),
                )
            )
        else:
            console.print(Text.assemble(("  执行记录：未见执行记录", "fee.muted")))
        console.print(Text.assemble((f"  匹配依据：{result.basis}", "")))
        console.print(
            Text.assemble(
                (
                    f"  依据出处：费用 {refs['fee']}　医嘱 {refs['order']}　执行 {refs['execution']}",
                    "fee.ref",
                )
            )
        )
        if top.cross_day:
            console.print(Text.assemble(("  跨自然日执行", "fee.warn")))
        break


def _record(result: BindingResult) -> Dict[str, Any]:
    fee = result.fee_line
    top = result.top
    return {
        "fee_line_id": fee.fee_line_id,
        "source_row_ref": fee.source_row_ref,
        "admission_hash": admission_hash(fee.admission_no),
        "item_code": fee.item_code,
        "item_name": fee.item_name,
        "amount": f"{fee.amount:.2f}",
        "charge_type": fee.charge_type,
        "charge_type_inferred": fee.charge_type_inferred,
        "occurred_at": fee.occurred_at_iso,
        "category_14": fee.category_14,
        "verdict": result.verdict,
        "order_no": top.order_no if top else "",
        "execution_no": top.execution_no if top else "",
        "order_source_row_ref": top.order.source_row_ref if top else "",
        "execution_source_row_ref": (
            top.execution.source_row_ref if top and top.execution else ""
        ),
        "matched_layers": list(top.matched_layers) if top else [],
        "cross_day": bool(top.cross_day) if top else False,
        "candidate_count": len(result.candidates),
        "basis": result.basis,
    }


if __name__ == "__main__":
    cli()
