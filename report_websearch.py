#!/usr/bin/env python3
"""DashScope 原生联网检索客户端（带真实信源回传）。

兼容模式 chat/completions 的 enable_search 只让模型"看过"检索结果，
不把来源回传给调用方，模型引用的 URL/摘录无法被程序核对。
原生 text-generation 接口配合 search_options.enable_source 会额外返回
output.search_info.search_results（真实命中的 URL / 标题 / 站点），用于：

1. 核心事件核验：把真实检索结果回传给模型，模型给出的信源必须落在
   回传列表内或能被抓取页面逐字核对，否则丢弃（fail-closed）；
2. 事实核查：按批次注入检索结果，作为核对数字/事实的确定性依据；
3. zstp_app 新闻检索：直接返回真实来源，而不是模型凭记忆复述。

只依赖 requests，不引入新依赖；网络失败统一返回 {"ok": False, "error": ...}，
由调用方决定降级方式（核心闸门按未确认处理，新闻检索回退旧路径）。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

import requests

from report_gates import source_tier, url_domain, validate_core_source

logger = logging.getLogger(__name__)

DEFAULT_NATIVE_URL = "https://dashscope.aliyuncs.com/api/v1/services/aigc/text-generation/generation"
DEFAULT_MODEL = "qwen-plus"

_CACHE_TTL = 900.0
_CACHE_MAX = 256
_cache: dict[tuple[str, int], tuple[float, dict]] = {}
_cache_lock = threading.Lock()

_MODEL_HINT = {"official": "官方", "trusted": "权威媒体", "unknown": "其他"}


# ---------------------------------------------------------------------------
# 连接配置
# ---------------------------------------------------------------------------

def search_endpoint(base_url: str | None = None) -> str:
    """原生检索端点。QWEN_SEARCH_URL 显式覆盖；否则由兼容模式 Base URL 推导。"""
    explicit = os.environ.get("QWEN_SEARCH_URL", "").strip()
    if explicit:
        return explicit
    base = (base_url or os.environ.get("QWEN_BASE_URL") or os.environ.get("OPENAI_BASE_URL")
            or "https://dashscope.aliyuncs.com/compatible-mode/v1").strip()
    try:
        u = urlparse(base)
    except ValueError:
        return DEFAULT_NATIVE_URL
    if not u.scheme or not u.netloc:
        return DEFAULT_NATIVE_URL
    return f"{u.scheme}://{u.netloc}/api/v1/services/aigc/text-generation/generation"


def _api_key(api_key: str | None) -> str:
    return (api_key or os.environ.get("QWEN_API_KEY")
            or os.environ.get("OPENAI_API_KEY") or "").strip()


def _model(model: str | None) -> str:
    return (model or os.environ.get("REPORT_MODEL") or DEFAULT_MODEL).strip() or DEFAULT_MODEL


# ---------------------------------------------------------------------------
# 原生检索
# ---------------------------------------------------------------------------

def _request_body(query: str, model: str) -> dict:
    return {
        "model": model,
        "input": {"messages": [{"role": "user", "content": query}]},
        "parameters": {
            "enable_search": True,
            "result_format": "message",
            "search_options": {"enable_source": True, "forced_search": True},
        },
    }


def _post_json(url: str, body: dict, api_key: str, timeout: float) -> tuple[int, str]:
    resp = requests.post(
        url, json=body, timeout=timeout,
        headers={"Authorization": f"Bearer {api_key}",
                 "Content-Type": "application/json"},
    )
    return resp.status_code, resp.text


def _url_key(url: str) -> str:
    try:
        u = urlparse((url or "").strip())
    except ValueError:
        return ""
    host = (u.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return f"{host}{u.path.rstrip('/')}?{u.query}"


def parse_search_results(data: dict, limit: int = 10) -> list[dict]:
    """把原生接口响应解析为按信源层级排序的列表。无结果时返回 []。"""
    output = (data or {}).get("output") or {}
    info = output.get("search_info") or {}
    raw = info.get("search_results") or []
    out, seen = [], set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            continue
        key = _url_key(url)
        if not key or key in seen:
            continue
        seen.add(key)
        site = str(item.get("site_name") or item.get("site") or "").strip()
        title = str(item.get("title") or "").strip()
        if title.startswith(("{", "[")) and '":' in title:  # 少数站点标题回传为 JSON 源码
            title = ""
        out.append({
            "title": title[:200],
            "url": url,
            "site": (site or url_domain(url))[:60],
            "tier": source_tier(url),
            "snippet": str(item.get("snippet") or "").strip()[:300],
        })
    rank = {"official": 0, "trusted": 1, "unknown": 2}
    out.sort(key=lambda r: rank.get(r["tier"], 3))
    return out[:limit]


def search_sources(query: str, count: int = 10, *,
                   api_key: str | None = None, base_url: str | None = None,
                   model: str | None = None, timeout: float = 40.0,
                   retries: int = 1, use_cache: bool = True) -> dict:
    """原生联网检索，返回 {"ok", "query", "results": [...], "error"}。

    ok=False 仅表示检索服务不可用（未配置 token / 网络失败 / HTTP 错误）；
    检索成功但没有命中时 ok=True、results=[]。
    """
    query = re.sub(r"\s+", " ", (query or "")).strip()
    if not query:
        return {"ok": False, "query": "", "results": [], "error": "检索关键词为空"}
    count = max(1, min(int(count or 10), 20))
    key = (query, count)
    now = time.time()
    if use_cache:
        with _cache_lock:
            hit = _cache.get(key)
        if hit and now - hit[0] < _CACHE_TTL:
            cached = hit[1]
            return {**cached, "results": [dict(r) for r in cached["results"]]}

    key_str = _api_key(api_key)
    if not key_str:
        return {"ok": False, "query": query, "results": [], "error": "未配置 API Token"}
    endpoint = search_endpoint(base_url)
    body = _request_body(query, _model(model))

    last_error = ""
    for attempt in range(retries + 1):
        try:
            status, text = _post_json(endpoint, body, key_str, timeout)
        except Exception as exc:  # noqa: BLE001 - 网络异常按失败处理
            last_error = f"检索请求失败：{exc}"
        else:
            if status == 200:
                try:
                    data = json.loads(text)
                except ValueError:
                    last_error = "检索返回非 JSON 内容"
                else:
                    results = parse_search_results(data, count)
                    official = sum(1 for r in results if r["tier"] == "official")
                    trusted = sum(1 for r in results if r["tier"] == "trusted")
                    logger.info("联网检索「%s」返回 %d 条（官方 %d / 权威 %d）",
                                query[:40], len(results), official, trusted)
                    result = {"ok": True, "query": query, "results": results, "error": ""}
                    if use_cache:
                        with _cache_lock:
                            if len(_cache) >= _CACHE_MAX:
                                _cache.clear()
                            _cache[key] = (time.time(), result)
                    return {**result, "results": [dict(r) for r in results]}
            else:
                last_error = f"HTTP {status}: {(text or '')[:200]}"
        if attempt < retries:
            time.sleep(1.0)
    logger.warning("联网检索失败「%s」：%s", query[:40], last_error)
    return {"ok": False, "query": query, "results": [], "error": last_error}


def search_many(queries: list[str], count: int = 6, max_workers: int = 4,
                **kwargs) -> list[dict]:
    """并行检索多条查询，按 URL 去重合并（保持首次出现顺序）。"""
    qs = []
    for q in queries or []:
        q = re.sub(r"\s+", " ", (q or "")).strip()
        if q and q not in qs:
            qs.append(q)
    if not qs:
        return []
    merged, seen = [], set()
    with ThreadPoolExecutor(max_workers=min(max_workers, len(qs))) as pool:
        for res in pool.map(lambda q: search_sources(q, count, **kwargs), qs):
            for item in (res.get("results") or []) if res.get("ok") else []:
                k = _url_key(item.get("url", ""))
                if k and k not in seen:
                    seen.add(k)
                    merged.append(item)
    return merged


def format_sources_block(results: list[dict] | None, limit: int = 12,
                         empty_note: str = "（检索工具未返回可用来源）") -> str:
    """渲染成提示词里可直接引用的来源清单。"""
    rows = (results or [])[:limit]
    if not rows:
        return empty_note
    lines = ["以下链接由程序实际检索返回（URL 真实存在）："]
    for i, r in enumerate(rows, start=1):
        tier = _MODEL_HINT.get(r.get("tier", "unknown"), "其他")
        title = f"《{r['title']}》" if r.get("title") else ""
        lines.append(f"[{i}] {r.get('site') or url_domain(r.get('url', ''))}"
                     f"（{tier}）{r.get('url', '')}{title}")
    lines.append("引用来源时只能使用上述链接，或你实际访问过且能核对的权威白名单页面；"
                 "不得编造列表之外的 URL。")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 模型自报信源的确定性核对
# ---------------------------------------------------------------------------

_DEAD_LINK_RE = re.compile(r"HTTP (?:Error )?(?:404|410)\b|Not Found|页面不存在", re.I)
_FETCH_FAILED_RE = re.compile(r"页面抓取失败")


def validate_sources(sources: list[dict] | None, *, allowed_urls: set[str] | None = None,
                     max_sources: int = 6, timeout: float = 15.0) -> tuple[list[dict], list[str]]:
    """核对模型给出的信源，返回 (可用信源, 核对说明)。

    判定顺序（fail-closed）：
    1. 抓取页面逐字核对摘录通过 → 可用（verified_by=page）；
    2. 页面抓取成功但摘录对不上、URL 不在白名单、或链接确定失效（404/410）→ 丢弃；
    3. 页面抓取受限（403/超时等）且 URL 出自本次检索回传 → 可用但标注未逐字核对
       （verified_by=search）；
    4. 抓取失败且不在检索回传中 → 丢弃（无法证明链接真实存在）。
    """
    allowed = set(allowed_urls or set())
    rows = [s for s in (sources or []) if isinstance(s, dict)][:max_sources]
    if not rows:
        return [], []

    def _check(i_src):
        i, src = i_src
        name = str(src.get("name") or "").strip()
        url = str(src.get("url") or "").strip()
        quote = str(src.get("quote") or "").strip()
        label = name or url or f"来源{i + 1}"
        if not url.lower().startswith(("http://", "https://")):
            return None, f"{label}：URL 不是 http(s) 绝对地址，已丢弃"
        if source_tier(url) == "unknown":
            return None, f"{label}：域名不在权威白名单（{url_domain(url)}），已丢弃"
        ok, reason = validate_core_source({"name": label, "url": url, "quote": quote})
        if ok:
            return {"name": label, "url": url, "quote": quote,
                    "page_excerpt": ok.get("page_excerpt", ""),
                    "verified_by": "page"}, f"{label}：页面逐字核对通过"
        if _DEAD_LINK_RE.search(reason):
            return None, f"{label}：{reason}（链接失效），已丢弃"
        if _FETCH_FAILED_RE.search(reason) and _url_key(url) in allowed:
            if len(re.sub(r"\s+", "", quote)) < 8:
                return None, f"{label}：出自检索结果但无有效摘录，已丢弃"
            return {"name": label, "url": url, "quote": quote, "page_excerpt": "",
                    "verified_by": "search"}, f"{label}：出自检索结果，页面抓取受限，摘录未逐字核对"
        return None, f"{label}：{reason}，且不在检索回传中，已丢弃"

    if len(rows) > 1:
        with ThreadPoolExecutor(max_workers=min(4, len(rows))) as pool:
            outcomes = list(pool.map(_check, enumerate(rows)))
    else:
        outcomes = [_check((0, rows[0]))]
    kept, notes = [], []
    for item, note in outcomes:
        notes.append(note)
        if item:
            kept.append(item)
    return kept, notes


# ---------------------------------------------------------------------------
# 事实核查的查询构造
# ---------------------------------------------------------------------------

_NUM_RE = re.compile(r"\d+(?:\.\d+)?")
_CITE_RE = re.compile(r"\[\d+\]")


def claim_query(statement: str, limit: int = 60) -> str:
    s = _CITE_RE.sub("", statement or "")
    s = re.sub(r"\s+", " ", s).strip()
    s = re.split(r"[。；;]", s)[0].strip()
    return s[:limit]


def claim_queries(claims: list[dict] | None, limit: int = 4) -> list[str]:
    """挑选数字信息最丰富的声明，构造检索查询（最多 limit 条）。"""
    scored = sorted(claims or [],
                    key=lambda c: len(_NUM_RE.findall(str(c.get("statement") or ""))),
                    reverse=True)
    out, seen = [], set()
    for c in scored:
        q = claim_query(str(c.get("statement") or ""))
        if len(q) < 4 or q in seen:
            continue
        seen.add(q)
        out.append(q)
        if len(out) >= limit:
            break
    return out


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()
