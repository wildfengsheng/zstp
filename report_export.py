#!/usr/bin/env python3
"""
报告交付导出模块：Markdown 报告 → Word (.docx) / PDF。

- Word：基于 python-docx 手写轻量 Markdown 块解析器（标题/表格/列表/引用/代码/内联加粗链接）。
- PDF ：markdown → HTML → xhtml2pdf；自动注册本机 CJK 字体以正常渲染中文。

用法：
    from report_export import export_report
    export_report("report.md", "report.docx", fmt="docx", meta={"org": "某某研究院"})
    export_report("report.md", "report.pdf", fmt="pdf", meta={"cover": True})

说明：
- 报告正文首行 `<!-- COVER -->` 标记 + meta["cover"]=True 时生成封面页。
- Mermaid 代码块在 Word/PDF 中无法渲染，转为文字说明。
"""

import io
import logging
import os
import re
from collections import Counter
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Markdown 块解析（供 docx 使用）
# ---------------------------------------------------------------------------

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)")
_HR_RE = re.compile(r"^\s*(-{3,}|\*{3,}|_{3,})\s*$")
_BULLET_RE = re.compile(r"^\s*[-*+]\s+")
_ORDERED_RE = re.compile(r"^\s*\d+[.、]\s+")
_CODE_FENCE_RE = re.compile(r"^(`{3,}|~{3,})")
_IMAGE_RE = re.compile(r"^!\[([^\]]*)\]\(([^)\s]+)\)\s*$")
_TABLE_CELL_SPLIT_RE = re.compile(r"^\||\|$")


def _is_table_sep(line: str) -> bool:
    stripped = line.strip().lstrip("|").rstrip("|")
    body = stripped.replace("|", "").replace(":", "").replace("-", "").replace(" ", "")
    return bool(body) is False and "|" in line


def _collect_list_items(lines: list[str], i: int, marker_re) -> tuple[list[str], int]:
    """收集列表项及其（缩进或懒）续行，续行拼回同一项。"""
    items: list[list[str]] = []
    while i < len(lines):
        cs = lines[i].strip()
        if not cs:
            break
        if marker_re.match(cs):
            items.append([marker_re.sub("", cs)])
            i += 1
            continue
        if (cs == "<!-- COVER -->" or cs.startswith("|")
                or _CODE_FENCE_RE.match(cs) or _HEADING_RE.match(cs)
                or cs.startswith(">") or _BULLET_RE.match(cs)
                or _ORDERED_RE.match(cs) or _HR_RE.match(cs) or _IMAGE_RE.match(cs)):
            break
        items[-1].append(cs)
        i += 1
    return [_join_lines(it) for it in items], i


def parse_blocks(md: str) -> list[tuple]:
    """把 Markdown 拆成块。块类型：
    ('heading', (level, text)) ('table', [rows]) ('code', (lang, text))
    ('hr', None) ('quote', text) ('bullet', [items]) ('ordered', [items])
    ('para', text) ('cover', None)
    """
    lines = md.split("\n")
    blocks: list[tuple] = []
    i = 0
    while i < len(lines):
        line = lines[i].rstrip()
        stripped = line.strip()
        if stripped == "<!-- COVER -->":
            blocks.append(("cover", None))
            i += 1
            continue
        if not stripped:
            i += 1
            continue

        # 表格：连续以 | 开头的行，且第二行为分隔行
        if stripped.startswith("|") and i + 1 < len(lines) and _is_table_sep(lines[i + 1]):
            rows = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(lines[i].strip())
                i += 1
            blocks.append(("table", rows))
            continue

        # 围栏代码块（mermaid 等）
        m = _CODE_FENCE_RE.match(stripped)
        if m:
            lang = stripped[len(m.group(1)):].strip()
            code_lines = []
            i += 1
            while i < len(lines) and not _CODE_FENCE_RE.match(lines[i].strip()):
                code_lines.append(lines[i].rstrip())
                i += 1
            i += 1  # 结束围栏
            blocks.append(("code", (lang, "\n".join(code_lines))))
            continue

        # 标题
        m = _HEADING_RE.match(stripped)
        if m:
            blocks.append(("heading", (len(m.group(1)), m.group(2).strip())))
            i += 1
            continue

        # 分隔线
        if _HR_RE.match(stripped):
            blocks.append(("hr", None))
            i += 1
            continue

        # 引用块
        if stripped.startswith(">"):
            q_lines = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                q_lines.append(lines[i].strip().lstrip(">").strip())
                i += 1
            blocks.append(("quote", _join_lines(q_lines)))
            continue

        # 无序列表
        if _BULLET_RE.match(stripped):
            items, i = _collect_list_items(lines, i, _BULLET_RE)
            blocks.append(("bullet", items))
            continue

        # 有序列表
        if _ORDERED_RE.match(stripped):
            items, i = _collect_list_items(lines, i, _ORDERED_RE)
            blocks.append(("ordered", items))
            continue

        # 独立行图片
        m = _IMAGE_RE.match(stripped)
        if m:
            blocks.append(("image", (m.group(2), m.group(1))))
            i += 1
            continue

        # 文本树状图：每行独立成段
        if _TREE_RE.match(stripped):
            blocks.append(("para", stripped))
            i += 1
            continue

        # 普通段落
        para_lines = [stripped]
        i += 1
        while i < len(lines):
            nxt = lines[i].strip()
            if not nxt:
                break
            if (nxt == "<!-- COVER -->" or nxt.startswith("|")
                    or _CODE_FENCE_RE.match(nxt) or _HEADING_RE.match(nxt)
                    or nxt.startswith(">") or _BULLET_RE.match(nxt)
                    or _ORDERED_RE.match(nxt) or _HR_RE.match(nxt)
                    or _IMAGE_RE.match(nxt) or _TREE_RE.match(nxt)):
                break
            para_lines.append(nxt)
            i += 1
        blocks.append(("para", _join_lines(para_lines)))

    return blocks


# ---------------------------------------------------------------------------
# 内联 Markdown 解析（供 docx 使用）
# ---------------------------------------------------------------------------

_INLINE_TOKEN_RE = re.compile(
    r"(\*\*.+?\*\*|`[^`]+?`|\[[^\]]+\]\([^)]+\)|~~.+?~~|\*[^*]+\*)"
)


def add_inline_text(paragraph, text: str, *, bold_all: bool = False):
    """把内联 Markdown（加粗/代码/链接/斜体）逐段写进 docx 段落。
    兼容报告渲染器中插入的 <sub>（核查备注）HTML 标签。
    """
    # 预处理：<sub>…</sub> 拆成单独 run（小号、灰色）
    from docx.shared import Pt
    pos = 0
    for m in re.finditer(r"<sub>(.*?)</sub>", text):
        seg = text[pos:m.start()]
        if seg:
            _add_inline_segment(paragraph, seg, bold_all=bold_all)
        note_run = paragraph.add_run(m.group(1))
        note_run.font.size = Pt(7.5)  # 核查备注角标：小号灰字
        note_run.font.color.rgb = _RGB(0x88, 0x88, 0x88)
        pos = m.end()
    seg = text[pos:]
    if seg:
        _add_inline_segment(paragraph, seg, bold_all=bold_all)


def _add_inline_segment(paragraph, text: str, *, bold_all: bool = False):
    for token in _INLINE_TOKEN_RE.split(text):
        if not token:
            continue
        if token.startswith("**") and token.endswith("**"):
            r = paragraph.add_run(token[2:-2])
            r.bold = True
        elif token.startswith("`") and token.endswith("`"):
            r = paragraph.add_run(token[1:-1])
            r.font.name = "Courier New"
        elif token.startswith("[") and "](" in token:
            m = re.match(r"\[([^\]]+)\]\(([^)]+)\)", token)
            if m:
                _add_hyperlink(paragraph, m.group(2), m.group(1))
        elif token.startswith("~~") and token.endswith("~~"):
            r = paragraph.add_run(token[2:-2])
            r.font.strike = True
        elif token.startswith("*") and token.endswith("*") and len(token) > 2:
            r = paragraph.add_run(token[1:-1])
            r.italic = True
        else:
            text_only = re.sub(r"[*_`]", "", token)
            if text_only:
                r = paragraph.add_run(text_only)
                if bold_all:
                    r.bold = True


def _add_hyperlink(paragraph, url: str, text: str):
    """在 docx 段落中插入可点击超链接（python-docx 无内建 API，走 oxml）。"""
    from docx.oxml.ns import qn
    from docx.oxml import OxmlElement
    from docx.opc.constants import RELATIONSHIP_TYPE as RT

    part = paragraph.part
    r_id = part.relate_to(url, RT.HYPERLINK, is_external=True)
    hyperlink = OxmlElement("w:hyperlink")
    hyperlink.set(qn("r:id"), r_id)
    run = OxmlElement("w:r")
    rpr = OxmlElement("w:rPr")
    color = OxmlElement("w:color")
    color.set(qn("w:val"), "1F4E79")
    rpr.append(color)
    underline = OxmlElement("w:u")
    underline.set(qn("w:val"), "single")
    rpr.append(underline)
    run.append(rpr)
    t = OxmlElement("w:t")
    t.text = text
    run.append(t)
    hyperlink.append(run)
    paragraph._p.append(hyperlink)


def _RGB(r, g, b):
    from docx.shared import RGBColor
    return RGBColor(r, g, b)


# ---------------------------------------------------------------------------
# Word 导出
# ---------------------------------------------------------------------------

_WORD_FONT_EAST = "PingFang SC"
_WORD_FONT_ASCII = "Arial"
_ACCENT_HEX = "174D8C"
_HEAD_HEX = "172B4D"


def _setup_docx(doc):
    """页面尺寸、页边距、Normal/标题样式（对齐参考版式：22/16/13pt，深蓝灰配色）。"""
    from docx.oxml.ns import qn
    from docx.shared import Cm, Pt, RGBColor

    sec = doc.sections[0]
    sec.page_width, sec.page_height = Cm(21.0), Cm(29.7)
    sec.top_margin, sec.bottom_margin = Cm(2.2), Cm(2.0)
    sec.left_margin = sec.right_margin = Cm(1.8)

    normal = doc.styles["Normal"]
    normal.font.name = _WORD_FONT_ASCII
    normal.font.size = Pt(10.5)
    normal.font.color.rgb = RGBColor(0x20, 0x25, 0x2B)
    normal.element.get_or_add_rPr().get_or_add_rFonts().set(qn("w:eastAsia"), _WORD_FONT_EAST)
    pf = normal.paragraph_format
    pf.line_spacing = 1.5
    pf.space_after = Pt(5)
    pf.space_before = Pt(0)

    for lvl, size, color, before in [(1, 22, _HEAD_HEX, 0), (2, 16, _ACCENT_HEX, 16),
                                     (3, 13, "2E5F91", 10), (4, 11, _HEAD_HEX, 8)]:
        st = doc.styles[f"Heading {lvl}"]
        st.font.name = _WORD_FONT_ASCII
        st.font.size = Pt(size)
        st.font.bold = True
        st.font.color.rgb = RGBColor.from_string(color)
        st.element.get_or_add_rPr().get_or_add_rFonts().set(qn("w:eastAsia"), _WORD_FONT_EAST)
        st.paragraph_format.space_before = Pt(before)
        st.paragraph_format.space_after = Pt(6)
        st.paragraph_format.keep_with_next = True
        st.paragraph_format.line_spacing = 1.25


