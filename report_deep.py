#!/usr/bin/env python3
"""公司深度研究报告生成器（对标券商深度研报质量：数据密度 + 估值重算 + 溯源）。

流程（Stage1 数据先行 → Stage2 叙述生成 → 本地组装表格/估值）：
- Stage1a 基本面搜集（强制联网）：概况/主营/份额/财务表/负债现金流/时间线
- Stage1b 市场与估值搜集（强制联网）：现价/估值/可比公司/盈利预测
- Stage2   叙述生成（投资要点/基本面/动态/评价记分卡/专题/风险，不联网）
- 本地组装：财务表/可比表/PE 情景矩阵/简化 DCF/综合估值矩阵全部 Python 计算，
  不经 LLM 转述，数字只出现一次（Stage1），杜绝表格编造。

防幻觉：关键数字必须来自检索并附 URL（claims 机制复用）；检索不到的写"待核实"；
估值假设（PE 区间/WACC/增速）明示为假设。

用法：
    python3 report_deep.py --stock "紫光股份 000938.SZ" --export all
    python3 report_deep.py --stock "宁德时代 300750.SZ" --output 宁德深度.md --export md
"""

import argparse
import json
import logging
import re
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator

from report_langchain_framework import (
    ClaimItem,
    ReportFramework,
    _invoke_with_retry,
)
from report_renderer import render_deep_research_report
from report_export import export_report

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)


class _StrModel(BaseModel):
    """LLM 常把数字输出为 JSON float/int，统一在校验前强制转字符串。"""

    @field_validator("*", mode="before")
    @classmethod
    def _coerce_scalars(cls, v):
        if isinstance(v, bool):
            return v
        if isinstance(v, (int, float)):
            return str(v)
        if isinstance(v, list):
            return [str(i) if isinstance(i, (int, float)) and not isinstance(i, bool) else i
                    for i in v]
        return v


# ---------------------------------------------------------------------------
# Stage1 结构化数据模型
# ---------------------------------------------------------------------------

class SourceItem(_StrModel):
    name: str = ""       # 来源名称（含标题/机构）
    date: str = ""       # 发布日期
    url: str = ""        # 真实链接（检索不到留空）
    note: str = ""


class Row(_StrModel):
    """通用表格行：cells 为单元格文本，按列对齐渲染。"""
    cells: list[str] = Field(default_factory=list)


class BasicData(_StrModel):
    """Stage1a：基本面与财务数据。"""

    company: str = ""
    ticker: str = ""
    as_of: str = ""
    profile_rows: list[Row] = Field(default_factory=list)      # 公司概况表（项目/内容…）
    segment_rows: list[Row] = Field(default_factory=list)      # 主营结构表
    segment_headers: list[str] = Field(default_factory=list)   # 表头（如 板块/收入/占比/同比/备注）
    position_rows: list[Row] = Field(default_factory=list)     # 行业地位表（产品/份额/排名/趋势）
    strategy_points: list[str] = Field(default_factory=list)   # 战略方向要点
    fin_headers: list[str] = Field(default_factory=list)       # 财务表表头（指标/2021/…/2026H1）
    fin_rows: list[Row] = Field(default_factory=list)          # 核心财务表（每行首格为指标名）
    fin_notes: list[str] = Field(default_factory=list)         # 财务解读要点
    debt_points: list[str] = Field(default_factory=list)       # 资产负债与现金流要点
    timeline_rows: list[Row] = Field(default_factory=list)     # 近期大事时间线（日期/事件…）
    sources: list[SourceItem] = Field(default_factory=list)
    claims: list[ClaimItem] = Field(default_factory=list)


class PeerRow(_StrModel):
    cells: list[str] = Field(default_factory=list)  # 公司/市值/PE(TTM)/PB/2025净利/2026E净利/2026E增速


class MarketData(_StrModel):
    """Stage1b：市场定价与估值数据。"""

    price: str = ""            # 现价（元）
    price_date: str = ""
    market_cap: str = ""       # 总市值（亿）
    shares: str = ""           # 总股本（亿股）
    pe_ttm: str = ""
    pb: str = ""
    ps: str = ""
    peers: list[PeerRow] = Field(default_factory=list)
    peers_year_a: str = ""     # peers 实际数据年度（如 "2023"）
    peers_year_e: str = ""     # peers 预测数据年度（如 "2026"）
    peers_note: str = ""       # 可比均值/区间说明
    profit_2026e: str = ""     # 2026E 归母净利一致预期（亿）
    profit_2027e: str = ""     # 2027E 归母净利（亿）
    forecast_note: str = ""    # 预测口径说明（券商区间/一致预期）
    consensus_target: str = "" # 机构目标价均值（元，无则空）
    valuation_notes: list[str] = Field(default_factory=list)  # 定价解读/分歧点
    sources: list[SourceItem] = Field(default_factory=list)
    claims: list[ClaimItem] = Field(default_factory=list)


