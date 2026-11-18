#!/usr/bin/env python3
"""发布门禁（deterministic publication gates）。

设计目标：事实核查的结论必须**反向阻断**正文与交付，而不是只追加一条备注。
本模块只做确定性判定，不调用 LLM（核心事件核验的结论由 framework 传入）。

六道门禁：
1. 核心事件真实性：≥2 个独立权威信源确认，否则不生成正文（事件无法确认）。
2. 时效性：涉估值/价格数字时，必须存在 365 天内的数据基准日；事件日期不得在未来。
3. 关键事实白名单：高可信声明必须有 URL；来源层级过低占比过高时阻断。
4. 引用闭环：正文裸写具体数字（无限定词、无引用编号）超过阈值时阻断。
5. 一致性与计算：引用编号越界、高可信声明缺 URL/quote、声明编号重复。
6. 人工审核：未经审批人确认，不得标记为“可发布/已发布”。

另有 factcheck 阻断：被核查判定为编造/不存在/矛盾的表述，必须重写或删除；
重写后仍存在则阻断导出。
"""

from __future__ import annotations

import json
import os
import re
from datetime import date, datetime
from pathlib import Path
from urllib.parse import urlparse

# ---------------------------------------------------------------------------
# 信源白名单
# ---------------------------------------------------------------------------

OFFICIAL_DOMAINS = {
    "gov.cn",              # 中国政府网及各级部委（含 *.gov.cn）
    "sse.com.cn",          # 上交所
    "szse.cn",             # 深交所
    "bse.cn",              # 北交所
    "cninfo.com.cn",       # 巨潮资讯（法定披露）
    "hkexnews.hk",         # 港交所披露易
    "pbc.gov.cn",
    "stats.gov.cn",
    "ndrc.gov.cn",
    "mofcom.gov.cn",
    "miit.gov.cn",
    "csrc.gov.cn",
    "mof.gov.cn",
    "moa.gov.cn",
    "mohurd.gov.cn",
    "mem.gov.cn",
    "cma.gov.cn",
    "nmc.cn",              # 中央气象台
    "weather.com.cn",
    "mot.gov.cn",
    "mwr.gov.cn",
    "nhc.gov.cn",
    "samr.gov.cn",
    "sasac.gov.cn",
    "customs.gov.cn",
    "safe.gov.cn",
    "nea.gov.cn",
}

TRUSTED_MEDIA_DOMAINS = {
    "xinhuanet.com", "news.cn", "people.com.cn", "cctv.com", "chinadaily.com.cn",
    "reuters.com", "bloomberg.com", "ft.com", "wsj.com", "apnews.com",
    "caixin.com", "yicai.com", "21jingji.com", "stcn.com", "cs.com.cn", "cnstock.com",
    "southcn.com", "thepaper.cn", "cls.cn", "wallstreetcn.com", "guancha.cn",
    "sina.com.cn", "sina.cn", "163.com", "qq.com", "sohu.com", "ifeng.com",
    "eastmoney.com", "10jqka.com.cn", "hexun.com", "jrj.com.cn",
    "chinanews.com.cn", "gmw.cn", "legaldaily.com.cn", "cns.com.cn", "cctv.cn",
    "ithome.com", "xueqiu.com", "cailianpress.com", "baijiahao.baidu.com",
    # 国际主流媒体
    "nytimes.com", "washingtonpost.com", "theguardian.com", "bbc.com", "bbc.co.uk",
    "cnn.com", "nbcnews.com", "cnbc.com", "npr.org", "usatoday.com", "politico.com",
    "axios.com", "thehill.com", "scmp.com", "nikkei.com", "ftchinese.com",
    "cbsnews.com", "abcnews.go.com", "indianexpress.com", "channelnewsasia.com",
    # 国际科技/商业媒体
    "techcrunch.com", "theverge.com", "arstechnica.com", "wired.com", "venturebeat.com",
    "theinformation.com", "businessinsider.com", "fortune.com", "forbes.com",
    "semafor.com", "qz.com", "engadget.com", "zdnet.com", "protocol.com",
    "tomsguide.com", "kingy.ai", "shattered.io",
    # 国内科技/财经媒体
    "36kr.com", "tmtpost.com", "leiphone.com", "iyiou.com", "geekpark.net",
    "pedaily.cn", "lieyunwang.com", "huxiu.com", "jiemian.com", "mydrivers.com",
}

# 公司官网/官方发布（企业级"一手来源"，按官方 official 对待）
CORPORATE_DOMAINS = {
    # 国际科技公司
    "anthropic.com", "openai.com", "google.com", "microsoft.com", "nvidia.com",
    "meta.com", "apple.com", "amazon.com", "tesla.com", "netflix.com", "ibm.com",
    "intel.com", "amd.com", "oracle.com", "salesforce.com", "adobe.com", "cisco.com",
    "qualcomm.com", "arm.com", "samsung.com", "tsmc.com", "asml.com",
    # AI 实验室/公司
    "deepmind.com", "deepseek.com", "mistral.ai", "x.ai", "perplexity.ai",
    "stability.ai", "runwayml.com", "huggingface.co", "eleuther.ai",
    # 国内科技/互联网
    # 注：baidu.com 被排除——baike.baidu.com（百度百科，UGC 编辑）不能算"官方"，
    # 否则百科词条会被误当权威信源（黄仁勋事件中已实际误伤）。百度官方声明走
    # baijiahao.baidu.com（已在 trusted 媒体层）。
    "huawei.com", "tencent.com", "alibaba.com", "alibabagroup.com",
    "bytedance.com", "jd.com", "meituan.com", "xiaomi.com", "pinduoduo.com",
    "antgroup.com", "iflytek.com", "sensetime.com", "iask.ai", "qwen.ai",
    "zhipuai.cn", "moonshot.cn", "kimi.com", "minimax.io", "01.ai", "dashscope.aliyun.com",
    # 科研/标准/国际组织
    "arxiv.org", "who.int", "un.org", "worldbank.org", "imf.org", "oecd.org",
    "federalreserve.gov", "whitehouse.gov", "sec.gov", "ecb.europa.eu", "europa.eu",
}


def url_domain(url: str) -> str:
    try:
        host = (urlparse((url or "").strip()).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _match(host: str, domains: set[str]) -> bool:
    return bool(host) and any(host == d or host.endswith("." + d) for d in domains)


def source_tier(url: str) -> str:
    """official | trusted | unknown"""
    host = url_domain(url)
    if _match(host, OFFICIAL_DOMAINS) or _match(host, CORPORATE_DOMAINS):
        return "official"
    if _match(host, TRUSTED_MEDIA_DOMAINS):
        return "trusted"
    if _match(host, _extra_whitelist().get("official", set())) or _match(host, _extra_whitelist().get("corporate", set())):
        return "official"
    if _match(host, _extra_whitelist().get("trusted", set())):
        return "trusted"
    return "unknown"


def is_authoritative_url(url: str) -> bool:
    return source_tier(url) in ("official", "trusted")


_EXTRA_WHITELIST_CACHE: dict | None = None


def _extra_whitelist() -> dict:
    """用户自维护白名单：~/.zstp/source_whitelist.json。

    形如 {"official": ["example.gov.cn"], "corporate": ["myco.com"],
          "trusted": ["somemedia.com"]}，与内置白名单合并（带缓存）。
    用于把实名认证企业账号官网、内部媒体等加入白名单而无需改代码。
    """
    global _EXTRA_WHITELIST_CACHE
    if _EXTRA_WHITELIST_CACHE is not None:
        return _EXTRA_WHITELIST_CACHE
    data: dict = {}
    p = Path(__file__).parent.parent / ".zstp" / "source_whitelist.json"
    env_home = os.environ.get("ZSTP_HOME")
    if env_home:
        p = Path(env_home) / "source_whitelist.json"
    else:
        home = Path.home() / ".zstp" / "source_whitelist.json"
        p = home
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k in ("official", "corporate", "trusted"):
                    v = raw.get(k)
                    if isinstance(v, list):
                        data[k] = {str(x).strip().lower() for x in v if str(x).strip()}
        except (OSError, ValueError):
            pass
    _EXTRA_WHITELIST_CACHE = data
    return data


# ---------------------------------------------------------------------------
# 外部权威信源注入（检索索引滞后的近期事件专用）
# ---------------------------------------------------------------------------

def fetch_url_text(url: str, timeout: float = 15.0) -> str:
    """抓取网页并转为纯文本，供摘录核对。失败抛异常（调用方按失败关闭处理）。"""
    import html as _html
    from urllib.request import Request, urlopen

    req = Request(url, headers={
        "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"),
        "Accept-Encoding": "identity",
    })
    with urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        charset = resp.headers.get_content_charset() or "utf-8"
    try:
        text = raw.decode(charset, errors="ignore")
    except LookupError:
        text = raw.decode("utf-8", errors="ignore")
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return _html.unescape(text)


