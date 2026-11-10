#!/usr/bin/env python3
"""
Report renderer: convert structured LLM output into polished Markdown reports
with citations, tables, Mermaid diagrams, and executive summary.
"""

import difflib
import re
from collections import Counter
from datetime import datetime
from typing import Any


_TABLE_SEP_LINE_RE = re.compile(r"^\|[\s:|\-]+\|?$")


def _split_inline_table_headers(text: str) -> str:
    """把粘在正文末尾的表头拆成独立行。

    模型常写成「事件驱动窗口：| 阶段 | 时间 | 驱动因素 |」紧跟分隔行，
    整张表因此退化为若干竖线段落。
    """
    lines = (text or "").splitlines()
    out: list[str] = []
    for i, raw in enumerate(lines):
        s = raw.strip()
        nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
        if ("|" in s and not s.startswith("|") and s.count("|") >= 2
                and _TABLE_SEP_LINE_RE.match(nxt)):
            cut = s.find("|")
            lead = s[:cut].rstrip()
            if lead:
                out.append(lead)
            out.append(s[cut:])
            continue
        out.append(raw)
    return "\n".join(out)


_OVERVIEW_LABEL_RE = re.compile(
    r"^\s*(?:\d+[.、]\s*)?(\*\*(?:事件名称|核心内容摘录|事件性质判断|"
    r"事件对主体战略意义|事件主体战略意义|【传导路径速览】|"
    r"【具体传导影响汇总表】))")


def _strip_overview_numbering(text: str) -> str:
    """事件概述章节的固定字段不应变成编号列表（与子条目、传导树混排）。

    去掉 "1. " 编号后各字段必须独占段落，否则 Markdown 会把相邻行并成一段。
    非概述内容原样返回（正文里也可能出现"事件名称"字样）。
    """
    text = text or ""
    if "【传导路径速览】" not in text:
        return text
    out: list[str] = []
    for raw in text.splitlines():
        s = raw.strip()
        if _OVERVIEW_LABEL_RE.match(raw):
            if out and out[-1].strip():
                out.append("")
            out.append(_OVERVIEW_LABEL_RE.sub(r"\1", raw))
            continue
        prev = out[-1].lstrip() if out else ""
        if s.startswith("- ") and prev and not prev.startswith("- "):
            out.append("")
        elif s.startswith("|") and prev and not prev.startswith("|"):
            out.append("")
        out.append(raw)
    return "\n".join(out)


def _pad_short_table_rows(text: str) -> str:
    """数据行少于表头列数时用"待核实"补齐末列。

    LLM 偶尔漏写某行末列（如"主要约束"），最后那列会被 xhtml2pdf 压成一条缝，
    表头竖排断行、整表右溢；列数对齐后版式才稳定。
    """
    lines = (text or "").splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if (s.startswith("|") and i + 1 < len(lines)
                and _TABLE_SEP_LINE_RE.match(lines[i + 1].strip())):
            ncols = len(s.strip("|").split("|"))
            out.append(lines[i])
            out.append(lines[i + 1])
            i += 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                row = lines[i]
                cells = row.strip().strip("|").split("|")
                if len(cells) < ncols:
                    row = (row.rstrip().rstrip("|") + "|"
                           + "|".join(["待核实"] * (ncols - len(cells))) + "|")
                out.append(row)
                i += 1
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


def _split_merged_blockquotes(text: str) -> str:
    """模型常把两段 > 引用写在同一行（“…”[1]。> “…”），Markdown 会并成一个引用块；拆开。"""
    out: list[str] = []
    for line in text.splitlines():
        if line.lstrip().startswith(">") and re.search(r"[。！？]\s*>\s*", line):
            parts = re.split(r"(?<=[。！？])\s*>\s*", line)
            if len(parts) > 1:
                out.append(parts[0])
                out.extend("> " + p for p in parts[1:] if p.strip())
                continue
        out.append(line)
    return "\n".join(out)


def _normalize_md_tables(text: str) -> str:
    """相邻两张表之间补空行、表格块后补空行。

    LLM 常把三张商机表连续输出且漏掉小标题，第二张表的表头/分隔行会被
    Markdown 解析成前表的数据行（表格错列、末列挤成一条缝）。
    """
    lines = _split_inline_table_headers(text).splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        s = lines[i].strip()
        if s.startswith("|") and i + 1 < len(lines) and _TABLE_SEP_LINE_RE.match(lines[i + 1].strip()):
            prev = out[-1].strip() if out else ""
            if prev and not _TABLE_SEP_LINE_RE.match(prev):
                out.append("")
            first = True
            while i < len(lines) and lines[i].strip().startswith("|"):
                # 表内再出现"表头行+分隔行"= 模型把两张表直接粘在一起，此处断开
                if (not first and i + 1 < len(lines)
                        and _TABLE_SEP_LINE_RE.match(lines[i + 1].strip())):
                    break
                out.append(lines[i])
                i += 1
                first = False
            if i < len(lines) and lines[i].strip():
                out.append("")
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


_MD_HEADING_RE = re.compile(r"^#{2,6}\s+\S")