class ScorecardRow(_StrModel):
    dimension: str = ""   # 维度（成长性/盈利质量/…）
    score: str = ""       # 得分（5分制）
    trend: str = ""       # 趋势（↑/↓/→）
    comment: str = ""     # 简评


class Chapter(_StrModel):
    title: str = ""
    content: str = ""


class WriterData(_StrModel):
    """Stage2：叙述章节（表格章节由本地组装）。"""

    report_title: str = ""
    subtitle: str = ""
    investment_points: list[str] = Field(default_factory=list)  # 投资要点 bullets
    chapters: list[Chapter] = Field(default_factory=list)       # 二/四/五/七/八章叙述（五含记分卡行）
    scorecard_rows: list[ScorecardRow] = Field(default_factory=list)
    valuation_comment: str = ""       # 估值对标要点与结论叙述
    sensitivity_points: list[str] = Field(default_factory=list)  # 敏感性提示
    special_topic_title: str = ""     # 第七章专题标题
    risk_points: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Stage1 提示词
# ---------------------------------------------------------------------------

_DATA_RULES = """【数据纪律（最高优先级）】
1. 所有数字必须来自你实际检索到的公司公告/年报/权威财经数据（如巨潮资讯、交易所、东方财富、同花顺、IDC 等）或用户给定信息；检索不到的字段留空字符串，绝不编造。
2. 每个关键数字（财务数据、份额、价格、预测）在 claims 中给出陈述 + 真实 URL + 原文片段（quote）；quote 必须逐字摘自来源。
3. 表格行只填检索到的年份/项目；缺失年份填空字符串 ""，不要估算补齐。
4. sources 列出实际使用的主要信息来源（名称/日期/URL）。
5. 优先检索并使用最新数据（最新年报/半年报/行情）；若最新可得数据早于当前 6 个月以上，必须在 fin_notes 或 valuation_notes 中明确标注"数据时点偏旧"。
6. 中期数据（半年报/季报）在表头明确标注期间（如 "2024H1"），不得把中期数据填入年度列。"""

BASIC_PROMPT = """你是资深行业研究员。请针对以下上市公司，通过联网检索搜集基本面与财务数据，输出严格 JSON（不要 Markdown 代码块、不要解释文字）。

""" + _DATA_RULES + """

JSON 结构：
{{
  "company": "公司全称",
  "ticker": "代码",
  "as_of": "数据基准日（YYYY-MM-DD）",
  "profile_rows": [{{"cells": ["项目", "内容"]}}],
  "segment_headers": ["板块", "收入(亿)", "占比", "同比", "备注"],
  "segment_rows": [{{"cells": ["ICT 基础设施", "768.5", "79.4%", "+41.1%", "…"]}}],
  "position_rows": [{{"cells": ["产品领域", "份额", "排名", "趋势"]}}],
  "strategy_points": ["战略要点1", "…"],
  "fin_headers": ["指标", "2021", "2022", "2023", "2024", "2025", "2026H1"],
  "fin_rows": [{{"cells": ["营业收入(亿元)", "676.4", "740.6", "…"]}}],
  "fin_notes": ["财务解读要点：增速、结构变化、异常项", "…"],
  "debt_points": ["资产负债率/商誉/现金流/分红等要点", "…"],
  "timeline_rows": [{{"cells": ["2026-09", "事件描述"]}}],
  "sources": [{{"name": "…年报/公告（机构，日期）", "date": "…", "url": "…", "note": ""}}],
  "claims": [{{"id": "1", "statement": "…", "source": "…", "source_title": "…", "quote": "原文片段", "url": "…", "confidence": "高"}}]
}}

财务表 fin_rows 至少覆盖：营业收入、归母净利润、扣非净利润、毛利率、加权ROE、经营现金流、研发投入（尽量多年份，缺失留空）。

【公司】
{stock}
"""