def _norm_text(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def validate_core_source(src: dict) -> tuple[dict | None, str]:
    """校验外部注入信源：URL 白名单 + 摘录逐字出现在页面原文。

    返回 (可用的信源 dict, 说明)；校验不通过时第一项为 None。
    """
    name = str(src.get("name") or "").strip()
    url = str(src.get("url") or "").strip()
    quote = str(src.get("quote") or "").strip()
    label = name or url
    if not url.lower().startswith(("http://", "https://")):
        return None, f"{label}：URL 必须是 http(s) 绝对地址"
    tier = source_tier(url)
    if tier == "unknown":
        # 用户显式提供的信源不再因域名不在内置白名单而直接拒绝：
        # 下方"抓页 + 摘录逐字核对"已提供足够强的真实性证据（用户亲手从页面复制）。
        # 内置白名单只用于拦模型自报的链接，不拦人工注入的信源。
        tier = "trusted"
        note_suffix = "；域名不在内置白名单，按用户注入+逐字核对采信"
    else:
        note_suffix = ""
    if len(_norm_text(quote)) < 8:
        return None, f"{label}：原文摘录过短（<8 字），无法核对"
    try:
        page = _norm_text(fetch_url_text(url))
    except Exception as e:  # noqa: BLE001 - 抓取失败按不可用处理（失败即关闭）
        return None, f"{label}：页面抓取失败（{e}）"
    # 摘录可用“…”分隔为多段，每段都必须在原文中检出
    segments = [s for s in re.split(r"…|\.\.\.", _norm_text(quote)) if len(s) >= 6]
    if not segments or not all(s in page for s in segments):
        return None, f"{label}：摘录未能在页面原文中检出，拒绝作为核验依据"
    return ({"name": label, "url": url, "quote": quote, "page_excerpt": page[:6000],
             "tier": tier},
            f"{label}：校验通过（{tier}）{note_suffix}")


def merge_external_core_sources(verification: dict, extra_sources: list[dict] | None) -> dict:
    """把外部注入信源校验后并入核验结论；双独立权威域名则升级为 confirmed。"""
    out = dict(verification or {})
    sources = list(out.get("authoritative_sources") or [])
    notes: list[str] = []
    for src in extra_sources or []:
        ok, reason = validate_core_source(src)
        notes.append(reason)
        if ok:
            sources.append(ok)
    seen: set[str] = set()
    uniq = []
    for s in sources:
        u = str((s or {}).get("url", ""))
        if u and u in seen:
            continue
        seen.add(u)
        uniq.append(s)
    out["authoritative_sources"] = uniq
    # 逐字核对通过的信源：内置白名单域名计 official/trusted；
    # 用户注入+逐字核对通过的非白名单域名也计入"独立权威"（人工背书 + 页面原文证据）
    usable = [s for s in uniq
              if str((s or {}).get("url", "")).lower().startswith(("http://", "https://"))
              and len(str((s or {}).get("quote", "")).strip()) >= 8]
    domains = set()
    official = set()
    for s in usable:
        d = url_domain(s.get("url", ""))
        if not d:
            continue
        if _match(d, OFFICIAL_DOMAINS) or _match(d, CORPORATE_DOMAINS):
            official.add(d)
            domains.add(d)
        elif _match(d, TRUSTED_MEDIA_DOMAINS) or s.get("tier") in ("trusted", "official"):
            domains.add(d)
    if (official or len(domains) >= 2) and out.get("status") != "confirmed":
        out["status"] = "confirmed"
        basis = (f"官方来源 {len(official)} 个" if official
                 else f"{len(domains)} 个独立权威域名")
        notes.append(f"外部校验信源覆盖 {basis}，核验结论升级为 confirmed")
    if notes:
        prev = str(out.get("note") or "").strip()
        out["note"] = "；".join([x for x in [prev, *notes] if x])
    return out


# ---------------------------------------------------------------------------
# 事实核查结论的阻断判定
# ---------------------------------------------------------------------------

# 明确指向“编造/不存在”的措辞。注意不把“未检索到/未证实”当成编造——
# 那只是 unverified，按可信度降级处理即可。
_FABRICATION_RE = re.compile(
    r"编造|虚构|伪造|属幻觉|细节幻觉|纯属想象|查无|辟谣|子虚乌有|不实"
    r"|(?:事件|机构|组织|文件|公告|会议|报道|政策|数据|网页|链接|网址).{0,12}不存在"
    r"|不存在(?:该|此|这份|这项)|与(?:事实|检索结果)(?:明显)?不符"
)


def factcheck_blocker(verdict: str, quote_supports: bool, note: str) -> bool:
    """一条核查结论是否构成硬阻断（必须重写/删除，不能只降级）。"""
    if verdict == "contradicted":
        return True
    if quote_supports is False and _FABRICATION_RE.search(note or ""):
        return True
    return bool(_FABRICATION_RE.search(note or ""))


# ---------------------------------------------------------------------------
# 正文清理：删除被阻断声明的句子并重编号
# ---------------------------------------------------------------------------

_CITE_RE = re.compile(r"\[(\d+)\]")


def _cited_nums(text: str) -> set[int]:
    return {int(n) for n in _CITE_RE.findall(text or "")}


def purge_blocked_claims(data: dict, blocked_ids: set[str]) -> tuple[dict, list[dict]]:
    """从正文与证据索引中删除被阻断声明（含引用它的句子/表格行），并全局重编号。

    返回 (清理后的 data, 被删除的 claim 列表)。data 为 EventReport.model_dump()。
    """
    claims = data.get("claims") or []
    if not blocked_ids or not claims:
        return data, []

    old_nums: list[int] = []
    for i, c in enumerate(claims, start=1):
        raw = str(c.get("id") or i)
        old_nums.append(int(raw) if raw.isdigit() else i)

    blocked_pos = {i for i, c in enumerate(claims, start=1)
                   if str(c.get("id") or i) in blocked_ids}
    blocked_nums = {old_nums[i - 1] for i in blocked_pos}
    kept_pos = [i for i in range(1, len(claims) + 1) if i not in blocked_pos]
    old_to_new = {old_nums[p - 1]: new for new, p in enumerate(kept_pos, start=1)}
    audit = [c for i, c in enumerate(claims, start=1) if i in blocked_pos]

    def remap(text: str) -> str:
        return _CITE_RE.sub(
            lambda m: f"[{old_to_new.get(int(m.group(1)), m.group(1))}]", text)

    def scrub(text: str) -> str:
        out: list[str] = []
        for line in (text or "").splitlines():
            if line.lstrip().startswith("|"):
                if _cited_nums(line) & blocked_nums:
                    continue  # 整行（表格行）含被阻断引用 → 删除该行
                out.append(remap(line))
                continue
            if not (_cited_nums(line) & blocked_nums):
                out.append(remap(line))
                continue
            # 与已安全的句子同处一行：按句剥离，避免误删整段
            parts = re.split(r"(?<=[。！？；])", line)
            kept = "".join(p for p in parts if not (_cited_nums(p) & blocked_nums)).strip()
            if kept:
                out.append(remap(kept))
        return "\n".join(out)

    new_claims = []
    for new_id, p in enumerate(kept_pos, start=1):
        c = dict(claims[p - 1])
        c["id"] = str(new_id)
        if c.get("statement"):
            c["statement"] = remap(c["statement"])
        new_claims.append(c)

    new_data = dict(data)
    new_data["claims"] = new_claims
    if data.get("executive_summary"):
        new_data["executive_summary"] = scrub(data["executive_summary"])
    new_data["sections"] = [
        {**s, "content": scrub(s.get("content", ""))} for s in (data.get("sections") or [])
    ]
    return new_data, audit


# ---------------------------------------------------------------------------
# 各道门禁
# ---------------------------------------------------------------------------

def _confirmed_bar(sources: list) -> tuple[set, set]:
    """按确认标准统计来源域名，返回 (权威域名集合, 官方域名集合)。

    只有同时给出可访问 URL 与原文摘录（≥8字）的来源才计入"有效权威信源"。
    """
    usable = [s for s in sources
              if str(s.get("url", "")).lower().startswith(("http://", "https://"))
              and len(str(s.get("quote", "")).strip()) >= 8]
    domains: set = set()
    official_domains: set = set()
    for s in usable:
        d = url_domain(s.get("url", ""))
        if not d:
            continue
        if _match(d, OFFICIAL_DOMAINS) or _match(d, CORPORATE_DOMAINS):
            official_domains.add(d)
            domains.add(d)
        elif _match(d, TRUSTED_MEDIA_DOMAINS) or s.get("tier") in ("trusted", "official"):
            domains.add(d)
    return domains, official_domains


def meets_confirmed_bar(verification: dict) -> bool:
    """confirmed 的硬标准：status=confirmed 且（≥1 个官方来源 或 ≥2 个独立权威来源）。

    模型可能自报 confirmed 但信源数量不达标（如仅 1 个权威媒体）——下游一律以
    本函数为准，防止把未证实事件当已确认处理（出版分级/前提声明提升）。
    """
    if (verification or {}).get("status", "not_found") != "confirmed":
        return False
    sources = (verification or {}).get("authoritative_sources") or []
    domains, official_domains = _confirmed_bar(sources)
    return len(official_domains) >= 1 or len(domains) >= 2


def evaluate_core_event(verification: dict, *, allow_unverified: bool = False) -> dict:
    """核心事件真实性闸门：1 个官方来源，或 2 个独立权威来源，才放行。"""
    status = (verification or {}).get("status", "not_found")
    sources = (verification or {}).get("authoritative_sources") or []
    domains, official_domains = _confirmed_bar(sources)
    note = (verification or {}).get("note", "")
    confirmed = status == "confirmed" and (len(official_domains) >= 1 or len(domains) >= 2)
    detail_sources = "、".join(sorted(domains)) or "无"
    if confirmed:
        basis = (f"官方来源 {len(official_domains)} 个" if official_domains
                 else f"{len(domains)} 个独立权威来源")
        return {"name": "核心事件真实性", "passed": True,
                "detail": f"已获确认（{basis}）：{detail_sources}"}
    detail = (f"核验结论={status}；有效权威信源 {len(domains)} 个"
              f"（官方 {len(official_domains)} 个：{detail_sources}）"
              + (f"；{note}" if note else ""))
    if allow_unverified:
        return {"name": "核心事件真实性", "passed": True, "detail": detail,
                "warnings": ["核心事件未获双权威源确认，仅按用户显式豁免继续（--allow-unverified-event）；"
                             "本报告只能作为内部稿，禁止对外发布"]}
    # 放宽模式（用户决策 2026-11-15）：未获权威信源确认，但程序检索真实命中了
    # 多个独立域名的相关来源（非模型编造）→ 允许产出报告，标注非权威信源版、仅限内部。
    ev = (verification or {}).get("tool_evidence") or {}
    supporting = [d for d in (ev.get("domains") or []) if d]
    if status != "contradicted" and len(supporting) >= 3:
        doms = "、".join(supporting[:5])
        return {"name": "核心事件真实性", "passed": True,
                "detail": (f"未获权威信源确认（{status}）；程序检索命中 {ev.get('count', 0)} 条"
                           f"相关来源（{doms}），按放宽模式放行"),
                "warnings": [f"【非权威信源版】核心事件仅由检索来源支撑（{doms}），"
                             "无官方/权威媒体确认；结论须人工复核，仅限内部使用，禁止对外发布"]}
    issue = ("核心事件与公开检索结果矛盾，已停止生成：" if status == "contradicted"
             else "核心事件未获权威信源确认，已停止生成：") + detail
    return {"name": "核心事件真实性", "passed": False, "detail": detail, "blockers": [issue]}


_DATE_RE = re.compile(r"(20\d{2})[-年/](\d{1,2})(?:[-月/](\d{1,2}))?")


def _extract_dates(text: str) -> list[date]:
    out = []
    for m in _DATE_RE.finditer(text or ""):
        try:
            out.append(date(int(m.group(1)), int(m.group(2)), int(m.group(3) or 1)))
        except ValueError:
            continue
    return out


_VALUATION_RE = re.compile(r"市盈率|\bPE\b|\bPB\b|市净率|估值|股价|市值|元/股|目标价")

# 前瞻性语境线索：验证期/数据发布计划/任期日程/申报截止等未来年月属于计划性或制度性引用，不是时间线矛盾
# （"州长就职日为2027年1月""2027年10月31日前完成专项审计"这类客观日程曾被误判为
#  "事件时间线不成立"而误拦整份报告）
_FORWARD_CUE_RE = re.compile(
    r"验证|核实|监测|发布|计划|预计|预期|拟于|将于|启动|实施|窗口|目标|展望|届时|跟踪|下一年度"
    r"|就职|上任|就任|任期|换届|宣誓|典礼|卸任|交接"
    r"|截止|申报|有效期|期限|不迟于|之前|前完成|截至|缴|办结|报送"
    r"|等待|披露|到期|届满|举行|召开"
)


def _future_date_refs(text: str, today: date) -> list[tuple[date, bool]]:
    """返回 (未来日期, 是否前瞻语境)。

    判定依据（任一命中即前瞻）：
    1. 上下文 ±30 字符含前瞻线索词（_FORWARD_CUE_RE：计划/截止/任期等）；
    2. 结构性截止——日期后紧跟"前/之前/以前"（"2027年3月31日前完成/前在…嵌入"）；
    3. 日期前紧邻"截止/不迟于/最迟/期限"。
    """
    out: list[tuple[date, bool]] = []
    for m in _DATE_RE.finditer(text or ""):
        try:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3) or 1))
        except ValueError:
            continue
        if (d - today).days <= 31:
            continue
        t = text or ""
        ctx = t[max(0, m.start() - 30): m.end() + 30]
        tail = t[m.end(): m.end() + 4]
        head = t[max(0, m.start() - 8): m.start()]
        fwd = bool(_FORWARD_CUE_RE.search(ctx)
                   or re.match(r"^\s*[日号月底末周季]*\s*(?:之?前|以前)", tail)
                   or re.search(r"(截止|不迟于|最迟|期限|截至|须在|应在)\s*$", head))
        out.append((d, fwd))
    return out


