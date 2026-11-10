"""report_websearch 离线测试：原生检索解析、缓存、信源核对、查询构造。"""

from __future__ import annotations

import json

import pytest

import report_websearch as ws


@pytest.fixture(autouse=True)
def _clean_cache():
    ws.clear_cache()
    yield
    ws.clear_cache()


def _response(results):
    return json.dumps({
        "output": {
            "choices": [{"message": {"content": "已检索"}}],
            "search_info": {"search_results": results},
        }
    }, ensure_ascii=False)


def _raw(url, title="标题", site="站点"):
    return {"title": title, "url": url, "site_name": site, "icon": "", "index": 1}


# -- 原生检索 ---------------------------------------------------------------

def test_parse_results_dedupes_filters_and_orders():
    data = json.loads(_response([
        _raw("https://blog.example.com/x", site="博客"),
        _raw("https://www.nea.gov.cn/a.htm", site="国家能源局"),
        _raw("https://www.nea.gov.cn/a.htm/", site="国家能源局重复"),
        _raw("javascript:alert(1)", site="坏链接"),
        _raw("https://www.news.cn/b.htm", site="新华社"),
    ]))
    rows = ws.parse_search_results(data, limit=10)
    assert [r["tier"] for r in rows] == ["official", "trusted", "unknown"]
    assert len(rows) == 3
    assert rows[0]["url"] == "https://www.nea.gov.cn/a.htm"


def test_search_sources_request_and_cache(monkeypatch):
    calls = []

    def fake_post(url, body, api_key, timeout):
        calls.append((url, body, api_key))
        return 200, _response([_raw("https://www.nea.gov.cn/a.htm", site="国家能源局")])

    monkeypatch.setattr(ws, "_post_json", fake_post)
    r1 = ws.search_sources("储能政策", count=5, api_key="sk-x")
    r2 = ws.search_sources("储能政策", count=5, api_key="sk-x")
    assert r1["ok"] is True and r1["results"][0]["site"] == "国家能源局"
    assert r2["ok"] is True and len(calls) == 1  # 第二次命中缓存

    url, body, key = calls[0]
    assert url.endswith("/api/v1/services/aigc/text-generation/generation")
    assert body["parameters"]["search_options"]["enable_source"] is True
    assert body["parameters"]["search_options"]["forced_search"] is True
    assert body["parameters"]["enable_search"] is True
    assert body["input"]["messages"][0]["content"] == "储能政策"
    assert key == "sk-x"


def test_search_sources_errors(monkeypatch):
    monkeypatch.delenv("QWEN_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert ws.search_sources("q", api_key=None)["ok"] is False

    monkeypatch.setattr(ws, "_post_json", lambda *a, **k: (500, "boom"))
    res = ws.search_sources("q", api_key="sk-x", retries=0)
    assert res["ok"] is False and "500" in res["error"]

    def boom(*a, **k):
        raise OSError("network down")

    monkeypatch.setattr(ws, "_post_json", boom)
    res = ws.search_sources("q", api_key="sk-x", retries=0)
    assert res["ok"] is False and "network down" in res["error"]


def test_search_many_merges_and_dedupes(monkeypatch):
    def fake(q, count=10, **k):
        if q == "甲":
            return {"ok": True, "results": [
                {"title": "A", "url": "https://www.nea.gov.cn/a.htm", "site": "国家能源局",
                 "tier": "official", "snippet": ""}]}
        return {"ok": True, "results": [
            {"title": "A2", "url": "https://www.nea.gov.cn/a.htm/", "site": "国家能源局",
             "tier": "official", "snippet": ""},
            {"title": "B", "url": "https://www.news.cn/b.htm", "site": "新华社",
             "tier": "trusted", "snippet": ""}]}

    monkeypatch.setattr(ws, "search_sources", fake)
    rows = ws.search_many(["甲", "乙", "甲"], count=3)
    assert [r["title"] for r in rows] == ["A", "B"]


def test_format_sources_block_labels_and_empty():
    block = ws.format_sources_block([
        {"title": "新政", "url": "https://www.nea.gov.cn/a.htm", "site": "国家能源局",
         "tier": "official"},
    ])
    assert "国家能源局（官方）" in block
    assert "https://www.nea.gov.cn/a.htm" in block
    assert "《新政》" in block
    assert ws.format_sources_block([]) == "（检索工具未返回可用来源）"


# -- 模型自报信源核对 -------------------------------------------------------

def _src(url, quote="国家能源局发布了新型储能新政", name="国家能源局"):
    return {"name": name, "url": url, "quote": quote}


def test_validate_sources_keeps_verbatim_verified(monkeypatch):
    def fake_validate(src):
        return ({"name": src["name"], "url": src["url"], "quote": src["quote"],
                 "page_excerpt": "页面原文"}, "校验通过")

    monkeypatch.setattr(ws, "validate_core_source", fake_validate)
    kept, notes = ws.validate_sources([_src("https://www.nea.gov.cn/a.htm")])
    assert len(kept) == 1 and kept[0]["verified_by"] == "page"
    assert "逐字核对通过" in notes[0]


def test_validate_sources_drops_mismatched_quote(monkeypatch):
    monkeypatch.setattr(ws, "validate_core_source", lambda src: (
        None, f"{src['name']}：摘录未能在页面原文中检出，拒绝作为核验依据"))
    kept, notes = ws.validate_sources(
        [_src("https://www.nea.gov.cn/a.htm")],
        allowed_urls={ws._url_key("https://www.nea.gov.cn/a.htm")})
    assert kept == []
    assert "已丢弃" in notes[0]


def test_validate_sources_search_fallback_and_dead_link(monkeypatch):
    def fake_validate(src):
        if "news.cn" in src["url"]:
            return None, f"{src['name']}：页面抓取失败（HTTP Error 403: Forbidden）"
        return None, f"{src['name']}：页面抓取失败（HTTP Error 404: Not Found）"

    monkeypatch.setattr(ws, "validate_core_source", fake_validate)
    allowed = {ws._url_key("https://www.news.cn/b.htm"),
               ws._url_key("https://www.nea.gov.cn/dead.htm")}
    kept, notes = ws.validate_sources(
        [_src("https://www.news.cn/b.htm"), _src("https://www.nea.gov.cn/dead.htm")],
        allowed_urls=allowed)
    assert [k["url"] for k in kept] == ["https://www.news.cn/b.htm"]
    assert kept[0]["verified_by"] == "search"
    assert any("失效" in n for n in notes)


def test_validate_sources_drops_unknown_domain_and_unfetched(monkeypatch):
    calls = []
    monkeypatch.setattr(ws, "validate_core_source",
                        lambda src: calls.append(src) or (None, "抓取失败（timeout）"))
    kept, notes = ws.validate_sources([_src("https://blog.example.com/x")])
    assert kept == [] and calls == []  # 非白名单不抓取
    kept, notes = ws.validate_sources([_src("https://www.nea.gov.cn/a.htm")])
    assert kept == []  # 抓取失败且不在检索回传中 → 丢弃


# -- 查询构造 ---------------------------------------------------------------

def test_claim_queries_prioritise_numbers():
    claims = [
        {"statement": "事件获得广泛关注。"},
        {"statement": "本次发布 136 项标准，覆盖 20 个行业 [3]。"},
        {"statement": "总装机达到 1.7 亿千瓦。"},
        {"statement": "本次发布 136 项标准，覆盖 20 个行业 [4]。"},
    ]
    qs = ws.claim_queries(claims, limit=3)
    assert qs[0] == "本次发布 136 项标准，覆盖 20 个行业"
    assert len(qs) == 3 and len(set(qs)) == 3