MARKET_PROMPT = """你是资深行业研究员。请针对以下上市公司，通过联网检索搜集最新市场定价与估值数据，输出严格 JSON（不要 Markdown 代码块、不要解释文字）。

""" + _DATA_RULES + """

JSON 结构：
{{
  "price": "现价（元）", "price_date": "行情日期",
  "market_cap": "总市值（亿）", "shares": "总股本（亿股）",
  "pe_ttm": "PE(TTM)", "pb": "PB", "ps": "PS",
  "peers": [{{"cells": ["可比公司", "市值(亿)", "PE(TTM)", "PB", "2025净利(亿)", "2026E净利(亿)", "2026E增速"]}}],
  "peers_year_a": "peers 实际净利的年度（如 2023，全体口径一致）",
  "peers_year_e": "peers 预测净利的年度（如 2026）",
  "peers_note": "可比均值/区间一句话",
  "profit_2026e": "2026E 归母净利一致预期（亿）",
  "profit_2027e": "2027E 归母净利（亿）",
  "forecast_note": "预测口径（如：券商研报区间 48-57 亿，取中值）",
  "consensus_target": "机构目标价均值（元，无则留空）",
  "valuation_notes": ["当前定价解读/市场分歧点", "…"],
  "sources": [{{"name": "…", "date": "…", "url": "…", "note": ""}}],
  "claims": [{{"id": "1", "statement": "…", "source": "…", "source_title": "…", "quote": "原文片段", "url": "…", "confidence": "高"}}]
}}

可比公司 peers 选 3-5 家业务最接近的 A 股/港股公司。所有 peers 的市值/PE/PB 必须为同一行情日，
净利列的年度口径必须一致（分别在 peers_year_a / peers_year_e 标注），增速列带 % 号。

【公司】
{stock}
"""

WRITER_PROMPT = """你是资深券商首席分析师。基于以下已核实的结构化数据，撰写公司深度研究报告的叙述章节。只输出严格 JSON。

【写作纪律】
1. 叙述中引用具体数字时必须与给定数据完全一致，不得新增给定数据之外的数字；需要外推判断时用"约/预计"并标注"(测算)"。
2. 投资要点 5-8 条 bullets，每条一个加粗小标题 + 量化支撑（如"**核心结论**：…(+33.9%)"）。
3. 第五章给出记分卡（scorecard_rows，5 分制）：成长性/盈利质量/财务稳健性/行业地位/治理与股权/战略执行力 等维度，附一句话简评。
4. 第七章专题：从给定数据中提炼一个最具投资含义的专项（如并购整合/产能投放/涨价弹性），自拟标题，做定量拆解。
5. 第八章风险提示 5-7 条。
6. valuation_comment：可比对标要点 + 综合估值结论叙述（100-200 字）；sensitivity_points：敏感性提示 2-3 条。

【基本面数据】
{basic_json}

【市场与估值数据】
{market_json}

JSON 结构：
{{
  "report_title": "公司（代码）深度研究报告",
  "subtitle": "副标题（一句话定位）",
  "investment_points": ["**要点**：…", "…"],
  "chapters": [{{"title": "二、公司基本面：…", "content": "正文 Markdown（可含小标题 #### 2.1 …）"}}, {{"title": "四、最新动态", "content": "…"}}, {{"title": "五、财务与战略综合评价", "content": "优势面/隐忧面叙述"}}, {{"title": "七、专题：…", "content": "…"}}, {{"title": "八、风险提示", "content": "…"}}],
  "scorecard_rows": [{{"dimension": "成长性", "score": "4.5", "trend": "↑", "comment": "…"}}],
  "valuation_comment": "…",
  "sensitivity_points": ["…", "…"],
  "special_topic_title": "七、专题：…",
  "risk_points": ["…"]
}}
"""


# ---------------------------------------------------------------------------
# 本地表格与估值计算（数字只出现一次，不经 LLM 转述）
# ---------------------------------------------------------------------------

def _md_table(headers: list[str], rows: list[list[str]], note: str = "") -> str:
    # 剔除数据全空的列（检索不到的年份留了表头但无数据，空列只会撑宽表格）
    if rows:
        keep = [ci for ci in range(len(headers))
                if any(ci < len(r) and str(r[ci] or "").strip() for r in rows)]
        if keep and len(keep) < len(headers):
            headers = [headers[ci] for ci in keep]
            rows = [[(r[ci] if ci < len(r) else "") for ci in keep] for r in rows]

    def esc(c: str) -> str:
        return str(c or "").replace("|", "\\|").replace("\n", " ")
    lines = ["| " + " | ".join(esc(h) for h in headers) + " |",
             "|" + "|".join("---" for _ in headers) + "|"]
    for r in rows:
        cells = [esc(c) for c in r] + [""] * (len(headers) - len(r))
        lines.append("| " + " | ".join(cells[:len(headers)]) + " |")
    if note:
        lines.append("")
        lines.append(f"*{note}*")
    return "\n".join(lines)


