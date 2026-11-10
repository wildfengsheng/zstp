#!/usr/bin/env python3
"""
行业舆情事件商业影响分析报告生成脚本（LangChain 框架：自动识别事件类型 + 双框架 + 引用索引 + 联网搜索）。

事件类型自动识别（LLM 分类）：
- 灾害/危机类（disaster）→ 灾害分析框架（8 模块）
- 利好/机遇类（opportunity）→ 机遇分析框架（9 模块）

能力（P0/P2/P3 优化）：
- P0 防幻觉：联网事实核查二次校验（--no-factcheck 关闭）、来源 URL 列、严禁编造文号/报告名
- P2 内容增强：舆情速览模块（--no-sentiment 关闭）、三张重叠表格去重合并
- P3 交付增强：Word/PDF 导出（--export）、封面与报告元数据（--cover --org --report-no --status）、
  双版本对比（--compare，联网版 vs 非联网版）

底层实现见 report_langchain_framework.py / report_renderer.py / report_export.py。
"""

import csv as _csv
import hashlib
import json
import argparse
import logging
import time
from pathlib import Path

from report_langchain_framework import ReportFramework
from report_export import export_report

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)


def build_meta(args) -> dict:
    return {
        "org": args.org or "",
        "report_no": args.report_no or "",
        "status": args.status or "待审核",
        "cover": args.cover,
    }


def _parse_core_sources(items: list[str] | None) -> list[dict] | None:
    """解析 --core-source NAME|URL|QUOTE（可重复）为信源 dict 列表。"""
    out = []
    for raw in items or []:
        parts = str(raw).split("|", 2)
        if len(parts) != 3 or not all(p.strip() for p in parts):
            logger.warning("--core-source 格式应为 NAME|URL|QUOTE，已忽略：%s", str(raw)[:80])
            continue
        out.append({"name": parts[0].strip(), "url": parts[1].strip(), "quote": parts[2].strip()})
    return out or None


def generate_one(framework: ReportFramework, event: str, news: list[str], args,
                 meta: dict, version_label: str | None = None,
                 chart_dir: str | None = None) -> tuple[str, str, dict]:
    if version_label:
        meta = dict(meta, version_label=version_label)
    core_sources = _parse_core_sources(getattr(args, "core_source", None))
    template = getattr(args, "template", "auto")
    if template == "auto":
        # 图编排目前只支持模块引擎；未显式指定模板时，走图则沿用模块模板
        template = "modules" if getattr(args, "graph", False) else "evidence"
    if args.company:
        # 企业利好报告走单次调用框架（暂无图编排）；--graph 在此路径下不生效
        if getattr(args, "graph", False):
            logger.warning("--company 使用单次调用框架，--graph 已忽略")
        kwargs = dict(
            fact_check=not args.no_factcheck, sentiment=not args.no_sentiment, meta=meta,
            allow_unverified_event=getattr(args, "allow_unverified_event", False),
            approved_by=getattr(args, "approved_by", "") or "",
            core_sources=core_sources, template=template,
        )
        md, run_meta = framework.generate_company_benefit_report(event, news, **kwargs)
        return md, "opportunity", run_meta
    if getattr(args, "graph", False) and template != "modules":
        logger.warning("--template %s 为单次调用模板，--graph 已忽略（改用顺序路径）", template)
    if getattr(args, "graph", False) and template == "modules":
        # LangGraph 路径：checkpoint 续跑 + 核查回炉循环
        from report_graph import run_event_graph
        assemble_opts = {}
        if getattr(args, "max_modules", None):
            assemble_opts["max_modules"] = args.max_modules
        if getattr(args, "pattern", None):
            assemble_opts["pattern"] = args.pattern
        if getattr(args, "modules", None):
            assemble_opts["custom_modules"] = [m.strip() for m in args.modules.split(",") if m.strip()]
            if getattr(args, "strict_modules", False):
                assemble_opts["strict"] = True
        return run_event_graph(
            framework, event, news,
            fact_check=not args.no_factcheck,
            sentiment=not args.no_sentiment,
            meta=meta,
            use_graph=getattr(args, "use_graph", False),
            chart_dir=chart_dir or ".",
            assemble_opts=assemble_opts,
            thread_id=getattr(args, "resume_thread", None),
            review=not getattr(args, "no_review", False),
            allow_unverified_event=getattr(args, "allow_unverified_event", False),
            approved_by=getattr(args, "approved_by", "") or "",
            core_sources=core_sources,
        )
    kwargs = dict(
        fact_check=not args.no_factcheck, sentiment=not args.no_sentiment, meta=meta,
        allow_unverified_event=getattr(args, "allow_unverified_event", False),
        approved_by=getattr(args, "approved_by", "") or "",
        core_sources=core_sources, template=template,
    )
    kwargs["use_graph"] = getattr(args, "use_graph", False)
    kwargs["max_modules"] = getattr(args, "max_modules", None)
    kwargs["pattern"] = getattr(args, "pattern", None)
    kwargs["chart_dir"] = chart_dir
    kwargs["per_module"] = not getattr(args, "single_call", False)
    kwargs["review"] = not getattr(args, "no_review", False)
    if getattr(args, "modules", None):
        kwargs["custom_modules"] = [m.strip() for m in args.modules.split(",") if m.strip()]
        if getattr(args, "strict_modules", False):
            kwargs["strict"] = True
    md, event_type, run_meta = framework.generate_event_report(event, news, **kwargs)
    return md, event_type, run_meta