def _add_left_bar(paragraph, color: str = _ACCENT_HEX, size: int = 18):
    """给标题段落加左侧强调竖条（模仿 PDF 的 border-left）。"""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    p_pr = paragraph._p.get_or_add_pPr()
    bdr = OxmlElement("w:pBdr")
    left = OxmlElement("w:left")
    left.set(qn("w:val"), "single")
    left.set(qn("w:sz"), str(size))
    left.set(qn("w:space"), "6")
    left.set(qn("w:color"), color)
    bdr.append(left)
    p_pr.append(bdr)


def _add_bottom_rule(paragraph, color: str, size: int = 8):
    """主标题下的蓝色细分隔线（对应 PDF 的 h1 border-bottom）。"""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    p_pr = paragraph._p.get_or_add_pPr()
    bdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), str(size))
    bottom.set(qn("w:space"), "6")
    bottom.set(qn("w:color"), color)
    bdr.append(bottom)
    p_pr.append(bdr)


def _add_toc_field(doc):
    """插入 Word 原生目录域（打开/更新域后自动生成带页码的目录）。"""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Pt

    par = doc.add_paragraph()
    run = par.add_run()
    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = r'TOC \o "1-2" \h \z \u'
    sep = OxmlElement("w:fldChar")
    sep.set(qn("w:fldCharType"), "separate")
    placeholder = OxmlElement("w:t")
    placeholder.text = "（目录：在 Word / WPS 中右键选择“更新域”生成页码）"
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    for el in (begin, instr, sep, placeholder, end):
        run._r.append(el)
    for r in par.runs:
        r.font.size = Pt(10)
        r.font.color.rgb = _RGB(0x33, 0x33, 0x33)

    # 打开文档时提示更新域，确保目录页码即时生成
    settings = doc.settings.element
    if settings.find(qn("w:updateFields")) is None:
        upd = OxmlElement("w:updateFields")
        upd.set(qn("w:val"), "true")
        settings.append(upd)


def _add_header_footer(doc, title: str):
    """页眉留空（模板要求无页眉）；页脚居中：第 X 页 / 共 Y 页（灰色 8pt）。"""
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Pt

    sec = doc.sections[0]
    head = sec.header.paragraphs[0]
    head.text = ""

    foot = sec.footer.paragraphs[0]
    foot.alignment = WD_ALIGN_PARAGRAPH.CENTER
    foot.paragraph_format.space_before = Pt(0)
    foot.paragraph_format.space_after = Pt(0)

    def _field(par, code: str):
        r1 = par.add_run()
        b = OxmlElement("w:fldChar")
        b.set(qn("w:fldCharType"), "begin")
        r1._r.append(b)
        r2 = par.add_run()
        it = OxmlElement("w:instrText")
        it.set(qn("xml:space"), "preserve")
        it.text = code
        r2._r.append(it)
        r3 = par.add_run()
        e = OxmlElement("w:fldChar")
        e.set(qn("w:fldCharType"), "end")
        r3._r.append(e)
        for rr in (r1, r2, r3):
            rr.font.size = Pt(8)
            rr.font.color.rgb = _RGB(0x7A, 0x84, 0x91)

    pre = foot.add_run("第 ")
    _field(foot, " PAGE ")
    mid = foot.add_run(" 页 / 共 ")
    _field(foot, " NUMPAGES ")
    suf = foot.add_run(" 页")
    for r2 in (pre, mid, suf):
        r2.font.size = Pt(8)
        r2.font.color.rgb = _RGB(0x7A, 0x84, 0x91)


def _add_cover(doc, title: str, meta: dict, date_str: str, subtitle: str = ""):
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt

    for _ in range(5):
        doc.add_paragraph()
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = p.add_run(title)
    r.bold = True
    r.font.size = Pt(26)
    r.font.color.rgb = _RGB(0x1B, 0x3A, 0x5C)

    if subtitle:
        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = p.add_run(subtitle)
        r.font.size = Pt(12)
        r.font.color.rgb = _RGB(0x5A, 0x6A, 0x7D)

    doc.add_paragraph()
    for label, key in [("报告编号", "report_no"), ("编制单位", "org"),
                       ("审核状态", "status"), ("成文日期", "generated_at")]:
        val = meta.get(key) or (date_str if key == "generated_at" else "")
        if not val:
            continue
        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        r = p.add_run(f"{label}：{val}")
        r.font.size = Pt(12)
    for _ in range(6):
        doc.add_paragraph()
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    r = p.add_run("仅供研究参考，不构成投资或经营决策依据")
    r.font.size = Pt(9)
    r.font.color.rgb = _RGB(0x9A, 0xA4, 0xB2)


def _style_quote_paragraph(p) -> None:
    """引用块：浅灰底 + 左侧竖线（对应 PDF 的 blockquote 样式）。"""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    p_pr = p._p.get_or_add_pPr()
    p_bdr = OxmlElement("w:pBdr")
    left = OxmlElement("w:left")
    left.set(qn("w:val"), "single")
    left.set(qn("w:sz"), "18")
    left.set(qn("w:space"), "8")
    left.set(qn("w:color"), "A9BDD6")
    p_bdr.append(left)
    p_pr.append(p_bdr)
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), "F4F7FB")
    p_pr.append(shd)


def _add_lead_box_docx(doc, items: list[str]) -> None:
    """报告头元数据：无边框单元格 + 浅蓝底纹摘要框。"""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Cm, Pt

    table = doc.add_table(rows=1, cols=1)
    table.autofit = False
    cell = table.cell(0, 0)
    cell.width = Cm(17.2)
    _shade_cell(cell, "EAF2FB")
    tbl_pr = table._tbl.tblPr
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        el = OxmlElement(f"w:{edge}")
        el.set(qn("w:val"), "nil")
        borders.append(el)
    tbl_pr.append(borders)

    first = True
    for item in items:
        p = cell.paragraphs[0] if first else cell.add_paragraph()
        first = False
        p.paragraph_format.space_after = Pt(1.5)
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.line_spacing = 1.35
        bold, _, rest = item.partition("：")
        r = p.add_run(f"{bold}：")
        r.bold = True
        r.font.size = Pt(9.6)
        r.font.color.rgb = _RGB(0x1F, 0x38, 0x64)
        r2 = p.add_run(rest)
        r2.font.size = Pt(9.6)
        r2.font.color.rgb = _RGB(0x1F, 0x38, 0x64)
    sp = doc.add_paragraph()
    sp.paragraph_format.space_after = Pt(2)


def md_to_docx(md: str, out_path: str, meta: dict | None = None) -> str:
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Cm, Pt

    meta = meta or {}
    doc = Document()
    _setup_docx(doc)

    blocks = parse_blocks(_split_adjacent_tables(
        _split_inline_table_headers(_strip_overview_numbering(
            _ensure_heading_blank_lines(md)))))
    # 目录条目合并为双列表格块，避免 9 章目录把前置页撑到下一页
    merged_blocks = []
    k = 0
    while k < len(blocks):
        kind, payload = blocks[k]
        if (kind == "heading"
                and _strip_md_markup(payload[1]).strip() == "目录"
                and k + 1 < len(blocks) and blocks[k + 1][0] == "bullet"):
            merged_blocks.append((kind, payload))
            merged_blocks.append(("tocfield", None))
            k += 2
            continue
        merged_blocks.append((kind, payload))
        k += 1
    blocks = merged_blocks
    has_cover = any(kind == "cover" for kind, _ in blocks)
    use_cover = meta.get("cover", False) or has_cover
    title = _extract_title(md)
    subtitle = _extract_meta_line(md, "事件名称")
    table_sections = {_strip_md_markup(t).strip() for t in _sections_with_tables(md)}
    _add_header_footer(doc, title)

    # 标题下的 **标签**：值 元数据块单独抽出来，渲染成浅蓝摘要框（与 PDF 一致）
    meta_items: list[str] = []
    h1_idx = next((i for i, (k, p) in enumerate(blocks)
                   if k == "heading" and p[0] == 1), None)
    if h1_idx is not None:
        j = h1_idx + 1
        while (j < len(blocks) and blocks[j][0] == "para"
               and re.search(r"\*\*[^*]+\*\*\s*[：:]", blocks[j][1])):
            for part in re.split(r"(?=\*\*[^*]+\*\*\s*[：:])", blocks[j][1]):
                part = part.strip()
                if part and re.match(r"\*\*[^*]+\*\*\s*[：:]", part):
                    meta_items.append(_strip_md_markup(part))
            j += 1
        del blocks[h1_idx + 1:j]

    if use_cover:
        _add_cover(doc, title, meta, datetime.now().strftime("%Y-%m-%d"), subtitle)
        doc.add_page_break()
    skip_first_h1 = use_cover
    lead_done = False
    in_toc = False
    in_disclaimer = False  # 文末免责声明：小字条款，压缩行距避免单独溢到新页
    h2_count = 0
    h3_count = 0

    for kind, payload in blocks:
        if kind == "cover":
            continue
        if kind == "heading":
            level, text = payload
            if skip_first_h1 and level == 1:
                skip_first_h1 = False
                continue
            orig_text = _strip_md_markup(text).strip()
            in_toc = orig_text == "目录"
            in_disclaimer = level == 2 and orig_text in ("分析边界与免责声明", "免责声明")
            need_break = False
            if level == 2:
                if _is_unnumbered_title(orig_text):
                    h3_count = 0
                    text = orig_text
                else:
                    h2_count += 1
                    h3_count = 0
                    # 仅正文首章另起一页；其余章节连续排版（模板：章节顺接不分页）
                    need_break = h2_count == 1
                    text = (orig_text if _is_already_numbered(orig_text)
                            else f"{_cn_index(h2_count)}、{orig_text}")
            elif level == 3:
                h3_count += 1
                text = (orig_text if _is_already_numbered(orig_text)
                        else f"（{_cn_index(h3_count)}）{orig_text}")
            else:
                text = orig_text
            heading = doc.add_heading(text, level=min(level, 3))
            if need_break:
                heading.paragraph_format.page_break_before = True
            if level == 1:
                _add_bottom_rule(heading, "1267B1", 12)
            if level == 1 and meta_items and not lead_done:
                _add_lead_box_docx(doc, meta_items)
                lead_done = True
        elif kind == "para":
            p = doc.add_paragraph()
            add_inline_text(p, payload)
        elif kind == "tocfield":
            _add_toc_field(doc)
        elif kind == "bullet":
            for item in payload:
                p = doc.add_paragraph(style="List Bullet")
                if in_toc:  # 目录条目用纯文本，不做成超链接
                    p.add_run(_strip_md_markup(item))
                else:
                    add_inline_text(p, item)
                    if in_disclaimer:
                        p.paragraph_format.space_before = Pt(0)
                        p.paragraph_format.space_after = Pt(1)
                        for r in p.runs:
                            r.font.size = Pt(9)
        elif kind == "ordered":
            for item in payload:
                p = doc.add_paragraph(style="List Number")
                add_inline_text(p, item)
        elif kind == "quote":
            p = doc.add_paragraph()
            _style_quote_paragraph(p)
            p.paragraph_format.left_indent = Pt(14)
            p.paragraph_format.space_before = Pt(4)
            p.paragraph_format.space_after = Pt(8)
            add_inline_text(p, payload, bold_all=False)
            for r in p.runs:
                r.font.size = Pt(9.8)
                r.font.color.rgb = _RGB(0x44, 0x50, 0x5F)
        elif kind == "code":
            lang, code = payload
            if lang.lower().startswith("mermaid"):
                p = doc.add_paragraph()
                r = p.add_run("（流程图：需在支持 Mermaid 的渲染器中查看）")
                r.italic = True
                r.font.color.rgb = _RGB(0x88, 0x88, 0x88)
            else:
                p = doc.add_paragraph()
                p.paragraph_format.left_indent = Pt(18)
                for ln in code.split("\n"):
                    r = p.add_run(ln)
                    r.font.name = "Courier New"
                p.add_run("")
        elif kind == "table":
            _add_docx_table(doc, payload)
        elif kind == "image":
            src, alt = payload
            try:
                from docx.shared import Cm
                doc.add_picture(src, width=Cm(15))
            except Exception as e:  # noqa: BLE001 - 图片缺失/损坏不阻断导出
                p = doc.add_paragraph()
                r = p.add_run(f"（图片无法加载：{alt or src}）")
                r.italic = True
                r.font.color.rgb = _RGB(0x88, 0x88, 0x88)
                logger.warning("docx image skipped (%s): %s", src, e)
        elif kind == "hr":
            pass
        else:
            pass

    doc.save(out_path)
    logger.info("docx saved: %s", out_path)
    return out_path