def _f(x: str) -> float | None:
    try:
        return float(str(x).replace(",", "").replace("约", "").strip())
    except (ValueError, TypeError):
        return None


def _pe_scenario_table(profit: float | None, shares: float | None,
                       scenarios: list[tuple[str, float, float, float]],
                       year: str, note: str) -> str | None:
    """PE 情景矩阵：情景=(名称, 净利(亿), PE下限, PE上限)。"""
    if profit is None or shares is None or shares <= 0:
        return None
    rows = []
    for name, p, lo, hi in scenarios:
        mv_lo, mv_hi = p * lo, p * hi
        rows.append([name, f"{p:.1f}", f"{lo:.0f}-{hi:.0f}x",
                     f"{mv_lo:.0f}-{mv_hi:.0f}亿 / {mv_lo / shares:.1f}-{mv_hi / shares:.1f}元"])
    return _md_table(["情景", f"{year}净利(亿)", "适用PE", "对应市值/股价"], rows, note)


def _dcf_table(ni0: float | None, shares: float | None,
               scenarios: list[tuple[str, float, list[float]]],
               note: str, g_term: float = 0.03) -> str | None:
    """简化 DCF（FCFE≈归母净利近似）：情景=(名称, WACC, 5年增速路径)。"""
    if ni0 is None or shares is None or shares <= 0:
        return None
    rows = []
    for name, wacc, g_path in scenarios:
        pv = 0.0
        ni = ni0
        for t, g in enumerate(g_path[:5], start=1):
            ni = ni * (1 + g)
            pv += ni / (1 + wacc) ** t
        tv = ni * (1 + g_term) / (wacc - g_term) / (1 + wacc) ** len(g_path[:5])
        ev = pv + tv
        rows.append([f"{name}：WACC {wacc * 100:.1f}%，g: {'→'.join(f'{g * 100:.0f}' for g in g_path[:5])}%",
                     f"{ni:.1f}", f"{pv:.0f}+{tv:.0f}", f"{ev:.0f}亿 / {ev / shares:.1f}元"])
    return _md_table(["假设", "显性期末净利(亿)", "终值PV+显性PV", "企业价值/股价"], rows, note)


def _latest_actual_profit(basic: BasicData) -> tuple[float | None, int | None]:
    """从财务表提取最新一期归母净利润及其年度（用于锚定估值增速）。"""
    for r in basic.fin_rows:
        if r.cells and "归母净利润" in r.cells[0]:
            best = None  # (value, col_idx)
            for ci, c in enumerate(r.cells[1:], start=1):
                v = _f(c)
                if v is not None:
                    best = (v, ci)
            if best:
                year = None
                if basic.fin_headers and best[1] < len(basic.fin_headers):
                    m = re.search(r"(20\d{2})", basic.fin_headers[best[1]])
                    if m:
                        year = int(m.group(1))
                return best[0], year
    return None, None


def _anchored_growth_path(g0: float, n: int = 5) -> list[float]:
    """增速路径：从 g0 线性衰减到 max(g0*0.4, 3%)。"""
    g_end = max(g0 * 0.4, 0.03)
    return [g0 + (g_end - g0) * t / (n - 1) for t in range(n)]