def evaluate_timeliness(claims: list[dict], sections: list[dict], event_time: str = "",
                        today: date | None = None) -> dict:
    """时效性闸门：估值/价格类数字必须基于 365 天内的数据；事件不得在未来。

    修正：只从 claims+event_time 里提取日期当"数据基准日"，正文背景资料不算入过期判定
    （避免引用历史政策文档就被误拦）。前瞻计划/验证期按 _FORWARD_CUE_RE 识别放行。
    """
    today = today or date.today()
    claim_text = "\n".join(str(c.get("statement", "")) for c in claims)
    section_text = "\n".join(s.get("content", "") for s in sections)
    # 只从 claims + event_time 提取日期——背景资料不算"数据基准日"的证据，只是参考语境
    dates_from_claims = _extract_dates(claim_text)
    dates_from_event = _extract_dates(event_time)
    blob = claim_text + "\n" + section_text  # 仍用于全文前瞻语境识别
    warnings: list[str] = []
    blockers: list[str] = []
    # 未来日期统一按"前瞻语境"判定（声明层同样适用——政策申报截止/审计期限是合法日程）；
    # 无前瞻语境的未来日期（凭空出现的时间线）才阻断
    all_refs = (_future_date_refs(claim_text + "\n" + event_time, today)
                + _future_date_refs(section_text, today))
    hard_future = sorted({d for d, fwd in all_refs if not fwd})
    planned = sorted({d for d, fwd in all_refs if fwd})
    if hard_future:
        blockers.append(f"报告引用了未来日期 {max(hard_future).isoformat()}，事件/数据时间线不成立")
    if planned:
        warnings.append("正文含前瞻性计划/验证期日期 "
                        + "、".join(d.isoformat() for d in planned)
                        + "（按计划性引用放行）")
    # 合并 claims+event_time 的日期（正文背景资料不算数据基准日）；未来日期不作为基准
    all_dates = dates_from_claims + dates_from_event
    past_dates = [d for d in all_dates if (today - d).days >= 0]
    has_valuation = bool(_VALUATION_RE.search(blob))
    if has_valuation:
        # 估值类判断：完全没有可用的过去/当日基准日期或数据已过期时阻断
        if not past_dates:
            blockers.append("含估值/价格类数字但无法确定数据基准日，禁止作为可发布结论")
        else:
            latest = max(past_dates)
            age = (today - latest).days
            if age > 365:
                blockers.append(f"估值/价格数据基准日 {latest.isoformat()} 距今天 {age} 天（>365），已过期")
            elif age > 180:
                warnings.append(f"数据基准日 {latest.isoformat()} 距今天 {age} 天，建议更新")
    elif past_dates:
        latest = max(past_dates)
        if (today - latest).days > 730:
            warnings.append(f"报告引用日期最早/最新为 {latest.isoformat()}，时效性需人工确认")
    return {"name": "时效性", "passed": not blockers,
            "detail": f"数据基准日 {max(past_dates).isoformat() if past_dates else '未识别'}",
            "blockers": blockers, "warnings": warnings}


