"""门禁回归重放集：全部历史真实误拦/误放样本固化，发版前必须全绿。

每个用例都来自实际翻车现场（runs.rar / 本地多轮 E2E），防止同类问题改回来。
"""

from __future__ import annotations

import datetime
import json

import pytest

import report_gates as g

TODAY = datetime.date(2026, 11, 15)


def _tl(claims, event_time="2026-11-10"):
    return g.evaluate_timeliness([{"statement": c} for c in claims], [],
                                 event_time=event_time, today=TODAY)


# -- 时效性：5 类申报截止/期限变体（全部真实翻车样本，一律放行降提示） -----------

@pytest.mark.parametrize("stmt,desc", [
    ("中审亚太北京分所于2027年10月31日前完成首期扶持资金使用情况专项审计",
     "日前完成（第1类）"),
    ("孵化载体运营方于2027年3月31日前在自有企业服务系统中嵌入知识产权保险线上投保入口",
     "日前在…嵌入（第2类：动词不可枚举）"),
    ("中关村担保须于2027年3月底前上线保费补贴申领系统模块",
     "月底前（第3类：_DATE_RE 不吞'日'字/tail 以'月'开头）"),
    ("申报截止日期为2027年6月30日", "截止日期为（第4类）"),
    ("2027年12月31日截止申报", "日期后接截止（第5类）"),
    ("须在2027-06-30以前提交申报材料", "以前（结构变体）"),
    ("州长就职日为2027年1月", "制度日程（前瞻线索词）"),
])
def test_deadline_variants_pass(stmt, desc):
    r = _tl([stmt])
    assert r["passed"], f"{desc} 被误拦: {r['blockers']}"


# -- 时效性：真编造仍拦（防修过头） ---------------------------------------------

@pytest.mark.parametrize("stmt", [
    "该政策于2027年10月31日已经生效，市场反响热烈",   # 凭空未来已发生
    "公司宣布2027年6月30日完成重组并披露业绩",        # 无语境未来断言
])
def test_fabricated_future_still_blocks(stmt):
    assert not _tl([stmt])["passed"]


def test_stale_background_doc_not_baseline():
    """runs.rar 知识产权事件：模型引用 2023 背景文档，事件锚点来自官方信源 URL。"""
    claims = ["根据《2023年度知识产权信息公告》（2023年12月13日发布），知识产权ABS规模超5亿元，市值显著"]
    # 无锚点（旧行为保留：拦截）
    r = g.evaluate_timeliness([{"statement": c} for c in claims], [],
                              event_time="", today=TODAY)
    assert not r["passed"]
    # 信源 URL 日期注入锚点后放行
    r2 = _tl(claims, event_time="2026-11-10")
    assert r2["passed"] and not r2["blockers"]


def test_event_time_from_verification_url():
    cv = {"authoritative_sources": [
        {"url": "https://www.beijing.gov.cn/zhengce/zhengcefagui/202611/t20261110_4939689.html",
         "quote": "x" * 20}]}
    assert g._event_time_from_verification(cv) == "2026-11-10"


# -- 白名单：公司官网/国际媒体/用户自维护/用户注入信源 ---------------------------

def test_whitelist_tiers():
    assert g.source_tier("https://www.anthropic.com/news/fable") == "official"
    assert g.source_tier("https://openai.com/index/x") == "official"
    assert g.source_tier("https://arxiv.org/abs/2601.00001") == "official"
    assert g.source_tier("https://www.theverge.com/news/x") == "trusted"
    assert g.source_tier("https://www.36kr.com/p/x") == "trusted"
    assert g.source_tier("https://techcrunch.com/x") == "trusted"


def test_user_core_source_unknown_domain_accepted(tmp_path, monkeypatch):
    """用户显式注入的信源：摘录逐字核对通过即采信，不因域名白名单外被拒。"""
    monkeypatch.setattr(g, "fetch_url_text", lambda url, timeout=15.0: "为贯彻落实国家和北京市关于强化企业知识产权风险保障的工作部署和要求" * 3)
    ok, reason = g.validate_core_source({
        "name": "某行业媒体", "url": "https://www.some-industry-media.cn/a/202611/x.html",
        "quote": "为贯彻落实国家和北京市关于强化企业知识产权风险保障的工作部署和要求"})
    assert ok is not None and ok["tier"] == "trusted"
    assert "用户注入" in reason


# -- 核心闸门放宽：非权威但有真实来源可出报告（用户决策 2026-11-15） -------------

def test_relaxed_gate_three_domains_passes_with_annotation():
    cv = {"status": "not_found", "authoritative_sources": [],
          "tool_evidence": {"count": 8,
                            "domains": ["qq.com", "weibo.com", "csdn.net", "donews.com"]}}
    r = g.evaluate_core_event(cv)
    assert r["passed"]
    assert any("非权威信源版" in w for w in r["warnings"])
    gates = g.run_gates(claims=[], sections=[], core_verification=cv, event_desc="x")
    assert gates["passed"]
    assert gates["publication_status"] == "内部稿·非权威信源版（禁止对外发布）"


def test_relaxed_gate_two_domains_still_blocks():
    cv = {"status": "not_found",
          "tool_evidence": {"count": 4, "domains": ["qq.com", "weibo.com"]}}
    assert not g.evaluate_core_event(cv)["passed"]


def test_contradicted_always_blocks_even_with_sources():
    """防编造底线：与检索矛盾（如'黄仁勋辞职'）即使多来源也拦。"""
    cv = {"status": "contradicted",
          "tool_evidence": {"count": 9, "domains": ["a.com", "b.com", "c.com", "d.com"]}}
    assert not g.evaluate_core_event(cv)["passed"]


def test_official_source_still_confirms_normally():
    cv = {"status": "confirmed", "authoritative_sources": [
        {"url": "https://www.beijing.gov.cn/zhengce/zhengcefagui/202611/t20261110_4939689.html",
         "quote": "x" * 20}]}
    r = g.evaluate_core_event(cv)
    assert r["passed"] and "官方来源" in r["detail"]
