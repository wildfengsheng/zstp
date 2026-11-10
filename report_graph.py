#!/usr/bin/env python3
"""LangGraph 版图编排：事件报告图（逐模块 map-reduce + 核查-回炉循环）与深度研究图。

设计要点：
- ReportFramework 保留为 LLM 工具箱，节点函数内调用其方法，不重写任何提示词/解析逻辑；
- 状态全部用 dict/pydantic-dump，SqliteSaver 可安全序列化 checkpoint；
- 回炉循环：factcheck 后按"声明归属模块"统计被证伪/降级的模块，
  携带核查反馈重生成（最多 MAX_REWRITE_ROUNDS 轮），再合并-核查；
- 事件级 JSONL checkpoint（M3 批量）与本图级 checkpoint 正交：前者跨事件，后者单事件内断点续跑。

CLI 入口见 run_event_graph / run_deep_graph。
"""

import logging
from datetime import datetime
from pathlib import Path
from typing import Annotated, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send

from report_langchain_framework import (
    MAX_MODULES,
    EventProfile,
    EventReport,
    ModuleOutput,
    ReportFramework,
    SkeletonOutput,
    _align_sections_to_modules,
    _invoke_with_retry,
    _maybe_attach_charts,
    assemble,
    merge_module_outputs,
    placeholder_module_output,
    query_supply_chain,
)
from report_gates import evaluate_core_event, purge_blocked_claims, run_gates
from report_renderer import (
    render_blocked_report,
    render_deep_research_report,
    render_event_report,
)

logger = logging.getLogger(__name__)

MAX_REWRITE_ROUNDS = 2
DEFAULT_CHECKPOINT_DB = Path.home() / ".zstp" / "graph_checkpoints.sqlite"


def _dict_merge(a: dict, b: dict) -> dict:
    return {**a, **b}


# ---------------------------------------------------------------------------
# 事件报告图
# ---------------------------------------------------------------------------

class EventGraphState(TypedDict):
    # 输入
    event_desc: str
    news_items: list[str]
    fact_check: bool
    sentiment: bool
    use_graph: bool
    meta: dict
    assemble_opts: dict          # {max_modules, pattern, custom_modules, strict}
    chart_dir: str
    allow_unverified_event: bool  # 显式豁免核心事件真实性闸门（仅内部稿）
    approved_by: str             # 人工审批人（为空则只能输出内部稿）
    core_sources: list[dict]     # 外部注入的权威信源（NAME/URL/QUOTE）
    # 中间状态
    core_verification: dict      # CoreVerification.model_dump()
    core_gate: dict              # 核心事件闸门结果（n_core_gate 产出，条件边消费）
    profile: dict                # EventProfile.model_dump()
    modules: list[dict]
    module: dict                 # Send 载荷（当前待生成模块，含可选 _feedback）
    module_results: Annotated[dict[str, dict], _dict_merge]   # module_id -> ModuleOutput dump
    skeleton: dict               # SkeletonOutput dump
    report_data: dict            # EventReport.model_dump()（含 claims）
    claim_owners: list[str]      # 每条 claim 归属的 module_id（按 claims 顺序）
    rewrite_candidates: dict     # module_id -> 核查反馈文本
    rewrite_rounds: int
    fact_blocked: list[dict]     # 重写后仍被判定为编造/矛盾的声明（门禁阻断依据）
    charts: list[str]
    sentiment_data: dict
    review: dict                 # ReviewResult dump（对外输出门禁）
    review_rounds: int
    review_rewrite_pending: bool  # n_review 触发的全量回炉标志（条件边专用）
    review_flag: bool            # 是否启用审核（--no-review 时 False）
    # 输出
    markdown: str
    event_type: str
    run_meta: dict
    error: str