def _strip_md_markup(text: str) -> str:
    text = re.sub(r"<sub>.*?</sub>", "", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    return re.sub(r"[*_`#]", "", text)


def _is_separator_row(row: list[str]) -> bool:
    return all(not re.search(r"[^:\-\s]", c) for c in row if c != "")


def _shade_cell(cell, hex_color: str):
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    tc_pr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), hex_color)
    tc_pr.append(shd)


def _set_repeat_table_header(row):
    """表格跨页时重复表头行。"""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    tr_pr = row._tr.get_or_add_trPr()
    tbl_header = OxmlElement("w:tblHeader")
    tbl_header.set(qn("w:val"), "true")
    tr_pr.append(tbl_header)


def _setup_docx_table(table, widths: list[int], total_dxa: int = 9800):
    """固定布局、细浅灰边框、单元格边距（对齐参考模板表格版式）。"""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    tbl_pr = table._tbl.tblPr
    for tag in ("w:tblW", "w:tblLayout", "w:tblBorders", "w:tblCellMar"):
        old = tbl_pr.find(qn(tag))
        if old is not None:
            tbl_pr.remove(old)
    tbl_w = OxmlElement("w:tblW")
    tbl_w.set(qn("w:w"), str(total_dxa))
    tbl_w.set(qn("w:type"), "dxa")
    tbl_pr.append(tbl_w)
    layout = OxmlElement("w:tblLayout")
    layout.set(qn("w:type"), "fixed")
    tbl_pr.append(layout)
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        el = OxmlElement(f"w:{edge}")
        el.set(qn("w:val"), "single")
        el.set(qn("w:sz"), "4")
        el.set(qn("w:space"), "0")
        el.set(qn("w:color"), "CBD5DF")
        borders.append(el)
    tbl_pr.append(borders)
    margins = OxmlElement("w:tblCellMar")
    for edge, val in (("top", 60), ("left", 90), ("bottom", 60), ("right", 90)):
        el = OxmlElement(f"w:{edge}")
        el.set(qn("w:w"), str(val))
        el.set(qn("w:type"), "dxa")
        margins.append(el)
    tbl_pr.append(margins)
    table.autofit = False
    from docx.shared import Twips

    for ci, pct in enumerate(widths):
        # 必须用 Twips 包一层：直接赋 int 会被当成 EMU，列宽缩到几百分之一、列被压成缝
        w = Twips(int(total_dxa * pct / 100))
        table.columns[ci].width = w
        # 同时写 tcW：部分渲染器（预览器/在线转换）只认单元格宽度
        for row in table.rows:
            row.cells[ci].width = w


def _add_docx_table(doc, rows: list[str]):
    from docx.enum.table import WD_ALIGN_VERTICAL
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt

    cells = []
    for row in rows:
        cells.append([c.strip() for c in row.strip().strip("|").split("|")])
    data_cells = [r for r in cells if not _is_separator_row(r)]
    if not data_cells:
        return
    ncols = len(data_cells[0])
    norm_rows = []
    for row in data_cells:
        row = list(row[:ncols]) if len(row) >= ncols else list(row) + [""] * (ncols - len(row))
        norm_rows.append(row)
    table = doc.add_table(rows=len(norm_rows), cols=ncols)
    table.style = "Table Grid"
    widths = (_content_widths(norm_rows, ncols)
              or _COL_WIDTHS.get(ncols) or [int(100 / max(ncols, 1))] * ncols)
    _setup_docx_table(table, widths)
    for ri, row in enumerate(norm_rows):
        for ci in range(ncols):
            cell = table.cell(ri, ci)
            cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
            cell.paragraphs[0].text = ""
            add_inline_text(cell.paragraphs[0], row[ci])
            for p in cell.paragraphs:
                p.paragraph_format.space_after = Pt(1.5)
                p.paragraph_format.space_before = Pt(1.5)
                p.paragraph_format.line_spacing = 1.15
                p.alignment = WD_ALIGN_PARAGRAPH.LEFT
            for r in cell.paragraphs[0].runs:
                r.font.size = Pt(8.5)
                if ri == 0:
                    r.bold = True
                    r.font.color.rgb = _RGB(0x17, 0x4D, 0x8C)
            if ri == 0:
                _shade_cell(cell, "EAF2FB")
            elif ri % 2 == 0:
                _shade_cell(cell, "F7F9FC")
    _set_repeat_table_header(table.rows[0])
    doc.add_paragraph()


# ---------------------------------------------------------------------------
# PDF 导出
# ---------------------------------------------------------------------------

_CJK_FONT_CANDIDATES = [
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/System/Library/Fonts/Supplemental/Songti.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
]


def _cjk_font_candidates() -> list[str]:
    """中文字体候选：Windows 系统 TrueType + 包内捆绑 STHeitiMedium（glyf 子集化）
    + macOS 系统 .ttf + 用户目录字体。

    注意：①CFF(PostScript) 轮廓字体（HiraginoSansGB 等）reportlab 无法解析直接崩；
    ②冻结态下 xhtml2pdf 资源策略禁止读应用目录外的文件（含 /System 字体）——
    所以包内必须自带一份 glyf 字体（assets/STHeitiMedium.ttf）。
    """
    paths: list[str] = []
    if os.name == "nt":
        # Windows 自带 TrueType(glyf) 中文字体
        paths += [r"C:\Windows\Fonts\simhei.ttf",       # 黑体
                  r"C:\Windows\Fonts\simkai.ttf",       # 楷体
                  r"C:\Windows\Fonts\simfang.ttf"]      # 仿宋
    # 包内捆绑字体（冻结态唯一不受 xhtml2pdf 资源策略拦截的中文字体）
    try:
        from zstp_app.resources import resource_path
        paths.append(str(resource_path("assets/STHeitiMedium.ttf")))
    except ImportError:
        pass
    paths.append(str(Path(__file__).parent / "assets" / "STHeitiMedium.ttf"))  # 开发态
    paths.append(str(Path.home() / ".zstp" / "assets" / "PingFangSC-Regular.ttf"))
    paths.extend(_CJK_FONT_CANDIDATES)                   # macOS 系统 .ttf（Arial Unicode 等）
    return paths


def _is_glyf_font(path: str) -> bool:
    """TrueType(glyf) 轮廓才被 reportlab 支持；CFF 字体返回 False。"""
    try:
        from fontTools.ttLib import TTFont
        with TTFont(path, fontNumber=0, lazy=True) as f:
            return "glyf" in f and "CFF " not in f
    except Exception:  # noqa: BLE001 - 无法解析的一律不用
        return False

# PingFang.ttc 提取出的 TTF 缓存（xhtml2pdf 不认 ttc，fontTools 可解包）。
# 冻结态：优先用包内捆绑字体，其次缓存到用户目录（包内目录不可长期写）。
def _pingfang_ttf_cache() -> Path:
    try:
        from zstp_app.resources import is_frozen, resource_path
        if is_frozen():
            bundled = resource_path("assets/PingFangSC-Regular.ttf")
            if bundled.exists():
                return bundled
            return Path.home() / ".zstp" / "assets" / "PingFangSC-Regular.ttf"
    except ImportError:
        pass
    return Path(__file__).parent / "assets" / "PingFangSC-Regular.ttf"


def _extract_pingfang_sc() -> str:
    """从 macOS PingFang.ttc 提取 SC Regular 子字体为 TTF（缓存一次复用）。"""
    cache = _pingfang_ttf_cache()
    if cache.exists():
        return str(cache)
    src = Path("/System/Library/Fonts/PingFang.ttc")
    if not src.exists():
        return ""
    try:
        from fontTools.ttLib import TTCollection
        for f in TTCollection(str(src)).fonts:
            name = f["name"].getDebugName(4) or ""
            if "PingFang SC" in name and "Regular" in name:
                cache.parent.mkdir(parents=True, exist_ok=True)
                f.save(str(cache))
                return str(cache)
    except Exception as e:  # noqa: BLE001 - 提取失败静默回退
        logger.warning("PingFang SC 提取失败: %s", e)
    return ""


