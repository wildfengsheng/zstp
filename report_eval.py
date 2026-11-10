#!/usr/bin/env python3
"""质量回归评测：对测试事件集批量生成报告并按规则打分，可选 LLM 裁判。

规则维度（动态权重，有图表则图表占 20 分，总分恒为 100）：
- 结构完整性：标题/执行摘要/证据索引表/引用明细/免责声明齐全 + 各 H2 章节非空
- 模块符合度：run_meta.modules 中每个模块标题都出现在报告正文中
- 声明质量：高可信度声明有 URL 比例、⚠️ 未核实占比、引用明细条数与声明数一致
- 图表（若生成）：图片文件存在且被 md 引用

用法：
    python3 report_eval.py                          # 默认 eval_events.jsonl → eval_out/
    python3 report_eval.py --limit 3 --judge        # 前 3 条 + LLM 裁判
    python3 report_eval.py --max-modules 8          # 回归敏感性：改拼装参数对比总分

输出：eval_out/scores.csv（逐条）、eval_out/summary.md（聚合 + 最差项）
"""

import argparse
import json
import logging
import re
import time
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from report_langchain_framework import EVIDENCE_SECTION_TITLES, MODULE_REGISTRY, ReportFramework
from report_event_impact import generate_one, write_sidecar

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# 规则打分
# ---------------------------------------------------------------------------

def _sections(md: str) -> list[tuple[int, str, str]]:
    """解析 H2 章节：返回 [(level, title, content)]。"""
    out = []
    for m in re.finditer(r"^(#{2,3})\s+(.+?)\n(.*?)(?=^#{1,3}\s|\Z)", md, re.M | re.S):
        out.append((len(m.group(1)), m.group(2).strip(), m.group(3).strip()))
    return out


def _reference_rows(md: str) -> list[str]:
    """参考来源表数据行（新附录：| [n] | 来源标题 | 媒体/机构 | 发布时间 | 链接/出处 |）。"""
    m = re.search(r"## 参考来源\n(.*?)(?=\n## |\Z)", md, re.S)
    if not m:
        return []
    return [ln for ln in m.group(1).splitlines() if re.match(r"^\|\s*\[\d+\]", ln)]


def _evidence_counts(md: str) -> dict[str, int]:
    """精简证据说明中的高/中/低条数。"""
    out = {"高": 0, "中": 0, "低": 0}
    m = re.search(r"## 精简证据说明\n(.*?)(?=\n## |\Z)", md, re.S)
    if not m:
        return out
    for ln in m.group(1).splitlines():
        cells = [c.strip() for c in ln.strip().strip("|").split("|")]
        if len(cells) >= 2 and cells[0] in out:
            try:
                out[cells[0]] = int(cells[1])
            except ValueError:
                pass
    return out


def _body_citations(md: str) -> set[int]:
    body = md.split("## 参考来源")[0]
    return {int(n) for n in re.findall(r"\[(\d+)\]", body)}


def _h2_blocks(md: str) -> list[tuple[str, str]]:
    """按 H2 切块（含其下 H3 子节），返回 [(title, body)]。"""
    parts = re.split(r"^##\s+(.+)$", md, flags=re.M)
    return [(parts[i].strip(), parts[i + 1]) for i in range(1, len(parts) - 1, 2)]


def score_structure(md: str) -> tuple[float, list[str]]:
    """结构完整性 0-1（扣分项列表随返回）。"""
    checks, fails = [], []
    checks.append(("标题", bool(re.search(r"^#\s+\S", md, re.M))))
    checks.append(("执行摘要", bool(re.search(r"^##\s+(?:一页)?执行摘要\n\n(?!（待生成）)\S", md, re.M))))
    checks.append(("舆情速览", "## 舆情速览" in md))
    checks.append(("目录", "## 目录" in md))
    checks.append(("参考来源", bool(_reference_rows(md))))
    checks.append(("证据说明", "## 精简证据说明" in md))
    checks.append(("免责声明", "## 分析边界与免责声明" in md or "## 免责声明" in md))
    excluded = ("执行摘要", "一页执行摘要", "目录", "舆情速览",
                "参考来源", "精简证据说明", "分析边界与免责声明", "免责声明",
                "其他参考资料", "发布门禁记录", "自动审核记录")
    thin = [t for t, body in _h2_blocks(md)
            if t not in excluded and len(body.strip()) < 100]
    checks.append(("章节非空", not thin))
    for name, ok in checks:
        if not ok:
            fails.append(f"结构:{name}" + (f"({','.join(thin[:3])})" if name == "章节非空" else ""))
    return sum(1 for _, ok in checks if ok) / len(checks), fails


def score_modules(md: str, run_meta: dict) -> tuple[float, list[str]]:
    if run_meta.get("template") == "evidence":
        missing = [t for t in EVIDENCE_SECTION_TITLES if t not in md]
        return ((len(EVIDENCE_SECTION_TITLES) - len(missing)) / len(EVIDENCE_SECTION_TITLES),
                [f"章节缺失:{t}" for t in missing])
    ids = run_meta.get("modules", [])
    if not ids:
        return 0.0, ["模块:run_meta 缺失"]
    missing = [mid for mid in ids
               if MODULE_REGISTRY.get(mid, {}).get("title", mid) not in md]
    return (len(ids) - len(missing)) / len(ids), [f"模块缺失:{m}" for m in missing]