def _repair_table_separators(text: str) -> str:
    """表头后缺分隔行时补齐（否则整张表退化成竖线段落）。

    LLM 偶尔只写表头与数据行、漏掉 `|---|---|`：Markdown 解析不出表格，
    导出后是一串带竖线的正文。列数取表头的单元格数。
    """
    lines = (text or "").splitlines()
    out: list[str] = []
    for i, raw in enumerate(lines):
        s = raw.strip()
        if (s.startswith("|") and i + 1 < len(lines)
                and not _TABLE_SEP_LINE_RE.match(s)
                and lines[i + 1].strip().startswith("|")
                and not _TABLE_SEP_LINE_RE.match(lines[i + 1].strip())
                and (i == 0 or not lines[i - 1].strip().startswith("|"))):
            cols = max(1, len([c for c in s.strip("|").split("|")]))
            out.append(raw)
            out.append("|" + "|".join(["---"] * cols) + "|")
            continue
        out.append(raw)
    return "\n".join(out)


def _normalize_stray_headings(text: str) -> str:
    """正文里的四级及以下标题改为加粗段落，并清掉紧跟冒号的 `#### ` 残片。

    报告骨架只允许 ##/### 两级：`#### 模型厂商` 会在 PDF/Word 里出现
    目录外的第四级标题；`**事件性质判断**：#### 市场/客户突破` 则是模型把
    字段值写成了标题，导出后是裸的井号。
    """
    text = re.sub(r"([：:]\s*)#{2,}\s*", r"\1", text or "")
    return re.sub(r"^#{4,6}\s+(.+?)\s*$", r"**\1**", text, flags=re.M)


_BOLD_LABEL_RE = re.compile(r"^\*\*[^*\n]{1,30}\*\*$")


def _drop_empty_bold_labels(text: str) -> str:
    """删除后面没有任何正文的加粗小标签（"**炼厂**"下面一片空白）。

    清洗删掉无源句子后，二级分组标签可能变成光杆：后面直接是另一个标签或
    标题/文末。整行删除，避免版面出现孤立标签。
    """
    lines = (text or "").splitlines()
    out: list[str] = []
    i, n = 0, len(lines)
    while i < n:
        s = lines[i].strip()
        if _BOLD_LABEL_RE.match(s):
            j = i + 1
            while j < n and not lines[j].strip():
                j += 1
            nxt = lines[j].strip() if j < n else ""
            if not nxt or _BOLD_LABEL_RE.match(nxt) or nxt.startswith("#"):
                i = j
                continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


def _drop_empty_subsections(text: str) -> str:
    """删除没有任何正文的三级小节标题。

    清洗后可能出现"### （三）中长期估值锚点"下面直接接下一个标题的空洞小节，
    导出后是目录里有、正文里只有一行光杆标题的缺陷——整节删除比留空标题好。
    """
    lines = (text or "").splitlines()
    out: list[str] = []
    i, n = 0, len(lines)
    while i < n:
        s = lines[i].strip()
        if s.startswith("### ") and not s.startswith("#### "):
            j = i + 1
            while j < n and not lines[j].strip():
                j += 1
            if j >= n or lines[j].strip().startswith("#"):
                i = j
                continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


def _fold_thin_subsections(text: str) -> str:
    """把只剩一句空泛结语的三级小节抬升为章首导语，消除"标题+一句话"的空洞小节。

    清洗链删掉无源数字/假溯源分句后，个别小节可能只剩一句泛化判断
    （如"（一）对头部竞品的影响：国内与国际头部企业均面临…压力。"），
    导出后是一节只有一行的空洞小节。这里删去小节标题、把残句并入章首导语，
    编号由 _renumber_subsections 补齐。
    """
    lines = (text or "").splitlines()
    out: list[str] = []
    hoist: dict[int, list[str]] = {}  # H2 在 out 中的下标 -> 抬升的句子
    # 渲染链是逐章传入的（H2 标题由调用方另加），没有 H2 行时抬升到内容最前面，
    # 效果等同于成为该章导语。
    cur_h2: int | None = -1  # -1：插到内容最前面（out[0:0]）
    i, n = 0, len(lines)
    while i < n:
        s = lines[i].strip()
        if s.startswith("## "):
            cur_h2 = len(out)
            out.append(lines[i])
            i += 1
            continue
        if s.startswith("### ") and not s.startswith("#### "):
            j = i + 1
            while j < n and not lines[j].strip().startswith("#"):
                j += 1
            body = [l.strip() for l in lines[i + 1:j] if l.strip()]
            body_txt = "".join(body)
            # 只折叠"一整个小节就是一句平铺直叙的泛化判断"：列表、表格、引用块都是有结构的内容，
            # 即使短也保留（列表条目本身即信息，抬成导语会变成一段乱码似的连写）。
            plain = (len(body) == 1
                     and not body[0].startswith(("-", "*", ">", "|", "#", "1.", "（1）")))
            thin = (plain and len(body_txt) < 40
                    and not re.search(r"\[\d+\]", body_txt)
                    and body_txt.count("。") <= 1)
            if thin and cur_h2 is not None:
                hoist.setdefault(cur_h2, []).extend(body)
                i = j
                continue
        out.append(lines[i])
        i += 1
    if not hoist:
        return "\n".join(out)
    for idx in sorted(hoist, reverse=True):
        para = " ".join(hoist[idx])
        out[idx + 1:idx + 1] = ["", para]
    return "\n".join(out)