def _find_cjk_font() -> str:
    """优先 PingFang SC（渲染质量最好），其次现成 TTF；CFF 轮廓字体一律跳过。"""
    cand = _extract_pingfang_sc()
    if cand and _is_glyf_font(cand):
        return cand
    return next(
        (p for p in _cjk_font_candidates() if Path(p).exists() and _is_glyf_font(p)), "")


_CSS = """
body { font-family: ZSTPCJK, sans-serif; font-size: 10.5pt; line-height: 1.7;
       color: #20252B; -pdf-word-wrap: normal; }
p { margin: 0 0 6pt 0; text-align: left; }
h1 { font-size: 22pt; color: #172B4D; text-align: left; line-height: 1.35;
     margin: 0 0 10pt 0; padding: 0 0 7pt 0;
     border-bottom: 1.4pt solid #1267B1; }
h2 { font-size: 16pt; color: #174D8C; margin: 18pt 0 8pt 0; padding: 0;
     page-break-after: avoid; -pdf-keep-with-next: true; }
/* h3 keep-with-next 会让紧跟的整张表变成不可分页的原子块：
   表格只要不是一次放得下就整张推到下一页，页面底部留下半页空白。
   这里只保留 page-break-after: avoid，表格按行跨页（thead 自动重复）。 */
h3 { font-size: 13pt; color: #2E5F91; margin: 12pt 0 5pt 0; page-break-after: avoid; }
/* 标题后面紧接表格时关掉 keep-with-next（见 _flat_headings_before_tables）：
   否则标题与整张表被当成不可分组的原子块，表格放不下就整张推页，留下半页空白。 */
h2.flat, h3.flat { -pdf-keep-with-next: false; }
h2.sticky, h3.sticky { -pdf-keep-with-next: true; }
h4 { font-size: 11pt; color: #172B4D; margin: 9pt 0 4pt 0; page-break-after: avoid; }
strong, b { color: #172B4D; }
.leadbox { background-color: #EAF2FB; padding: 8pt 11pt; margin: 4pt 0 16pt 0;
           color: #174D8C; font-size: 9.6pt; }
.leadbox p { margin: 0; padding: 0; text-align: left; line-height: 1.75; }
table { border-collapse: collapse; width: 100%; margin: 8pt 0 12pt 0; }
/* 参考来源表行数多：按 8pt 下限排，压缩附录高度，避免文末条款被挤到新页 */
.app-src th, .app-src td { font-size: 8pt; padding: 2.5pt 4pt; }
thead { display: table-header-group; }
tr { page-break-inside: avoid; }
th { background-color: #EAF2FB; color: #174D8C; font-weight: bold;
     border: 0.5pt solid #D6DEE8; padding: 4pt 5pt; font-size: 8.5pt; text-align: left; }
td { border: 0.5pt solid #D6DEE8; padding: 3.5pt 5pt; font-size: 8.5pt;
     line-height: 1.55; text-align: left; }
th, td { word-wrap: normal; -pdf-word-wrap: normal; }
blockquote { background-color: #F7F9FC; border-left: 2.5pt solid #A9C1DC; color: #44505F;
             padding: 7pt 10pt; margin: 8pt 0; font-size: 9.8pt; }
ul, ol { margin: 4pt 0 8pt 22pt; padding: 0; }
li { margin: 3pt 0; line-height: 1.7; text-align: left; padding-left: 2pt; }
/* 文末免责声明是固定小字条款：压小字号收在正文末页，不留半页空白尾页 */
.disclaimer h2 { font-size: 12pt; margin: 9pt 0 2pt 0; }
.disclaimer ul { margin: 2pt 0 0 16pt; padding: 0; }
.disclaimer li { font-size: 9pt; line-height: 1.5; margin: 1pt 0; color: #44505F; }
.disclaimer.tight h2 { font-size: 11pt; margin: 7pt 0 2pt 0; }
.disclaimer.tight ul { margin: 1pt 0 0 14pt; }
.disclaimer.tight li { font-size: 8.5pt; line-height: 1.45; }
.disclaimer.tinier h2 { font-size: 10.5pt; margin: 6pt 0 1pt 0; }
.disclaimer.tinier ul { margin: 0 0 0 12pt; }
.disclaimer.tinier li { font-size: 8pt; line-height: 1.4; }
.toc { font-size: 10pt; }
.toc ul { margin: 1pt 0 3pt 18pt; } .toc li { margin: 0; line-height: 1.4; }
.toc a { color: #333333; text-decoration: none; }
.toc-table { width: 100%; margin: 2pt 0 4pt 4pt; }
.toc-table td.toc-cell { width: 50%; border: none; padding: 1pt 6pt 1pt 0;
                         font-size: 10pt; line-height: 1.5; vertical-align: top; }
.toc-table td.toc-cell a { color: #333333; text-decoration: none; }
code { font-family: 'Courier New', monospace; font-size: 8.5pt; }
hr { border: none; border-top: 1.2pt solid #2E6DB4; margin: 10pt 0 12pt 0; }
a { color: #1267B1; text-decoration: underline; }
img { max-width: 95%; }
.cover { text-align: center; }
.cover h1 { border: none; font-size: 25pt; color: #172B4D; margin-top: 150pt; text-align: center; }
.cover .subtitle { font-size: 12pt; color: #5A6A7D; margin: 10pt 0 0 0; text-align: center; }
.cover .rule { border-top: 2.5pt solid #2E6DB4; width: 55%; margin: 14pt auto 0 auto; height: 1pt; }
.cover .metabox { margin-top: 55pt; font-size: 11pt; color: #333333; }
.cover .metabox p { margin: 6pt 0; text-align: center; }
.cover .foot { margin-top: 260pt; font-size: 8.5pt; color: #9AA4B2; text-align: center; }
"""

_CN_NUM = "一二三四五六七八九十"


def _cn_index(i: int) -> str:
    """1→一，11→十一。"""
    if i <= 10:
        return _CN_NUM[i - 1]
    if i < 20:
        return "十" + _CN_NUM[i - 11]
    return str(i)


_UNNUMBERED_PREFIXES = ("一页执行摘要", "执行摘要", "舆情速览", "目录", "参考来源",
                        "精简证据说明", "发布门禁记录", "自动审核记录", "免责声明",
                        "分析边界与免责声明", "其他参考资料")

# 标题已自带中文序号（模型按模板写了"（一）"或"一、"），导出时不得再叠加
_CN_PREFIX_RE = re.compile(
    r"^\s*(?:（[一二三四五六七八九十]+）|\([一二三四五六七八九十]+\)|"
    r"[一二三四五六七八九十]+、|第[一二三四五六七八九十\d]+[章节])")
# "商机方向 N：…" 自带编号，属模板固定写法，导出时不得再套（一）（二）
_ACTION_CARD_RE = re.compile(r"^\s*商机方向\s*\d+")


def _is_already_numbered(text: str) -> bool:
    return bool(_CN_PREFIX_RE.match(text) or _ACTION_CARD_RE.match(text))


def _is_unnumbered_title(title: str) -> bool:
    t = _strip_md_markup(title).strip()
    return any(t.startswith(p) for p in _UNNUMBERED_PREFIXES)


def _first_numbered_section(md: str) -> str:
    """正文第一个编号章节标题（用于正文另起一页，前置内容不与正文混排）。"""
    for ln in md.split("\n"):
        if ln.startswith("## "):
            t = _strip_md_markup(ln[3:]).strip()
            if not _is_unnumbered_title(t):
                return t
    return ""


_FLAT_HEADING_RE = re.compile(r"<(h[23])>(.*?)</\1>(\s*)(<table\b)")


def _flat_headings_before_tables(html: str) -> str:
    """标题直接后接表格时加 class="flat"，关掉 keep-with-next 让表格能按行跨页。

    xhtml2pdf 的 -pdf-keep-with-next 会把标题与紧随的整张表并成一个不可分块，
    表格只要不是一次放得下就整张推到下一页，页面底部留下半页空白（实测 36%–62%）。
    """
    return _FLAT_HEADING_RE.sub(r'<\1 class="flat">\2</\1>\3\4', html)


try:
    import fitz  # PyMuPDF：PDF 末页留白/孤悬标题排版优化
except ImportError:  # 缺失时优雅降级：排版微调功能关闭，导出不受影响
    fitz = None

_DISCLAIMER_HTML_RE = re.compile(
    r"(<h2>(?:分析边界与免责声明|免责声明)</h2>\s*<ul>.*?</ul>)", re.S)


def _wrap_disclaimer(html: str) -> str:
    """免责声明包一层 .disclaimer（小字号），避免它整块溢到新页留下大尾巴空白页。"""
    return _DISCLAIMER_HTML_RE.sub(r'<div class="disclaimer">\1</div>', html)


def _set_disclaimer_class(html: str, cls: str) -> str:
    """给文末条款换更紧凑的样式类（tight/tinier），用于末页留白过大时收缩重排。"""
    return html.replace('<div class="disclaimer">', f'<div class="disclaimer {cls}">', 1)


def _tail_blank_ratio(pdf_bytes: bytes) -> float:
    """末页正文底边以下的留白占比（页码由后处理盖印，模版正文里没有页脚行）。"""
    if fitz is None:
        return 0.5  # 中性值：不触发末页收缩重排
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    page = doc[-1]
    bottoms = [ln["bbox"][3] for b in page.get_text("dict")["blocks"]
               for ln in b.get("lines", [])
               if "".join(s["text"] for s in ln["spans"]).strip()]
    if not bottoms:
        return 1.0
    return 1 - max(bottoms) / page.rect.height


def _orphan_heading_texts(pdf_bytes: bytes, min_size: float = 12.5) -> set[str]:
    """找出"孤零零落在页面最底部"的标题（标题后无正文，表格被推到下一页）。"""
    if fitz is None:
        return set()  # PyMuPDF 缺失：跳过孤悬标题优化
    found: set[str] = set()
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    for page in doc:
        lines = []
        for b in page.get_text("dict")["blocks"]:
            for ln in b.get("lines", []):
                txt = "".join(s["text"] for s in ln["spans"]).strip()
                if txt:
                    lines.append((ln["bbox"][3], max(s["size"] for s in ln["spans"]), txt))
        lines.sort()
        lines = [x for x in lines if x[0] < page.rect.height - 40]  # 排除页脚
        if lines and lines[-1][1] >= min_size:
            found.add(re.sub(r"\s+", "", lines[-1][2]))
    return found


def _sticky_headings(html: str, texts: set[str]) -> str:
    """把掉在页底的标题改回 sticky（恢复 keep-with-next），让它和后文一起换页。

    不能直接加 page-break-before：强制分页会连锁产生新孤悬标题并留下大块空白，
    恢复 keep-with-next 只影响标题与下一块，稳定得多。
    """
    if not texts:
        return html

    def _sub(m):
        tag, attrs, inner = m.group(1), m.group(2) or "", m.group(3)
        plain = re.sub(r"\s+", "", re.sub(r"<[^>]+>", "", inner))
        if plain not in texts or "sticky" in attrs:
            return m.group(0)
        return f'<{tag} class="sticky">{inner}</{tag}>'

    return re.sub(r'<(h[23])((?:\s+class="[^"]*")?)>(.*?)</\1>', _sub, html)


