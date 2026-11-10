"""内置新闻检索（DashScope enable_search）与原文摘录抓取。"""

from __future__ import annotations

import html as html_lib
import ipaddress
import re
import socket
from datetime import date
from urllib.parse import urlparse

from .config import effective_config

NEWS_PROMPT = """你是新闻检索助手。今天是 {today}。
围绕下面的事件，检索最近（优先 7 天内，最多放宽到 30 天）的公开权威报道，供分析报告选用。

事件：{query}

要求：
1. 只返回真实、可访问的新闻报道，禁止编造标题、媒体或 URL。
2. 优先官方媒体（新华社、人民日报、中国政府网、部委官网、交易所、上市公司公告）与主流财经媒体。
3. 同一事件不同媒体各保留一条；最多 8 条。
4. summary 用 80–120 字概括该报道与本事件相关的核心事实（含关键数字，勿评论）。

只输出 JSON：
{"items": [{"title": "报道标题", "source": "媒体/机构", "date": "YYYY-MM-DD 或空字符串",
"url": "https://...", "summary": "核心事实摘要"}]}"""


def _clean_item(raw: dict) -> dict | None:
    if not isinstance(raw, dict):
        return None
    title = str(raw.get("title") or "").strip()
    url = str(raw.get("url") or "").strip()
    if not title or not _is_http_url(url):
        return None
    return {
        "title": title[:200],
        "source": str(raw.get("source") or "").strip()[:60],
        "date": str(raw.get("date") or "").strip()[:20],
        "url": url,
        "summary": str(raw.get("summary") or "").strip()[:400],
    }


def _item_from_source(raw: dict) -> dict:
    """把原生检索返回的来源转成 UI 的新闻条目（无摘要/日期字段时留空）。"""
    return {
        "title": str(raw.get("title") or raw.get("site") or "").strip()[:200],
        "source": str(raw.get("site") or "").strip()[:60],
        "date": "",
        "url": str(raw.get("url") or "").strip(),
        "summary": str(raw.get("snippet") or "").strip()[:400],
    }


def search_news(query: str, limit: int = 8) -> list[dict]:
    """检索候选新闻：优先原生检索（返回真实来源），失败回退 LLM 复述路径。"""
    query = (query or "").strip()
    if not query:
        raise ValueError("检索关键词不能为空")

    cfg = effective_config()
    if not cfg["api_key"]:
        raise RuntimeError("未配置 API Token，请先在设置页填写")

    native_error = ""
    try:
        from report_websearch import search_sources
        res = search_sources(query, count=max(limit, 8), api_key=cfg["api_key"],
                             base_url=cfg["base_url"], model=cfg["model"])
    except Exception as exc:  # 原生通道异常不阻断回退
        res = {"ok": False, "results": [], "error": str(exc)}
    if res.get("ok") and res.get("results"):
        return [_item_from_source(r) for r in res["results"][:limit]]
    native_error = str(res.get("error") or "无检索结果")

    from report_llm_client import generate_json

    try:
        data = generate_json(
            NEWS_PROMPT.replace("{today}", date.today().isoformat()).replace("{query}", query),
            api_key=cfg["api_key"], base_url=cfg["base_url"], model=cfg["model"],
            temperature=0.1, max_tokens=2400, search=True,
        )
    except Exception as exc:  # 网络/解析失败统一为可读错误
        raise RuntimeError(f"新闻检索失败：{exc}（原生检索：{native_error}）") from exc

    items = data.get("items") if isinstance(data, dict) else data
    if not isinstance(items, list):
        items = []
    out, seen = [], set()
    for raw in items:
        item = _clean_item(raw)
        if not item:
            continue
        key = item["url"].rstrip("/") or item["title"]
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
        if len(out) >= limit:
            break
    return out


# -- 原文摘录抓取（核心信源 quote 需逐字取自页面） ---------------------------

_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36")


def _is_http_url(url: str) -> bool:
    try:
        u = urlparse(url)
        return u.scheme in ("http", "https") and bool(u.hostname)
    except ValueError:
        return False


def _assert_public_host(url: str) -> None:
    """拒绝内网/本机地址，避免本地服务被当作 SSRF 代理。"""
    host = urlparse(url).hostname
    if not host:
        raise ValueError("URL 缺少主机名")
    if host.lower() in ("localhost",) or host.lower().endswith(".local"):
        raise ValueError("不允许访问本机/内网地址")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise ValueError(f"域名解析失败：{host}") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise ValueError("不允许访问本机/内网地址")


def fetch_excerpt(url: str, max_chars: int = 6000) -> dict:
    """抓取网页可见文本前若干字符，供用户挑选逐字摘录。"""
    import requests

    url = (url or "").strip()
    if not _is_http_url(url):
        raise ValueError("请输入 http/https 开头的有效链接")
    _assert_public_host(url)
    try:
        resp = requests.get(url, timeout=15, headers={"User-Agent": _UA})
        resp.raise_for_status()
    except requests.RequestException as exc:
        raise RuntimeError(f"页面抓取失败：{exc}") from exc

    # 解码：响应头常缺 charset（如央行官网），requests 会误判 ISO-8859-1 导致中文乱码。
    # 依次尝试：Content-Type → <meta charset> → chardet 探测 → utf-8。
    raw = resp.content
    charset = ""
    m = re.search(r"charset=([\w\-]+)", resp.headers.get("Content-Type", ""), re.I)
    if m:
        charset = m.group(1)
    if not charset:
        m = re.search(rb"<meta[^>]+charset=[\"']?\s*([\w\-]+)", raw[:4096], re.I)
        if m:
            charset = m.group(1).decode("ascii", "ignore")
    if not charset:
        charset = resp.apparent_encoding or "utf-8"
    try:
        text = raw.decode(charset, errors="ignore")
    except LookupError:
        text = raw.decode("utf-8", errors="ignore")
    text = re.sub(r"(?s)<!--.*?-->", " ", text)
    text = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", text)
    text = re.sub(r"(?is)<br\s*/?>|</p>|</div>|</li>|</h\d>", "\n", text)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = html_lib.unescape(text)
    text = re.sub(r"[ \t\u3000]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text).strip()
    return {"url": url, "chars": len(text), "text": text[:max_chars]}
