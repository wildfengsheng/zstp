#!/usr/bin/env python3
"""
小类上下游图谱批量发现（DashScope 批量推理 API，标准价 5 折）。

两阶段：
  Stage1: 批量判断候选小类对是否存在直接上下游关系（yes / no）
  Stage2: 对正向关系对批量判定方向（哪个是上游/下游）并枚举具体产品对

本地检索（TF-IDF 召回候选、同名关键词 boost、跨大类启发式）与单机脚本
discover_supply_chain.py 完全一致，仅把 LLM 调用改为批量推理。

CSV 的 relationship 列语义（从源小类视角）：
  upstream   = 源小类是上游，其产品流入目标小类
  downstream = 源小类是下游，目标小类的产品流入源小类

用法：
  # 小批测试（约 3 个源小类 × 5 候选）
  python3 batch_discover_supply_chain.py --limit 3 --top-k 5

  # 全量
  python3 batch_discover_supply_chain.py --top-k 15

断点续跑：--workdir 下按 scope 保存 requests/results/state，相同 scope 重跑自动复用已完成 batch。
"""

import json
import csv
import argparse
import logging
from pathlib import Path

import discover_supply_chain as dsc
from discover_supply_chain import (
    load_xiaolei_data,
    build_xiaolei_tfidf,
    generate_candidate_pairs,
    extract_json,
    derive_relationship,
)
from dashscope_batch import DashScopeBatchClient, make_request

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

CONFIDENCE_RANK = {"high": 3, "medium": 2, "low": 1}


def s1_cid(src: str, tgt: str) -> str:
    return f"s1_{src}->{tgt}"


def s2_cid(src: str, tgt: str) -> str:
    return f"s2_{src}->{tgt}"


def _norm_pair(p):
    """把 Stage2 产品对条目规范化为 (upstream_product, downstream_product, reason)。

    兼容 dict 与 list/tuple 两种返回形态；无法解析返回 None。
    """
    if isinstance(p, dict):
        up = p.get("upstream_product") or p.get("upstream") or ""
        down = p.get("downstream_product") or p.get("downstream") or ""
        if up and down:
            return str(up), str(down), str(p.get("reason", ""))
    elif isinstance(p, (list, tuple)):
        items = [str(x) for x in p]
        if len(items) >= 2:
            return items[0], items[1], (items[2] if len(items) >= 3 else "")
    return None


def build_stage1_req(cid: str, source: dict, target: dict, model: str) -> dict:
    prompt = dsc.STAGE1_PROMPT.format(
        STAGE1_EXAMPLES=dsc.STAGE1_EXAMPLES,
        source_code=source["xiaolei_code"],
        source_name=source["xiaolei_name"],
        source_desc=source["desc"][:400],
        source_products="、".join(source["products"][:30]) or "无",
        target_code=target["xiaolei_code"],
        target_name=target["xiaolei_name"],
        target_desc=target["desc"][:400],
        target_products="、".join(target["products"][:30]) or "无",
    )
    return make_request(cid, prompt, model=model, max_tokens=400, temperature=0.0)


def build_stage2_req(cid: str, a: dict, b: dict, model: str) -> dict:
    """Stage2 判定：给定两个小类，模型自行判定上下游方向并枚举产品对。"""
    prompt = dsc.STAGE2_PROMPT.format(
        STAGE2_EXAMPLES=dsc.STAGE2_EXAMPLES,
        a_code=a["xiaolei_code"],
        a_name=a["xiaolei_name"],
        a_products="、".join(a["products"][:40]) or "无",
        b_code=b["xiaolei_code"],
        b_name=b["xiaolei_name"],
        b_products="、".join(b["products"][:40]) or "无",
    )
    return make_request(cid, prompt, model=model, max_tokens=800, temperature=0.0)