def evaluate_sources(claims: list[dict]) -> dict:
    """关键事实白名单：高可信声明必须有真实 URL；官方/一手来源占比目标 ≥80%。"""
    high = [c for c in claims if c.get("confidence") == "高"]
    blockers: list[str] = []
    warnings: list[str] = []
    no_url = [c for c in high if not (c.get("url") or "").strip().lower().startswith(("http://", "https://"))]
    if no_url:
        blockers.append(f"{len(no_url)} 条高可信声明缺少真实 URL（高可信必须可溯源）")
    unknown = [c for c in high if source_tier(c.get("url", "")) == "unknown"]
    # 样本过少时比例无统计意义（1 条未知不应等于 100% 阻断），只提示
    if len(high) >= 4 and len(unknown) / len(high) > 0.5:
        blockers.append(f"高可信声明中 {len(unknown)}/{len(high)} 条来自白名单外来源，"
                        "不能作为关键事实")
    elif high and len(unknown) / len(high) > 0.2:
        warnings.append(f"高可信声明中 {len(unknown)}/{len(high)} 条来自白名单外来源，建议替换为官方披露")
    with_url = [c for c in high if source_tier(c.get("url", "")) != "unknown"
                or (c.get("url") or "").strip().lower().startswith(("http://", "https://"))]
    official = sum(1 for c in with_url if source_tier(c.get("url", "")) == "official")
    share = official / len(with_url) if with_url else 0.0
    detail = (f"高可信 {len(high)} 条，官方来源 {official}/{len(with_url)}"
              f"（{share:.0%}），白名单外 {len(unknown)} 条")
    # 官方占比只作为质量目标提示、不再阻断：商业/舆情类事件本身就以权威媒体为主，
    # 官方占比低是事件属性而非缺陷（核心事件真实性由前置闸门按"1官方或2独立权威"把关，
    # 高可信声明仍必须带白名单 URL——白名单外占比才是硬约束）。
    if with_url and share < 0.8:
        warnings.append(f"官方/一手来源占比 {share:.0%}（{official}/{len(with_url)}），未达 80% 目标，"
                        "建议补充官方披露（商业/舆情事件可接受）")
    return {"name": "关键事实白名单", "passed": not blockers,
            "detail": detail, "blockers": blockers, "warnings": warnings}


_HEDGE_RE = re.compile(r"约|预计|估计|有望|可能|左右|大约|或达|接近|逾|超过|近|不到|以上|以下|区间")
# 疑问句不是断言：待验证清单里的"是否…""能否…""多少"属提问，不按裸数字阻断
_QUESTION_RE = re.compile(r"是否|能否|有无|多少|何时|？|\?")
_NUMERIC_SENT_RE = re.compile(
    r"\d+(?:\.\d+)?\s*(?:%|％|亿|万|元|倍|个百分点|美元|吨|家|个|座|公里|天|人)|[¥$]\s*\d")
_SENT_SPLIT_RE = re.compile(r"(?<=[。！？；])")


def evaluate_citation_closure(sections: list[dict]) -> dict:
    """引用闭环：正文（不含执行摘要/表格/标题）裸写具体数字且无限定词、无引用 → 计问题。

    九章骨架下所有正文章节都需绑定数字：假设/推演章节的裸数字在生成后已被
    `_strip_unsourced_assumption_numbers` 确定性删除，门禁只做最后防线（阈值 0）。
    """
    unsourced: list[str] = []
    for sec in sections:
        for line in (sec.get("content") or "").splitlines():
            s = line.strip()
            if not s or s.startswith(("|", "#", "!", "- [", "> ")):
                continue
            for sent in _SENT_SPLIT_RE.split(s):
                if not _NUMERIC_SENT_RE.search(sent) or _CITE_RE.search(sent):
                    continue
                if _HEDGE_RE.search(sent) or _QUESTION_RE.search(sent):
                    continue
                unsourced.append(sent.strip()[:80])
    blockers = []
    warnings = []
    if unsourced:
        blockers.append(f"{len(unsourced)} 处具体数字未绑定任何来源，违反引用闭环（阈值 0）")
    return {"name": "引用闭环", "passed": not blockers,
            "detail": f"{len(unsourced)} 处无引用具体数字" + (f"；例：{unsourced[0]}" if unsourced else ""),
            "blockers": blockers, "warnings": warnings}


_NUM_UNIT_RE = re.compile(
    r"(?<![A-Za-z0-9.])\d+(?:\.\d+)?(?:%|％|亿|万|元|倍|个百分点|美元|吨|家|个|座|公里|天|周|人|项|款|条|台|套)?(?![A-Za-z\d])")
_MASK_DATE_RE = re.compile(r"20\d{2}年|\d{1,2}月\d{1,2}日|\d{1,2}月|\d{1,2}日|\d{1,2}时")


def _sentence_numbers(text: str) -> list[str]:
    masked = _MASK_DATE_RE.sub(" ", text)
    out = []
    for m in _NUM_UNIT_RE.finditer(masked):
        num = m.group(0)
        if re.fullmatch(r"(?:19|20)\d{2}", num):
            continue
        out.append(num)
    return out