def _cn_ordinal(n: int) -> str:
    digits = "零一二三四五六七八九"
    if n < 10:
        return digits[n]
    if n < 20:
        return "十" + (digits[n % 10] if n % 10 else "")
    return digits[n // 10] + "十" + (digits[n % 10] if n % 10 else "")


def _renumber_subsections(text: str) -> str:
    """按实际存在顺序重排小节编号，填补「被删空小节」留下的断号（（二）→（四））。"""
    lines = (text or "").splitlines()
    idx = 0
    for i, ln in enumerate(lines):
        m = re.match(r"^(###\s*)（[一二三四五六七八九十]+）(.*)$", ln.strip())
        if m:
            lines[i] = f"{m.group(1)}（{_cn_ordinal(idx + 1)}）{m.group(2)}"
            idx += 1
    return "\n".join(lines)


def _fix_orphan_numbering(text: str) -> str:
    """去掉缺了（1）的残号列表标记（清洗删句后常见「（2）…；（3）…」）。"""
    out = []
    for ln in (text or "").splitlines():
        s = ln.strip()
        if s.startswith(("#", "|", ">", "-", "*", "[")):
            out.append(ln)
            continue
        marks = re.findall(r"（(\d+)）", ln)
        if marks and "1" not in marks:
            ln = re.sub(r"（\d+）", "", ln)
        out.append(ln)
    return "\n".join(out)


def _drop_repeated_sentences(text: str) -> str:
    """删除同一章节内重复的句子（模型常把核心事实连写两遍）。

    除逐字重复外还要认"详略改写"的重复：同一事实写成"2026年1—9月…"与
    "今年1—9月…"时逐字比对抓不到，用 difflib 高相似度兜住。
    """
    seen: list[str] = []
    out_lines = []
    for ln in (text or "").splitlines():
        if ln.strip().startswith(("|", "#", ">", "-", "*", "[")):
            out_lines.append(ln)
            continue
        kept = []
        for part in re.split(r"(?<=[。！？])", ln):
            key = re.sub(r"\s+", "", part).strip("。！？")
            if len(key) >= 10:
                dup = key in seen or any(
                    difflib.SequenceMatcher(None, key, s).ratio() >= 0.86
                    for s in seen[-40:] if abs(len(s) - len(key)) <= max(8, len(key) // 3))
                if dup:
                    continue
                seen.append(key)
            kept.append(part)
        out_lines.append("".join(kept))
    return "\n".join(out_lines)


def _dedupe_risk_repeat(text: str, title: str = "") -> str:
    """风险章里「触发条件→…影响机制→…」段落与风险矩阵表逐条重复时，删段落留表。"""
    if "风险" not in (title or ""):
        return text
    lines = (text or "").splitlines()
    if not any(l.strip().startswith("|") and "风险类别" in l for l in lines):
        return text
    return "\n".join(l for l in lines if not l.strip().startswith("触发条件→"))


_RISK_DETAIL_PREFIX = ("触发条件→", "影响主体→", "影响机制→", "观察信号→", "预警信号→")
_RISK_VOID_CELLS = ("不适用", "无", "—", "-", "待补充", "待验证", "待核实", "待确认")


def _normalize_risk_chapter(text: str, title: str = "") -> str:
    """风险章的 6 列风险矩阵统一提到章末（表格级），并清掉与矩阵逐行重复的细节段落。

    模型常把整张风险矩阵塞进最后一个"竞争反制风险"小节里，读者看到的是
    「竞争反制风险」标题下挂着七类风险的表；同时每个小节又用"触发条件→…"
    把矩阵同一行的内容重写一遍。这里：
    ① 矩阵块从所在小节抽出，移到章末（小节标题因此变空时由空小节清理兜底）；
    ② 删除与矩阵逐行重复的"触发条件→影响主体→…"细节段落；
    ③ 删除"不适用/无"占满多格的凑数行（如"技术路线风险｜无直接证据…｜不适用×4"）。
    """
    if "风险" not in (title or ""):
        return text
    lines = (text or "").splitlines()
    tbl = None
    for i, ln in enumerate(lines):
        if ln.strip().startswith("|") and "风险类别" in ln:
            tbl = i
            break
    if tbl is None:
        return text
    end = tbl
    while end < len(lines) and lines[end].strip().startswith("|"):
        end += 1
    table: list[str] = []
    for r in lines[tbl:end]:
        cells = [c.strip() for c in r.strip().strip("|").split("|")]
        void = sum(1 for c in cells if c in _RISK_VOID_CELLS or c.startswith("无直接证据"))
        if void >= 3:
            continue
        table.append(r)
    # 矩阵已覆盖的风险类别：对应小节整节删除，否则会出现「政策风险」小节与其矩阵行逐句同义
    cats = set()
    for r in table[2:]:
        cells = [c.strip() for c in r.strip().strip("|").split("|")]
        if cells and cells[0] and cells[0] not in _RISK_VOID_CELLS:
            cats.add(cells[0])
    body = lines[:tbl] + lines[end:]
    kept_lines: list[str] = []
    i, n = 0, len(body)
    while i < n:
        s = body[i].strip()
        m = re.match(r"^###\s*（[一二三四五六七八九十]+）\s*(.+)$", s) or re.match(r"^###\s*(.+)$", s)
        if m and m.group(1).strip() in cats:
            j = i + 1
            while j < n and not body[j].strip().startswith("#"):
                j += 1
            i = j
            continue
        if s.startswith(_RISK_DETAIL_PREFIX):
            i += 1
            continue
        kept_lines.append(body[i])
        i += 1
    while kept_lines and not kept_lines[-1].strip():
        kept_lines.pop()
    out = kept_lines + ([""] if kept_lines else []) + table
    return "\n".join(out)


_DELETED_MARK_RE = re.compile(r"此项删除|此项省略|此项略去|本节删除|本节略去|本小节删除")


def _drop_deleted_subsections(text: str) -> str:
    """删除模型把"编辑指令"写进正文的小节（"（本事件不涉及…，此项删除）"）。

    prompt 里要求"不涉及的风险类型可省略"，模型偶发把省略说明原样留在正文，
    导出后读者会看到"此项删除"字样——整节删除，编号由 _renumber_subsections 补齐。
    """
    lines = (text or "").splitlines()
    out: list[str] = []
    i, n = 0, len(lines)
    while i < n:
        s = lines[i].strip()
        if s.startswith("### ") and not s.startswith("#### "):
            j = i + 1
            while j < n and not lines[j].strip().startswith("#"):
                j += 1
            if any(_DELETED_MARK_RE.search(lines[k]) for k in range(i + 1, j)):
                i = j
                continue
        if _DELETED_MARK_RE.search(s) and not s.startswith(("|", "#")):
            i += 1
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


_NATURE_LABEL_RE = re.compile(r"^[\u4e00-\u9fa5]{2,10}/[\u4e00-\u9fa5]{2,12}$")


def _drop_dangling_nature_label(text: str, title: str = "") -> str:
    """删"事件概述"里孤立的第二份事件性质取值（同一字段被模型写了两遍）。"""
    if "事件概述" not in (title or ""):
        return text
    out: list[str] = []
    for ln in (text or "").splitlines():
        if _NATURE_LABEL_RE.match(ln.strip()) and any(
                "事件性质判断" in prev for prev in out[-4:]):
            continue
        out.append(ln)
    return "\n".join(out)


def _split_inline_quote_and_labels(text: str) -> str:
    """把句中内嵌的 "> 引文" 拆成独立引用块，并在 "**标签**：" 行前补空行。

    模型常把官方原文以 "；> 原文…" 直接接在段尾，markdown 不认行中 > ，
    导出后正文出现裸的 ">" 且下一段 "**数据口径与局限**：" 被并进同一段。
    """
    out: list[str] = []
    for ln in (text or "").splitlines():
        s = ln.rstrip()
        if not s.startswith(">") and ">" in s:
            m = re.search(r"(?<=[。；！？”’)）])>\s*", s)
            if m:
                head, tail = s[:m.start()], s[m.end():]
                if head.strip():
                    out.append(head.rstrip())
                if tail.strip():
                    out.extend(["", "> " + tail.strip()])
                continue
        is_label = bool(re.match(r"^\*\*[^*]{2,20}\*\*[：:]", s))
        if is_label and out and out[-1].strip() and not out[-1].strip().startswith(("|", "#")):
            out.append("")
        out.append(s)
    return "\n".join(out)


def _ensure_heading_blank_lines(text: str) -> str:
    """三级/四级标题前后补空行（模型常把标题与正文写在同一行块里）。"""
    lines = text.split("\n")
    out: list[str] = []
    for i, ln in enumerate(lines):
        if _MD_HEADING_RE.match(ln.strip()):
            while out and not out[-1].strip():  # 标题前只留一个空行
                out.pop()
            if out:
                out.append("")
            out.append(ln.rstrip())
            if i + 1 < len(lines) and lines[i + 1].strip():
                out.append("")
            continue
        out.append(ln)
    return "\n".join(out)


def _ensure_sentence_terminators(text: str) -> str:
    """给被清洗删掉尾句后留下断尾的正文段落补句号。

    数字/假溯源清洗是按分句删除的：一句"…占比升至58%。客户黏性…延伸。"里删掉前半句后，
    后半段仍是完整判断，但不少情况下原文的分句本就不带标点、由被删分句收尾，
    渲染出来就是"…运维服务延伸"这种断头断尾的残句。只对纯正文行（长句、CJK 结尾）补"。"。
    """
    out = []
    for ln in (text or "").splitlines():
        s = ln.rstrip()
        t = s.strip()
        if (len(t) >= 20 and re.search(r"[\u4e00-\u9fa5]$", t)
                and not t.startswith(("#", "|", ">", "-", "*", "[", "!", "图片", "表"))):
            s = s + "。"
        out.append(s)
    return "\n".join(out)


def _make_anchor(text: str) -> str:
    return re.sub(r"[^\w\s-]", "", text).strip().replace(" ", "-").lower()[:40]


def _build_toc(sections: list[dict]) -> str:
    lines = ["## 目录", ""]
    for sec in sections:
        level = sec.get("level", 2)
        title = sec["title"]
        indent = "  " * (level - 2)
        lines.append(f"{indent}- [{title}](#{_make_anchor(title)})")
    lines.append("")
    return "\n".join(lines)


def _credibility_stats(claims: list[dict]) -> tuple[int, int, int]:
    """(total, low, high) 统计，供量化警示与前置警示共用。"""
    total = len(claims)
    low = sum(1 for c in claims if c.get("confidence") == "低")
    high = sum(1 for c in claims if c.get("confidence") == "高")
    return total, low, high


def _build_credibility_alert(claims: list[dict]) -> str:
    """执行摘要后的前置强警示（审核高频问题"高可信为零/低可信过半却无正文强提示"）。

    触发条件与证据索引页的量化警示一致：低可信占比 >50%，或高可信为 0。
    """
    if not claims:
        return ""
    total, low, high = _credibility_stats(claims)
    if high == 0:
        return ("> 【数据可靠性警示】本报告全部核心事实与数据**均未获权威信源独立验证**"
                f"（{total} 条声明中高可信度为 0 条）。**全文结论请按假设看待，"
                "用于决策前必须对每一关键数字独立核实**。")
    if total and low / total > 0.5:
        return (f"> 【数据可靠性警示】本报告 {total} 条声明中 {low} 条（{low / total:.0%}）可信度为"
                "“低/待核实”（多为检索无源的推演结论），**正文相关结论请按假设看待，使用前必须独立核实**。")
    return ""


def _clean_cell(value: str, fallback: str = "—") -> str:
    s = (value or "").strip().replace("\n", " ").replace("|", "\\|")
    return s or fallback


def _url_domain(url: str) -> str:
    m = re.match(r"https?://([^/]+)", url or "")
    return (m.group(1) if m else "").lower().removeprefix("www.")


def _build_sources_block(claims: list[dict]) -> str:
    """参考来源：编号 [n] 与正文角标一一对应（模板：编号|来源标题|媒体/机构|发布时间|链接/出处）。

    按模板要求，链接列只展示域名（蓝色下划线标题本身即指向原文），不展示整段裸 URL。
    发布时间没有一条真实数据时整列删掉——整列都是"—"属于占位符，不可出现在对外报告里。
    """
    if not claims:
        return ""
    lines = ["---", "", "## 参考来源", ""]
    def _is_inference(c: dict) -> bool:
        url = (c.get("url") or "").strip().lower()
        if url.startswith(("http://", "https://")):
            return False
        src = (c.get("source_title") or c.get("source") or "").strip()
        return src in ("", "模型推断", "分析推断", "—", "-")

    # 无外部来源的推断条目连成一段范围行，避免参考来源表出现十几行
    # "模型推断 | 模型推断 | — | 待核实" 的噪音（编号仍与正文角标一一对应）
    rows: list[tuple[str, str, str, str, str]] = []  # 编号|来源标题|媒体/机构|发布时间|链接/出处
    run: list[str] = []

    def _flush_run() -> None:
        if not run:
            return
        ids = f"[{run[0]}]" if len(run) == 1 else f"[{run[0]}]–[{run[-1]}]"
        rows.append((ids, "分析推断（无外部来源）", "本报告推导", "", "本报告推导，无外部链接"))
        run.clear()

    for n, c in enumerate(claims, start=1):
        cid = c.get("id", "") or str(n)
        if _is_inference(c):
            run.append(cid)
            continue
        _flush_run()
        title = _clean_cell(c.get("source_title") or "", "")
        if not title:
            title = _clean_cell(c.get("source") or "", "待核实")
        url = (c.get("url") or "").strip()
        has_url = url.lower().startswith(("http://", "https://"))
        if has_url:
            title = f"[{title}]({url})"
        media = _clean_cell(c.get("source") or c.get("source_title") or "")
        date = _clean_cell(c.get("date") or c.get("publish_date") or "", "")
        domain = _url_domain(url) if has_url else ""
        link = f"[{domain}]({url})" if domain else "待核实"
        rows.append((f"[{cid}]", title, media, "" if date in ("—", "-") else date, link))
    _flush_run()

    if any(r[3] for r in rows):
        lines += ["| 编号 | 来源标题 | 媒体/机构 | 发布时间 | 链接/出处 |",
                  "|------|----------|-----------|----------|-----------|"]
        lines += [f"| {a} | {b} | {c} | {d or '—'} | {e} |" for a, b, c, d, e in rows]
    else:
        lines += ["| 编号 | 来源标题 | 媒体/机构 | 链接/出处 |",
                  "|------|----------|-----------|-----------|"]
        lines += [f"| {a} | {b} | {c} | {e} |" for a, b, c, _d, e in rows]
    lines.append("")
    return "\n".join(lines)


def _build_evidence_note(claims: list[dict]) -> str:
    """精简证据说明：可信度分级与条数统计（替代原长篇证据索引，置于正式报告附录）。"""
    if not claims:
        return ""
    total, low, high = _credibility_stats(claims)
    mid = total - low - high
    with_url = sum(1 for c in claims if (c.get("url") or "").lower().startswith(("http://", "https://")))
    lines = [
        "## 精简证据说明",
        "",
        "| 可信度 | 条数 | 判定口径 |",
        "|--------|------|----------|",
        f"| 高 | {high} | 官方原文、交易所披露或权威媒体可直接核实 |",
        f"| 中 | {mid} | 方向可信但关键细节未获独立来源确认 |",
        f"| 低 | {low} | 检索无源或属分析推断，正文已标“待核实” |",
        "",
        f"全文共 {total} 条可追溯陈述，其中 {with_url} 条附有原文链接；"
        "分级明细与逐条核查过程保留在内部质量附件，不占正式报告篇幅。",
        "",
    ]
    return "\n".join(lines)


def _build_disclaimer() -> str:
    return (
        "## 分析边界与免责声明\n\n"
        "- 行业逻辑分析属于推断，不代表新增可核验事实；证据不足处已标注“待核实”。\n"
        "- 数据来源存在检索索引滞后与统计口径差异，前瞻性判断以给定假设为前提。\n"
        "- 本报告由 AI 基于事件描述、舆情信息及联网检索自动生成；标注“待核实”或可信度为"
        "“低”的内容，使用前请务必独立核实。\n"
        "- 本报告仅供研究参考，不构成投资、法律或经营决策依据。\n"
    )


_REVIEW_VERDICT_CN = {"pass": "通过", "revise": "有保留通过（以下问题已标注，使用前请注意）", "reject": "拒绝输出"}


def _build_review_block(review: dict) -> str:
    """自动审核记录（对外输出门禁的留痕）。"""
    if not review:
        return ""
    verdict = review.get("verdict", "")
    if verdict not in _REVIEW_VERDICT_CN:
        return ""
    lines = [
        "---\n\n",
        "## 自动审核记录\n\n",
        f"- **审核结论**：{_REVIEW_VERDICT_CN[verdict]}\n",
        f"- **审核意见**：{review.get('summary', '')}\n",
    ]
    issues = review.get("issues") or []
    if issues:
        lines.append("\n**审核发现的问题**：\n\n")
        lines.extend(f"- {i}\n" for i in issues[:10])
    return "".join(lines)


def render_internal_appendix(run_meta: dict) -> str:
    """内部质量附件（发布门禁记录、自动审核记录），与正式报告分离留档。"""
    gates = (run_meta or {}).get("gates") or {}
    review = (run_meta or {}).get("review") or {}
    parts = ["# 内部质量附件：发布门禁与自动审核记录", "",
             "> 本附件仅供内部质量管理使用，不随正式报告对外交付。", ""]
    gate_txt = _build_gate_block(gates)
    review_txt = _build_review_block(review)
    if gate_txt:
        parts.append(gate_txt)
    if review_txt:
        parts.append(review_txt)
    if not gate_txt and not review_txt:
        return ""
    return "\n".join(parts)


def _build_sentiment_block(sentiment: dict) -> str:
    if not sentiment:
        return ""
    hotness = sentiment.get("hotness", "中")
    senti = sentiment.get("sentiment", "中性")
    topics = sentiment.get("topics", []) or []
    summary = sentiment.get("summary", "")
    lines = [
        "## 舆情速览",
        "",
        f"- **热度**：{hotness}",
        f"- **情绪倾向**：{senti}",
        f"- **焦点主题**：{'、'.join(topics) if topics else '—'}",
        f"- **概括**：{summary or '—'}",
        "",
        "---",
        "",
    ]
    return "\n".join(lines)


_ISO_DT_RE = re.compile(r"\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}:\d{2}Z?)?")


def _fmt_event_time(raw: str) -> str:
    """事件卡时间美化：LLM 常返回 ISO 区间（如 2026-09-23T00:00:00Z/2026-09-25T23:59:59Z），
    压缩为“2026-09-23 至 2026-09-25”；单点日期去掉时分秒。其余原样返回。"""
    if not raw:
        return "未知"
    stamps = _ISO_DT_RE.findall(raw)
    if not stamps:
        return raw
    dates = [s[:10] for s in stamps]
    if len(dates) >= 2 and dates[0] != dates[1]:
        return f"{dates[0]} 至 {dates[-1]}"
    return dates[0]


_CITE_NUM_RE = re.compile(r"\[(\d+)\](?!（待核实）)")

# 事件时间占位符（LLM 常返回"未知""2026年XX月"），需从正文/声明原文确定性回填
_TIME_PLACEHOLDER_RE = re.compile(r"^\s*$|未知|不详|待定|未明确|不明|[XxＸ]{2,}")
_FULL_DATE_RE = re.compile(r"(20\d{2})[-年/.](\d{1,2})[-月/.](\d{1,2})日?")
_DECADE_RE = re.compile(r"(20\d{2})年\s*(\d{1,2})月\s*(上|中|下)旬")


def _backfill_event_time(event: dict, claims: list[dict],
                         summary: str, sections: list[dict]) -> dict:
    """发生时间为占位符时，从执行摘要/声明原文/章节正文提取出现最多的完整日期。

    只补元数据展示，不改动正文；附"据报告正文提取"以区分模型给定值。
    """
    raw = str(event.get("time") or "").strip()
    if raw and not _TIME_PLACEHOLDER_RE.search(raw):
        return event
    corpus = [str(summary or "")]
    for c in claims or []:
        corpus.append(f"{c.get('statement', '')} {c.get('quote', '')}")
    for s in (sections or [])[:4]:
        corpus.append(str(s.get("content") or ""))
    hits: Counter[str] = Counter()
    for text in corpus:
        for m in _FULL_DATE_RE.finditer(text):
            hits[f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"] += 1
    if hits:
        best = hits.most_common(1)[0][0]
        out = dict(event)
        out["time"] = f"{best}（据报告正文提取）"
        return out
    # 没有完整日期：优先找"2026年10月下旬"这类旬次表述，再退到年月
    decade: Counter[str] = Counter()
    for text in corpus:
        for m in _DECADE_RE.finditer(text):
            decade[f"{int(m.group(1))}年{int(m.group(2))}月{m.group(3)}旬"] += 1
    out = dict(event)
    if decade:
        out["time"] = f"{decade.most_common(1)[0][0]}（据报告正文提取）"
        return out
    m = re.search(r"(20\d{2})\s*[-年/.]\s*(\d{1,2})", raw)
    if m:
        out["time"] = f"{int(m.group(1))}年{int(m.group(2))}月（具体日期未披露）"
        return out
    return event


def _mark_low_conf_citations(content: str, claims: list[dict]) -> str:
    """正文引用标记：被引声明可信度=低 的 [n] 后补"（待核实）"。

    审核高频问题"低可信数字以确定语态+引用编号呈现，与高可信外观无别"
    （事实性裸奔）的确定性根治。声明表已有完整可信度列，此处只做正文视觉区分。
    """
    low_ids: set[int] = set()
    for n, c in enumerate(claims, start=1):
        if c.get("confidence") != "低":
            continue
        try:
            low_ids.add(int(c.get("id") or n))
        except (TypeError, ValueError):
            low_ids.add(n)
    if not low_ids:
        return content

    def _mark(m: re.Match) -> str:
        return f"{m.group(0)}（待核实）" if int(m.group(1)) in low_ids else m.group(0)

    return _CITE_NUM_RE.sub(_mark, content)


def _build_gate_block(gates: dict) -> str:
    """发布门禁记录（审核/门禁结果留痕）。"""
    if not gates:
        return ""
    status = "通过" if gates.get("passed") else "阻断"
    lines = [
        "---",
        "",
        "## 发布门禁记录",
        "",
        f"- **门禁结论**：{status}",
        f"- **发布状态**：{gates.get('publication_status', '—')}",
        "- **检查项**：",
    ]
    for chk in gates.get("checks") or []:
        mark = "通过" if chk.get("passed") else "未通过"
        lines.append(f"  - 【{mark}】{chk.get('name', '—')}：{chk.get('detail', '')}")
    blockers = gates.get("blockers") or []
    if blockers:
        lines.append("- **阻断原因**：")
        lines.extend(f"  - {b}" for b in blockers)
    warnings = gates.get("warnings") or []
    if warnings:
        lines.append("- **提示**：")
        lines.extend(f"  - {w}" for w in warnings[:8])
    lines.append("")
    return "\n".join(lines)


def _gate_banner(gates: dict) -> str:
    if not gates or gates.get("passed"):
        return ""
    reasons = "；".join((gates.get("blockers") or [])[:2])
    return ("> 【发布阻断】本报告未通过发布门禁，**禁止对外交付**。"
            + (f"原因：{reasons}" if reasons else ""))


def render_blocked_report(event_desc: str, verification: dict, gates: dict) -> str:
    """核心事件无法确认时输出的阻断说明（不生成任何分析正文）。"""
    title = re.sub(r"\s+", " ", (event_desc or "").strip())[:48] or "未命名事件"
    status = (verification or {}).get("status", "not_found")
    note = (verification or {}).get("note", "")
    lines = [
        f"# 事件无法确认：{title}",
        "",
        "> 【发布阻断】核心事件未通过真实性核验，**本报告未生成任何分析正文**。",
        "> 在确认事件真实存在且获得权威信源支持前，禁止对外交付。",
        "",
        "## 核验记录",
        "",
        f"- **核验结论**：{status}",
        f"- **说明**：{note or '未在公开权威信源中检索到对该事件的支持'}",
    ]
    sources = (verification or {}).get("authoritative_sources") or []
    if sources:
        lines.append("- **检索到的相关权威来源**：")
        for s in sources:
            lines.append(f"  - {s.get('name', '—')}：{s.get('url', '')}")
    contradictions = (verification or {}).get("contradictions") or []
    if contradictions:
        lines.append("- **与事件描述矛盾的发现**：")
        lines.extend(f"  - {c}" for c in contradictions[:6])
    lines.append("")
    lines.append(_build_gate_block(gates))
    lines.append("")
    lines.append("> 处理建议：核实事件来源后重新提交；若事件确属内部信息，"
                 "请使用 `--allow-unverified-event` 显式豁免，并仅作内部稿使用。")
    return "\n".join(lines)


def _build_meta_lines(meta: dict, event: dict) -> list[str]:
    """交付元数据（报告编号/编制单位/审核状态）行。"""
    lines = []
    if meta.get("report_no"):
        lines.append(f"**报告编号**：{meta['report_no']}  ")
    if meta.get("org"):
        lines.append(f"**编制单位**：{meta['org']}  ")
    if meta.get("status"):
        lines.append(f"**审核状态**：{meta['status']}  ")
    if meta.get("version_label"):
        lines.append(f"**版本**：{meta['version_label']}  ")
    return lines


def _render_common(data: dict, *, company: bool) -> str:
    """事件影响 / 企业利好两种报告的公共渲染逻辑。"""
    title = data.get("title", "事件驱动型商业分析报告")
    event = data.get("event", {})
    meta = dict(data.get("meta", {}) or {})
    gate_status = ((data.get("gates") or {}).get("publication_status") or "").strip()
    if gate_status:
        meta["status"] = gate_status
    summary = data.get("executive_summary", "")
    sections = data.get("sections", [])
    claims = data.get("claims", [])
    sentiment = data.get("sentiment")
    if not company:
        event = _backfill_event_time(event, claims, summary, sections)

    # 首页：标题 → 2-3 行元数据 → 蓝色分隔线 → 执行摘要 → 舆情速览 → 目录
    if company:
        report_title = f"{event.get('company') or title}：企业经营利好与战略突破报告"
    else:
        report_title = f"{event.get('name') or title}：商业影响与战略跟进报告"

    parts = [f"# {report_title}", ""]

    banner = _gate_banner(data.get("gates"))
    if banner:
        parts.extend([banner, ""])

    # 交付元数据压缩为 2 行（正式报告不展示内部审核状态）
    meta_line1 = []
    if meta.get("org"):
        meta_line1.append(f"**编制单位**：{meta['org']}")
    meta_line1.append(f"**生成时间**：{datetime.now().strftime('%Y-%m-%d')}")
    parts.append("　　".join(meta_line1))
    parts.append("")
    meta_line2 = []
    if not company and event.get("time"):
        meta_line2.append(f"**事件时间**：{_fmt_event_time(event['time'])}")
    if not company and event.get("location"):
        meta_line2.append(f"**事件地点**：{event['location']}")
    if meta.get("report_no"):
        meta_line2.append(f"**报告编号**：{meta['report_no']}")
    if meta_line2:
        parts.append("　　".join(meta_line2))
        parts.append("")
    parts.append("---")
    parts.append("")

    parts.append("## 执行摘要")
    parts.append("")
    parts.append(summary or "（待生成）")
    parts.append("")
    alert = _build_credibility_alert(claims)
    if alert:
        parts.append(alert)
        parts.append("")

    parts.append(_build_sentiment_block(sentiment))
    # 2026-10-29 用户要求：PDF/Word 目录排版不好看，正式报告不再输出目录章节

    for sec in sections:
        parts.append(f"{'#' * sec.get('level', 2)} {sec['title']}")
        parts.append("")
        content = _dedupe_risk_repeat(sec.get("content", "").strip(), sec["title"])
        content = _normalize_risk_chapter(content, sec["title"])
        content = _mark_low_conf_citations(content, claims)
        content = _strip_overview_numbering(content)
        content = _drop_repeated_sentences(content)
        content = _drop_dangling_nature_label(content, sec["title"])
        content = _split_inline_quote_and_labels(content)
        content = _split_merged_blockquotes(content)
        content = _fix_orphan_numbering(content)
        content = _normalize_stray_headings(content)
        content = _repair_table_separators(content)
        content = _pad_short_table_rows(content)
        content = _normalize_md_tables(content)
        content = _drop_empty_bold_labels(content)
        content = _drop_deleted_subsections(content)
        content = _fold_thin_subsections(content)
        content = _drop_empty_subsections(content)
        content = _renumber_subsections(content)
        content = _ensure_sentence_terminators(content)
        content = _ensure_heading_blank_lines(content)
        parts.append(content)
        parts.append("")

    parts.append(_build_sources_block(claims))
    parts.append(_build_evidence_note(claims))
    parts.append("")
    parts.append(_build_disclaimer())
    return "\n".join(parts)


def render_event_report(data: dict) -> str:
    """Render event-impact report from structured JSON."""
    return _render_common(data, company=False)


def render_company_benefit_report(data: dict) -> str:
    """Render company-benefit report from structured JSON."""
    return _render_common(data, company=True)


def render_deep_research_report(data: dict) -> str:
    """公司深度研究报告：首页行情卡 + 目录 + 章节 + 声明/引用/来源附录。"""
    title = data.get("title", "公司深度研究报告")
    meta = data.get("meta", {}) or {}
    claims = data.get("claims", [])
    sections = data.get("sections", [])

    cover_marker = "<!-- COVER -->\n\n" if meta.get("cover") else ""
    parts = [cover_marker, f"# {title}", ""]
    if data.get("subtitle"):
        parts.append(f"**{data['subtitle']}**")
        parts.append("")

    # 交付元数据 + 行情卡
    meta_lines = _build_meta_lines(meta, {})
    parts.extend(meta_lines)
    parts.append(f"**公司**：{data.get('company', '—')}（{data.get('ticker', '—')}）  ")
    parts.append(f"**数据基准日**：{data.get('as_of') or '—'}  ")
    if data.get("price"):
        parts.append(f"**现价**：{data['price']} 元  ")
    if data.get("market_cap"):
        parts.append(f"**总市值**：{data['market_cap']} 亿元  ")
    if data.get("shares"):
        parts.append(f"**总股本**：{data['shares']} 亿股  ")
    parts.append(f"**生成时间**：{datetime.now().strftime('%Y-%m-%d %H:%M')}")
    parts.append("")
    if data.get("stale_note"):
        parts.append(f"> 【时效】**数据时效提示**：{data['stale_note']}")
        parts.append("")
    parts.append("---")
    parts.append("")

    parts.append(_build_toc(sections))

    for sec in sections:
        parts.append(f"{'#' * sec.get('level', 2)} {sec['title']}")
        parts.append("")
        parts.append(sec.get("content", "").strip())
        parts.append("")

    parts.append(_build_claims_block(claims))
    parts.append(_build_references_block(claims))

    sources_md = (data.get("sources_md") or "").strip()
    if sources_md:
        parts.append("---")
        parts.append("")
        parts.append("## 附录：主要信息来源")
        parts.append("")
        parts.append(sources_md)
        parts.append("")

    parts.append(_build_disclaimer())
    return "\n".join(parts)


if __name__ == "__main__":
    sample = {
        "title": "测试事件影响报告",
        "event": {"name": "台风摩羯", "type": "自然灾害", "time": "2024-09", "location": "海南"},
        "executive_summary": "本次台风对海南橡胶、热带水果种植及港口物流造成阶段性冲击。",
        "sections": [
            {"title": "事件概述", "level": 2, "content": "摩羯台风于2024年9月登陆海南，造成橡胶园大面积受损[1]。"},
            {"title": "产业链传导", "level": 2, "content": "橡胶断供将传导至轮胎制造行业[2]。"},
        ],
        "claims": [
            {"id": "1", "statement": "摩羯台风造成海南橡胶园大面积受损", "source": "海南省农业农村厅通报", "confidence": "高"},
            {"id": "2", "statement": "海南橡胶种植面积占全国约40%", "source": "国家统计局/行业研报", "confidence": "高"},
        ],
    }
    print(render_event_report(sample))