def _build_event_graph(fw: ReportFramework):
    """事件报告图。fw 经由闭包注入节点（图定义与 LLM 工具箱解耦）。"""

    def n_core_gate(state: EventGraphState) -> dict:
        """发布门禁第 1 道：核心事件真实性核验（不通过则不进入生成）。"""
        if not state.get("fact_check"):
            return {"core_verification": {"status": "skipped", "note": "事实核查已关闭（--no-factcheck）"},
                    "core_gate": {"passed": True, "detail": "核验已关闭", "warnings": []}}
        cv = fw.verify_core_event(state["event_desc"], state["news_items"],
                                  state.get("core_sources") or None)
        verification = cv.model_dump()
        check = evaluate_core_event(
            verification, allow_unverified=state.get("allow_unverified_event", False))
        logger.info("图节点：核心事件核验 status=%s 权威源=%d → %s",
                    verification.get("status"), len(verification.get("authoritative_sources") or []),
                    "通过" if check.get("passed") else "阻断")
        return {"core_verification": verification, "core_gate": check}

    def e_after_core_gate(state: EventGraphState):
        check = state.get("core_gate") or {}
        return "n_profile" if check.get("passed") else "n_blocked"

    def n_blocked(state: EventGraphState) -> dict:
        check = state.get("core_gate") or {"blockers": ["核心事件未获权威信源确认"]}
        gates = {
            "passed": False,
            "blockers": check.get("blockers") or ["核心事件未获权威信源确认"],
            "warnings": check.get("warnings") or [],
            "checks": [check],
            "publication_status": "发布阻断·核心事件无法确认",
        }
        md = render_blocked_report(state["event_desc"], state.get("core_verification") or {}, gates)
        return {
            "markdown": md,
            "event_type": "blocked",
            "run_meta": {"engine": "langgraph", "event_nature": "unconfirmed",
                         "core_verification": state.get("core_verification") or {},
                         "gates": gates},
        }

    def n_profile(state: EventGraphState) -> dict:
        profile = fw.profile_event(state["event_desc"], state["news_items"])
        return {"profile": profile.model_dump()}

    def n_assemble(state: EventGraphState) -> dict:
        profile = EventProfile(**state["profile"])
        modules = assemble(profile, **state.get("assemble_opts", {}))
        if state.get("use_graph"):
            hint = query_supply_chain(profile.affected_industries)
            if hint:
                for m in modules:
                    if m["id"] == "supply_chain":
                        m["focus"] += "\n" + hint
                        break
        return {"modules": modules}

    def n_gen_module(state: EventGraphState) -> dict:
        module = dict(state["module"])
        feedback = module.pop("_feedback", None)
        profile = EventProfile(**state["profile"])
        out = None
        try:
            out = fw.generate_module(module, profile, state["event_desc"],
                                     state["news_items"], rewrite_feedback=feedback)
        except Exception as e:  # noqa: BLE001 - 与顺序路径同策略：失败串行重试一次
            logger.warning("图节点：模块 %s 生成失败（%s），串行重试一次", module["id"], e)
            try:
                out = fw.generate_module(module, profile, state["event_desc"],
                                         state["news_items"], rewrite_feedback=feedback)
            except Exception as e2:  # noqa: BLE001 - 失败隔离：占位节不中断图
                logger.warning("图节点：模块 %s 重试仍失败，插入占位节: %s", module["id"], e2)
                out = placeholder_module_output(module)
        logger.info("图节点：模块 %s 生成完成（%d 节 / %d 声明）",
                    module["id"], len(out.sections), len(out.claims))
        return {"module_results": {module["id"]: out.model_dump()}}

    def n_skeleton(state: EventGraphState) -> dict:
        profile = EventProfile(**state["profile"])
        sk = fw._generate_skeleton(profile, state["event_desc"], state["news_items"])
        return {"skeleton": sk.model_dump()}

    def n_merge(state: EventGraphState) -> dict:
        modules = state["modules"]
        outputs = {mid: ModuleOutput(**d) for mid, d in state["module_results"].items()}
        skeleton = SkeletonOutput(**state["skeleton"])
        report = merge_module_outputs(modules, outputs, skeleton)
        _align_sections_to_modules(report, modules)
        # 声明归属（回炉循环按此归因）
        owners: list[str] = []
        for m in modules:
            out = outputs.get(m["id"])
            if out:
                owners.extend([m["id"]] * len(out.claims))
        return {"report_data": report.model_dump(), "claim_owners": owners}

    def n_charts(state: EventGraphState) -> dict:
        data = dict(state["report_data"])
        report = EventReport(**data)
        charts = _maybe_attach_charts(report, state["modules"], EventProfile(**state["profile"]),
                                      use_graph=state.get("use_graph", False),
                                      chart_dir=state.get("chart_dir") or ".")
        data = report.model_dump()
        if charts:
            data["charts"] = charts
        return {"report_data": data, "charts": charts}

    def n_sentiment(state: EventGraphState) -> dict:
        if not state.get("sentiment"):
            return {}
        senti = fw.generate_sentiment_module(state["news_items"])
        return {"sentiment_data": senti.model_dump() if senti is not None else {}}

    def n_factcheck(state: EventGraphState) -> dict:
        data = dict(state["report_data"])
        candidates: dict[str, str] = {}
        fact_blocked: list[dict] = []
        if state.get("fact_check"):
            claims = data.get("claims", [])
            fc = fw.fact_check(claims, state["event_desc"], state["news_items"])
            data["claims"] = fw._apply_fact_check(claims, fc)
            core_confirmed = (state.get("core_verification") or {}).get("status") == "confirmed"
            blocked = fw._blocked_claims(data["claims"], state["event_desc"], core_confirmed,
                                         state.get("news_items"))
            if blocked and state.get("rewrite_rounds", 0) < MAX_REWRITE_ROUNDS:
                # 归因：被判定为编造/矛盾的声明 → 归属模块进入回炉候选（携带阻断反馈）
                owners = state.get("claim_owners", [])
                grouped: dict[str, list[dict]] = {}
                for idx, c in enumerate(data["claims"]):
                    if c not in blocked or idx >= len(owners):
                        continue
                    grouped.setdefault(owners[idx], []).append(c)
                for mid, items in grouped.items():
                    candidates[mid] = (
                        "【事实核查阻断：本模块有表述被判定为编造/不存在，必须删改】\n"
                        + fw._factcheck_feedback(items))
                logger.info("图节点：factcheck 阻断 %d 条声明，回炉模块 %s（第 %d 轮后）",
                            len(blocked), list(candidates), state.get("rewrite_rounds", 0))
            elif blocked:
                # 回炉轮次用尽仍不成立：确定性删除，交由发布门禁阻断导出
                data, purged = purge_blocked_claims(
                    data, {str(c.get("id")) for c in blocked})
                fact_blocked = purged
                logger.error("图节点：核查后仍有 %d 条编造/矛盾表述，已从正文删除并阻断发布",
                             len(purged))
        data["claims"] = fw._promote_premise_claims(
            data.get("claims", []), state.get("core_verification"), state["event_desc"],
            state.get("news_items"))
        data["claims"] = fw._postprocess_claims(data.get("claims", []))
        data = fw._strip_forbidden(data)
        data = fw._scrub_unverified_urls(data)
        data = fw._renumber_claims(data)
        data = fw._strip_unsourced_assumption_numbers(data)
        data = fw._strip_unsourced_table_numbers(data)
        data = fw._repair_table_rows(data)
        data = fw._strip_unverified_doc_refs(data)
        data = fw._ensure_module_subsections(data)
        data = fw._strip_unsupported_number_clauses(data)
        data = fw._strip_unsourced_assumption_numbers(data)
        return {"report_data": data, "rewrite_candidates": candidates,
                "fact_blocked": fact_blocked}

    def n_rewrite_fanout(state: EventGraphState) -> dict:
        """回炉计数 +1 并清除审核回炉标志（目标模块列表由后续条件边展开为 Send）。"""
        rounds = state.get("rewrite_rounds", 0) + 1
        logger.info("图节点：启动第 %d 轮回炉重写，目标 %s", rounds, list(state["rewrite_candidates"]))
        return {"rewrite_rounds": rounds, "review_rewrite_pending": False}

    def e_fanout(state: EventGraphState):
        """把回炉候选模块展开为 Send（携带核查反馈与上下文，回到 map 节点重新生成）。"""
        sends = []
        for m in state["modules"]:
            fb = state["rewrite_candidates"].get(m["id"])
            if fb:
                sends.append(Send("n_gen_module", {"module": {**m, "_feedback": fb},
                                                   "profile": state["profile"],
                                                   "event_desc": state["event_desc"],
                                                   "news_items": state["news_items"]}))
        return sends

    def _compose_data(state: EventGraphState) -> dict:
        """组装渲染 data（n_review 预览与 n_render 终稿共用）。"""
        profile = EventProfile(**state["profile"])
        data = dict(state["report_data"])
        if state.get("meta"):
            data["meta"] = state["meta"]
        data["event_type"] = "disaster" if profile.valence == "negative" else "opportunity"
        data["event_profile"] = state["profile"]
        data["modules"] = [m["id"] for m in state["modules"]]
        if state.get("sentiment_data"):
            data["sentiment"] = state["sentiment_data"]
        if state.get("review"):
            data["review"] = state["review"]
        return data

    def n_review(state: EventGraphState) -> dict:
        """对外输出前审核：规则门禁 + LLM 审核员（不通过可回炉一次）。"""
        if not state.get("review_flag", True):
            return {"review": {"verdict": "pass", "issues": [], "summary": "审核已关闭（--no-review）"},
                    "review_rewrite_pending": False}
        md = render_event_report(_compose_data(state))
        result = fw.review_report(md, state["event_desc"], state["news_items"])
        update: dict = {"review": result.model_dump(), "review_rewrite_pending": False}
        if result.verdict in ("revise", "reject") and state.get("review_rounds", 0) < 1:
            # 审核回炉用独立计数（review_rounds），不与 factcheck 的 rewrite_rounds 共享上限——
            # factcheck 已耗尽两轮后审核仍应有一次修复机会。revise/reject 均给一次。
            update["review_rounds"] = state.get("review_rounds", 0) + 1
            update["review_rewrite_pending"] = True
            update["rewrite_candidates"] = {
                m["id"]: "【审核意见：对外输出前审核未通过，请按下述问题重写本模块】" + result.summary + "\n"
                         + "\n".join(result.issues[:6])
                         + "\n（纪律：审核意见仅供定位问题，其中的统计数字、占比、审核措辞、流程描述"
                           "一律禁止写入正文或声明；正文不得评论本报告自身的可信度统计与审核流程。）"
                for m in state["modules"]
            }
            logger.info("图节点：审核未通过（%s），启动第 %d 轮审核回炉（全量模块）",
                        result.verdict, update["review_rounds"])
        return update

    def e_after_factcheck(state: EventGraphState):
        # 核查阻断且轮次用尽：直接出门禁（不再浪费审核调用），由 n_render 阻断导出
        if state.get("fact_blocked"):
            return "n_render"
        if (state.get("rewrite_candidates") and state.get("fact_check")
                and not state.get("review_rewrite_pending")
                and state.get("rewrite_rounds", 0) < MAX_REWRITE_ROUNDS):
            return "n_rewrite_fanout"
        return "n_review"

    def e_after_review(state: EventGraphState):
        if state.get("review_rewrite_pending"):
            return "n_rewrite_fanout"
        return "n_render"

    def n_render(state: EventGraphState) -> dict:
        profile = EventProfile(**state["profile"])
        data = _compose_data(state)
        gates = run_gates(
            claims=data.get("claims", []),
            sections=data.get("sections", []),
            summary=data.get("executive_summary", ""),
            event_time=str((data.get("event") or {}).get("time", "")),
            core_verification=state.get("core_verification"),
            fact_blocked=state.get("fact_blocked") or [],
            meta=state.get("meta") or {},
            approved_by=state.get("approved_by", ""),
            allow_unverified_event=state.get("allow_unverified_event", False),
            event_desc=state.get("event_desc", ""),
        )
        data["gates"] = gates
        if not gates["passed"]:
            logger.error("图节点：发布门禁阻断：%s", gates["blockers"])
        opts = state.get("assemble_opts", {})
        run_meta = {
            "pattern": opts.get("pattern"),
            "modules": data["modules"],
            "valence": profile.valence,
            "event_nature": profile.event_nature,
            "custom_modules": bool(opts.get("custom_modules")),
            "strict": bool(opts.get("strict")),
            "max_modules": opts.get("max_modules") or MAX_MODULES,
            "engine": "langgraph",
            "rewrite_rounds": state.get("rewrite_rounds", 0),
            "claims_count": len(data.get("claims", [])),
            "core_verification": state.get("core_verification"),
            "purged_claims": len(state.get("fact_blocked") or []),
            "gates": gates,
        }
        if state.get("review"):
            run_meta["review"] = state["review"]
        if state.get("charts"):
            run_meta["charts"] = state["charts"]
        return {
            "markdown": render_event_report(data),
            "event_type": data["event_type"],
            "run_meta": run_meta,
        }

    g = StateGraph(EventGraphState)
    g.add_node("n_core_gate", n_core_gate)
    g.add_node("n_blocked", n_blocked)
    g.add_node("n_profile", n_profile)
    g.add_node("n_assemble", n_assemble)
    g.add_node("n_gen_module", n_gen_module)
    g.add_node("n_skeleton", n_skeleton)
    g.add_node("n_merge", n_merge)
    g.add_node("n_charts", n_charts)
    g.add_node("n_sentiment", n_sentiment)
    g.add_node("n_factcheck", n_factcheck)
    g.add_node("n_rewrite_fanout", n_rewrite_fanout)
    g.add_node("n_review", n_review)
    g.add_node("n_render", n_render)

    # 生成前先过核心事件真实性闸门：不通过则不生成任何分析正文
    g.add_edge(START, "n_core_gate")
    g.add_conditional_edges("n_core_gate", e_after_core_gate,
                            {"n_profile": "n_profile", "n_blocked": "n_blocked"})
    g.add_edge("n_blocked", END)
    g.add_edge("n_profile", "n_assemble")
    # assemble 后 fan-out：逐模块 map + 骨架调用，二者汇聚到 merge
    # （Send 载荷自带节点所需上下文，兼容 1.x 不合并全量状态的语义）
    g.add_conditional_edges("n_assemble", lambda s: [
        Send("n_gen_module", {"module": m, "profile": s["profile"],
                              "event_desc": s["event_desc"], "news_items": s["news_items"]})
        for m in s["modules"]
    ])
    g.add_edge("n_assemble", "n_skeleton")
    g.add_edge("n_gen_module", "n_merge")
    g.add_edge("n_skeleton", "n_merge")
    g.add_edge("n_merge", "n_charts")
    g.add_edge("n_charts", "n_sentiment")
    g.add_edge("n_sentiment", "n_factcheck")
    # factcheck 核查回炉 → 核查通过 → 对外审核 n_review → 审核回炉/终稿
    g.add_conditional_edges("n_factcheck", e_after_factcheck,
                            {"n_rewrite_fanout": "n_rewrite_fanout",
                             "n_review": "n_review", "n_render": "n_render"})
    g.add_conditional_edges("n_review", e_after_review,
                            {"n_rewrite_fanout": "n_rewrite_fanout", "n_render": "n_render"})
    # 回炉重写后重新走 merge → ... → factcheck → review 闭环
    g.add_conditional_edges("n_rewrite_fanout", e_fanout)
    g.add_edge("n_render", END)
    return g