def evaluate_number_support(claims: list[dict], sections: list[dict]) -> dict:
    """数字-声明对应：正文句子里的数字必须出现在它所引用的声明中。

    引用闭环只检查"有没有 [n]"，不检查"这个 [n] 支不支持该数字"。模型会把
    编造的数字（如"延迟上升42%""连续12周"）挂到一条真实声明 [1] 上，
    条文层面看起来有来源、实质是假溯源。这里逐句核对数字归属（阈值 0）。
    """
    by_num: dict[int, str] = {}
    for i, c in enumerate(claims, start=1):
        try:
            by_num[int(str(c.get("id") or i))] = " ".join([
                str(c.get("statement", "")), str(c.get("quote", "")),
                str(c.get("source_title", "")), str(c.get("source", "")),
            ]).replace("％", "%")
        except (TypeError, ValueError):
            continue
    offenders: list[str] = []
    for sec in sections:
        for line in (sec.get("content") or "").splitlines():
            s = line.strip()
            if not s or s.startswith(("|", "- [", "> ")):
                continue
            for sent in _SENT_SPLIT_RE.split(s):
                nums = _sentence_numbers(sent.replace("％", "%"))
                if not nums:
                    continue
                cites = [int(n) for n in _CITE_RE.findall(sent)]
                if not cites:
                    continue  # 无引用由引用闭环负责
                support = " ".join(by_num.get(n, "") for n in cites)
                bad = [n for n in nums
                       if n not in support and n.rstrip("%") not in support]
                if bad:
                    offenders.append(f"{bad[:3]} 未在所引声明中出现：{sent.strip()[:60]}")
    blockers = []
    if offenders:
        blockers.append(f"{len(offenders)} 处正文数字在所引声明中找不到（疑似假溯源）")
    return {"name": "数字-声明对应", "passed": not blockers,
            "detail": (f"{len(offenders)} 处疑似假溯源" + (f"；例：{offenders[0]}" if offenders else "")),
            "blockers": blockers, "warnings": []}


_CONFIRMED_SEC_RE = re.compile(r"事件事实|官方原文|已确认影响|事件概述|核心内容")
_ASSUMPTION_SEC_RE = re.compile(
    r"候选客户|需求假设|风险|外溢|转化路径|跟进策略|竞争格局|资本市场|估值|传导链条|总览|行动指南")
_INFERENCE_RE = re.compile(r"预计|预测|有望|可能|或将|假设|推断|估计|目标价|加仓|概念股|黄牛|短炒")

_TABLE_SEP_RE = re.compile(r"^\|[\s:|\-]+\|?$")
_TABLE_NUM_RE = re.compile(r"\d{2,}(?:\.\d+)?%?")


def evaluate_table_text_consistency(claims: list[dict], sections: list[dict]) -> dict:
    """表文一致性：表格所有单元格的数字必须能在声明（证据索引）中找到同值。

    表格也是正文——"无来源推断进入正文=0"对表格同样适用，所有单元格出现裸数字
    均阻断（时间/期间数字除外）。旧模块模板的商机矩阵另要求每行『原文依据』带 [n]。
    """
    blockers: list[str] = []
    warnings: list[str] = []
    sourced = "\n".join(
        f"{c.get('statement', '')} {c.get('quote', '')}" for c in claims)

    # 表格结构：任一数据行列数与表头不一致（少一格会把末列挤成一条缝），直接阻断
    for sec in sections:
        title = str(sec.get("title") or "")
        lines = (sec.get("content") or "").splitlines()
        i = 0
        while i < len(lines) - 1:
            head_line, sep_line = lines[i].strip(), lines[i + 1].strip()
            if not (head_line.startswith("|") and _TABLE_SEP_RE.match(sep_line)):
                i += 1
                continue
            header = [x.strip() for x in head_line.strip("|").split("|")]
            ncols = len(header)
            if "商机" in header and "原文依据" in header and ncols != 8:
                blockers.append(
                    f"「{title}」商机矩阵应为 8 列（商机/原文依据/影响机制/需求假设/"
                    f"候选客户/当前证据/证据等级/验证动作），实际 {ncols} 列")
            j = i + 2
            rownum = 0
            while j < len(lines) and lines[j].strip().startswith("|"):
                row = [x.strip() for x in lines[j].strip().strip("|").split("|")]
                rownum += 1
                if len(row) != ncols:
                    blockers.append(
                        f"「{title}」表格第 {rownum} 行有 {len(row)} 列，表头 {ncols} 列"
                        f"（单元格缺失/错位，末列会被挤成一条缝）")
                j += 1
            i = j

    for sec in sections:
        title = str(sec.get("title") or "")
        lines = (sec.get("content") or "").splitlines()
        i = 0
        while i < len(lines) - 1:
            head_line, sep_line = lines[i].strip(), lines[i + 1].strip()
            if not (head_line.startswith("|") and _TABLE_SEP_RE.match(sep_line)):
                i += 1
                continue
            header = [x.strip() for x in head_line.strip("|").split("|")]
            bi = header.index("原文依据") if "原文依据" in header else -1
            # 旧模块模板：证据列（原文依据/当前证据）严格阻断；推演列只告警。
            # 新九章模板表格不带原文依据列：所有单元格都属正文，裸数字一律阻断。
            lenient_idx: set[int] = set()
            if bi >= 0:
                lenient_idx = set(range(len(header))) - {bi}
                if "当前证据" in header:
                    lenient_idx.discard(header.index("当前证据"))
            j = i + 2
            rownum = 0
            while j < len(lines) and lines[j].strip().startswith("|"):
                cells = [x.strip() for x in lines[j].strip().strip("|").split("|")]
                rownum += 1
                if bi >= 0 and bi < len(cells) and not _CITE_RE.search(cells[bi]):
                    blockers.append(
                        f"「{title}」某行『原文依据』缺少引用编号：{cells[bi][:30] or '（空）'}")
                clean = [re.sub(r"\[\d+\]", "", c) for c in cells]
                for idx, cell in enumerate(clean):
                    # 先掩掉日期/期间（"10月31日""2026年""6–12个月""两个季度"）：
                    # 时间是相对表述不是关键事实数字
                    masked = re.sub(
                        r"20\d{2}年|\d{1,2}月\d{1,2}日|\d{1,2}(?:个)?月|\d{1,2}日|"
                        r"\d{1,2}时|\d+(?:\.\d+)?\s*(?:个月|天|周|年|小时|季度)", " ", cell)
                    for m in _TABLE_NUM_RE.finditer(masked):
                        num = m.group(0)
                        if re.fullmatch(r"(?:19|20)\d{2}", num):
                            continue  # 纯年份（检索窗口/时间指令）
                        if (m.start() > 0 and masked[m.start() - 1].isascii()
                                and masked[m.start() - 1].isalpha()):
                            continue  # 字母+数字的标识符（P99 延迟、GB10、V4.1）不是数据
                        if num.rstrip("%") in sourced or num in sourced:
                            continue
                        if idx in lenient_idx:
                            warnings.append(
                                f"「{title}」推演列出现未溯源数字 {num}（建议改为定性表述）")
                        else:
                            blockers.append(
                                f"「{title}」表格第 {rownum} 行数字 {num} 未在证据索引"
                                f"（声明）中出现，表文不一致")
                j += 1
            i = j

    detail = ("证据表格数字已与声明核对" if not blockers
              else f"{len(blockers)} 处表格数字/引用异常")
    return {"name": "表文一致性", "passed": not blockers, "detail": detail,
            "blockers": blockers, "warnings": warnings}



