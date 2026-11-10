"""P1/P2 落地项离线测试：公文腔、商机多样性、传导权重、分型提示词、反馈样本。"""

from __future__ import annotations

import json

from report_gates import (
    evaluate_officialese,
    evaluate_opportunity_diversity,
    run_gates,
)
import report_event_impact as rei
from report_langchain_framework import (
    EventProfile,
    _adjustments,
    _build_module_prompt,
    _build_profiling_prompt,
    _conduction_hint,
    _opportunity_hint,
)


def _sec(title: str, body: str) -> dict:
    return {"title": title, "content": body, "level": 2}


# -- P1-4 公文腔 ------------------------------------------------------------

def test_officialese_flags_action_sections_only():
    body = ("采购部应在 7 月 15 日前完成自检。\n"
            "同行业企业应加强安全隐患排查，做好整改工作。\n"
            "建议企业与供应商签订应急供货协议（正常句不命中）。")
    res = evaluate_officialese([_sec("商业机会转化路径", body)])
    assert res["passed"] is True
    assert len(res["warnings"]) >= 1
    assert all("公文腔谓语" in w for w in res["warnings"])

    # 推演/概述章节不受检查（或然表述合法）
    body2 = "行业可能加强整合；企业有望做好替代准备。"
    res2 = evaluate_officialese([_sec("行业竞争格局重塑", body2)])
    assert res2["warnings"] == []


# -- P2-9 商机多样性 --------------------------------------------------------

_ROWS = (
    "| 商机方向 | 适用企业 | 需求方 | 关键行动 | 窗口期 | 操作要点 |\n"
    "|---|---|---|---|---|---|\n"
    "| 合规整改服务 | 咨询机构 | 化工企业 | 签整改咨询协议 | 2027 年起 | 资质核验 |\n"
    "| 第二行 | 培训公司 | 化工企业 | 安全培训 | 2027 年起 | 对接安全部 |\n"
    "| 第三行 | 咨询公司 | 制造企业 | 体系辅导 | 2027 年起 | 签协议 |\n"
    "| 第四行 | 培训机构 | 园区 | 应急预案培训 | 未来两个季度 | 对接管委会 |\n"
    "| 第五行 | 顾问公司 | 同行企业 | 合规托管 | 未来两个季度 | 签框架协议 |\n"
    "| 第六行 | 培训服务商 | 同行企业 | 岗位培训 | 未来两个季度 | 对接 HR |\n")


def test_diversity_warns_when_under_four_types():
    res = evaluate_opportunity_diversity([_sec("潜在外溢产业与衍生商机", _ROWS)])
    assert res["passed"] is True
    assert res["warnings"], "只有咨询培训类时应告警"
    assert "来源可能过于集中" in res["warnings"][0]


def test_diversity_ok_when_varied():
    varied = (_ROWS.replace("培训公司", "监测设备商")
              .replace("培训机构", "保险公司")
              .replace("培训服务商", "SaaS 服务商"))
    res = evaluate_opportunity_diversity([_sec("商业机会转化路径", varied)])
    assert res["warnings"] == []


def test_diversity_skips_non_opportunity_sections():
    res = evaluate_opportunity_diversity([_sec("行业竞争格局重塑", _ROWS)])
    assert res["detail"] == "未识别到商机表格" and res["warnings"] == []


# -- P1-5 传导维度权重 ------------------------------------------------------

def test_conduction_hint_by_nature():
    hint = _conduction_hint("policy_support")
    assert "资本市场（板块联动、资金流入）" in hint
    assert _conduction_hint("industry_data") == ""
    assert _conduction_hint(None) == ""


def test_module_prompt_injects_hints():
    profile = EventProfile(event_nature="policy_support", valence="positive",
                           analysis_type="3")
    reg = __import__("report_langchain_framework", fromlist=["MODULE_REGISTRY"]).MODULE_REGISTRY
    prompt = _build_module_prompt(profile, {
        "id": "overview", "title": reg["overview"]["title"],
        "one_liner": reg["overview"]["one_liner"], "focus": reg["overview"]["views"]["positive"],
    })
    assert "传导维度权重" in prompt
    opp = _build_module_prompt(profile, {
        "id": "opportunity", "title": reg["opportunity"]["title"],
        "one_liner": "商机", "focus": "写商机",
    })
    assert "商机来源多样性" in opp and "合规整改" in opp


# -- P2-8 analysis_type -----------------------------------------------------

def test_profiling_prompt_declares_analysis_type():
    prompt = _build_profiling_prompt()
    assert '"analysis_type": "0|1|2|3|4"' in prompt
    assert "报告类型判定" in prompt
    assert "不要" in prompt and "监管传导" in prompt


def test_adjustments_by_analysis_type():
    p3 = EventProfile(analysis_type="3")
    ids3 = _adjustments(p3)
    assert "compliance_guide" in ids3 and "policy_deep_dive" in ids3
    p4 = EventProfile(analysis_type="4")
    ids4 = _adjustments(p4)
    assert {"competition", "capital", "benchmark_case"} <= set(ids4)
    assert _adjustments(EventProfile()) == []


def test_opportunity_hint_content():
    assert "保险金融" in _opportunity_hint("3")
    assert "份额承接" in _opportunity_hint("4")
    assert _opportunity_hint("0") == "" and _opportunity_hint("") == ""


# -- P1-7 反馈样本 ----------------------------------------------------------

def test_append_feedback_sample(tmp_path):
    stem = str(tmp_path / "r1")
    run_meta = {
        "template": "evidence", "engine": "seq",
        "gates": {"passed": True, "publication_status": "内部草稿",
                  "blockers": [], "warnings": ["w1"]},
        "review": {"verdict": "revise", "summary": "软性问题"},
        "factcheck_rounds": 1, "claims_count": 18,
    }
    rei.append_feedback_sample(stem, "2026年9月某事件", run_meta, "ok_with_reservations",
                               approved_by="")
    path = tmp_path / "eval_feedback.jsonl"
    rec = json.loads(path.read_text(encoding="utf-8").strip())
    assert rec["event"] == "2026年9月某事件"
    assert rec["gate_status"] == "ok_with_reservations"
    assert rec["review_verdict"] == "revise"
    # 追加不覆盖
    rei.append_feedback_sample(stem, "另一事件", {}, "gate_blocked")
    lines = path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2 and json.loads(lines[1])["gate_status"] == "gate_blocked"


# -- 汇总回归：新增检查接入 run_gates ---------------------------------------

def test_run_gates_includes_new_checks():
    gates = run_gates(claims=[], sections=[_sec("商业机会转化路径", _ROWS)],
                      summary="", event_desc="2026年9月某监管新规发布")
    names = [c["name"] for c in gates["checks"]]
    for expect in ("时间锚点", "企业颗粒度", "行动句颗粒度", "商机多样性"):
        assert expect in names, names
