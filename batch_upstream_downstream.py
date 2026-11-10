#!/usr/bin/env python3
"""
产品级最近上下游词批量发现（DashScope 批量推理 API，标准价 5 折）。

流程：
  Batch1: 为每个 in_only/out_only 产品生成候选上下游关键词
  本地:   用 TF-IDF 把关键词召回映射词库最近词，合并 TF-IDF 候选
  Batch2: 从合并后的候选列表中严格选择最近的上下游词
  规则:   以"批发/零售"结尾的流通产品直接规则化处理，跳过 LLM

本地检索逻辑与单机脚本 find_upstream_downstream.py 完全一致。

用法：
  # 小批测试
  python3 batch_upstream_downstream.py --limit 20

  # 全量
  python3 batch_upstream_downstream.py

断点续跑：--workdir 下按 scope 保存 requests/results/state，相同 scope 重跑自动复用。
"""

import json
import csv
import argparse
import logging
from pathlib import Path

import find_upstream_downstream as fud
from find_upstream_downstream import (
    load_mapping_words,
    build_tfidf,
    retrieve_tfidf_candidates,
    find_nearest,
    extract_json,
    load_targets,
    handle_circulation_product,
)
from dashscope_batch import DashScopeBatchClient, make_request

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)


def cat_desc(category: str) -> str:
    return {
        "out_only": "该行业生产此产品（产出品）",
        "in_only": "该行业消耗此产品（投入品）",
    }.get(category, category)


