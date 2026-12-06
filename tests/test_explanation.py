"""《住院费用解释单》：字段齐全 / 不可判定原样带出 / 掩码后查不到明文住院号。

三条验收主线（任务 33）：

1. **字段齐全** —— R6 必填项（项目名 / 金额 / 发生时间 / 医嘱号 / 执行记录号）
   一个不缺，且模板里**一句话对一个字段**（``data-field`` 标记 + 取值非空）。
2. **不可判定原样带出** —— 算子写「不可判定 · 需人工核实」，单据里就是这句话，
   一个字都不改；系统不替它下结论。
3. **掩码导出** —— 住院号脱敏、姓名掩码、**金额保留**；导出文件名与文件内容里
   都查不到明文住院号。

另外守住三条产品纪律：模板外置（文案不在代码里）、必填项缺了就拒出单、
打印版式是 A4 纵向且页眉页脚固定。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from inpatient_fee_explain.adapters.dropfile import read_sample_workbook  # noqa: E402
from inpatient_fee_explain.binding.operators_documents import (  # noqa: E402
    DOCUMENT_REQUIRED_FIELDS,
)
from inpatient_fee_explain.outbound import explanation as explanation_module  # noqa: E402
from inpatient_fee_explain.outbound.explanation import (  # noqa: E402
    KIND_UNDECIDABLE,
    REASON_AMBIGUOUS,
    UNDECIDABLE_MARK,
    ExportLeakError,
    TemplateMissingFieldError,
    assemble_explanation,
    export_explanation,
    export_filename,
    render_csv,
    render_html,
    render_pdf,
)
from inpatient_fee_explain.workflow.session import (  # noqa: E402
    AttributionSession,
    WorkflowStore,
)
from inpatient_fee_explain.workflow.steps import AttributionData  # noqa: E402

SAMPLE = ROOT / "tests" / "fixtures" / "admission_A.xlsx"
HOSPITAL = "示例市第一人民医院"
PATIENT_NAME = "张三"
ADMISSION_NO = "ZY20260312001"


def _chromium_ready() -> bool:
    """本机有没有可用的 Chromium 渲染器。

    PDF 走 Chromium 打印，属于 ``pyproject.toml`` 里的 **可选** 依赖
    （``render = ["playwright"]`` + ``playwright install chromium``）：
    干净机器上没装也能跑测试，但此时不能断言「导出的是合法 PDF」，
    只能断言「明确报错并给出替代动作」。两种情况各有一条测试覆盖。
    """
    try:
        from playwright.sync_api import sync_playwright
    except Exception:  # noqa: BLE001 - 缺依赖就是降级路径，不是测试失败
        return False
    try:
        with sync_playwright() as playwright:
            return Path(playwright.chromium.executable_path).exists()
    except Exception:  # noqa: BLE001 - 装了包但没下浏览器
        return False


CHROMIUM_READY = _chromium_ready()

requires_chromium = pytest.mark.skipif(
    not CHROMIUM_READY,
    reason=(
        "本机没装 Chromium（pyproject 的 render 可选依赖）；"
        "PDF 降级路径由 test_pdf_export_degrades_without_chromium 覆盖"
    ),
)


# ---------------------------------------------------------------------------
# 夹具：真跑一次五步归因，拿到依据卡
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def attribution() -> Tuple[Any, List[Dict[str, Any]]]:
    """读真实形态投递文件 → 跑五步归因 → 返回（费用行, 依据卡列表）。"""
    bundle = read_sample_workbook(SAMPLE)
    admission_no = bundle.fee_lines[0].admission_no
    data = AttributionData(
        admission_no=admission_no,
        fee_lines=bundle.fee_lines,
        orders=bundle.orders,
        executions=bundle.executions,
        notes=bundle.notes,
    )
    store = WorkflowStore(":memory:")
    session = AttributionSession.create(store, admission_no=admission_no, actor="收费员李四")
    session.run(data)
    cards = session.evidence_card()["cards"]
    return bundle, cards


@pytest.fixture()
def sheet(attribution):
    """一张解释单（解释第一笔费用行）。"""
    bundle, cards = attribution
    return assemble_explanation(
        admission_no=ADMISSION_NO,
        fee_line=bundle.fee_lines[0],
        card=cards[0],
        patient_name=PATIENT_NAME,
        dept="住院收费处",
        hospital=HOSPITAL,
        issuer="收费员李四",
        issued_at="2026-03-15 10:42",
    )


def _field_values(html: str) -> Dict[str, List[str]]:
    """从渲染结果里抽出 ``data-field`` → 取值列表（按出现顺序）。"""
    pattern = re.compile(r'data-field="([a-z_]+)"[^>]*>(.*?)</', re.S)
    out: Dict[str, List[str]] = {}
    for key, value in pattern.findall(html):
        out.setdefault(key, []).append(re.sub(r"<[^>]+>", "", value).strip())
    return out


# ---------------------------------------------------------------------------
# 1. 字段齐全
# ---------------------------------------------------------------------------


def test_sheet_carries_every_r6_required_field(sheet) -> None:
    """R6 必填项一个不缺，缺了就点名列出来。"""
    for key, label in DOCUMENT_REQUIRED_FIELDS:
        assert sheet.fields.get(key), f"解释单缺必填项：{label}（{key}）"
    assert sheet.missing_fields == ()
    assert sheet.is_complete


def test_rendered_document_has_one_sentence_per_field(sheet) -> None:
    """模板里每句话对应一个字段：``data-field`` 标记 + 取值非空。"""
    html = render_html(sheet)
    values = _field_values(html)
    for key, _required in explanation_module.FIELD_SLOTS:
        assert key in values, f"模板里没有字段槽位：{key}"
        assert any(item for item in values[key]), f"字段槽位取值为空：{key}"
    # R6 必填项在文档里各出现一次（一笔费用一行，对应一句话）
    for key, _label in DOCUMENT_REQUIRED_FIELDS:
        assert len(values[key]) == 1, f"必填项 {key} 在文档里出现了 {len(values[key])} 次"


def test_document_has_the_four_sections_and_signature(sheet) -> None:
    """抬头 + 费用行表格 + 四项依据 + 归集口径 + 归因结论 + 签字栏，缺一不可。"""
    html = render_html(sheet)
    for heading in ("一、费用行", "二、依据与出处", "三、归集口径", "四、归因结论"):
        assert heading in html, f"缺少区块：{heading}"
    assert "收费员签字" in html
    assert "科室负责人复核" in html
    # 四项依据各带 HIS 行号出处
    for key in ("order_ref", "note_ref"):
        assert f'data-field="{key}"' in html
    assert re.search(r'class="ref"[^>]*>[^<]*!\d+', html), "依据行没有 HIS 行号出处"


def test_evidence_row_numbers_match_the_his_source(attribution, sheet) -> None:
    """依据出处是 HIS 行号，与依据卡逐条一致。"""
    _bundle, cards = attribution
    card = cards[0]
    assert sheet.evidence.order.source_row_ref == card["basis"]["order"]["ref"]
    assert sheet.evidence.execution.source_row_ref == card["basis"]["execution"]["ref"]
    assert sheet.evidence.order.number == card["basis"]["order"]["number"]
    assert sheet.evidence.execution.number == card["basis"]["execution"]["number"]


def test_evidence_card_carries_identifiers_and_category(attribution) -> None:
    """依据卡要带医嘱号 / 执行记录号 / 归集口径 —— 解释单才拼得出来。"""
    _bundle, cards = attribution
    card = cards[0]
    assert card["basis"]["order"]["number"]
    assert card["basis"]["execution"]["number"]
    assert card["category"]["label"]
    assert card["category"]["basis"]["文件"]


# ---------------------------------------------------------------------------
# 2. 不可判定原样带出
# ---------------------------------------------------------------------------


def test_undecidable_entry_is_carried_verbatim(sheet) -> None:
    """算子原话进单据，一个字都不改。"""
    conclusion = sheet.conclusion
    assert conclusion.kind == KIND_UNDECIDABLE
    html = render_html(sheet)
    assert UNDECIDABLE_MARK in html
    assert conclusion.text in html, "算子的原话被改写了"
    assert UNDECIDABLE_MARK in conclusion.text or conclusion.marker == UNDECIDABLE_MARK


def test_undecidable_basis_is_shown_with_clause(sheet) -> None:
    """不可判定的依据要能点回去查（文件 + 文号 + 条款）。"""
    assert sheet.conclusion.basis
    basis = sheet.conclusion.basis[0]
    assert "domain/rules/医保违规负面清单.md" in basis
    assert "国务院令第 735 号" in basis
    assert "§" in basis
    assert basis in render_html(sheet)


def test_flag_conclusion_is_reported_as_a_suspicion(attribution) -> None:
    """判出违规疑点 → 结论是「疑点」，不写成「已确认违规」。"""
    bundle, cards = attribution
    card = dict(cards[0])
    card["rules"] = [
        {
            "rule_id": "R2",
            "verdict": "flag",
            "flag_kind": "violation",
            "violation_suspected": True,
            "evidence": {
                "文件": "domain/rules/医保违规负面清单.md",
                "文号": "《医疗保障基金使用监督管理条例》（国务院令第 735 号）",
                "条款": "§3.3 超标准收费",
            },
            "reason": "按日计费数量大于实际住院天数",
            "detail": "按日计费 12 天，实际住院 9 天，超计 3 天。",
        }
    ]
    flagged = assemble_explanation(
        admission_no=ADMISSION_NO,
        fee_line=bundle.fee_lines[0],
        card=card,
        patient_name=PATIENT_NAME,
        dept="住院收费处",
        hospital=HOSPITAL,
        issuer="收费员李四",
        issued_at="2026-03-15 10:42",
    )
    assert flagged.conclusion.kind == "flag"
    assert "按日计费 12 天" in flagged.conclusion.text
    html = render_html(flagged)
    assert "疑点" in html
    assert "按日计费 12 天，实际住院 9 天，超计 3 天。" in html


def test_ambiguous_card_is_not_resolved_to_one_order(attribution) -> None:
    """歧义不自动取第一条：结论是「不可判定」，医嘱号不填。"""
    bundle, cards = attribution
    card = dict(cards[1])
    card["verdict"] = "ambiguous"
    card["basis"] = {
        "order": {"ref": "医嘱!3", "number": "", "text": "", "doctor": ""},
        "execution": {"ref": "", "number": "", "time": "", "nurse": "", "dept": ""},
        "note": {"ref": "", "text": "", "entity": ""},
    }
    sheet_ambiguous = assemble_explanation(
        admission_no=ADMISSION_NO,
        fee_line=bundle.fee_lines[1],
        card=card,
        patient_name=PATIENT_NAME,
        dept="住院收费处",
        hospital=HOSPITAL,
        issuer="收费员李四",
        issued_at="2026-03-15 10:42",
    )
    assert sheet_ambiguous.conclusion.kind == KIND_UNDECIDABLE
    assert sheet_ambiguous.conclusion.reason_code == REASON_AMBIGUOUS
    assert sheet_ambiguous.evidence.order.number == ""
    assert "医嘱号" in sheet_ambiguous.missing_fields
    with pytest.raises(TemplateMissingFieldError):
        render_html(sheet_ambiguous)


# ---------------------------------------------------------------------------
# 3. 掩码导出
# ---------------------------------------------------------------------------


def test_masked_export_has_no_plaintext_admission_no(sheet, tmp_path) -> None:
    """明文住院号既不进文件内容，也不进文件名。"""
    html = render_html(sheet)
    assert ADMISSION_NO not in html
    csv_text = render_csv(sheet)
    assert ADMISSION_NO not in csv_text

    for fmt in ("html", "csv") + (("pdf",) if CHROMIUM_READY else ()):
        result = export_explanation(sheet, tmp_path / fmt, fmt=fmt, admission_no=ADMISSION_NO)
        assert result.path.exists()
        assert result.path.stat().st_size > 0
        assert ADMISSION_NO not in result.path.name
        assert ADMISSION_NO not in result.as_dict()["filename"]
        payload = result.path.read_bytes()
        assert ADMISSION_NO.encode("utf-8") not in payload
        assert ADMISSION_NO.encode("utf-16-be") not in payload
        assert result.masked is True


def test_export_filename_carries_hash_not_plaintext(sheet) -> None:
    """文件名只带住院号哈希，方便归档又不外泄。"""
    name = export_filename(sheet, "html")
    assert ADMISSION_NO not in name
    assert sheet.admission_hash[:8] in name
    assert name.endswith(".html")


def test_sheet_object_keeps_no_plaintext_admission_no(sheet) -> None:
    """单据对象本身也不带明文（它会被归档、会被审计留痕）。"""
    payload = sheet.as_dict()
    text = repr(payload)
    assert ADMISSION_NO not in text
    assert payload["admission_no_masked"].count("*") > 0
    assert payload["admission_hash"]


def test_amount_is_preserved_after_masking(sheet) -> None:
    """金额**保留** —— 家属问的就是这笔钱。"""
    assert sheet.fee_rows[0].amount == "12.50"
    html = render_html(sheet)
    assert "12.50" in html
    assert "12.50" in render_csv(sheet)


def test_patient_name_is_masked(sheet) -> None:
    """姓名掩码：保留姓氏首字。"""
    assert sheet.patient_name_masked == "张*"
    html = render_html(sheet)
    assert PATIENT_NAME not in html
    assert "张*" in html


def test_export_leak_gate_refuses_to_write(sheet, tmp_path, monkeypatch) -> None:
    """导出前最后一道闸：文本里查到了明文住院号就拦下来，不落盘。"""

    def _leaky(_sheet, *, strict=True):
        return f"<html>{ADMISSION_NO}</html>"

    monkeypatch.setattr(explanation_module, "render_html", _leaky)
    with pytest.raises(ExportLeakError) as excinfo:
        export_explanation(sheet, tmp_path, fmt="html", admission_no=ADMISSION_NO)
    assert excinfo.value.code == "EXPORT_LEAK"
    assert list(tmp_path.glob("*.html")) == [], "泄漏的导出物不该落盘"


def test_csv_export_is_excel_friendly(sheet, tmp_path) -> None:
    """CSV 带 BOM，Excel 双击不乱码（中文医院的老问题）。"""
    result = export_explanation(sheet, tmp_path, fmt="csv", admission_no=ADMISSION_NO)
    payload = result.path.read_bytes()
    assert payload.startswith(b"\xef\xbb\xbf")
    assert "住院号（掩码）" in payload.decode("utf-8-sig")


# ---------------------------------------------------------------------------
# 4. 必填项缺失 → 拒出单
# ---------------------------------------------------------------------------


def test_missing_required_field_blocks_the_document(attribution) -> None:
    """缺医嘱号 → 报错点名，不出一份看着齐全的单。"""
    bundle, cards = attribution
    card = dict(cards[0])
    card["basis"] = dict(card["basis"])
    card["basis"]["order"] = dict(card["basis"]["order"])
    card["basis"]["order"]["number"] = ""
    card["basis"]["execution"] = dict(card["basis"]["execution"])
    card["basis"]["execution"]["number"] = ""
    incomplete = assemble_explanation(
        admission_no=ADMISSION_NO,
        fee_line=bundle.fee_lines[0],
        card=card,
        patient_name=PATIENT_NAME,
        dept="住院收费处",
        hospital=HOSPITAL,
        issuer="收费员李四",
        issued_at="2026-03-15 10:42",
    )
    assert "医嘱号" in incomplete.missing_fields
    assert "执行记录号" in incomplete.missing_fields
    with pytest.raises(TemplateMissingFieldError) as excinfo:
        incomplete.assert_complete()
    assert excinfo.value.code == "TEMPLATE_MISSING_FIELD"
    assert "医嘱号" in str(excinfo.value)


def test_non_strict_render_marks_the_missing_fields(attribution) -> None:
    """非严格模式出单，但必填项缺失要显式标出来。"""
    bundle, cards = attribution
    card = dict(cards[0])
    card["basis"] = dict(card["basis"])
    card["basis"]["execution"] = dict(card["basis"]["execution"])
    card["basis"]["execution"]["number"] = ""
    incomplete = assemble_explanation(
        admission_no=ADMISSION_NO,
        fee_line=bundle.fee_lines[0],
        card=card,
        patient_name=PATIENT_NAME,
        dept="住院收费处",
        hospital=HOSPITAL,
        issuer="收费员李四",
        issued_at="2026-03-15 10:42",
    )
    html = render_html(incomplete, strict=False)
    assert "必填项缺失" in html
    assert "执行记录号" in html


# ---------------------------------------------------------------------------
# 5. 打印版式与模板外置
# ---------------------------------------------------------------------------


def test_print_layout_is_a4_portrait_with_fixed_header_and_footer(sheet) -> None:
    """A4 纵向、隐藏交互控件、页眉页脚固定、表格跨页重复表头。"""
    html = render_html(sheet)
    assert "@page" in html
    assert "size: A4 portrait" in html
    assert "@media print" in html
    assert ".no-print { display: none !important; }" in html
    assert "position: fixed" in html
    assert "display: table-header-group" in html
    assert "break-inside: avoid" in html
    # 页眉页脚在屏幕上不占位
    assert ".sheet__print-head," in html


def test_template_file_is_externalised_and_holds_the_wording() -> None:
    """单据文案在模板里，不散在代码里。"""
    template = ROOT / "templates" / "explanation.html"
    assert template.is_file()
    source = (ROOT / "src" / "inpatient_fee_explain" / "outbound" / "explanation.py").read_text(
        encoding="utf-8"
    )
    for heading in ("一、费用行", "二、依据与出处", "三、归集口径", "四、归因结论"):
        assert heading in template.read_text(encoding="utf-8")
        assert heading not in source, f"文案散进代码了：{heading}"
    assert "本单据仅陈述费用项目与依据出处" in template.read_text(encoding="utf-8")
    assert "本单据仅陈述费用项目与依据出处" not in source


def test_design_tokens_are_inlined_not_hardcoded(sheet) -> None:
    """导出的单据是单文件：令牌解析后内联，源码里不写裸色值。"""
    html = render_html(sheet)
    assert ":root {" in html
    assert "--color-text:" in html
    source = (
        ROOT / "src" / "inpatient_fee_explain" / "outbound" / "explanation.py"
    ).read_text(encoding="utf-8")
    assert not re.search(r"#[0-9a-fA-F]{6}\b", source), "源码里出现了裸色值"
    template_source = (ROOT / "templates" / "explanation.html").read_text(encoding="utf-8")
    assert not re.search(r"#[0-9a-fA-F]{6}\b", template_source), "模板里出现了裸色值"


@requires_chromium
def test_pdf_export_is_a_valid_pdf(sheet, tmp_path) -> None:
    """PDF 走 CID 中文字体，不依赖外部字体文件。"""
    result = export_explanation(sheet, tmp_path, fmt="pdf", admission_no=ADMISSION_NO)
    payload = result.path.read_bytes()
    assert payload.startswith(b"%PDF-")
    assert b"%%EOF" in payload[-64:]


def test_pdf_export_degrades_without_chromium(sheet, tmp_path, monkeypatch) -> None:
    """没有 Chromium 时：明确报错 + 给出替代动作，**不静默换一种版式**。

    这条测试与 ``test_pdf_export_is_a_valid_pdf`` 互为补充：装了 Chromium 的
    机器验「导出的确实是 PDF」，没装的机器验「降级路径说得清楚」。
    干净机器（``pip install -e .[dev]`` 不带 render 可选依赖）跑的就是这条。
    """
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)  # 让 import 失败
    with pytest.raises(explanation_module.PdfRendererUnavailableError) as excinfo:
        export_explanation(sheet, tmp_path, fmt="pdf", admission_no=ADMISSION_NO)
    message = str(excinfo.value)
    assert "渲染器" in message
    assert "打印 / 存为 PDF" in message, "报错必须给出可执行的替代动作"
    assert not list(Path(tmp_path).glob("*.pdf")), "降级时不该留下半成品文件"