def evaluate_layering(claims: list[dict], sections: list[dict]) -> dict:
    """事实/推断/预测分层。

    - 已确认章节：只能引用高可信、可溯源声明（或已核验前提），不得混入推断性表述。
    - 假设/风险章节：允许推演，但不得出现未绑定来源的具体数字（目标：无来源推断进入正文=0）。
    """
    by_num: dict[int, dict] = {}
    for i, c in enumerate(claims, start=1):
        try:
            by_num[int(str(c.get("id") or i))] = c
        except (TypeError, ValueError):
            continue
    blockers: list[str] = []
    warnings: list[str] = []
    for sec in sections:
        title = str(sec.get("title") or "")
        body = str(sec.get("content") or "")
        confirmed = bool(_CONFIRMED_SEC_RE.search(title))
        assumption = bool(_ASSUMPTION_SEC_RE.search(title))
        if not confirmed and not assumption:
            continue
        if confirmed:
            strict_fact = "已确认" in title
            for n in sorted(_cited_nums(body)):
                c = by_num.get(n)
                if c is None:
                    continue  # 越界由一致性门禁负责
                note = str(c.get("note") or "")
                premise = ("核心事件已由权威信源核验确认" in note
                           or "依据给定前提" in note)
                sourced = (c.get("confidence") == "高"
                           and (c.get("url") or "").strip().lower().startswith(("http://", "https://")))
                if not sourced and not premise:
                    blockers.append(f"「{title}」引用 [{n}] 为{c.get('confidence') or '未知'}可信/无来源，"
                                    "已确认事实只能引用高可信且可溯源声明（或已核验前提）")
            for line in body.splitlines():
                s = line.strip()
                if not s or s.startswith(("|", "#", "!", "- [", "> ")):
                    continue
                for sent in _SENT_SPLIT_RE.split(s):
                    if not _INFERENCE_RE.search(sent):
                        continue
                    if strict_fact:
                        blockers.append(f"「{title}」混入推断/预测性表述：{sent.strip()[:60]}")
                    else:
                        warnings.append(f"{title} 出现预期性措辞，需确认属官方原文：{sent.strip()[:50]}")
                    break
        else:
            for line in body.splitlines():
                s = line.strip()
                if not s or s.startswith(("|", "#", "!", "- [", "> ")):
                    continue
                for sent in _SENT_SPLIT_RE.split(s):
                    if _CITE_RE.search(sent) or "待核实" in sent:
                        continue
                    if _NUMERIC_SENT_RE.search(sent):
                        blockers.append(f"「{title}」出现未绑定来源的具体数字（推演章节）：{sent.strip()[:60]}")
                        break
    return {"name": "事实推断分层", "passed": not blockers,
            "detail": (f"已确认章节 "
                       f"{sum(1 for s in sections if _CONFIRMED_SEC_RE.search(str(s.get('title') or '')))} 个；"
                       f"假设/风险章节 "
                       f"{sum(1 for s in sections if _ASSUMPTION_SEC_RE.search(str(s.get('title') or '')))} 个"),
            "blockers": blockers, "warnings": warnings}


_GROWTH_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(亿|万)?元[^。！？；]{0,20}?(?:增至|升至|增长至|达到)"
    r"\s*(\d+(?:\.\d+)?)\s*(亿|万)?元[^。！？；]{0,20}?"
    r"(?:同比|环比)?\s*(增长|上升|下降|下滑|减少|提升)\s*(\d+(?:\.\d+)?)\s*[%％]")


def _to_yi(value: float, unit: str) -> float:
    return value * 0.0001 if unit == "万" else value


def evaluate_calculations(claims: list[dict], sections: list[dict]) -> dict:
    """计算与单位检查：增幅与数值矛盾、同一表述混用万元/亿元。"""
    blockers: list[str] = []
    warnings: list[str] = []
    checked = 0
    texts = [str(c.get("statement") or "") for c in claims]
    texts += [str(s.get("content") or "") for s in sections]
    for text in texts:
        for line in text.splitlines():
            s = line.strip()
            if not s or s.startswith("|"):
                continue
            if "万元" in s and "亿元" in s:
                warnings.append(f"同一表述混用“万元/亿元”，需统一单位：{s[:50]}")
            for m in _GROWTH_RE.finditer(s):
                old_v, old_u, new_v, new_u, verb, pct = m.groups()
                if not old_u or not new_u:
                    continue
                old, new = _to_yi(float(old_v), old_u), _to_yi(float(new_v), new_u)
                if old <= 0:
                    continue
                checked += 1
                actual = (new - old) / old * 100
                down = verb in ("下降", "下滑", "减少")
                if (down and actual > 0) or (not down and actual < 0):
                    blockers.append(f"增减方向与数值矛盾：{s[:60]}")
                elif abs(actual - float(pct)) > 1.5:
                    blockers.append(f"增幅计算不一致：数值应为 {actual:.1f}%，文中写 {pct}%（{s[:50]}）")
    return {"name": "计算与单位", "passed": not blockers,
            "detail": f"校验增幅表述 {checked} 处",
            "blockers": blockers, "warnings": warnings}


def evaluate_event_reality_coherence(sections: list[dict], summary: str = "") -> dict:
    """事件未实际发生与商机推演的逻辑自洽门禁。

    若报告在摘要/事件概述中明确断言"事件未实际发生/不实传闻/辟谣"，
    则商机方向/商机矩阵必须为空——给不存在的事件编商机报告是自相矛盾的产物。
    （用户实测案例："黄仁勋辞职"未发生，旧版报告却列了 7 个商机方向。）
    """
    blob = "\n".join([summary or ""] + [str(s.get("content", "")) for s in sections])
    overview_zone = "\n".join([summary or ""]
                              + [str(s.get("content", "")) for s in sections
                                 if re.search(r"概述|定性|简介", str(s.get("title", "")))])
    non_occur = re.compile(
        r"未实际发生|并未发生|没有发生|事件不实|传闻不实|不实传闻|属于不实|辟谣|子虚乌有|不实信息")
    markers = non_occur.findall(overview_zone) or non_occur.findall(blob[:4000])
    if not markers:
        return {"name": "事件真实性-商机自洽", "passed": True,
                "detail": "未见'事件未发生'断言", "blockers": [], "warnings": []}
    has_opp = bool(re.search(r"商机方向\s*\d+|商机方向[一二三四五六七八九十]|商机矩阵",
                             "\n".join(str(s.get("content", "")) for s in sections)))
    if has_opp:
        return {"name": "事件真实性-商机自洽", "passed": False,
                "detail": "报告断言事件未实际发生，但仍含商机推演",
                "blockers": ["报告明确事件未实际发生（如'{0}'类表述），却仍含商机方向/商机矩阵——"
                             "给不存在的事件编商机报告，逻辑自相矛盾；请将该报告标记为"
                             "不实信息核查结论，禁止含商机推演".format(markers[0])],
                "warnings": []}
    return {"name": "事件真实性-商机自洽", "passed": True,
            "detail": "事件未实际发生，未含商机推演（正确）",
            "blockers": [], "warnings": []}


def evaluate_consistency(claims: list[dict], sections: list[dict]) -> dict:
    """一致性与计算：引用越界、高可信缺 quote、声明编号重复。"""
    blockers: list[str] = []
    warnings: list[str] = []
    ids = [str(c.get("id") or i) for i, c in enumerate(claims, start=1)]
    if len(set(ids)) != len(ids):
        blockers.append("声明编号存在重复，引用与证据索引无法一一对应")
    body = "\n".join(s.get("content", "") for s in sections)
    cited = _cited_nums(body)
    over = sorted(n for n in cited if n < 1 or n > len(claims))
    if over:
        blockers.append(f"正文引用编号越界 {over[:6]}（声明共 {len(claims)} 条）")
    high_no_quote = [c for c in claims if c.get("confidence") == "高" and not (c.get("quote") or "").strip()]
    if high_no_quote:
        blockers.append(f"{len(high_no_quote)} 条高可信声明缺少可溯源引用片段")
    seen: dict[str, str] = {}
    for c in claims:
        key = re.sub(r"\s+", "", str(c.get("statement", "")))
        if not key:
            continue
        if key in seen and seen[key] != str(c.get("id")):
            warnings.append(f"声明 {c.get('id')} 与 {seen[key]} 内容重复")
        seen.setdefault(key, str(c.get("id")))
    return {"name": "一致性与计算", "passed": not blockers,
            "detail": f"声明 {len(claims)} 条，正文引用 {len(cited)} 个编号",
            "blockers": blockers, "warnings": warnings}


def evaluate_human(meta: dict | None, approved_by: str = "") -> dict:
    """人工审核闸门：没有审批人不得输出“可发布”状态。"""
    meta = meta or {}
    status = str(meta.get("status", ""))
    publish_marks = ("可发布", "已发布", "对外发布", "定稿", "最终版")
    blockers = []
    if any(k in status for k in publish_marks) and not approved_by:
        blockers.append("报告标记为可发布/已发布，但未提供人工审批人（--approved-by）")
    return {"name": "人工审核", "passed": not blockers,
            "detail": (f"审批人：{approved_by}" if approved_by else "未获人工审批，仅限内部稿"),
            "blockers": blockers}