def _number_headings_html(html: str) -> str:
    """给正文 h2 加“一、二、…”序号，h3 在每个 h2 内加“（一）（二）…”。
    摘要/舆情/目录/参考来源等前后置章节不编号。"""
    state = {"h2": 0, "h3": 0}

    # 必须单遍扫描：分两遍处理 h2/h3 会丢失章节边界，h3 序号跨章累加（曾出现"（28）政策风险"）
    def _num(m):
        tag, inner = m.group(1), m.group(2)
        raw = re.sub(r"<[^>]+>", "", inner)
        if tag == "h2":
            if _is_unnumbered_title(inner):
                state["h3"] = 0
                return m.group(0)
            state["h2"] += 1
            state["h3"] = 0
            if _is_already_numbered(raw):
                return f"<h2>{inner}</h2>"
            return f"<h2>{_cn_index(state['h2'])}、{inner}</h2>"
        state["h3"] += 1
        if _is_already_numbered(raw):
            return f"<h3>{inner}</h3>"
        return f"<h3>（{_cn_index(state['h3'])}）{inner}</h3>"

    return re.sub(r"<(h2|h3)>(.*?)</\1>", _num, html, flags=re.S)


_COL_WIDTHS = {
    2: [24, 76],
    3: [20, 45, 35],
    4: [14, 38, 28, 20],
    5: [9, 36, 16, 9, 30],
    6: [17, 15, 14, 20, 12, 22],
    7: [14, 20, 20, 16, 12, 9, 9],
    8: [12, 11, 15, 12, 11, 13, 9, 17],
}


_STOCK_CODE_RE = re.compile(r"\d{6}\.(?:SH|SZ|BJ)|（\d{6}）|\(\d{6}\)")


