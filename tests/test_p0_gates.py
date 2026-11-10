"""P0 落地项离线测试：时间锚点一致性、企业颗粒度、画像负边界提示词。"""

from __future__ import annotations

from report_gates import (
    evaluate_business_granularity,
    evaluate_time_anchor,
    parse_event_anchor,
)
from report_langchain_framework import _build_profiling_prompt


# -- 时间锚点 ---------------------------------------------------------------

def test_parse_event_anchor():
    assert parse_event_anchor("2025年2月9日，国家发展改革委发布…") == (2025, 2)
    assert parse_event_anchor("2026-10-30 某企业发布新品") == (2026, 10)
    assert parse_event_anchor("近日某公司宣布融资（无日期）") is None
    assert parse_event_anchor("2026年13月异常月份") is None


def _overview(excerpt: str) -> list[dict]:
    return [{"title": "事件概述与战略定性",
             "content": f"**核心内容摘录**：{excerpt}\n\n其他正文。", "level": 2}]


def test_time_anchor_pass_on_consistent_dates():
    desc = "2025年2月9日，两部门发布新能源电价改革通知"
    res = evaluate_time_anchor(
        _overview("2025年2月9日，国家发展改革委、国家能源局印发通知，明确自2026年1月1日起实施。"),
        "2025年2月9日发布的通知将重塑电价机制。", desc)
    assert res["passed"] is True and res["blockers"] == []


def test_time_anchor_blocks_wrong_year_in_excerpt():
    desc = "2026年2月9日，两部门发布新能源电价改革通知"
    res = evaluate_time_anchor(
        _overview("2025年2月9日，国家发展改革委印发通知（检索到往年同类新闻所致）。"),
        "通知将重塑电价机制。", desc)
    assert res["passed"] is False
    assert any("时间锚点" in b for b in res["blockers"])


def test_time_anchor_blocks_summary_year_mismatch():
    desc = "2026年9月，某平台发布治理规范"
    res = evaluate_time_anchor([], "2024年9月发布的规范引发行业关注。", desc)
    assert res["passed"] is False
    assert any("执行摘要" in b for b in res["blockers"])


def test_time_anchor_allows_other_years_besides_anchor():
    desc = "2025年2月9日，两部门发布通知"
    res = evaluate_time_anchor(
        _overview("2025年2月9日印发通知，自2026年7月1日起实施，回顾2020年试点。"),
        "通知自2026年起实施；2025年2月发布。", desc)
    assert res["passed"] is True


def test_time_anchor_skips_without_input_date():
    res = evaluate_time_anchor(_overview("近日发布通知。"), "摘要。", "近日某公司发布新产品")
    assert res["passed"] is True and "跳过" in res["detail"]


# -- 企业颗粒度 -------------------------------------------------------------

_HEADER = ("| 商机方向 | 适用企业（具体名单/角色） | 需求方 | 关键行动 | 窗口期 | 操作要点 |\n"
           "|---|---|---|---|---|---|\n")


def _sec(title: str, body: str) -> list[dict]:
    return [{"title": title, "content": body, "level": 2}]


def test_granularity_warns_on_vague_actor():
    body = _HEADER + "| 成本优化 | 相关企业 | 平台采购部 | 提交方案 | 2027 年起 | 对接采购部 |\n"
    res = evaluate_business_granularity(_sec("潜在外溢产业与衍生商机", body))
    assert res["passed"] is True
    assert len(res["warnings"]) == 1
    assert "相关企业" in res["warnings"][0]
    assert "第 1 行" in res["warnings"][0]


def test_granularity_accepts_role_definition_and_company():
    body = (_HEADER
            + "| 合规审计 | 具备等保测评资质的安全服务商 | 平台风控部 | 签服务协议 | 2027 年起 | 资质核验 |\n"
            + "| 配件供应 | 华特气体、金宏气体 | 制造企业 | 报价 | 未来两个季度 | 对接采购部 |\n")
    res = evaluate_business_granularity(_sec("商业机会转化路径", body))
    assert res["warnings"] == []


def test_granularity_ignores_prose_and_other_columns():
    body = ("正文提到行业龙头与相关企业（ prose 不检查）。\n\n" + _HEADER
            + "| 配件供应 | 华特气体 | 相关企业作为需求方不检查 | 报价 | 未来两个季度 | 对接采购部 |\n")
    res = evaluate_business_granularity(_sec("商业机会转化路径", body))
    assert res["warnings"] == []


# -- 画像负边界提示词 -------------------------------------------------------

def test_profiling_prompt_contains_negative_boundaries():
    prompt = _build_profiling_prompt()
    assert "判别负边界" in prompt
    assert "policy_support" in prompt and "policy_regulation" in prompt
    assert "不要" in prompt
    assert "{module_catalog}" not in prompt  # 目录已注入
    assert "{event_desc}" in prompt and "{news_text}" in prompt