# ---------------------------------------------------------------------------
# 时间锚点一致性（学习 SKILL 写作纪律：禁止因知识截止/检索到往年同类新闻改写事件年份）
# ---------------------------------------------------------------------------

_ANCHOR_DATE_RE = re.compile(r"(20\d{2})\s*[-年/.]\s*(\d{1,2})(?:\s*[-月/.]\s*(\d{1,2}))?")


def parse_event_anchor(event_desc: str) -> tuple[int, int] | None:
    """从输入事件描述解析时间锚点（首个 年-月），返回 (year, month) 或 None。"""
    for m in _ANCHOR_DATE_RE.finditer(event_desc or ""):
        try:
            year, month = int(m.group(1)), int(m.group(2))
        except ValueError:
            continue
        if 1 <= month <= 12:
            return year, month
    return None


def _first_dates(text: str, limit: int = 8) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for m in _ANCHOR_DATE_RE.finditer(text or ""):
        try:
            year, month = int(m.group(1)), int(m.group(2))
        except ValueError:
            continue
        if 1 <= month <= 12:
            out.append((year, month))
            if len(out) >= limit:
                break
    return out


def evaluate_time_anchor(sections: list[dict], summary: str, event_desc: str) -> dict:
    """时间锚点一致性：正文复述事件日期必须与输入【事件描述】中的日期一致。

    只检查两处**前提复述位**——执行摘要与「事件概述」的核心内容摘录：
    - 摘录行中必须能找到锚点年月（摘录按纪律须复述"谁、何时、做了什么"）；
    - 摘要中出现日期时，至少一个日期与锚点同年（同年不同月不阻断——摘要可能
      引用政策实施期等其他前提日期）。
    正文其余年份（政策期限/规划区间/历史案例）不检查，避免误伤合法引用。
    """
    anchor = parse_event_anchor(event_desc)
    if not anchor:
        return {"name": "时间锚点", "passed": True, "detail": "输入未含事件日期，跳过"}
    ay, am = anchor
    checks: list[tuple[str, str]] = []
    ov = next((s for s in sections if "事件概述" in str(s.get("title") or "")), None)
    ov_text = str((ov or {}).get("content") or "") if ov else ""
    m = re.search(r"\*\*核心内容摘录\*\*[：:]?(.*)", ov_text)
    if ov is not None:
        checks.append(("事件概述·核心内容摘录", m.group(1) if m else ov_text))
    if (summary or "").strip():
        checks.append(("执行摘要", summary))
    blockers: list[str] = []
    for label, text in checks:
        dates = _first_dates(text)
        if not dates:
            continue
        if label.startswith("事件概述"):
            hit = any(y == ay and mm == am for y, mm in dates)
            if not hit:
                got = f"{dates[0][0]}年{dates[0][1]}月"
                blockers.append(f"{label}未复述输入的事件时间锚点（{ay}年{am}月），"
                                f"首个日期为 {got}——疑似写成其他年份（检索到往年同类新闻所致）")
        else:
            if all(y != ay for y, _ in dates):
                blockers.append(f"{label}中的日期均不在事件时间锚点年份（{ay}年）内，"
                                "疑似把事件写成其他年份")
    return {"name": "时间锚点", "passed": not blockers,
            "detail": f"锚点 {ay}年{am}月；检查 {len(checks)} 处前提复述位",
            "blockers": blockers, "warnings": []}


# ---------------------------------------------------------------------------
# 企业颗粒度（学习 SKILL 写作规范：商机路径禁止"相关企业/行业龙头"式模糊泛指）
# ---------------------------------------------------------------------------

_VAGUE_ACTOR_RE = re.compile(
    r"相关企业|相关厂商|相关公司|有关企业|部分企业|部分厂商|各类企业|多家企业|"
    r"业内企业|行业内企业|行业龙头|龙头企业|头部厂商|主流厂商|相关机构|相关单位")
_GRANULARITY_COL_RE = re.compile(r"候选客户|适用企业|受益企业|利好企业")


def evaluate_business_granularity(sections: list[dict]) -> dict:
    """商机表"候选客户/适用企业"列的模糊泛指检查（只告警，不阻断）。

    "精确定义的产业链角色"（如"具备HAZOP资质的第三方机构"）是合法写法，
    正则无法区分泛指与角色定义，因此门禁只定位问题，由审核回炉点名修改。
    """
    findings: list[str] = []
    for sec in sections:
        title = str(sec.get("title") or "")
        lines = (sec.get("content") or "").splitlines()
        i = 0
        while i < len(lines) - 1:
            head_line, sep_line = lines[i].strip(), lines[i + 1].strip()
            if not (head_line.startswith("|") and _TABLE_SEP_RE.match(sep_line)):
                i += 1
                continue
            header = [x.strip() for x in head_line.strip("|").split("|")]
            cols = [idx for idx, h in enumerate(header) if _GRANULARITY_COL_RE.search(h)]
            j = i + 2
            rownum = 0
            while j < len(lines) and lines[j].strip().startswith("|"):
                rownum += 1
                cells = [x.strip() for x in lines[j].strip().strip("|").split("|")]
                for idx in cols:
                    if idx >= len(cells):
                        continue
                    for m in _VAGUE_ACTOR_RE.finditer(cells[idx]):
                        findings.append(
                            f"「{title}」第 {rownum} 行『{header[idx]}』列模糊泛指：“{m.group(0)}”")
                j += 1
            i = j
    warnings = findings[:8]
    if len(findings) > 8:
        warnings.append(f"…另有 {len(findings) - 8} 处模糊泛指未列出")
    detail = ("商机表主体均为具体企业/角色定义" if not findings
              else f"{len(findings)} 处模糊泛指（候选客户/适用企业列）")
    return {"name": "企业颗粒度", "passed": True, "detail": detail,
            "blockers": [], "warnings": warnings}


# ---------------------------------------------------------------------------
# 公文腔检查（学习 SKILL 语气规范：行动建议禁止无主体/时限/数量的空洞倡议句）
# ---------------------------------------------------------------------------

_OFFICIALESE_RE = re.compile(
    r"(?:应|要|须|需)(?:加强|做好|重视|提高认识|建立健全|压实责任|统筹推进)"
    r"|统筹部署|狠抓落实|强化监管|加强督导|严格落实|扎实推进|层层压实"
    r"|积极应对|妥善处置|妥善处理|全力做好|切实保障|努力实现")
_ACTION_SEC_RE = re.compile(r"转化|应对|行动指南|跟进策略|风险提示")


def evaluate_officialese(sections: list[dict]) -> dict:
    """行动建议类章节的公文腔谓语检查（只告警）。

    判定取自 SKILL 语气规范：出现"应加强/要做好/统筹部署/严格落实…"这类
    空洞倡议谓语（缺具体主体、时限、数量）即记一处，由审核回炉改写为
    "[主体]+[时限]+[可验证动作]"的企业决策句。只作用于行动建议类章节，
    推演章节的或然表述（可能/有望）不在检查范围。
    """
    findings: list[str] = []
    for sec in sections:
        title = str(sec.get("title") or "")
        if not _ACTION_SEC_RE.search(title):
            continue
        for line in (sec.get("content") or "").splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            for m in _OFFICIALESE_RE.finditer(s):
                start = max(0, m.start() - 18)
                ctx = s[start: m.end() + 18]
                findings.append(f"「{title}」出现公文腔谓语“{m.group(0)}”：…{ctx}…")
    warnings = findings[:8]
    if len(findings) > 8:
        warnings.append(f"…另有 {len(findings) - 8} 处公文腔谓语未列出")
    detail = ("行动建议均为带主体/时限的企业决策句" if not findings
              else f"{len(findings)} 处空洞倡议谓语（应加强/要做好类）")
    return {"name": "行动句颗粒度", "passed": True, "detail": detail,
            "blockers": [], "warnings": warnings}