def export_all(md: str, stem: str, args, meta: dict) -> list[str]:
    """按 --export 导出多种格式（md/docx/pdf），返回生成路径列表。"""
    paths = []
    if args.export in ("md", "all"):
        paths.append(export_report(md, f"{stem}.md", "md", meta))
    if args.export in ("docx", "all"):
        paths.append(export_report(md, f"{stem}.docx", "docx", meta))
    if args.export in ("pdf", "all"):
        paths.append(export_report(md, f"{stem}.pdf", "pdf", meta))
    return paths


def _refresh_gate_artifacts(stem: str, gates: dict) -> None:
    """门禁通过时刷新 gates.json，并清掉上一轮失败留下的 BLOCKED.md（避免误导）。"""
    if gates:
        Path(f"{stem}.gates.json").write_text(
            json.dumps(gates, ensure_ascii=False, indent=2), encoding="utf-8")
    stale = Path(f"{stem}.BLOCKED.md")
    if gates.get("passed") and stale.exists():
        stale.unlink()
        logger.info("清理上一轮门禁阻断留档：%s", stale.name)


def _write_internal_attachment(stem: str, run_meta: dict) -> None:
    """门禁/审核记录写入 {stem}.internal.md（内部附件，不进入正式报告）。"""
    from report_renderer import render_internal_appendix
    txt = render_internal_appendix(run_meta or {})
    if txt:
        Path(f"{stem}.internal.md").write_text(txt, encoding="utf-8")