def score_claims(md: str) -> tuple[float, list[str]]:
    """声明质量：参考来源存在、正文引用闭合、来源附真实链接。"""
    rows = _reference_rows(md)
    if not rows:
        return 0.0, ["声明:参考来源表为空"]
    cites = _body_citations(md)
    n = len(rows)
    dangling = sorted(c for c in cites if c > n)
    with_url = sum(1 for r in rows if "](http" in r)
    counts = _evidence_counts(md)
    low = counts.get("低", 0)
    sub = [
        ("参考来源非空", 0.3, True),
        ("正文引用闭合", 0.4, not dangling),
        ("来源带真实链接≥50%", 0.3, with_url / n >= 0.5),
    ]
    fails = []
    if dangling:
        fails.append(f"声明:引用编号越界{dangling[:5]}")
    if with_url / n < 0.5:
        fails.append(f"声明:带链接来源{with_url}/{n}")
    if low and low / n > 0.6:
        fails.append(f"声明:低可信占比{low}/{n}")
    return sum(w for _, w, ok in sub if ok), fails


def score_charts(md: str, run_meta: dict) -> tuple[float, list[str]] | None:
    """有图表时返回 0-1；无图表返回 None（调用方降权）。"""
    charts = run_meta.get("charts") or []
    if not charts:
        return None
    fails = []
    ok = 0
    for p in charts:
        if Path(p).exists() and f"({p})" in md:
            ok += 1
        else:
            fails.append(f"图表:{Path(p).name}缺失或未被引用")
    return ok / len(charts), fails


def score_report(md: str, run_meta: dict) -> dict:
    s_struct, f1 = score_structure(md)
    s_mod, f2 = score_modules(md, run_meta)
    s_claim, f3 = score_claims(md)
    chart_res = score_charts(md, run_meta)
    if chart_res is None:
        weights = {"structure": 30, "modules": 30, "claims": 40}
        s_chart, f4 = None, []
    else:
        weights = {"structure": 25, "modules": 25, "claims": 30, "charts": 20}
        s_chart, f4 = chart_res
    total = (s_struct * weights["structure"] + s_mod * weights["modules"]
             + s_claim * weights["claims"] + (s_chart or 0) * weights.get("charts", 0))
    return {
        "total": round(total, 1),
        "structure": round(s_struct * weights["structure"], 1),
        "modules": round(s_mod * weights["modules"], 1),
        "claims": round(s_claim * weights["claims"], 1),
        "charts": (round(s_chart * weights["charts"], 1) if s_chart is not None else ""),
        "issues": ";".join(f1 + f2 + f3 + f4),
    }


# ---------------------------------------------------------------------------
# LLM 裁判（可选）
# ---------------------------------------------------------------------------

class JudgeResult(BaseModel):
    model_config = ConfigDict(extra="ignore")
    coherence: int = Field(default=5, ge=1, le=10)
    grounding: int = Field(default=5, ge=1, le=10)
    actionability: int = Field(default=5, ge=1, le=10)
    comment: str = ""


JUDGE_PROMPT = """你是报告质量评审专家。请评审下面这份事件影响分析报告，给出 1-10 的整数评分。

评分维度：
- coherence 结构连贯性：章节是否完整、逻辑是否连贯、有无重复或自相矛盾
- grounding 事实 grounded：正文具体断言是否均有引用编号[1][2]支撑、证据索引是否对应、有无明显编造痕迹（虚假文号/不存在的机构名/拼凑链接）
- actionability 行动价值：行动要点是否具体可落地（有对接方/窗口期），还是空泛口号

只输出 JSON：{{"coherence": 7, "grounding": 6, "actionability": 8, "comment": "一句话总评"}}

【事件】
{event_desc}

【报告】
{report_md}
"""


def judge_report(framework: ReportFramework, event: str, md: str) -> dict:
    chain = framework._build_chain(JUDGE_PROMPT, JudgeResult, temperature=0.0, max_tokens=400)
    try:
        from report_langchain_framework import _invoke_with_retry
        r = _invoke_with_retry(chain, {"event_desc": event, "report_md": md[:12000]})
    except Exception as e:  # noqa: BLE001 - 裁判失败不影响规则分
        logger.warning("judge failed: %s", e)
        return {"judge_c": "", "judge_g": "", "judge_a": "", "judge_comment": f"裁判失败:{e}"[:100]}
    return {"judge_c": r.coherence, "judge_g": r.grounding, "judge_a": r.actionability,
            "judge_comment": r.comment}