# ---------------------------------------------------------------------------
# 商机来源多样性（学习 SKILL"覆盖 ≥4 类商机来源"约束；关键词弱映射，只告警）
# ---------------------------------------------------------------------------

_OPPORTUNITY_TYPE_KEYWORDS = {
    "合规整改": ("合规", "整改", "准入", "体系认证", "资质代办"),
    "检测认证": ("检测", "认证", "测评", "审计", "验收", "鉴定"),
    "装备/设备": ("装备", "监测", "防护", "仪器", "备件", "设备"),
    "智能化/数字化": ("智能化", "无人", "自动化", "AI", "软件", "SaaS", "数字化", "系统"),
    "咨询培训": ("咨询", "培训", "顾问", "应急预案", "托管", "服务方案"),
    "保险金融": ("保险", "信贷", "金融", "租赁", "基金", "担保", "融资"),
}
_OPP_SEC_RE = re.compile(r"外溢|商机|转化")


def evaluate_opportunity_diversity(sections: list[dict]) -> dict:
    """商机章节的来源类型覆盖度检查（只告警）。

    关键词弱映射无法可靠分类（"设备租赁"同时命中两类），所以只在
    商机条目 ≥6 且覆盖类型 <4 时提示"来源可能过于集中"，交人工/审核判断。
    """
    rows = 0
    covered: set[str] = set()
    for sec in sections:
        title = str(sec.get("title") or "")
        if not _OPP_SEC_RE.search(title):
            continue
        lines = (sec.get("content") or "").splitlines()
        i = 0
        while i < len(lines) - 1:
            head_line, sep_line = lines[i].strip(), lines[i + 1].strip()
            if not (head_line.startswith("|") and _TABLE_SEP_RE.match(sep_line)):
                i += 1
                continue
            j = i + 2
            while j < len(lines) and lines[j].strip().startswith("|"):
                row_text = lines[j].strip().strip("|")
                rows += 1
                for tname, kws in _OPPORTUNITY_TYPE_KEYWORDS.items():
                    if any(k in row_text for k in kws):
                        covered.add(tname)
                j += 1
            i = j
    warnings: list[str] = []
    if rows >= 6 and len(covered) < 4:
        warnings.append(
            f"商机条目 {rows} 行仅覆盖 {len(covered)}/{len(_OPPORTUNITY_TYPE_KEYWORDS)} 类来源"
            f"（{('、'.join(sorted(covered))) or '未识别'}），来源可能过于集中")
    detail = (f"商机条目 {rows} 行，覆盖 {len(covered)} 类来源" if rows
              else "未识别到商机表格")
    return {"name": "商机多样性", "passed": True, "detail": detail,
            "blockers": [], "warnings": warnings}


_URL_DATE_RE = re.compile(r"(?:^|[^\d])(20\d{2})(\d{2})(\d{2})(?:[^\d]|$)")


def _event_time_from_verification(core_verification: dict | None) -> str:
    """从核心信源 URL 提取事件日期（如 beijing.gov.cn/…/202611/t20261110_4939689.html）。

    事件描述常不含日期（如"知识产权扶持"），画像的 event.time 也为空；
    用户注入的官方信源 URL 里往往带发布日期，作为时效闸门的锚点，
    防止模型引用的历史背景文档被误当成"数据基准日"。
    """
    best: str = ""
    for s in ((core_verification or {}).get("authoritative_sources") or []):
        u = str((s or {}).get("url", ""))
        for m in _URL_DATE_RE.finditer(u):
            try:
                d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            except ValueError:
                continue
            cand = d.isoformat()
            if cand > best:
                best = cand
    return best


def run_gates(*, claims: list[dict], sections: list[dict], summary: str = "",
              event_time: str = "", core_verification: dict | None = None,
              fact_blocked: list[dict] | None = None,
              meta: dict | None = None, approved_by: str = "",
              allow_unverified_event: bool = False,
              event_desc: str = "") -> dict:
    """汇总门禁。返回 {passed, blockers, warnings, checks, publication_status}。"""
    checks: list[dict] = []
    if not event_time:
        # 事件描述无日期时，用核心信源 URL 里的发布日期作时效锚点
        event_time = _event_time_from_verification(core_verification)
    if core_verification is not None:
        checks.append(evaluate_core_event(core_verification, allow_unverified=allow_unverified_event))
    checks.append(evaluate_timeliness(claims, sections, event_time))
    checks.append(evaluate_time_anchor(sections, summary, event_desc))
    checks.append(evaluate_sources(claims))
    checks.append(evaluate_layering(claims, sections))
    checks.append(evaluate_citation_closure(sections))
    checks.append(evaluate_number_support(claims, sections))
    checks.append(evaluate_calculations(claims, sections))
    checks.append(evaluate_table_text_consistency(claims, sections))
    checks.append(evaluate_business_granularity(sections))
    checks.append(evaluate_officialese(sections))
    checks.append(evaluate_opportunity_diversity(sections))
    checks.append(evaluate_consistency(claims, sections))
    checks.append(evaluate_event_reality_coherence(sections, summary))
    checks.append(evaluate_human(meta, approved_by))

    blockers: list[str] = []
    warnings: list[str] = []
    if fact_blocked:
        # 重写轮次用尽后若已从正文清除该表述，则只剩留痕；只有表述仍出现在最终正文里才阻断导出。
        # 判定用"头+尾"双片段：只用句首 12 字会把合法出现的公司全称
        # （"中国石油天然气股份有限公司（601857.SH）…"）误当成残留。
        body_norm = re.sub(r"\s+", "", summary + "\n" + "\n".join(
            str(s.get("content", "")) for s in sections or []))

        def _residual(c: dict) -> bool:
            st = re.sub(r"\s+", "", str(c.get("statement", ""))).rstrip("。！？；，、")
            if not st:
                return False
            if len(st) <= 24:
                return st in body_norm
            return st[:12] in body_norm and st[-12:] in body_norm

        residual = [c for c in fact_blocked if _residual(c)]
        if residual:
            blockers.append(
                f"事实核查判定 {len(residual)} 条表述为编造/矛盾，且重写后仍出现在正文中"
                f"（例：{(residual[0].get('statement') or '')[:40]}）")
        else:
            warnings.append(
                f"事实核查判定 {len(fact_blocked)} 条表述为编造/矛盾，已从正文与声明表中删除"
                f"（例：{(fact_blocked[0].get('statement') or '')[:40]}）")
    for chk in checks:
        blockers.extend(chk.get("blockers") or [])
        warnings.extend(chk.get("warnings") or [])

    passed = not blockers
    core_status = (core_verification or {}).get("status")
    # 以确认硬标准（1 官方或 2 独立权威）为准，而非模型自报的 status 字符串——
    # 模型可能报 confirmed 但信源不达标，此时必须按未确认走内部稿/非权威信源版分级。
    core_confirmed = (core_verification is None
                      or meets_confirmed_bar(core_verification))
    core_unconfirmed = core_verification is not None and not core_confirmed
    if not passed:
        publication_status = "发布阻断"
    elif core_unconfirmed and core_status != "contradicted":
        ev = (core_verification or {}).get("tool_evidence") or {}
        if len([d for d in (ev.get("domains") or []) if d]) >= 3:
            publication_status = "内部稿·非权威信源版（禁止对外发布）"
        else:
            publication_status = "内部稿·核心事件未确认，禁止对外发布"
    elif core_unconfirmed:
        # 核心事件未经双权威源确认时，即使 --allow-unverified-event / 人工审批
        # 也只能作为内部稿，禁止对外发布。
        publication_status = ("内部稿·核心事件与检索结果矛盾，禁止对外发布"
                              if core_status == "contradicted"
                              else "内部稿·核心事件未确认，禁止对外发布")
    elif approved_by:
        publication_status = f"可发布（审批人：{approved_by}）"
    else:
        publication_status = "内部草稿·待人工审核（未获审批，禁止对外）"
    return {
        "passed": passed,
        "blockers": blockers,
        "warnings": warnings,
        "checks": checks,
        "publication_status": publication_status,
    }