def export_or_reject(md: str, stem: str, args, meta: dict, run_meta: dict) -> tuple[list[str], str]:
    """审核门禁导出。分级放行：
    - pass / --no-review / --force-export → 正常导出（ok）
    - revise 且 rule_gate 对成稿的确定性复核无硬伤 → 有保留放行（ok_with_reservations，
      文末审核记录完整保留，meta 状态标注）。硬伤以 rule_gate 复核为准——
      不匹配审核员措辞（审核员在软性问题描述里也会用"占位/截断"字样，曾致误拦）。
    - reject 或 rule_gate 复核发现硬伤 → 拒绝正式输出，仅留 REJECTED.md 与 review.json
    返回 (paths, gate_status)。"""
    from report_langchain_framework import ReportFramework
    review = (run_meta or {}).get("review") or {}
    verdict = review.get("verdict", "")
    gates = (run_meta or {}).get("gates") or {}
    _write_internal_attachment(stem, run_meta)
    # 发布门禁结论优先决定对外状态：未获人工审批只能作为内部稿
    if gates.get("publication_status"):
        meta = dict(meta, status=gates["publication_status"])
    if gates and not gates.get("passed"):
        if getattr(args, "force_export", False):
            meta2 = dict(meta, status="强制导出·发布门禁未通过（禁止对外）")
            paths = export_all(md, stem, args, meta2)
            logger.error("发布门禁未通过，但按 --force-export 强制导出（禁止对外）：%s",
                         "；".join(gates.get("blockers") or [])[:160])
            return paths, "gate_blocked_forced"
        Path(f"{stem}.BLOCKED.md").write_text(md, encoding="utf-8")
        Path(f"{stem}.gates.json").write_text(
            json.dumps(gates, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.error("发布门禁阻断：%s —— 未导出正式文件（BLOCKED.md 与 gates.json 已留档；"
                     "--force-export 可强制导出内部稿）",
                     "；".join(gates.get("blockers") or [])[:160])
        return [], "gate_blocked"
    if getattr(args, "no_review", False) or verdict in ("", "pass") or getattr(args, "force_export", False):
        paths = export_all(md, stem, args, meta)
        _refresh_gate_artifacts(stem, gates)
        return paths, "ok"
    if verdict == "revise" and not ReportFramework.rule_gate(md):
        meta2 = dict(meta, status="有保留通过（审核意见见内部质量附件）")
        paths = export_all(md, stem, args, meta2)
        _refresh_gate_artifacts(stem, gates)
        logger.warning("审核有保留通过（revise，软性问题）：%s | %s —— 已导出，问题清单见报告尾部审核记录",
                       Path(stem).name, review.get("summary", "")[:70])
        return paths, "ok_with_reservations"
    Path(f"{stem}.REJECTED.md").write_text(md, encoding="utf-8")
    Path(f"{stem}.review.json").write_text(
        json.dumps(review, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.error("审核未通过（%s）：%s | %s —— 已拒绝导出正式文件（REJECTED 副本与 review.json 已留档；--force-export 可强制导出）",
                 verdict, Path(stem).name, review.get("summary", "")[:70])
    return [], f"review_{verdict}"


def write_sidecar(stem: str, run_meta: dict, event_type: str, event: str) -> str:
    """写 {stem}.meta.json：拼装与画像元数据，供批量汇总与质量评测消费。"""
    payload = {
        "event_type": event_type,
        "event": event,
        **run_meta,
    }
    path = f"{stem}.meta.json"
    Path(path).write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    return path


def append_feedback_sample(stem: str, event: str, run_meta: dict, gate_status: str,
                           approved_by: str = "") -> None:
    """人工反馈样本积累（评测样本闭环）：每次运行在 stem 同目录 eval_feedback.jsonl
    追加一条 {结论 + 可重放输入} 记录，供 report_eval 回归与阈值标定引用。

    审批/拦截/拒绝等人工与机器反馈隐含在 gate_status / review / publication_status 里，
    无需额外标注；同事件重跑会累积多条样本（含不同输入组合）。
    """
    from datetime import datetime
    run_meta = run_meta or {}
    gates = run_meta.get("gates") or {}
    review = run_meta.get("review") or {}
    rec = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "event": event,
        "template": run_meta.get("template", ""),
        "engine": run_meta.get("engine", ""),
        "gate_status": gate_status,
        "gates_passed": gates.get("passed"),
        "publication_status": gates.get("publication_status", ""),
        "blockers": gates.get("blockers") or [],
        "warnings": gates.get("warnings") or [],
        "review_verdict": review.get("verdict", ""),
        "review_summary": review.get("summary", ""),
        "factcheck_rounds": run_meta.get("factcheck_rounds", 0),
        "claims_count": run_meta.get("claims_count", 0),
        "approved_by": approved_by or "",
    }
    path = Path(stem).parent / "eval_feedback.jsonl"
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _event_hash(event: str) -> str:
    return hashlib.sha1(event.encode("utf-8")).hexdigest()


def run_batch(args, meta) -> None:
    """批量模式：checkpoint 断点续跑 + 单事件失败隔离 + batch_summary.csv。"""
    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    framework = ReportFramework(model=args.model, search=args.search)

    checkpoint_path = Path(args.checkpoint) if args.checkpoint else out_dir / "batch_checkpoint.jsonl"
    done: dict[str, dict] = {}
    if checkpoint_path.exists():
        for line in checkpoint_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                rec = json.loads(line)
                done[rec["hash"]] = rec
        logger.info("checkpoint 载入 %d 条已完成记录: %s", len(done), checkpoint_path)

    ckpt_f = open(checkpoint_path, "a", encoding="utf-8")
    summary_rows: list[dict] = []

    def _safe_name(event: str) -> str:
        return "".join(c if c.isalnum() or c in "_-" else "_" for c in event[:30]).rstrip("_")

    try:
        with open(args.input, "r", encoding="utf-8") as f:
            for idx, line in enumerate(f, start=1):
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                event = rec["event"]
                news = rec.get("news", [])
                h = _event_hash(event)
                if h in done and done[h].get("status") in ("ok", "ok_with_reservations"):
                    logger.info("[%03d] skip（checkpoint 已完成）: %s", idx, event[:40])
                    summary_rows.append({"idx": idx, "event": event, "nature": done[h].get("nature", ""),
                                         "status": "skipped", "modules": done[h].get("modules", ""),
                                         "claims": done[h].get("claims", ""), "duration_s": 0})
                    continue
                t0 = time.time()
                event_type, paths, run_meta, err = "", [], {}, ""
                stem = ""
                try:
                    md, event_type, run_meta = generate_one(
                        framework, event, news, args, meta,
                        chart_dir=str(out_dir / "_charts" / f"{idx:04d}"),
                    )
                    stem = str(out_dir / f"{idx:04d}_{event_type}_{_safe_name(event)}")
                    paths, gate = export_or_reject(md, stem, args, meta, run_meta)
                    write_sidecar(stem, run_meta, event_type, event)
                    append_feedback_sample(stem, event, run_meta, gate,
                                           getattr(args, "approved_by", ""))
                    status = gate
                except Exception as e:  # noqa: BLE001 - 单事件失败不阻断整批
                    logger.exception("[%03d] 生成失败: %s", idx, event[:40])
                    status, err = "failed", str(e)[:300]
                duration = round(time.time() - t0, 1)
                ckpt_rec = {
                    "hash": h, "idx": idx, "event": event[:80], "status": status,
                    "nature": run_meta.get("event_nature", ""), "event_type": event_type,
                    "output": stem, "error": err,
                    "modules": ",".join(run_meta.get("modules", [])),
                    "claims": run_meta.get("claims_count", ""), "duration_s": duration,
                }
                ckpt_f.write(json.dumps(ckpt_rec, ensure_ascii=False) + "\n")
                ckpt_f.flush()
                summary_rows.append({
                    "idx": idx, "event": event, "nature": run_meta.get("event_nature", ""),
                    "status": status, "modules": ",".join(run_meta.get("modules", [])),
                    "claims": run_meta.get("claims_count", ""), "duration_s": duration,
                })
                logger.info("[%03d] %s %s -> %s", idx, status, event_type,
                            "、".join(paths) if paths else err[:60])
    finally:
        ckpt_f.close()

    summary_path = out_dir / "batch_summary.csv"
    with open(summary_path, "w", newline="", encoding="utf-8-sig") as f:
        writer = _csv.DictWriter(f, fieldnames=["idx", "event", "nature", "status", "modules", "claims", "duration_s"])
        writer.writeheader()
        writer.writerows(summary_rows)
    ok = sum(1 for r in summary_rows if r["status"] in ("ok", "ok_with_reservations", "skipped"))
    logger.info("批量完成: %d/%d 成功（含跳过）, 汇总: %s", ok, len(summary_rows), summary_path)


def main():
    parser = argparse.ArgumentParser(
        description="行业舆情事件商业影响分析报告生成（自动识别类型 + 引用 + 搜索 + 事实核查 + 多格式交付）")
    parser.add_argument("--event", type=str, help="事件描述（单行模式）")
    parser.add_argument("--news", type=str, action="append", help="相关舆情/数据信息，可多次使用")
    parser.add_argument("--input", type=str, help="批量输入 JSONL 文件，每行包含 event 和 news 字段")
    parser.add_argument("--checkpoint", type=str, default=None,
                        help="批量模式 checkpoint JSONL 路径（默认 {output_dir}/batch_checkpoint.jsonl），"
                             "中断后重跑自动跳过已完成事件")
    parser.add_argument("--output", type=str, default="report_event_impact.md", help="单行模式输出文件（扩展名决定 md 路径）")
    parser.add_argument("--output-dir", type=str, default="./reports", help="批量模式输出目录")
    parser.add_argument("--model", type=str, help="模型名称（默认从环境变量 REPORT_MODEL 读取）")
    parser.add_argument("--search", action="store_true", help="主报告生成启用联网搜索（enable_search）")
    parser.add_argument("--company", action="store_true", help="生成企业经营利好与战略突破报告（9 模块机遇框架）")
    parser.add_argument("--org", type=str, help="编制单位（元数据）")
    parser.add_argument("--report-no", type=str, help="报告编号（元数据）")
    parser.add_argument("--status", type=str, default="待审核", help="审核状态（元数据）")
    parser.add_argument("--cover", action="store_true", help="生成封面页（docx/pdf 为独立封面，md 为标记）")
    parser.add_argument("--export", type=str, default="md", choices=["md", "docx", "pdf", "all"],
                        help="导出格式：md / docx / pdf / all")
    parser.add_argument("--compare", action="store_true",
                        help="双版本对比：同时生成联网搜索版与非联网版（_search / _nosearch 后缀）")
    parser.add_argument("--no-factcheck", action="store_true",
                        help="关闭事实核查与核心事件真实性闸门（仅限内部调试，输出禁止对外）")
    parser.add_argument("--allow-unverified-event", action="store_true",
                        help="核心事件未获双权威源确认时仍继续生成（仅内部稿，禁止对外发布）")
    parser.add_argument("--core-source", action="append", metavar="NAME|URL|QUOTE",
                        help="外部注入核心事件权威信源（可重复）。生成前抓取页面逐字核对摘录，"
                             "1 个官方来源或 2 个独立权威来源即可确认近期事件")
    parser.add_argument("--approved-by", type=str, default="",
                        help="人工审批人姓名/工号；未提供时报告只能以“内部稿·待人工审核”输出")
    parser.add_argument("--no-sentiment", action="store_true", help="关闭舆情速览模块")
    parser.add_argument("--use-graph", action="store_true",
                        help="检索供应链图谱，把真实上下游关系注入产业链模块")
    parser.add_argument("--single-call", action="store_true",
                        help="关闭逐模块并行生成，回退到单次大调用（旧路径）")
    parser.add_argument("--template", type=str, default="auto",
                        choices=["auto", "evidence", "modules"],
                        help="报告模板：evidence=九章式证据模板（默认）；modules=24 模块动态组装；"
                             "auto=无 --graph 时 evidence，--graph 时 modules")
    parser.add_argument("--graph", action="store_true",
                        help="走 LangGraph 图编排（checkpoint + 核查回炉循环），替代顺序路径")
    parser.add_argument("--resume-thread", type=str, default=None,
                        help="LangGraph checkpoint thread_id：从中断节点续跑（配合 --graph）")
    parser.add_argument("--no-review", action="store_true",
                        help="关闭对外输出前审核（规则门禁 + LLM 审核员）")
    parser.add_argument("--force-export", action="store_true",
                        help="审核未通过时仍强制导出正式文件（默认仅留 REJECTED 副本）")
    parser.add_argument("--max-modules", type=int, default=None,
                        help="单份报告模块数上限（默认 12）")
    parser.add_argument("--pattern", type=str, default=None,
                        help="强制使用指定主题模式 id（如 capital_action），默认按事件性质自动匹配")
    parser.add_argument("--modules", type=str, default=None,
                        help="完全自定义模块骨架：逗号分隔的模块 id 列表（优先于 --pattern 与自动匹配）")
    parser.add_argument("--strict-modules", action="store_true",
                        help="严格模式：与 --modules 搭配，禁用规则微调与 LLM 增补，生成模块与 --modules 完全一致")
    args = parser.parse_args()

    # ---- 拼装参数合法性校验 -------------------------------------------------
    if args.max_modules is not None and args.max_modules < 2:
        parser.error("--max-modules 至少为 2（需保留 overview 与 summary）")
    if args.pattern or args.modules:
        from report_langchain_framework import MODULE_REGISTRY, REPORT_PATTERNS
        if args.pattern:
            pattern_ids = [p["pattern_id"] for p in REPORT_PATTERNS]
            if args.pattern not in pattern_ids:
                parser.error(f"--pattern 未知: {args.pattern}；可用: {', '.join(pattern_ids)}")
        if args.modules:
            bad = [m.strip() for m in args.modules.split(",")
                   if m.strip() and m.strip() not in MODULE_REGISTRY]
            if bad:
                parser.error(f"--modules 含未知模块: {', '.join(bad)}；"
                             f"可用: {', '.join(sorted(MODULE_REGISTRY))}")

    meta = build_meta(args)

    # ---- 批量输入 ---------------------------------------------------------
    if args.input:
        run_batch(args, meta)
        return

    if not args.event:
        parser.error("请提供 --event 或使用 --input 批量输入")

    # ---- 单条模式 ---------------------------------------------------------
    if args.compare:
        fw_on = ReportFramework(model=args.model, search=True)
        fw_off = ReportFramework(model=args.model, search=False)
        stem = Path(args.output).with_suffix("")
        md_on, et_on, _ = generate_one(fw_on, args.event, args.news or [], args, meta, "联网搜索版",
                                       chart_dir=f"{stem}_search_charts")
        md_off, et_off, _ = generate_one(fw_off, args.event, args.news or [], args, meta, "非联网版",
                                         chart_dir=f"{stem}_nosearch_charts")
        paths_on = export_all(md_on, f"{stem}_search", args, meta)
        paths_off = export_all(md_off, f"{stem}_nosearch", args, meta)
        note = Path(f"{stem}.compare.md")
        note.write_text(
            "# 双版本对比说明\n\n"
            f"- **联网搜索版**（{et_on}）：主报告基于实时检索生成，且高置信度声明经二次联网核查。\n"
            f"- **非联网版**（{et_off}）：仅基于给定事件与舆情信息生成。\n\n"
            "差异通常体现在：具体数字是否可溯源、来源/文号是否真实、执行摘要口径。\n"
            "建议以联网版为准，但联网版也可能被搜索噪音影响，最终使用前仍需人工复核。\n",
            encoding="utf-8",
        )
        logger.info("compare done: %s | %s", "、".join(paths_on), "、".join(paths_off))
        return

    framework = ReportFramework(model=args.model, search=args.search)
    stem_str = str(Path(args.output).with_suffix(""))
    md, event_type, run_meta = generate_one(
        framework, args.event, args.news or [], args, meta,
        chart_dir=stem_str + "_charts",
    )
    stem = Path(stem_str)
    paths, gate = export_or_reject(md, str(stem), args, meta, run_meta)
    if run_meta:
        write_sidecar(str(stem), run_meta, event_type, args.event)
        append_feedback_sample(str(stem), args.event, run_meta, gate,
                               getattr(args, "approved_by", ""))
    if gate not in ("ok", "ok_with_reservations"):
        logger.error("done: 输出被审核门禁拦截（%s），正式文件未导出", gate)
        return
    logger.info("done: %s (%s)", "、".join(paths), event_type)


if __name__ == "__main__":
    main()