def main():
    parser = argparse.ArgumentParser(description="小类上下游图谱批量发现（DashScope batch）")
    parser.add_argument("--excel", default="国民经济行业分类_含国统.xlsx", help="合并 Excel 路径")
    parser.add_argument("--output", default="supply_chain_pairs_batch.csv", help="输出 CSV")
    parser.add_argument("--workdir", default="batch_work", help="断点续跑工作目录")
    parser.add_argument("--model", default="qwen-plus", help="模型名")
    parser.add_argument("--limit", type=int, default=0, help="源小类数量限制（0=全部）")
    parser.add_argument("--top-k", type=int, default=15, help="每个源小类的候选数")
    parser.add_argument("--min-confidence", default="medium", choices=["high", "medium", "low"])
    parser.add_argument("--completion-window", default="24h", help="batch 完成窗口")
    args = parser.parse_args()

    client = DashScopeBatchClient()

    # ---- 本地检索（不产生费用）----
    xiaolei = load_xiaolei_data(args.excel)
    vectorizer, X, codes = build_xiaolei_tfidf(xiaolei)
    source_codes = codes[: args.limit] if args.limit > 0 else codes
    pairs = generate_candidate_pairs(xiaolei, X, codes, source_codes=source_codes, top_k=args.top_k)
    logger.info("源小类 %d 个，候选对 %d 个", len(source_codes), len(pairs))

    min_conf = CONFIDENCE_RANK[args.min_confidence]
    scope = f"src{args.limit}_k{args.top_k}"

    # ---- Stage1：批量判断候选对 ----
    reqs1 = [build_stage1_req(s1_cid(s, t), xiaolei[s], xiaolei[t], args.model) for s, t, _ in pairs]
    logger.info("Stage1 提交 %d 条请求（batch）", len(reqs1))
    out1 = client.run_requests(reqs1, ds_name=f"stage1_{scope}", workdir=args.workdir,
                               completion_window=args.completion_window)
    logger.info("Stage1 完成：成功 %d，失败 %d", len(out1["results"]), len(out1["errors"]))

    # ---- 解析 Stage1，收集正向对 ----
    positive = []
    for src, tgt, sim in pairs:
        content = out1["results"].get(s1_cid(src, tgt))
        if not content:
            logger.warning("Stage1 缺结果：%s", s1_cid(src, tgt))
            continue
        try:
            r = extract_json(content)
        except Exception as e:
            logger.warning("Stage1 解析失败 %s: %s", s1_cid(src, tgt), e)
            r = {}
        rel = r.get("relationship", "no")
        conf = r.get("confidence", "low")
        reason = r.get("reason", "")
        if rel in ("yes", "true", "positive", "upstream", "downstream") and CONFIDENCE_RANK.get(conf, 0) >= min_conf:
            positive.append((src, tgt, sim, rel, conf, reason))

    logger.info("Stage1 正向对 %d 个（>=%s 置信度）", len(positive), args.min_confidence)

    # ---- Stage2：批量判定方向并枚举产品对 ----
    reqs2 = []
    for src, tgt, sim, rel, conf, reason in positive:
        cid = s2_cid(src, tgt)
        # 不预设方向，交给 Stage2 模型判定哪个小类是上游/下游
        reqs2.append(build_stage2_req(cid, xiaolei[src], xiaolei[tgt], args.model))

    out2 = {"results": {}}
    if reqs2:
        logger.info("Stage2 提交 %d 条请求（batch）", len(reqs2))
        out2 = client.run_requests(reqs2, ds_name=f"stage2_{scope}_pos{len(positive)}",
                                   workdir=args.workdir, completion_window=args.completion_window)
        logger.info("Stage2 完成：成功 %d，失败 %d", len(out2["results"]), len(out2["errors"]))
    else:
        logger.info("无正向对，跳过 Stage2")

    # ---- 写 CSV ----
    header = ["source_code", "source_name", "target_code", "target_name",
              "relationship", "confidence", "reason",
              "upstream_product", "downstream_product", "product_reason"]
    # 重跑去重：按 (source_code, target_code, upstream_product, downstream_product) 四元组
    # 过滤已写入行（同一上游可有多下游：大豆→毛油/豆粕 都是合法行，三元组会误删）
    existing = set()
    if Path(args.output).exists():
        with open(args.output, "r", newline="", encoding="utf-8-sig") as f:
            for row in csv.reader(f):
                if len(row) >= 10 and row[0] != "source_code":
                    existing.add((row[0], row[2], row[7], row[8]))
    write_header = not Path(args.output).exists()
    with open(args.output, "a", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        if write_header:
            writer.writerow(header)
        for src, tgt, sim, rel, conf, reason in positive:
            cid = s2_cid(src, tgt)
            content = out2["results"].get(cid)
            product_pairs = []
            rel_label = rel
            if content:
                try:
                    pr = extract_json(content)
                    product_pairs = pr.get("pairs", []) or []
                    rel_label = derive_relationship(xiaolei[src], xiaolei[tgt], pr)
                except Exception as e:
                    logger.warning("Stage2 解析失败 %s: %s", cid, e)
            if not product_pairs:
                if (src, tgt, "", "") not in existing:
                    writer.writerow([src, xiaolei[src]["xiaolei_name"], tgt, xiaolei[tgt]["xiaolei_name"],
                                     rel_label, conf, reason, "", "", ""])
            else:
                for p in product_pairs:
                    norm = _norm_pair(p)
                    if not norm:
                        continue
                    p_up, p_down, p_reason = norm
                    if (src, tgt, p_up, p_down) in existing:
                        continue
                    writer.writerow([src, xiaolei[src]["xiaolei_name"], tgt, xiaolei[tgt]["xiaolei_name"],
                                     rel_label, conf, reason,
                                     p_up, p_down, p_reason])
    logger.info("完成，结果写入 %s", args.output)


if __name__ == "__main__":
    main()