def _content_widths(rows: list[list[str]], ncols: int) -> list[int] | None:
    """按内容长度估算列宽：短的"排名/编号"列收窄，长文本列放宽。

    固定列宽会把"开源/价格/Agent 特征"这类长列压到 12%，中文只能逐字竖排，
    表格又高又难读；这里用表头+正文半角宽度的中位数打分（开方压缩差距），
    归一化到 100%。
    """
    if ncols < 2 or not rows:
        return None
    scores: list[float] = []
    for ci in range(ncols):
        vals = [c[ci].strip() for c in rows if ci < len(c) and c[ci].strip()]
        if not vals:
            scores.append(2.0)
            continue
        head = min(_visual_width(vals[0]), 24)
        body = sorted(min(_visual_width(v), 60) for v in vals[1:]) or [head]
        med = body[len(body) // 2]
        score = max(3.0, 0.4 * head + 0.6 * med) ** 0.6
        # 证券代码列（600028.SH）不能被压成 10%，否则代码在 PDF 里被拆成两行
        if any(_STOCK_CODE_RE.search(v) for v in vals):
            score = max(score, 5.2)
        scores.append(score)
    total = sum(scores) or 1.0
    widths = [max(10, round(s * 100 / total)) for s in scores]
    # 表头必须放得下一行：列宽太窄时"主要约束"被手动断行成"主要约/束"，
    # 右边缘还会压到版心外。按断行预算（含 10% 余量）反推最小列宽，从最宽列借。
    for ci in range(ncols):
        head = rows[0][ci].strip() if ci < len(rows[0]) else ""
        units = _visual_width(head)
        need = min(30, int((units * _UNIT_PT / 0.9 + _TABLE_CELL_PAD_PT)
                           / _WRAP_CONTENT_PT * 100) + 1)
        if need > widths[ci]:
            donors = [j for j in range(ncols) if j != ci and widths[j] - need >= 8]
            if donors:
                donor = max(donors, key=lambda j: widths[j])
                take = min(need - widths[ci], widths[donor] - 10)
                widths[ci] += take
                widths[donor] -= take
    diff = 100 - sum(widths)
    order = sorted(range(ncols), key=lambda k: scores[k], reverse=True)
    i = 0
    while diff and i < 400:
        idx = order[i % ncols]
        step = 1 if diff > 0 else -1
        if widths[idx] + step >= 10:
            widths[idx] += step
            diff -= step
        i += 1
    return widths


def _table_rows_html(block: str) -> list[list[str]]:
    """把 HTML 表格块拆成去标签的二维文本（表头行在前）。"""
    rows: list[list[str]] = []
    for rm in re.findall(r"<tr[^>]*>(.*?)</tr>", block, re.S):
        cells = [re.sub(r"<[^>]+>", "", c).strip()
                 for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", rm, re.S)]
        if cells:
            rows.append(cells)
    return rows


def _apply_col_widths(html: str) -> str:
    """按内容给表头 th 写宽度（xhtml2pdf 对 colgroup 支持不稳）。"""
    def _fix(m):
        block = m.group(0)
        ncols = len(re.findall(r"<th[ >]", block))
        heads = [re.sub(r"<[^>]+>", "", h).strip() for h in
                 re.findall(r"<th[^>]*>(.*?)</th>", block, re.S)][:2]
        # 参考来源表：媒体/机构列文字长，按专用列宽排（通用 5 列宽会把该列压得过窄）。
        # 无发布时间数据时该列已删掉（4 列），链接列必须放宽，否则域名/表头被拆成竖排。
        if heads == ["编号", "来源标题"]:
            widths = [8, 34, 28, 10, 20] if ncols >= 5 else [11, 37, 24, 28]
        else:
            widths = _content_widths(_table_rows_html(block), ncols) or _COL_WIDTHS.get(ncols)
        if not widths:
            return block
        if heads == ["编号", "来源标题"]:
            # 参考来源表行数多，字号收到 8pt（版式下限）压缩附录高度，避免文末条款被挤到新页
            block = block.replace("<table>", '<table class="app-src">', 1)
        counter = {"i": 0}

        def _th(mm):
            i = counter["i"]
            counter["i"] += 1
            if i >= len(widths):
                return mm.group(0)
            return f'<th style="width:{widths[i]}%">'

        return re.sub(r"<th>", _th, block, count=ncols)

    return re.sub(r"<table[^>]*>.*?</table>", _fix, html, flags=re.S)


_WRAP_CONTENT_PT = 493.0        # A4 21cm - 左右各 1.8cm 后的正文宽度
_TABLE_CELL_PAD_PT = 12.0       # 单元格 padding + 边框预留
_UNIT_PT = 4.25                 # 8.5pt 字号下半角宽度
_CJK_BREAK_AFTER = set("，。；：、！？）》」』】")


def _visual_width(s: str) -> int:
    return sum(2 if _CJK_CHAR_RE.match(ch) else 1 for ch in s)


_CELL_TOKEN_RE = re.compile(
    r"<[^>]+>|\[\d+\]|[A-Za-z0-9][A-Za-z0-9_%./\-—–+:#@&=?]*|\s+|.", re.S)


def _wrap_cell_inner(inner: str, budget: int) -> str:
    """按半角宽度预算给单元格文本手动断行（ASCII 词/年份/引用编号整体不拆）。

    xhtml2pdf 的 -pdf-word-wrap:CJK 会把 SaaS 拆成 Saa/S、把 2027—2028 拆成 2027—20/28，
    因此在导出前按列宽确定性插入 <br/>，表格单元格改用 normal 包裹模式。
    行内标签（<code> 等）零宽参与累积，避免标签两侧分段各自超宽。
    """
    # 预算再小也要断行：窄列（列宽 <12%）曾因 budget<8 直接跳过，
    # 而 CSS 是 word-wrap:normal，5–6 字的中文标签就整串溢出压到相邻列上。
    if budget < 3 or not inner.strip():
        return inner

    def _split_long(tok: str) -> list[str]:
        """超长 ASCII 词（agent-integration-failure、URL 片段）按 -/_/. 处硬断，
        否则 word-wrap:normal 下整词溢出，叠到相邻列上。"""
        if _visual_width(tok) <= budget:
            return [tok]
        out, cur, last_sep = [], "", -1
        for ch in tok:
            if cur and _visual_width(cur) + _visual_width(ch) > budget:
                if last_sep > 0 and last_sep < len(cur):
                    out.append(cur[:last_sep])
                    cur = cur[last_sep:]
                else:
                    out.append(cur)
                    cur = ""
                last_sep = -1
            cur += ch
            if ch in "-_/.:":
                last_sep = len(cur)
        if cur:
            out.append(cur)
        return out

    parts: list[str] = []
    cur, w = "", 0
    raw_tokens: list[str] = []
    for tok in _CELL_TOKEN_RE.findall(inner):
        if tok.startswith("<") or tok.isspace() or _CJK_CHAR_RE.match(tok[:1] or " "):
            raw_tokens.append(tok)
        else:
            raw_tokens.extend(_split_long(tok))
    for tok in raw_tokens:
        if tok.startswith("<"):
            cur += tok
            continue
        tw = 0 if tok.isspace() else _visual_width(tok)
        if cur.strip() and w + tw > budget:
            # 标点随上一行走（"…模型，" | "具备…"），否则断在标点前再合并回来，
            # 整行会超出列宽、xhtml2pdf 里溢出压到相邻列
            if tok[:1] in _CJK_BREAK_AFTER or tok[:1] in "”’）)】》」』":
                parts.append((cur + tok).rstrip())
                cur, w = "", 0
                continue
            parts.append(cur.rstrip())
            cur, w = "", 0
            if tok.isspace():
                continue
        cur += tok
        w += tw
        if tok[-1:] in _CJK_BREAK_AFTER and w >= budget * 0.55:
            parts.append(cur.rstrip())
            cur, w = "", 0
    if cur.strip():
        parts.append(cur.rstrip())
    # 避头尾：右括号/句读/引用编号不单起一行（仅在并回后不明显超宽时）；
    # 左括号不留在行末，随下一行起排
    def _w(text: str) -> int:
        return _visual_width(re.sub(r"<[^>]+>", "", text))

    merged: list[str] = []
    for part in parts:
        if not merged:
            merged.append(part)
            continue
        prev_w = _w(merged[-1])
        if part[:1] in "）)】》」』，。；：、！？%”’" and prev_w + _w(part) <= budget * 1.25:
            merged[-1] += part
            continue
        if re.fullmatch(r"(?:\[\d+\])+[。.]?", part) and prev_w + _w(part) <= budget * 1.25:
            merged[-1] += part
            continue
        if merged[-1][-1:] in "（(【《「『“‘":
            ch = merged[-1][-1]
            merged[-1] = merged[-1][:-1]
            if not merged[-1].strip():
                merged.pop()
            merged.append(ch + part)
            continue
        merged.append(part)
    return "<br/>".join(merged)


def _wrap_table_cells_html(html: str) -> str:
    """给每个表格单元格按列宽插入 <br/>，防止英文/年份被拆断。"""
    def _fix_table(m):
        block = m.group(0)
        # 单元格内的 <code> 用等宽字体且忽略我们插入的 <br/>，长标识符会溢出压到相邻列；
        # 表格里按普通文本排（标识符本身带连字符，等宽并不更好读）
        block = block.replace("<code>", "").replace("</code>", "")
        th_widths = [float(x) for x in re.findall(r"<th[^>]*width:\s*([\d.]+)%", block)]
        if not th_widths:
            first_row = re.search(r"<tr[^>]*>.*?</tr>", block, re.S)
            ncols = len(re.findall(r"<t[dh][ >]", first_row.group(0))) if first_row else 0
            th_widths = [x for x in (_COL_WIDTHS.get(ncols) or [])]
        if not th_widths:
            return block

        def _fix_row(rm):
            ci = {"i": 0}

            def _fix_cell(cm):
                i = ci["i"]
                ci["i"] += 1
                pct = th_widths[i] if i < len(th_widths) else th_widths[-1]
                # xhtml2pdf 的自动列宽并不严格等于我们写的 th 百分比（长内容列会吃掉别的列），
                # 实际列宽普遍比标称窄 5–15%，断行预算留 10% 余量，否则最后一个字符溢出压到邻列
                budget = int((pct / 100.0 * _WRAP_CONTENT_PT - _TABLE_CELL_PAD_PT) / _UNIT_PT * 0.9)
                return f'<{cm.group(1)}{cm.group(2)}>{_wrap_cell_inner(cm.group(3), budget)}</{cm.group(1)}>'

            return re.sub(r"<(td|th)([^>]*)>(.*?)</\1>", _fix_cell, rm.group(0), flags=re.S)

        return re.sub(r"<tr[^>]*>.*?</tr>", _fix_row, block, flags=re.S)

    return re.sub(r"<table[^>]*>.*?</table>", _fix_table, html, flags=re.S)


def _zebra_tables(html: str) -> str:
    """隔行浅灰底纹（#F7F9FC），表头行不参与。"""
    def _fix_table(m):
        counter = {"i": 0}

        def _fix_row(rm):
            counter["i"] += 1
            row = rm.group(0)
            if counter["i"] % 2 == 0 and "background-color" not in row:
                return row.replace("<tr>", '<tr style="background-color:#F7F9FC">', 1)
            return row

        return re.sub(r"<tr[^>]*>.*?</tr>", _fix_row, m.group(0), flags=re.S)

    return re.sub(r"<table[^>]*>.*?</table>", _fix_table, html, flags=re.S)


def _toc_titles(md: str) -> list[str]:
    """目录中需标注页码的章节标题（正文编号章节，排除摘要/舆情/附录）。"""
    titles = []
    for ln in md.split("\n"):
        if not ln.startswith("## "):
            continue
        t = _strip_md_markup(ln[3:]).strip()
        if _is_unnumbered_title(t) or not t:
            continue
        titles.append(t)
    return titles


def _find_heading_pages(pdf_bytes: bytes, titles: list[str]) -> dict[str, int]:
    """在首轮 PDF 中定位各章节标题所在页码（1 基），供目录回填。"""
    try:
        import fitz
    except ImportError:
        return {}
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    # 按行比对标题，不能用全文子串：正文"…风险提示备忘录"会让"风险提示"章记到前一页
    pages = [[re.sub(r"\s+", "", ln) for ln in p.get_text().splitlines()] for p in doc]
    doc.close()
    start = 0
    for i, lines in enumerate(pages):
        if any(ln == "目录" for ln in lines):
            start = i + 1
            break
    _num_prefix = re.compile(r"^[一二三四五六七八九十]+、")
    out: dict[str, int] = {}
    cur = start
    for title in titles:
        needle = re.sub(r"\s+", "", title)
        for i in range(cur, len(pages)):
            # 标题行（去掉"一、"类章节序号后）必须整行等于标题，
            # 正文句子里出现同名短语（"…风险提示备忘录"）不算章节起点
            if needle and any(
                    (ln2 := _num_prefix.sub("", ln)) == needle
                    or (ln2.startswith(needle) and len(ln2) - len(needle) <= 2)
                    for ln in pages[i]):
                out[title] = i + 1
                cur = i
                break
    return out


def _wrap_h1(html: str, budget: int = 42) -> str:
    """标题行手动断行：xhtml2pdf 的大字号标题不会自动折 CJK，长标题会溢出页面。"""
    def _fix(m):
        plain = re.sub(r"<[^>]+>", "", m.group(1)).strip()
        if _visual_width(plain) <= budget:
            return m.group(0)
        return "<h1>" + "<br/>".join(_wrap_cjk_text(plain, budget)) + "</h1>"

    return re.sub(r"<h1>(.*?)</h1>", _fix, html, flags=re.S)


def _wrap_lead_box(html: str) -> str:
    """把报告开头的 **标签**：值 元数据块包成浅蓝摘要条（参考版式）。"""
    lines = html.split("\n")
    first = 0
    while first < len(lines) and not lines[first].strip():
        first += 1
    idx = first
    if idx < len(lines) and lines[idx].strip().startswith("<h1"):
        idx += 1
    start = idx
    while start < len(lines) and not lines[start].strip():
        start += 1
    meta_re = re.compile(r"^(<p>)?<strong>[^<]+</strong>[：:]")
    end = start
    # 允许元数据段落之间夹空行（markdown 分段会产出空行），只有下一非空行仍为元数据才继续
    while end < len(lines):
        stripped = lines[end].strip()
        if meta_re.match(stripped):
            end += 1
            continue
        if not stripped:
            nxt = end + 1
            while nxt < len(lines) and not lines[nxt].strip():
                nxt += 1
            if nxt < len(lines) and meta_re.match(lines[nxt].strip()):
                end = nxt
                continue
        break
    if end == start:
        return html
    body = "".join(ln for ln in lines[start:end] if ln.strip()) or ""
    box = '<div class="leadbox">' + body + "</div>"
    return "\n".join(lines[:start] + [box] + lines[end:])


def _wrap_toc(html: str, pages: dict[str, int] | None = None) -> str:
    """目录排成双列紧凑表格，避免 9 章目录把前置页撑到下一页；可回填页码。"""
    def _repl(m):
        head, body = m.group(1), m.group(2)
        items = re.findall(r"<li>(.*?)</li>", body, flags=re.S)
        # xhtml2pdf 无法解析页内锚点到表格单元格，目录条目保留纯文本
        items = [re.sub(r"<a[^>]*>(.*?)</a>", r"\1", i, flags=re.S)
                 for i in items]
        plain = [re.sub(r"<[^>]+>", "", i).strip() for i in items]
        if pages:
            items = [
                f'{it}<span style="color:#7A8491">　……　{p}</span>'
                if (p := pages.get(pt)) else it
                for it, pt in zip(items, plain)
            ]
        if len(items) < 6:
            lis = "".join(f"<li>{i}</li>" for i in items)
            return f'{head}<div class="toc"><ul>{lis}</ul></div>'
        half = (len(items) + 1) // 2
        rows = []
        for i in range(half):
            left = items[i]
            right = items[i + half] if i + half < len(items) else "&nbsp;"
            rows.append(
                f'<tr><td class="toc-cell">{left}</td>'
                f'<td class="toc-cell">{right}</td></tr>')
        return f'{head}<table class="toc-table">{"".join(rows)}</table>'

    return re.sub(r"(<h2[^>]*>目录</h2>\s*)<ul>(.*?)</ul>", _repl, html, flags=re.S)


def _indent_li_continuations(html: str) -> str:
    """列表项内部被 nl2br 打断的续行补缩进，避免续行顶到左边距。"""
    def _fix(m):
        inner = re.sub(r"<br\s*/?>\s*", lambda mm: mm.group(0) + "&nbsp;" * 5,
                       m.group(1))
        return f"<li>{inner}</li>"

    return re.sub(r"<li>(.*?)</li>", _fix, html, flags=re.S)


def _stamp_page_numbers(pdf_bytes: bytes, out_path: str) -> None:
    """用 PyMuPDF 给每页底部居中盖“第 X 页 / 共 N 页”。"""
    try:
        import fitz
    except ImportError:
        with open(out_path, "wb") as f:
            f.write(pdf_bytes)
        return
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    n = doc.page_count
    for i in range(n):
        page = doc[i]
        rect = page.rect
        label = f"第 {i + 1} 页 / 共 {n} 页"
        font_size = 8
        width = fitz.get_text_length(label, fontname="china-s", fontsize=font_size)
        x = (rect.width - width) / 2
        y = rect.height - 24
        page.insert_text((x, y), label, fontname="china-s", fontsize=font_size,
                         color=(0.478, 0.518, 0.569))
    doc.save(out_path, garbage=3, deflate=True)
    doc.close()


# ---------------------------------------------------------------------------
# 导出前预处理：CJK 自动断行 + 表格行列规整
# ---------------------------------------------------------------------------

_CJK_CLASS = r"\u3000-\u303f\u4e00-\u9fff\uff00-\uffef"
_UNBREAK_RE = re.compile(rf"[^\s{_CJK_CLASS}]+")
_CLOSE_PUNCT = set("。，、；：！？）》」』”’,.;:!?)]%％")
_WRAP_BUDGET = 92  # 半角宽度预算（约 46 个全角字符，对应 A4 正文宽）

# docx 段落拼接用：判断字符是否为 CJK
_CJK_CHAR_RE = re.compile(rf"[{_CJK_CLASS}]")


def _tokenize_cjk(text: str) -> list[tuple[str, str]]:
    toks: list[tuple[str, str]] = []
    i = 0
    while i < len(text):
        ch = text[i]
        if ch.isspace():
            toks.append(("sp", " "))
            i += 1
        elif ch in _CLOSE_PUNCT:
            toks.append(("close", ch))
            i += 1
        elif _CJK_CHAR_RE.match(ch):
            toks.append(("cjk", ch))
            i += 1
        else:
            m = _UNBREAK_RE.match(text, i)
            toks.append(("ascii", m.group(0)))
            i = m.end()
    return toks


def _split_long_ascii(s: str, budget: int) -> list[str]:
    """超长 ASCII 词（多为 URL）在 / ? = & . 边界处分段，避免单行溢出。"""
    parts, cur = [], ""
    for ch in s:
        cur += ch
        if ch in "/?=&." and len(cur) >= max(12, int(budget * 0.6)):
            parts.append(cur)
            cur = ""
    if cur:
        parts.append(cur)
    return parts


def _wrap_cjk_text(text: str, budget: int = _WRAP_BUDGET) -> list[str]:
    """按半角宽度预算把一段中文文本断成多行；ASCII 词/URL 不随意拆开。"""
    lines: list[str] = []
    cur, width = "", 0
    for kind, s in _tokenize_cjk(text):
        if kind == "sp":
            if cur:
                cur += " "
                width += 1
            continue
        if kind == "close":
            cur += s
            width += 2
            continue
        tw = len(s) if kind == "ascii" else 2
        if width + tw > budget and cur.strip():
            if kind == "ascii" and tw > budget:
                chunks = _split_long_ascii(s, budget)
                for c in chunks:
                    if cur.strip() and width + len(c) > budget:
                        lines.append(cur.rstrip())
                        cur, width = "", 0
                    cur += c
                    width += len(c)
                continue
            lines.append(cur.rstrip())
            cur, width = "", 0
        cur += s
        width += tw
    if cur.strip():
        lines.append(cur.rstrip())
    return lines


_ITEM_RE = re.compile(r"^(\s*)((?:>\s*)*)((?:\d+\.|[-*])\s+)(.*)$")
_TREE_RE = re.compile(r"^[├└│┌┐┘─]")
_META_LINE_RE = re.compile(r"^\s*\*\*[^*]+\*\*\s*[：:]")
_SENT_END_RE = re.compile(r"[。！？!?][”’」』）)]?$")


def _wrap_md_paragraphs(md: str) -> str:
    """把被手工断行的段落/列表/引用先拼回整段，再按正文宽度重新断行。

    PDF 渲染层不做 CJK 折行（-pdf-word-wrap 会崩），行宽必须在这里定死；
    先合并再断行，这样 md 里是否已经手工换行都不影响最终版式。
    """
    out: list[str] = []
    in_code = False
    in_header = True  # 首个二级标题之前视为报告头，头部元数据行不参与合并
    buf: dict | None = None

    def flush() -> None:
        nonlocal buf
        if buf is None:
            return
        text, prefix, cont = buf["text"].strip(), buf["prefix"], buf["cont"]
        if not text:
            out.append(prefix.rstrip())
        else:
            wrapped = _wrap_cjk_text(text, buf["budget"])
            out.append(prefix + wrapped[0])
            out.extend(cont + w for w in wrapped[1:])
        buf = None

    for ln in md.split("\n"):
        s = ln.strip()
        if s.startswith("```"):
            flush()
            in_code = not in_code
            out.append(ln)
            continue
        if in_code:
            out.append(ln)
            continue
        if not s:
            flush()
            out.append(ln)
            continue
        if s.startswith("## "):
            in_header = False
        if (s.startswith("#") or s.startswith("|") or s.startswith("---")
                or s.startswith("![") or s.startswith("<!--")
                or (in_header and _META_LINE_RE.match(s))):
            flush()
            out.append(ln)
            continue
        if _TREE_RE.match(s):  # 文本树状图：每行独立成行（硬换行）并按行宽预折行
            flush()
            wrapped = _wrap_cjk_text(s, _WRAP_BUDGET - 4)
            out.append(wrapped[0] + "  ")
            out.extend("&nbsp;" * 4 + w + "  " for w in wrapped[1:])
            continue
        if ln.endswith("  "):  # 显式硬换行
            flush()
            out.append(ln)
            continue
        if re.match(r"^\[\d+\]\s", s):  # 引用明细条目：各自成段
            flush()
            if out and out[-1].strip():
                out.append("")
            buf = {"text": s, "prefix": "", "cont": "", "budget": _WRAP_BUDGET}
            continue
        m = _ITEM_RE.match(ln)
        if m and not ln.startswith("    "):
            flush()
            indent, quote, bullet, text = m.groups()
            prefix = indent + quote + bullet
            cont = indent + (quote or (" " * len(bullet)))
            budget = _WRAP_BUDGET - 4 - len(bullet) - 2 * quote.count(">")
            buf = {"text": text, "prefix": prefix, "cont": cont, "budget": budget}
            continue
        if s.startswith(">"):
            text = re.sub(r"^(>\s*)+", "", s)
            if buf is None or not buf.get("quote"):
                flush()
                buf = {"text": text, "prefix": "> ", "cont": "> ",
                       "budget": _WRAP_BUDGET - 2, "quote": True}
            else:
                buf["text"] = _join_lines([buf["text"], text])
            continue
        if buf is not None and _SENT_END_RE.search(buf["text"]):
            # 上一行已是句末：原意就是分段/换行，不再合并（列表项内则续接同一项）
            is_plain = buf["prefix"] == "" and not buf.get("quote")
            carry = {"prefix": buf["cont"], "cont": buf["cont"],
                     "budget": buf["budget"]}
            flush()
            if is_plain:
                out.append("")  # 普通段落间留空行，渲染成独立段落
            buf = {"text": s, **carry}
            continue
        if buf is None:
            buf = {"text": s, "prefix": "", "cont": "", "budget": _WRAP_BUDGET}
        else:
            buf["text"] = _join_lines([buf["text"], s])
    flush()
    return "\n".join(out)


def _table_cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _split_inline_table_headers(md: str) -> str:
    """「正文：| 列1 | 列2 |」单行紧跟分隔行时，把表头拆成独立行。"""
    lines = md.split("\n")
    out: list[str] = []
    for i, ln in enumerate(lines):
        s = ln.strip()
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if ("|" in s and not s.startswith("|") and s.count("|") >= 2
                and _is_table_sep(nxt)):
            cut = s.find("|")
            lead = s[:cut].rstrip()
            if lead:
                out.append(lead)
            out.append(s[cut:])
            continue
        out.append(ln)
    return "\n".join(out)


_OVERVIEW_NUM_RE = re.compile(
    r"^\s*(?:\d+[.、]\s*)?(\*\*(?:事件名称|核心内容摘录|事件性质判断|"
    r"事件对主体战略意义|事件主体战略意义|【传导路径速览】|"
    r"【具体传导影响汇总表】))")


def _strip_overview_numbering(md: str) -> str:
    """去掉事件概述固定字段前的 "1. " 编号，并保证各字段独占段落。

    只在「事件概述与战略定性」章节内处理，避免动到封面元数据块。
    """
    lines = md.split("\n")
    start = next((i for i, ln in enumerate(lines)
                  if ln.startswith("## ") and "事件概述" in ln), None)
    if start is None:
        return md
    end = next((j for j in range(start + 1, len(lines))
                if lines[j].startswith("## ")), len(lines))
    out: list[str] = list(lines[:start + 1])
    for ln in lines[start + 1:end]:
        s = ln.strip()
        if _OVERVIEW_NUM_RE.match(ln):
            if out and out[-1].strip():
                out.append("")
            out.append(_OVERVIEW_NUM_RE.sub(r"\1", ln))
            continue
        prev = out[-1].lstrip() if out else ""
        if s.startswith("- ") and prev and not prev.startswith("- "):
            out.append("")
        elif s.startswith("|") and prev and not prev.startswith("|"):
            out.append("")
        out.append(ln)
    return "\n".join(out + lines[end:])


def _split_adjacent_tables(md: str) -> str:
    """两张表首尾相接时补空行：否则后表表头/分隔行会被并入前表成为数据行。"""
    lines = md.split("\n")
    out: list[str] = []
    for i, ln in enumerate(lines):
        s = ln.strip()
        if (s.startswith("|") and i + 1 < len(lines) and _is_table_sep(lines[i + 1])
                and out and out[-1].strip().startswith("|")
                and not _is_table_sep(out[-1])):
            out.append("")
        out.append(ln)
    return "\n".join(out)


def _normalize_tables(md: str) -> str:
    """把所有 Markdown 表格规整为统一列数（按表头列数补齐/合并），
    防止某行少一列导致导出时末列被压成 1 字宽。"""
    lines = md.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        is_sep_next = (i + 1 < len(lines) and _is_table_sep(lines[i + 1]))
        if s.startswith("|") and is_sep_next:
            rows: list[str] = []
            first = True
            while i < len(lines) and lines[i].strip().startswith("|"):
                # 表内又出现"表头+分隔行"：两张表被粘在一起，断开后按新表处理
                if (not first and i + 1 < len(lines) and _is_table_sep(lines[i + 1])):
                    break
                rows.append(lines[i].strip())
                i += 1
                first = False
            header_cols = len(_table_cells(rows[0]))
            for ri, row in enumerate(rows):
                cells = _table_cells(row)
                if ri <= 1:
                    out.append(row)
                    continue
                if len(cells) < header_cols:
                    cells += [""] * (header_cols - len(cells))
                elif len(cells) > header_cols:
                    extra = "，".join(c for c in cells[header_cols - 1:] if c)
                    cells = cells[:header_cols - 1] + [extra]
                out.append("|" + "|".join(cells) + "|")
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


_MD_HEADING_RE = re.compile(r"^#{2,6}\s+\S")


def _ensure_heading_blank_lines(md: str) -> str:
    """标题行前后补空行：模型常把"### 政策风险"与正文写在同一行块里，
    python-markdown 会把它吞进段落，导出后标题层级消失。"""
    lines = md.split("\n")
    out: list[str] = []
    for i, ln in enumerate(lines):
        if _MD_HEADING_RE.match(ln.strip()):
            if out and out[-1].strip():
                out.append("")
            out.append(ln.rstrip())
            if i + 1 < len(lines) and lines[i + 1].strip():
                out.append("")
            continue
        out.append(ln)
    return "\n".join(out)


def _blank_line_after_tables(md: str) -> str:
    """表格后紧跟正文行时 python-markdown 会把正文吞进表格成为单格行，
    该超长无断点行会撑坏 xhtml2pdf 的列宽分配。在表格块后补空行。"""
    lines = md.split("\n")
    out: list[str] = []
    prev_pipe = False
    for ln in lines:
        is_pipe = ln.lstrip().startswith("|")
        if prev_pipe and ln.strip() and not is_pipe:
            out.append("")
        out.append(ln)
        prev_pipe = is_pipe
    return "\n".join(out)


def _strip_mermaid(md: str) -> str:
    out_lines = []
    in_mermaid = False
    for line in md.split("\n"):
        stripped = line.strip()
        if stripped.startswith("```"):
            lang = stripped[3:].strip().lower()
            if lang.startswith("mermaid"):
                in_mermaid = True
                out_lines.append("> （流程图：需在支持 Mermaid 的渲染器中查看）")
                continue
            elif in_mermaid:
                in_mermaid = False
                continue
            else:
                out_lines.append(line)
                continue
        if in_mermaid:
            continue
        out_lines.append(line)
    return "\n".join(out_lines)


def _sections_with_tables(md: str) -> list[str]:
    """找出“二级标题后紧跟表格”的章节名（这类章节换页起排，表格不被拦腰截断）。"""
    titles: list[str] = []
    lines = md.split("\n")
    for i, ln in enumerate(lines):
        if not ln.startswith("## "):
            continue
        j = i + 1
        while j < len(lines) and not lines[j].strip():
            j += 1
        if j < len(lines) and lines[j].lstrip().startswith("|"):
            titles.append(ln[3:].strip())
    return titles


def _extract_title(md: str) -> str:
    m = re.search(r"^#\s+(.+)$", md, re.M)
    return _strip_md_markup(m.group(1)).strip() if m else "报告"


_META_TIME_RE = re.compile(r"^(\*\*事件时间\*\*[：:])(.*)$", re.M)
_TIME_JUNK_RE = re.compile(r"[XxＸ]{2,}|未知|不详|待定|未明确|不明")


def _fix_meta_time_placeholder(md: str) -> str:
    """事件时间仍是占位符（"2026-10-XX"）时，用正文里出现的旬次/日期确定性回填。

    渲染阶段已回填过一次，但模型直接给出 "2026-10-XX" 这种半截日期时，
    只有正文里的"10月下旬"能还原；这里再兜一次：旬次 > 完整日期 > 年月。
    """
    m = _META_TIME_RE.search(md)
    if not m:
        return md
    raw = m.group(2).strip()
    if raw and not _TIME_JUNK_RE.search(raw):
        return md
    body = md[m.end():]
    dec = Counter(f"{int(y)}年{int(mo)}月{d}旬"
                  for y, mo, d in re.findall(r"(20\d{2})年\s*(\d{1,2})月\s*(上|中|下)旬", body))
    val = dec.most_common(1)[0][0] if dec else ""
    if not val:
        full = Counter(re.findall(r"20\d{2}[-年/.]\d{1,2}[-月/.]\d{1,2}", body))
        val = full.most_common(1)[0][0] if full else ""
    if not val:
        mm = re.search(r"(20\d{2})\s*[-年/.]\s*(\d{1,2})", raw)
        if mm:
            val = f"{int(mm.group(1))}年{int(mm.group(2))}月（具体日期未披露）"
    if not val:
        return md
    return md[:m.start(2)] + val + md[m.end(2):]


def _extract_meta_line(md: str, label: str) -> str:
    """从报告头部的 **标签**：值 行里取元数据。"""
    m = re.search(rf"^\*\*{re.escape(label)}\*\*[：:]\s*(.+?)\s*$", md, re.M)
    return m.group(1).strip() if m else ""


def md_to_pdf(md: str, out_path: str, meta: dict | None = None) -> str:
    import markdown
    from xhtml2pdf import pisa

    meta = meta or {}
    font_path = _find_cjk_font()
    title = _extract_title(md)
    event_name = _extract_meta_line(md, "事件名称")
    cover_css = "@page { size: A4; margin: 2.2cm 1.8cm 2.0cm 1.8cm; }\n"  # 上22 左右18 下20mm
    css = cover_css + _CSS
    if font_path:
        # 纯绝对路径：xhtml2pdf 对 file:// URI 解析失败（与 <img> 同理）
        css = (
            f"@font-face {{ font-family: 'ZSTPCJK'; src: url('{font_path}'); }}\n" + css
        )
    else:
        logger.warning("未找到本机 CJK 字体，PDF 中文可能显示为方块")

    body_md = _wrap_md_paragraphs(
        _normalize_tables(_blank_line_after_tables(_split_adjacent_tables(
            _split_inline_table_headers(_strip_overview_numbering(
                _ensure_heading_blank_lines(_strip_mermaid(md))))))))
    toc_titles = _toc_titles(md)
    has_cover = "<!-- COVER -->" in md
    use_cover = meta.get("cover", False) or has_cover

    if use_cover:
        body_md = re.sub(r"^#\s+.+\n", "", body_md, count=1, flags=re.M)
        now = datetime.now().strftime("%Y-%m-%d")
        subtitle = (
            f'<p class="subtitle">{_html_escape(event_name)}</p>' if event_name else ""
        )
        meta_rows = []
        for label, key in [("报告编号", "report_no"), ("编制单位", "org"),
                           ("审核状态", "status")]:
            val = meta.get(key) or (_extract_meta_line(md, label))
            if val:
                meta_rows.append(
                    f"<p>{_html_escape(label)}：{_html_escape(val)}</p>"
                )
        meta_rows.append(f"<p>成文日期：{now}</p>")
        cover_html = (
            '<div class="cover">'
            f'<h1>{_html_escape(title)}</h1>'
            f"{subtitle}"
            '<div class="rule">&nbsp;</div>'
            f'<div class="metabox">{"".join(meta_rows)}</div>'
            '<p class="foot">仅供研究参考，不构成投资或经营决策依据</p>'
            '</div>'
            '<div style="page-break-after: always;"></div>'
        )
    else:
        cover_html = ""

    html_body = markdown.markdown(
        body_md, extensions=["tables", "sane_lists", "fenced_code", "nl2br"]
    )
    # 首页（标题/摘要/舆情/目录）与正文分页；正文各章连续排版，不逐章强制分页
    first_sec = _first_numbered_section(body_md)
    if first_sec:
        tag = f"<h2>{_html_escape(first_sec)}</h2>"
        if tag in html_body:
            html_body = html_body.replace(
                tag, '<div style="page-break-before: always;"></div>' + tag, 1)
    html_body = _apply_col_widths(html_body)
    html_body = _wrap_h1(html_body)
    html_body = _number_headings_html(html_body)
    html_body = _wrap_disclaimer(html_body)
    html_body = _flat_headings_before_tables(html_body)
    html_body = _wrap_lead_box(html_body)
    html_body = _indent_li_continuations(html_body)
    html_body = _zebra_tables(html_body)
    html_body = _wrap_table_cells_html(html_body)
    # xhtml2pdf 的 repeat 属性：表格跨页时重复表头行（否则续页只剩裸数据行）
    html_body = re.sub(r"<table(\s[^>]*)?>",
                       lambda m: f"<table{m.group(1) or ''} repeat=\"1\">", html_body)

    def _render(html_inner: str) -> bytes:
        full = (f"<html><head><meta charset='utf-8'><style>{css}</style></head>"
                f"<body>{cover_html}{html_inner}</body></html>")
        b = io.BytesIO()
        res = pisa.CreatePDF(full, dest=b, encoding="utf-8")
        if res.err:
            raise RuntimeError(f"PDF 生成失败: {res.err}")
        return b.getvalue()

    # 第一轮：无页码，定位各章标题所在页；第二轮：目录回填页码。
    # 中间做孤悬标题修复：标题后紧跟表格时默认允许表格跨页（flat），
    # 渲染后发现某个标题掉在页底就把它改回 sticky 重排（最多 2 轮）。
    pass1 = _render(_wrap_toc(html_body))
    for _ in range(4):  # 每轮可能因重排产生新的孤悬标题，逐轮累积修正
        orphans = _orphan_heading_texts(pass1)
        patched = _sticky_headings(html_body, orphans)
        if patched == html_body:
            break
        html_body = patched
        pass1 = _render(_wrap_toc(html_body))
    pages = _find_heading_pages(pass1, toc_titles)
    final_bytes = _render(_wrap_toc(html_body, pages)) if pages else pass1
    # 末页只剩文末条款、留白过大时：逐级收缩小字条款字号重排，取末页留白最小的版本。
    if '<div class="disclaimer' in html_body:
        base_html = html_body
        best_bytes, best_blank = final_bytes, _tail_blank_ratio(final_bytes)
        for cls in ("tight", "tinier"):
            if best_blank <= 0.55:
                break
            staged = _set_disclaimer_class(base_html, cls)
            candidate = (_render(_wrap_toc(staged, pages)) if pages
                         else _render(_wrap_toc(staged)))
            blank = _tail_blank_ratio(candidate)
            if blank < best_blank:
                best_bytes, best_blank = candidate, blank
        final_bytes = best_bytes
    _stamp_page_numbers(final_bytes, out_path)
    logger.info("pdf saved: %s", out_path)
    return out_path


def _html_escape(text: str) -> str:
    return (str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def _css_string(text: str) -> str:
    """安全地把文本塞进 CSS content: "..." 里。"""
    return str(text).replace("\\", "").replace('"', "'").replace("\n", " ")


def _join_lines(lines: list[str]) -> str:
    """把 Markdown 源里被手工断行的段落复原：中英文之间补空格，中文之间直接相连。"""
    out = ""
    for i, ln in enumerate(lines):
        if i == 0:
            out = ln
            continue
        if out and _CJK_CHAR_RE.match(out[-1]) and ln and _CJK_CHAR_RE.match(ln[0]):
            out += ln
        else:
            out += " " + ln
    return out


# ---------------------------------------------------------------------------
# 统一入口
# ---------------------------------------------------------------------------

def export_report(md: str, out_path: str, fmt: str | None = None,
                  meta: dict | None = None) -> str:
    """按格式导出报告。fmt: md | docx | pdf（缺省按扩展名推断）。"""
    fmt = (fmt or Path(out_path).suffix.lstrip(".")).lower()
    md = _fix_meta_time_placeholder(md)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if fmt == "md":
        out_path.write_text(md, encoding="utf-8")
        logger.info("md saved: %s", out_path)
        return str(out_path)
    if fmt == "docx":
        return md_to_docx(md, str(out_path), meta=meta)
    if fmt == "pdf":
        return md_to_pdf(md, str(out_path), meta=meta)
    raise ValueError(f"不支持的导出格式: {fmt}（可选 md/docx/pdf）")


if __name__ == "__main__":
    import sys
    import tempfile
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    sample = sys.argv[1] if len(sys.argv) > 1 else None
    if sample:
        md_text = Path(sample).read_text(encoding="utf-8")
    else:
        md_text = ("# 导出自测\n\n## 章节\n\n正文含[链接](https://example.com)。\n\n"
                   "## 参考来源与证据索引\n\n| 编号 | 事实/数据陈述 | 来源/依据 | 可信度 | 参考链接 |\n"
                   "|------|--------------|-----------|--------|----------|\n"
                   "| [1] | 测试声明 [1] | 测试来源 | 高 | [https://example.com](https://example.com) |\n\n"
                   "## 免责声明\n\n> 测试\n")
    out = Path(tempfile.mkdtemp(prefix="zstp_export_"))
    export_report(md_text, str(out / "sample.docx"), "docx",
                  meta={"org": "测试", "cover": True, "report_no": "TEST-001"})
    export_report(md_text, str(out / "sample.pdf"), "pdf",
                  meta={"org": "测试", "cover": True, "report_no": "TEST-001"})
    print(f"done: {out}/sample.docx, {out}/sample.pdf")