# ---------------------------------------------------------------------------
# 深度研究图
# ---------------------------------------------------------------------------

class DeepGraphState(TypedDict):
    stock: str
    fact_check: bool
    meta: dict
    basic: dict
    market: dict
    writer: dict
    tables: dict
    sections: list[dict]
    claims: list[dict]
    markdown: str
    run_meta: dict


def _build_deep_graph(fw: ReportFramework):
    from report_deep import (  # 延迟导入：避免循环
        BASIC_PROMPT, MARKET_PROMPT, WRITER_PROMPT,
        BasicData, MarketData, WriterData,
        _valuation_tables, compose_sections, _source_lines,
    )

    def n_basic(state: DeepGraphState) -> dict:
        chain = fw._build_chain(BASIC_PROMPT, BasicData, temperature=0.0,
                                max_tokens=6000, num_predict=8000, search_override=True)
        basic = _invoke_with_retry(chain, {"stock": state["stock"]})
        logger.info("图节点：basic %s %s, %d fin rows", basic.company, basic.ticker, len(basic.fin_rows))
        return {"basic": basic.model_dump()}

    def n_market(state: DeepGraphState) -> dict:
        chain = fw._build_chain(MARKET_PROMPT, MarketData, temperature=0.0,
                                max_tokens=4000, num_predict=6000, search_override=True)
        market = _invoke_with_retry(chain, {"stock": state["stock"]})
        logger.info("图节点：market price=%s peers=%d", market.price, len(market.peers))
        return {"market": market.model_dump()}

    def n_writer(state: DeepGraphState) -> dict:
        basic = BasicData(**state["basic"])
        market = MarketData(**state["market"])
        chain = fw._build_chain(WRITER_PROMPT, WriterData, temperature=0.3,
                                max_tokens=6000, num_predict=8000, search_override=False)
        writer = _invoke_with_retry(chain, {
            "basic_json": basic.model_dump_json()[:12000],
            "market_json": market.model_dump_json()[:8000],
        })
        return {"writer": writer.model_dump()}

    def n_valuation(state: DeepGraphState) -> dict:
        """纯 Python 节点：估值表 + 章节组装（数字只出现一次，不经 LLM）。"""
        basic = BasicData(**state["basic"])
        market = MarketData(**state["market"])
        writer = WriterData(**state["writer"])
        tables = _valuation_tables(market, basic)
        sections = compose_sections(writer, basic, market, tables)
        return {"tables": tables, "sections": sections}

    def n_factcheck(state: DeepGraphState) -> dict:
        basic = BasicData(**state["basic"])
        market = MarketData(**state["market"])
        claims = [c.model_dump() for c in (list(basic.claims) + list(market.claims))]
        for i, c in enumerate(claims, start=1):
            c["id"] = str(i)
        if state.get("fact_check") and claims:
            fc = fw.fact_check(claims, f"公司深度研究：{state['stock']}", [])
            claims = fw._apply_fact_check(claims, fc)
        return {"claims": fw._postprocess_claims(claims)}

    def n_render(state: DeepGraphState) -> dict:
        from report_deep import build_deep_payload
        basic = BasicData(**state["basic"])
        market = MarketData(**state["market"])
        writer = WriterData(**state["writer"])
        data, run_meta = build_deep_payload(basic, market, writer,
                                            state["sections"], state["claims"],
                                            state["stock"], state.get("meta"))
        run_meta["engine"] = "langgraph"
        return {"markdown": render_deep_research_report(data), "run_meta": run_meta}

    g = StateGraph(DeepGraphState)
    g.add_node("n_basic", n_basic)
    g.add_node("n_market", n_market)
    g.add_node("n_writer", n_writer)
    g.add_node("n_valuation", n_valuation)
    g.add_node("n_factcheck", n_factcheck)
    g.add_node("n_render", n_render)
    # basic 与 market 并行，二者汇聚后进入 writer
    g.add_edge(START, "n_basic")
    g.add_edge(START, "n_market")
    g.add_edge("n_basic", "n_writer")
    g.add_edge("n_market", "n_writer")
    g.add_edge("n_writer", "n_valuation")
    g.add_edge("n_valuation", "n_factcheck")
    g.add_edge("n_factcheck", "n_render")
    g.add_edge("n_render", END)
    return g