def _peer_pe_median(market: MarketData) -> float | None:
    """可比公司 PE(TTM) 中位数（第 3 列），用于锚定 PE  bands。"""
    pes = sorted(x for x in (_f(p.cells[2]) for p in market.peers if len(p.cells) > 2)
                 if x and x > 0)
    if len(pes) < 2:
        return None
    n = len(pes)
    return pes[n // 2] if n % 2 else (pes[n // 2 - 1] + pes[n // 2]) / 2


def _valuation_tables(market: MarketData, basic: BasicData | None = None) -> dict:
    """生成第六章全部表格。返回 {tables: {name: md}, matrix: md, missing: list[str]}。"""
    shares = _f(market.shares)
    p26, p27 = _f(market.profit_2026e), _f(market.profit_2027e)
    missing = []
    if p26 is None:
        missing.append("2026E 净利预测")
    if shares is None:
        missing.append("总股本")
    ya, ye = market.peers_year_a or "实际", market.peers_year_e or "预测"
    tables = {}
    tables["peers"] = _md_table(
        ["公司", "市值(亿)", "PE(TTM)", "PB", f"净利(亿,{ya}A)", f"净利(亿,{ye}E)", f"{ye}E增速"],
        [p.cells for p in market.peers],
        "表6-1 可比公司估值对标（" + (market.price_date or "基准日见首页") + "；"
        + (market.forecast_note or "净利为公开券商研报区间整理") + "）")
    # DCF 增速锚定：2026E 相对最新实际净利的复合增速，夹在 [-5%, 40%]
    g_base = None
    if p26 and basic:
        latest, year = _latest_actual_profit(basic)
        if latest and latest > 0 and year and year < 2026:
            g_base = (p26 / latest) ** (1 / (2026 - year)) - 1
    if g_base is None:
        g_base = 0.10
    g_base = min(max(g_base, -0.05), 0.40)
    # PE bands 锚定可比公司中位数；不足 2 家时回退固定 bands
    mpe = _peer_pe_median(market)
    if mpe:
        b26 = [("保守", 0.95, round(mpe * 0.75), round(mpe * 0.9)),
               ("中性", 1.00, round(mpe * 0.9), round(mpe * 1.1)),
               ("乐观", 1.10, round(mpe * 1.1), round(mpe * 1.25))]
        b27 = [("折价", 1.0, round(mpe * 0.7), round(mpe * 0.85)),
               ("中性", 1.0, round(mpe * 0.85), round(mpe * 1.0)),
               ("溢价", 1.0, round(mpe * 1.0), round(mpe * 1.15))]
        band_note = f"PE 区间锚定可比公司 PE(TTM) 中位数 {mpe:.1f}x"
    else:
        b26 = [("保守", 0.95, 20, 24), ("中性", 1.00, 25, 28), ("乐观", 1.10, 30, 34)]
        b27 = [("折价", 1.0, 18, 22), ("中性", 1.0, 22, 26), ("溢价", 1.0, 26, 30)]
        band_note = "PE 区间为假设（可比数据不足，未锚定）"
    if p26 and shares:
        base = p26
        tables["pe26"] = _pe_scenario_table(
            p26, shares,
            [(n, base * k, lo, hi) for n, k, lo, hi in b26],
            "2026E", f"表6-2 PE 法估值（2026E；净利 ±5%/±10%；{band_note}）") or ""
    if p27 and shares:
        base = p27
        tables["pe27"] = _pe_scenario_table(
            p27, shares,
            [(n, base * k, lo, hi) for n, k, lo, hi in b27],
            "2027E", f"表6-3 PE 法估值（2027E 贴现口径；{band_note}）") or ""
    if p26 and shares:
        tables["dcf"] = _dcf_table(
            p26, shares,
            [("保守", 0.10, _anchored_growth_path(g_base * 0.7)),
             ("中性", 0.095, _anchored_growth_path(g_base)),
             ("乐观", 0.09, _anchored_growth_path(min(g_base * 1.3, 0.40)))],
            f"表6-4 简化 DCF（5 年显性期+永续 3%；FCFE≈归母净利近似；增速锚定 2026E 一致预期"
            f"相对最新年报的复合增速 {g_base * 100:.1f}%，±30% 情景）") or ""
    # 综合矩阵：三方法中性值
    matrix_rows = []
    methods = []
    for key, label in (("pe26", "PE法(2026E)"), ("pe27", "PE法(2027E)"), ("dcf", "DCF")):
        t = tables.get(key)
        if not t:
            continue
        nums = re.findall(r"/ ([\d.]+)-([\d.]+)元", t)
        if key == "dcf":
            # DCF 表价格列是单值（"NNN亿 / MM.M元"），无区间格式
            singles = re.findall(r"/ ([\d.]+)元", t)
            if singles:
                v = float(singles[1])  # 中性行
                matrix_rows.append([f"{label}（中性）", f"{v:.1f}元"])
                methods.append((v, v))
        elif nums:
            lo, hi = float(nums[1][0]), float(nums[1][1])  # 中性行
            matrix_rows.append([f"{label}（中性）", f"{lo:.1f}-{hi:.1f}元"])
            methods.append((lo, hi))
    if methods:
        wlo = min(m[0] for m in methods)
        whi = max(m[1] for m in methods)
        matrix_rows.append(["**加权合理区间**", f"**{wlo:.0f}~{whi:.0f} 元**"])
        price = _f(market.price)
        if price:
            matrix_rows.append(["现价", f"{price:.2f} 元（{'区间内' if wlo <= price <= whi else '区间外'}）"])
        tables["matrix"] = _md_table(["方法", "合理区间"], matrix_rows,
                                     "表6-5 综合估值矩阵（多方法交叉验证）")
    if missing:
        logger.warning("估值计算缺数据，相关表格已跳过: %s", missing)
    return tables


# ---------------------------------------------------------------------------
# 组装与生成
# ---------------------------------------------------------------------------

def compose_sections(writer: WriterData, basic: BasicData, market: MarketData,
                     tables: dict) -> list[dict]:
    """按 8 章骨架组装 sections（叙述 + 本地表格）。"""
    sections = []

    # 一、投资要点
    pts = "\n".join(f"- {p}" for p in writer.investment_points)
    sections.append({"title": "一、投资要点（Executive Summary）", "level": 2, "content": pts})

    # 二、公司基本面：叙述 + 概况表 + 主营表 + 份额表
    def _chapter(prefix: str) -> str:
        for c in writer.chapters:
            if c.title.startswith(prefix):
                return c.content
        return ""
    basic_text = _chapter("二")
    seg_h = basic.segment_headers or ["板块", "收入", "占比", "同比", "备注"]
    parts = [basic_text]
    if basic.profile_rows:
        parts.append(_md_table(["项目", "内容"], [r.cells for r in basic.profile_rows], "表2-1 公司概况"))
    if basic.segment_rows:
        parts.append(_md_table(seg_h, [r.cells for r in basic.segment_rows], "表2-2 分业务结构"))
    if basic.position_rows:
        parts.append(_md_table(["产品领域", "份额", "排名", "趋势"],
                               [r.cells for r in basic.position_rows], "表2-3 行业地位（份额口径见来源）"))
    if basic.strategy_points:
        parts.append("#### 战略方向\n\n" + "\n".join(f"- {p}" for p in basic.strategy_points))
    sections.append({"title": "二、公司基本面", "level": 2, "content": "\n\n".join(parts)})

    # 三、财务分析：叙述 + 核心财务表 + 要点
    fin_text = "\n".join(f"- {p}" for p in (basic.fin_notes or []))
    parts = [fin_text]
    if basic.fin_rows:
        headers = basic.fin_headers or (["指标"] + [""] * (len(basic.fin_rows[0].cells) - 1))
        parts.append(_md_table(headers, [r.cells for r in basic.fin_rows], "表3-1 核心财务数据一览"))
    if basic.debt_points:
        parts.append("#### 资产负债与现金流\n\n" + "\n".join(f"- {p}" for p in basic.debt_points))
    sections.append({"title": "三、财务分析", "level": 2, "content": "\n\n".join(parts)})

    # 四、最新动态：叙述 + 时间线表
    dyn_text = _chapter("四")
    parts = [dyn_text]
    if basic.timeline_rows:
        parts.append(_md_table(["日期", "事件"], [r.cells for r in basic.timeline_rows],
                               "表4-1 近期关键事件时间线（节选）"))
    sections.append({"title": "四、最新动态", "level": 2, "content": "\n\n".join(parts)})

    # 五、综合评价：叙述 + 记分卡
    eval_text = _chapter("五")
    parts = [eval_text]
    if writer.scorecard_rows:
        parts.append(_md_table(["维度", "得分(5分制)", "趋势", "简评"],
                               [[r.dimension, r.score, r.trend, r.comment] for r in writer.scorecard_rows],
                               "表5-1 综合记分卡（测算，主观评分仅供框架参考）"))
    sections.append({"title": "五、财务与战略综合评价", "level": 2, "content": "\n\n".join(parts)})

    # 六、估值对标与重算：叙述 + 表格群
    parts = []
    if market.pe_ttm:
        parts.append(f"截至 {market.price_date or '基准日'}：现价 {market.price} 元，总市值 {market.market_cap} 亿元，"
                     f"PE(TTM) {market.pe_ttm} 倍、PB {market.pb} 倍、PS {market.ps} 倍。")
    for key in ("peers", "pe26", "pe27", "dcf", "matrix"):
        if tables.get(key):
            parts.append(tables[key])
    if writer.valuation_comment:
        parts.append(writer.valuation_comment)
    if writer.sensitivity_points:
        parts.append("**敏感性提示**\n\n" + "\n".join(f"- {p}" for p in writer.sensitivity_points))
    sections.append({"title": "六、同行估值对标与估值重算", "level": 2, "content": "\n\n".join(parts)})

    # 七、专题
    topic_title = writer.special_topic_title or "七、专题分析"
    topic_text = _chapter("七") or "（未生成专题内容）"
    sections.append({"title": topic_title, "level": 2, "content": topic_text})

    # 八、风险提示
    risks = writer.risk_points or ["- （未生成风险提示）"]
    sections.append({"title": "八、风险提示", "level": 2,
                     "content": "\n".join(p if p.startswith("-") else f"- {p}" for p in risks)})
    return sections


_URL_SANE_RE = re.compile(r"^https?://[\w.-]+\.[a-zA-Z]{2,}(/\S*)?$")


def _url_sane(u: str) -> bool:
    """过滤明显编造的 URL（结构非法、超长、同一字符连续重复 20+ 次）。"""
    u = (u or "").strip()
    return bool(_URL_SANE_RE.match(u)) and len(u) < 300 and not re.search(r"(.)\1{19,}", u)


def _source_lines(*source_lists: list[SourceItem]) -> list[str]:
    seen, out = set(), []
    for lst in source_lists:
        for s in lst or []:
            key = (s.name, s.url)
            if key in seen:
                continue
            seen.add(key)
            url = s.url if _url_sane(s.url) else "（链接未通过校验，按名称人工检索）"
            out.append(f"- {s.name}（{s.date}）：{url}")
    return out


def build_deep_payload(basic: BasicData, market: MarketData, writer: WriterData,
                       sections: list[dict], claims: list[dict],
                       stock: str, meta: dict | None = None) -> tuple[dict, dict]:
    """深度研究的渲染数据与 run_meta 组装（顺序路径与 LangGraph 路径共用，
    含数据时效提示的确定性检查——数字与文案只在此出现一次）。"""
    src_lines = _source_lines(basic.sources, market.sources)
    stale_note = ""
    ref_date = basic.as_of or market.price_date
    try:
        dt = datetime.strptime(ref_date[:10], "%Y-%m-%d")
        age_days = (datetime.now() - dt).days
        if age_days > 365:
            stale_note = (f"检索到的最新数据基准日为 {ref_date[:10]}，距报告生成已 {age_days // 30} 个月，"
                          "行情与财务数据可能已发生重大变化，使用前请更新核实。")
    except (ValueError, TypeError):
        pass
    data = {
        "title": writer.report_title or f"{basic.company or stock}深度研究报告",
        "subtitle": writer.subtitle,
        "company": basic.company or stock,
        "ticker": basic.ticker,
        "as_of": basic.as_of or market.price_date,
        "stale_note": stale_note,
        "price": market.price, "market_cap": market.market_cap, "shares": market.shares,
        "executive_summary": "",
        "sections": sections,
        "claims": claims,
        "sources_md": "\n".join(src_lines),
        "meta": meta or {},
    }
    run_meta = {"event_nature": "deep_research", "company": basic.company,
                "ticker": basic.ticker, "modules": [s["title"][:2] for s in sections],
                "claims_count": len(claims)}
    return data, run_meta


class DeepResearchGenerator:
    """公司深度研究报告生成器（复用 ReportFramework 的链与防幻觉机制）。"""

    def __init__(self, framework: ReportFramework | None = None, **fw_kwargs):
        self.fw = framework or ReportFramework(**fw_kwargs)

    def generate(self, stock: str, *, fact_check: bool = True,
                 meta: dict | None = None) -> tuple[str, dict]:
        """返回 (markdown, run_meta)。"""
        # Stage1a 基本面（强制搜索）
        basic_chain = self.fw._build_chain(BASIC_PROMPT, BasicData, temperature=0.0,
                                           max_tokens=6000, num_predict=8000, search_override=True)
        basic = _invoke_with_retry(basic_chain, {"stock": stock})
        logger.info("basic data: %s %s, %d fin rows, %d claims",
                    basic.company, basic.ticker, len(basic.fin_rows), len(basic.claims))
        # Stage1b 市场估值（强制搜索）
        market_chain = self.fw._build_chain(MARKET_PROMPT, MarketData, temperature=0.0,
                                            max_tokens=4000, num_predict=6000, search_override=True)
        market = _invoke_with_retry(market_chain, {"stock": stock})
        logger.info("market data: price=%s mcap=%s peers=%d", market.price, market.market_cap, len(market.peers))

        # Stage2 叙述（不搜索）
        writer_chain = self.fw._build_chain(WRITER_PROMPT, WriterData, temperature=0.3,
                                            max_tokens=6000, num_predict=8000, search_override=False)
        writer = _invoke_with_retry(writer_chain, {
            "basic_json": basic.model_dump_json()[:12000],
            "market_json": market.model_dump_json()[:8000],
        })

        # 本地估值计算 + 组装
        tables = _valuation_tables(market, basic)
        sections = compose_sections(writer, basic, market, tables)

        claims = [c.model_dump() for c in (list(basic.claims) + list(market.claims))]
        for i, c in enumerate(claims, start=1):
            c["id"] = str(i)
        if fact_check and claims:
            fc = self.fw.fact_check(claims, f"公司深度研究：{stock}", [])
            claims = self.fw._apply_fact_check(claims, fc)
        claims = self.fw._postprocess_claims(claims)

        data, run_meta = build_deep_payload(basic, market, writer, sections, claims, stock, meta)
        return render_deep_research_report(data), run_meta


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="公司深度研究报告生成（数据先行 + 估值重算 + 溯源）")
    parser.add_argument("--stock", required=True, help="公司名称+代码，如：紫光股份 000938.SZ")
    parser.add_argument("--output", type=str, default=None, help="输出 md 路径（默认 深度研究_{股票}.md）")
    parser.add_argument("--export", type=str, default="md", choices=["md", "docx", "pdf", "all"])
    parser.add_argument("--model", type=str, default=None)
    parser.add_argument("--org", type=str, default="")
    parser.add_argument("--report-no", type=str, default="")
    parser.add_argument("--cover", action="store_true")
    parser.add_argument("--no-factcheck", action="store_true")
    parser.add_argument("--no-review", action="store_true",
                        help="关闭对外输出前审核（规则门禁 + LLM 审核员）")
    parser.add_argument("--force-export", action="store_true",
                        help="审核未通过时仍强制导出正式文件")
    parser.add_argument("--graph", action="store_true",
                        help="走 LangGraph 图编排（basic/market 并行 + checkpoint），替代顺序路径")
    parser.add_argument("--resume-thread", type=str, default=None,
                        help="LangGraph checkpoint thread_id：从中断节点续跑（配合 --graph）")
    args = parser.parse_args()

    meta = {"org": args.org, "report_no": args.report_no, "status": "待审核", "cover": args.cover}
    if args.graph:
        from report_graph import run_deep_graph
        from report_langchain_framework import ReportFramework
        fw = ReportFramework(model=args.model) if args.model else ReportFramework()
        md, run_meta = run_deep_graph(fw, args.stock, fact_check=not args.no_factcheck,
                                      meta=meta, thread_id=args.resume_thread)
    else:
        gen = DeepResearchGenerator(model=args.model)
        md, run_meta = gen.generate(args.stock, fact_check=not args.no_factcheck, meta=meta)

    stem = Path(args.output).with_suffix("") if args.output else Path(f"深度研究_{args.stock.split()[0]}")
    # 对外输出前审核门禁（与事件报告管线同一审核员）
    review = {}
    if not args.no_review:
        fw = DeepResearchGenerator(model=args.model).fw
        rv = fw.review_report(md, f"公司深度研究：{args.stock}", [])
        review = rv.model_dump()
        verdict_cn = {"pass": "通过", "revise": "未通过（已标注问题）", "reject": "拒绝输出"}.get(
            review["verdict"], review["verdict"])
        md = (md.rstrip("\n") + "\n\n---\n\n## 自动审核记录\n\n"
              f"- **审核结论**：{verdict_cn}\n"
              f"- **审核意见**：{review.get('summary', '')}\n")
        for i in (review.get("issues") or [])[:8]:
            md += f"- {i}\n"
    if review.get("verdict") not in ("", "pass") and not args.force_export:
        Path(f"{stem}.REJECTED.md").write_text(md, encoding="utf-8")
        Path(f"{stem}.review.json").write_text(json.dumps(review, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.error("审核未通过（%s）：%s —— 正式文件未导出（--force-export 可强制）",
                     review["verdict"], review.get("summary", "")[:70])
        return
    export_report(md, f"{stem}.md", "md", meta)
    if args.export in ("docx", "all"):
        export_report(md, f"{stem}.docx", "docx", meta)
    if args.export in ("pdf", "all"):
        export_report(md, f"{stem}.pdf", "pdf", meta)
    logger.info("done: %s.* (%s %s, %d claims)",
                stem, run_meta["company"], run_meta["ticker"], run_meta["claims_count"])


if __name__ == "__main__":
    main()