def _kw_to_str(item) -> str:
    """把关键词条目规范化为字符串。兼容字符串与对象（取 word/name/term）。"""
    if isinstance(item, str):
        return item.strip()
    if isinstance(item, dict):
        for key in ("word", "name", "term", "product"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def build_kw_req(cid: str, product_name: str, industry: str, category: str, model: str) -> dict:
    prompt = (
        f"你是一位中国国民经济行业分类与产品映射专家。\n\n"
        f"任务：给定目标产品，列出其产业链上直接相邻的上游原料/中间品和下游产品/应用。\n"
        f"\"最近\"指中间没有其他加工过程或中间产品。\n\n"
        f"{fud.KEYWORD_EXAMPLES}\n\n"
        f"现在请处理：\n"
        f"产品：{product_name}\n"
        f"行业：{industry}\n"
        f"类型：{cat_desc(category)}\n\n"
        "请分别列出5-8个上游词和5-8个下游词。\n"
        "要求：\n"
        "1. 使用通用、简短的产品名称\n"
        "2. 只列出产业链上直接相邻的\n"
        "3. 输出必须是合法 JSON\n"
        '4. 格式：{"upstream":["..."],"downstream":["..."]}\n'
        "5. 只输出 JSON，不要任何其他文字"
    )
    return make_request(cid, prompt, model=model, max_tokens=400, temperature=0.0)


def build_judge_req(cid: str, product_name: str, industry: str, category: str,
                    candidates: list, model: str) -> dict:
    candidate_list = "\n".join(f"{i + 1}. {w}" for i, (w, _) in enumerate(candidates))
    prompt = (
        f"你是一位中国国民经济行业分类与产品映射专家。\n\n"
        f"任务：从候选列表中为给定目标产品选出产业链上直接相邻的最近上游词和最近下游词。\n"
        f"\"最近\"指中间没有其他加工过程或中间产品。\n\n"
        f"{fud.JUDGE_EXAMPLES}\n\n"
        f"现在请处理：\n"
        f"目标产品：{product_name}\n"
        f"所属行业：{industry}\n"
        f"类型：{cat_desc(category)}\n\n"
        f"候选产品列表（严格只能从中选择，不得编造列表外的词）：\n{candidate_list}\n\n"
        "请从候选列表中分别选出：\n"
        f"1. 最近的\"上游词\"：直接用于生产 {product_name} 的原料或中间产品。\n"
        f"2. 最近的\"下游词\"：直接以 {product_name} 作为原料或关键成分生产的产品。\n\n"
        "约束：\n"
        "- 必须从候选列表中选择具体的词，不能回答列表外的词。\n"
        "- 如果候选列表中确实没有合适的上游或下游词，则对应字段填 null。\n"
        "- 不要仅根据字面相似度判断，要结合产业链知识。\n"
        "- 上游词和下游词不能是同一个词。\n\n"
        "请以 JSON 格式输出，不要包含其他解释：\n"
        '{\n'
        '  "target": "...",\n'
        '  "upstream": {"word": "...", "reason": "..."},\n'
        '  "downstream": {"word": "...", "reason": "..."}\n'
        "}"
    )
    return make_request(cid, prompt, model=model, max_tokens=600, temperature=0.0)


def main():
    parser = argparse.ArgumentParser(description="产品级最近上下游词批量发现（DashScope batch）")
    parser.add_argument("--csv", default="goods_category_detail.csv", help="输入 CSV")
    parser.add_argument("--excel", default="国统产品对齐_0521_630优化.xlsx", help="映射词库 Excel")
    parser.add_argument("--output", default="upstream_downstream_batch.csv", help="输出 CSV")
    parser.add_argument("--workdir", default="batch_work", help="断点续跑工作目录")
    parser.add_argument("--model", default="qwen-plus", help="模型名")
    parser.add_argument("--limit", type=int, default=0, help="产品处理数限制（0=全部）")
    parser.add_argument("--tfidf-k", type=int, default=25, help="TF-IDF 召回候选数")
    parser.add_argument("--gen-top-k", type=int, default=3, help="每个关键词召回最近词数")
    parser.add_argument("--min-sim", type=float, default=0.35, help="扩展候选最低相似度")
    parser.add_argument("--completion-window", default="24h", help="batch 完成窗口")
    args = parser.parse_args()

    client = DashScopeBatchClient()

    # ---- 本地准备（不产生费用）----
    words = load_mapping_words(args.excel)
    words_set = set(words)
    vectorizer, X = build_tfidf(words)
    targets = load_targets(args.csv)
    if args.limit > 0:
        targets = targets[: args.limit]
    logger.info("目标产品 %d 个", len(targets))

    # 规则化流通产品（批发/零售）不走 LLM
    rule_results = {}
    llm_targets = []
    for i, (product_name, category, industry) in enumerate(targets):
        r = handle_circulation_product(product_name, words_set, vectorizer, X, words)
        if r is not None:
            rule_results[product_name] = r
        else:
            llm_targets.append((product_name, category, industry))
    logger.info("规则化(流通) %d 个，LLM 处理 %d 个", len(rule_results), len(llm_targets))

    scope = f"lim{args.limit}"

    # ---- Batch1：关键词生成 ----
    reqs1 = [build_kw_req(f"kw_{i}", p, ind, cat, args.model) for i, (p, cat, ind) in enumerate(llm_targets)]
    if reqs1:
        logger.info("Batch1(关键词)提交 %d 条请求", len(reqs1))
        out1 = client.run_requests(reqs1, ds_name=f"kw_{scope}", workdir=args.workdir,
                                   completion_window=args.completion_window)
        logger.info("Batch1 完成：成功 %d，失败 %d", len(out1["results"]), len(out1["errors"]))
    else:
        out1 = {"results": {}}

    # ---- 本地构建候选列表 ----
    candidate_map = {}
    for i, (product_name, category, industry) in enumerate(llm_targets):
        cands = retrieve_tfidf_candidates(product_name, vectorizer, X, words, top_k=args.tfidf_k)
        content = out1["results"].get(f"kw_{i}")
        if content:
            try:
                kws = extract_json(content)
            except Exception as e:
                logger.warning("关键词解析失败 %s: %s", product_name, e)
                kws = {}
            expanded = set()
            for kw in (kws.get("upstream") or []) + (kws.get("downstream") or []):
                kw = _kw_to_str(kw)
                if not kw:
                    continue
                for m, s in find_nearest(kw, vectorizer, X, words, top_k=args.gen_top_k):
                    if s >= args.min_sim:
                        expanded.add((m, s))
        else:
            expanded = set()
        seen = set()
        combined = []
        for w, s in cands + sorted(expanded, key=lambda x: -x[1]):
            if w not in seen:
                seen.add(w)
                combined.append((w, s))
        candidate_map[i] = combined[:40]

    # ---- Batch2：最近词判定 ----
    reqs2 = [build_judge_req(f"jd_{i}", p, ind, cat, candidate_map[i], args.model)
             for i, (p, cat, ind) in enumerate(llm_targets)]
    if reqs2:
        logger.info("Batch2(判定)提交 %d 条请求", len(reqs2))
        out2 = client.run_requests(reqs2, ds_name=f"jd_{scope}", workdir=args.workdir,
                                   completion_window=args.completion_window)
        logger.info("Batch2 完成：成功 %d，失败 %d", len(out2["results"]), len(out2["errors"]))
    else:
        out2 = {"results": {}}

    # ---- 合并写 CSV ----
    header = ["product_name", "category", "industry",
              "upstream_word", "upstream_reason", "downstream_word", "downstream_reason"]
    # 重跑去重：产品名主键过滤已写入行，避免 append 翻倍
    existing = set()
    if Path(args.output).exists():
        with open(args.output, "r", newline="", encoding="utf-8-sig") as f:
            for row in csv.reader(f):
                if len(row) >= 7 and row[0] != "product_name":
                    existing.add(row[0])
    write_header = not Path(args.output).exists()
    with open(args.output, "a", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        if write_header:
            writer.writerow(header)

        for product_name, category, industry in targets:
            if product_name in existing:
                continue
            # 规则化结果
            if product_name in rule_results:
                r = rule_results[product_name]
            else:
                idx = next(i for i, (p, _, _) in enumerate(llm_targets) if p == product_name)
                content = out2["results"].get(f"jd_{idx}")
                if content:
                    try:
                        r = extract_json(content)
                    except Exception as e:
                        logger.warning("判定解析失败 %s: %s", product_name, e)
                        r = {}
                else:
                    r = {}
            up = r.get("upstream") or {}
            down = r.get("downstream") or {}
            writer.writerow([
                product_name, category, industry,
                up.get("word", "") or "", up.get("reason", "") or "",
                down.get("word", "") or "", down.get("reason", "") or "",
            ])
    logger.info("完成，结果写入 %s", args.output)


if __name__ == "__main__":
    main()