# ---------------------------------------------------------------------------
# 评测主流程
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="报告质量回归评测")
    parser.add_argument("--input", type=str, default="eval_events.jsonl")
    parser.add_argument("--outdir", type=str, default="eval_out")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--judge", action="store_true", help="启用 LLM 裁判（每条多一次调用）")
    parser.add_argument("--model", type=str, default=None)
    parser.add_argument("--search", action="store_true")
    parser.add_argument("--use-graph", action="store_true")
    parser.add_argument("--no-factcheck", action="store_true")
    parser.add_argument("--no-sentiment", action="store_true")
    parser.add_argument("--max-modules", type=int, default=None)
    parser.add_argument("--pattern", type=str, default=None)
    parser.add_argument("--engine", type=str, default="legacy", choices=["legacy", "graph"],
                        help="legacy=顺序框架；graph=LangGraph 图编排（含核查回炉循环）")
    args = parser.parse_args()

    out_dir = Path(args.outdir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # generate_one 需要的伪 args（与 report_event_impact CLI 字段对齐）
    gen_args = argparse.Namespace(
        company=False, org="", report_no="", status="待审核", cover=False,
        no_factcheck=args.no_factcheck, no_sentiment=args.no_sentiment,
        use_graph=args.use_graph, max_modules=args.max_modules, pattern=args.pattern,
        modules=None, strict_modules=False, export="md",
        graph=(args.engine == "graph"), resume_thread=None, single_call=False,
        template="auto",
        # eval_events.jsonl 为合成事件：显式豁免核心事件闸门，避免评测被整体阻断
        allow_unverified_event=True, approved_by="",
    )
    meta = {"org": "", "report_no": "", "status": "评测", "cover": False}

    framework = ReportFramework(model=args.model, search=args.search)
    events = [json.loads(ln) for ln in Path(args.input).read_text(encoding="utf-8").splitlines() if ln.strip()]
    if args.limit:
        events = events[: args.limit]

    rows = []
    for idx, rec in enumerate(events, start=1):
        event, news = rec["event"], rec.get("news", [])
        t0 = time.time()
        row = {"idx": idx, "event": event[:50], "nature": "", "status": "", "duration_s": 0}
        try:
            md, event_type, run_meta = generate_one(
                framework, event, news, gen_args, meta,
                chart_dir=str(out_dir / "charts" / f"{idx:02d}"),
            )
            stem = out_dir / f"{idx:02d}_{run_meta.get('event_nature', event_type)}"
            (Path(str(stem) + ".md")).write_text(md, encoding="utf-8")
            write_sidecar(str(stem), run_meta, event_type, event)
            scores = score_report(md, run_meta)
            row.update(nature=run_meta.get("event_nature", ""), status="ok", **scores)
            if args.judge:
                row.update(judge_report(framework, event, md))
        except Exception as e:  # noqa: BLE001 - 单条失败不中断评测
            logger.exception("[%02d] 生成失败: %s", idx, event[:40])
            row.update(status=f"failed:{str(e)[:80]}")
        row["duration_s"] = round(time.time() - t0, 1)
        rows.append(row)
        logger.info("[%02d] %s total=%s issues=%s", idx, row["status"], row.get("total"), row.get("issues", "")[:80])

    # ---- scores.csv ----
    import csv
    fieldnames = ["idx", "event", "nature", "status", "total", "structure", "modules",
                  "claims", "charts", "judge_c", "judge_g", "judge_a",
                  "judge_comment", "issues", "duration_s"]
    with open(out_dir / "scores.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)

    # ---- summary.md ----
    ok_rows = [r for r in rows if r["status"] == "ok"]
    lines = [f"# 评测汇总（{len(ok_rows)}/{len(rows)} 成功）", ""]
    if ok_rows:
        avg = sum(r["total"] for r in ok_rows) / len(ok_rows)
        lines.append(f"- 规则总分均值：**{avg:.1f}**（最低 {min(r['total'] for r in ok_rows)}，最高 {max(r['total'] for r in ok_rows)}）")
        for dim in ("structure", "modules", "claims"):
            lines.append(f"- {dim} 均值：{sum(r[dim] for r in ok_rows) / len(ok_rows):.1f}")
        judged = [r for r in ok_rows if r.get("judge_c")]
        if judged:
            lines.append(f"- LLM 裁判均值：coherence {sum(r['judge_c'] for r in judged) / len(judged):.1f} / "
                         f"grounding {sum(r['judge_g'] for r in judged) / len(judged):.1f} / "
                         f"actionability {sum(r['judge_a'] for r in judged) / len(judged):.1f}")
        lines += ["", "## 最差三项", ""]
        for r in sorted(ok_rows, key=lambda x: x["total"])[:3]:
            lines.append(f"- [{r['idx']:02d}] {r['event']}（{r['total']} 分）：{r['issues'] or '无扣分项'}")
    lines += ["", "## 逐条明细", ""]
    for r in rows:
        lines.append(f"- [{r['idx']:02d}] {r['status']} total={r.get('total', '-')} | {r['event']} | {r.get('issues', '')}")
    (out_dir / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    logger.info("评测完成: %s/scores.csv, %s/summary.md", out_dir, out_dir)


if __name__ == "__main__":
    main()