# ---------------------------------------------------------------------------
# 运行入口
# ---------------------------------------------------------------------------

def _saver(db_path: str | None) -> tuple[SqliteSaver, "sqlite3.Connection"]:
    import sqlite3

    path = Path(db_path) if db_path else DEFAULT_CHECKPOINT_DB
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    return SqliteSaver(conn), conn


def _stable_id(prefix: str, text: str) -> str:
    """跨进程稳定的短 id（hash() 受 PYTHONHASHSEED 影响不可复现）。"""
    import hashlib

    return f"{prefix}-{hashlib.sha1(text.encode('utf-8')).hexdigest()[:12]}"


def run_event_graph(framework: ReportFramework, event_desc: str, news_items: list[str],
                    *, fact_check: bool = True, sentiment: bool = True,
                    meta: dict | None = None, use_graph: bool = False,
                    chart_dir: str | None = None,
                    assemble_opts: dict | None = None,
                    thread_id: str | None = None,
                    checkpoint_db: str | None = None,
                    review: bool = True,
                    allow_unverified_event: bool = False,
                    approved_by: str = "",
                    core_sources: list[dict] | None = None) -> tuple[str, str, dict]:
    """事件报告图入口。thread_id 相同则续跑（checkpoint 恢复）。

    allow_unverified_event: 显式豁免核心事件真实性闸门（内部测试/已人工确认前提下使用）。
    approved_by: 人工审批人；为空时报告只能标记为内部稿。
    """
    saver, conn = _saver(checkpoint_db)
    graph = _build_event_graph(framework).compile(checkpointer=saver)
    tid = thread_id or _stable_id("evt", event_desc)
    config = {"configurable": {"thread_id": tid}}
    try:
        if thread_id is None and graph.get_state(config).values:
            # 同事件重跑：自动 tid 命中历史 thread 会残留 review/rewrite 轮次等状态，
            # 导致新一次生成被旧状态干扰——换带时间戳的新 tid 全新执行
            tid = f"{tid}-{datetime.now():%H%M%S}"
            config = {"configurable": {"thread_id": tid}}
        if thread_id is not None and graph.get_state(config).values:
            # 显式 thread_id 且已有 checkpoint = 从中断点续跑：传 None 不从 initial 重放
            final = graph.invoke(None, config=config)
            logger.info("图续跑完成 thread=%s", tid)
            return final["markdown"], final["event_type"], final["run_meta"]
        initial: EventGraphState = {
            "event_desc": event_desc,
            "news_items": news_items,
            "fact_check": fact_check,
            "sentiment": sentiment,
            "use_graph": use_graph,
            "meta": meta or {},
            "assemble_opts": assemble_opts or {},
            "chart_dir": chart_dir or ".",
            "review_flag": review,
            "allow_unverified_event": allow_unverified_event,
            "approved_by": approved_by,
            "core_sources": core_sources or [],
            "fact_blocked": [],
            "module_results": {},
            "rewrite_rounds": 0,
            "rewrite_candidates": {},
            "review": {},
            "review_rounds": 0,
            "review_rewrite_pending": False,
            "charts": [],
            "markdown": "", "event_type": "", "run_meta": {}, "error": "",
        }
        final = graph.invoke(initial, config=config)
        logger.info("图运行完成 thread=%s", tid)
        return final["markdown"], final["event_type"], final["run_meta"]
    finally:
        conn.close()


def run_deep_graph(framework: ReportFramework, stock: str, *,
                   fact_check: bool = True, meta: dict | None = None,
                   thread_id: str | None = None,
                   checkpoint_db: str | None = None) -> tuple[str, dict]:
    """深度研究图入口。"""
    saver, conn = _saver(checkpoint_db)
    graph = _build_deep_graph(framework).compile(checkpointer=saver)
    tid = thread_id or _stable_id("deep", stock)
    config = {"configurable": {"thread_id": tid}}
    try:
        if thread_id is not None and graph.get_state(config).values:
            final = graph.invoke(None, config=config)
            logger.info("深度图续跑完成 thread=%s", tid)
            return final["markdown"], final["run_meta"]
        initial: DeepGraphState = {
            "stock": stock, "fact_check": fact_check, "meta": meta or {},
            "basic": {}, "market": {}, "writer": {}, "tables": {},
            "sections": [], "claims": [], "markdown": "", "run_meta": {},
        }
        final = graph.invoke(initial, config=config)
        logger.info("深度图运行完成 thread=%s", tid)
        return final["markdown"], final["run_meta"]
    finally:
        conn.close()
