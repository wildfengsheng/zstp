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
    "该公司股价于2027年6月30日创历史新高",            # 未来日期的既成事实断言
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


# -- 训练记忆泄漏（2026-11-17 用户暴怒驱动："2024 记忆写进 2026 报告"） ----------

def test_training_memory_claim_demoted():
    from report_langchain_framework import ReportFramework
    claims = [
        {"id": "1", "statement": "截至知识截止时间（2024年），黄仁勋并未辞职",
         "confidence": "高", "url": "https://example.com/x", "quote": "x", "source": "x"},
        {"id": "2", "statement": "根据《2023年度公告》数据", "confidence": "高",
         "url": "https://example.com/y", "quote": "y", "source": "y"},
    ]
    out = ReportFramework._postprocess_claims(claims)
    assert out[0]["confidence"] == "低" and out[0]["url"] == "" and "训练记忆" in out[0]["note"]
    assert out[1]["confidence"] == "高"  # 正常声明不受影响


def test_training_memory_sentence_scrubbed():
    from report_langchain_framework import ReportFramework
    data = {"sections": [{"title": "事件概述", "level": 2,
            "content": "黄仁勋辞职引发关注。截至知识截止时间（2024年），黄仁勋并未辞职。据报道…"}],
            "claims": []}
    out = ReportFramework._strip_forbidden(data)
    assert "知识截止" not in out["sections"][0]["content"]
    assert "据报道" in out["sections"][0]["content"]


# -- 未实际发生 × 商机非空 一致性门禁（黄仁勋报告自相矛盾） ---------------------

def test_non_occur_with_opportunities_blocked():
    sections = [
        {"title": "事件概述", "content": "因'黄仁勋辞职'事件未实际发生，不存在直接变动主体。"},
        {"title": "商业机会转化路径", "content": "### 商机方向 1：AI芯片能效合规监测服务\n|项目|内容|"},
    ]
    r = g.evaluate_event_reality_coherence(sections, "该事件未实际发生")
    assert not r["passed"] and "逻辑自相矛盾" in r["blockers"][0]


def test_non_occur_without_opportunities_passes():
    sections = [{"title": "事件概述", "content": "因'黄仁勋辞职'事件未实际发生，本节无可列示主体。"}]
    r = g.evaluate_event_reality_coherence(sections, "传闻不实")
    assert r["passed"]


def test_real_event_with_opportunities_passes():
    sections = [
        {"title": "事件概述", "content": "2026年11月北京市知识产权局发布产品征集通知，属实。"},
        {"title": "商业机会转化路径", "content": "### 商机方向 1：知识产权保险经纪服务"},
    ]
    r = g.evaluate_event_reality_coherence(sections, "事件属实")
    assert r["passed"]


# -- 模板花括号逃逸防线（2026-11-17 自伤事故：纪律文字写 {中文变量} 炸掉生成） -----

def test_module_prompt_templates_brace_safe():
    """所有生成模板的单花括号变量必须属于已知占位符集合，且能被 LangChain 解析。"""
    import re as _re
    from langchain_core.prompts import ChatPromptTemplate
    from report_langchain_framework import EventProfile, _build_module_prompt, MODULE_REGISTRY

    profile = EventProfile(event_nature="policy_support", valence="positive")
    allowed = {"event_desc", "news_text", "claim_rules", "today", "today_date",
               "conduction_hint", "opportunity_hint", "module_name", "module_goal",
               "module_title", "module_focus", "profile_json", "date_hint",
               "profile_summary", "module_requirements", "source_date"}
    for mid, mod in list(MODULE_REGISTRY.items()):
        tpl = _build_module_prompt(profile, mod)
        tmpl = ChatPromptTemplate.from_template(tpl)
        bad = [v for v in tmpl.input_variables if v not in allowed]
        assert not bad, f"模块 {mid} 模板含未注册变量 {bad}（疑似漏转义花括号）"
        tmpl.format(**{v: "测试" for v in tmpl.input_variables})


def test_claim_rules_block_no_brace_variables():
    """纪律块本身不得含任何未转义模板变量（它会被注入所有模板）。

    用 LangChain 原生解析判定（手写正则无法区分 {{转义}} 与 {变量}）。
    """
    from langchain_core.prompts import ChatPromptTemplate
    from report_langchain_framework import _claim_rules_block
    tmpl = ChatPromptTemplate.from_template(_claim_rules_block())
    assert tmpl.input_variables == [], f"纪律块含未转义变量: {tmpl.input_variables}"


# -- 黄仁勋事件真实回归（2026-11-17：真实新闻被误判 contradicted） -----------------

def test_real_news_domains_whitelisted():
    """黄仁勋辞职真实报道涉及的媒体必须都在白名单内。"""
    for url in ["https://www.chinanews.com.cn/cj/2026/11-13/10731235.shtml",
                "https://www.caixin.com/2026-11-12/102504193.html",
                "https://m.163.com/dy/article/LBJ2VNPT0512D5FQ.html",
                "https://m.sohu.com/coo/hsdt/1100875225_120094090",
                "https://news.sina.cn/2026-11-13/detail-iniypvhp3756780.d.htm",
                "https://m.gmw.cn/2026-11/13/content_1304585655.htm",
                "https://www.ithome.com/1/026/457.htm",
                "https://xueqiu.com/1786904335/416915014"]:
        assert g.source_tier(url) in ("official", "trusted"), url


def test_baike_not_official():
    """百度百科是 UGC 编辑，绝不能算"官方"（黄仁勋事件中曾把百科词条误当权威信源）。"""
    assert g.source_tier("https://baike.baidu.com/item/黄仁勋/6343558") != "official"


def test_wait_disclose_meeting_cues():
    """"需等待X年X月大会披露"（黄仁勋报告实测拦点）：等待/披露/大会是前瞻语境。"""
    for s in ["需等待NVIDIA 2027年1月开发者大会披露生态指标",
              "燧原科技于2027年1月前向3所双一流高校提供工具链",
              "拟于2027年上半年召开全国知识产权保险工作会议"]:
        r = _tl([s])
        assert r["passed"], f"被误拦: {s}"
