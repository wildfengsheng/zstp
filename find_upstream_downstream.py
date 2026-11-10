#!/usr/bin/env python3
"""
为 goods_category_detail.csv 中的 in_only / out_only 产品寻找最近上下游词。

数据源：
- goods_category_detail.csv（目标产品、类别、行业）
- 国统产品对齐_0521_630优化.xlsx（映射词列作为候选词库）

流程：
1. 用 TF-IDF 字符 n-gram 从映射词库召回文本相似候选。
2. 用 qwen-turbo 生成目标产品的上下游关键词，再回映射词库找最近词，补充候选。
3. 用 qwen-plus 从合并后的候选中严格选择最近的上下游词。
4. 输出 CSV。

环境变量：
- QWEN_API_KEY（必填）
- QWEN_BASE_URL（可选，默认阿里 dashscope 兼容 endpoint）
"""

import os
import sys
import json
import time
import argparse
import logging
import re
import ast
from pathlib import Path

import csv
import openpyxl
import numpy as np
from openai import OpenAI
from json_repair import loads as repair_loads
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger(__name__)


DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"


def extract_json(text: str):
    """从可能包含 markdown/说明文字的文本中提取第一个 JSON 对象。"""
    text = text.strip()
    # 去除 markdown 代码块
    if text.startswith("```"):
        lines = text.split("\n")
        text = "\n".join(lines[1:-1]).strip()
        if text.startswith("json"):
            text = text[4:].strip()
    # json_repair 对 LLM 容易漏写括号的情况更宽容
    try:
        return repair_loads(text)
    except Exception:
        pass
    # 标准解析兜底
    try:
        return json.loads(text, strict=False)
    except Exception:
        pass
    try:
        return ast.literal_eval(text)
    except Exception:
        pass
    raise ValueError(f"Cannot extract JSON from: {repr(text[:500])}")


def load_mapping_words(excel_path: str):
    """从 Excel 最终版sheet 的映射词列提取唯一候选词。"""
    logger.info("Loading mapping words from %s", excel_path)
    wb = openpyxl.load_workbook(excel_path, data_only=True)
    ws = wb["最终版"]
    words = set()
    for row in ws.iter_rows(min_row=2, values_only=True):
        w = row[7]  # 映射词列（H列）
        if w and isinstance(w, str):
            words.add(w.strip())
    words = sorted(words)
    logger.info("Loaded %d unique mapping words", len(words))
    return words


def build_tfidf(words):
    """基于字符边界 2-4 gram 构建 TF-IDF 向量。"""
    logger.info("Building TF-IDF char_wb n-gram model...")
    vectorizer = TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 4), max_features=50000)
    X = vectorizer.fit_transform(words)
    logger.info("TF-IDF matrix shape: %s", X.shape)
    return vectorizer, X


def find_nearest(query: str, vectorizer, X, words, top_k: int = 5):
    """对单个查询词返回映射词库中相似度最高的 top_k 词。"""
    q_vec = vectorizer.transform([query])
    sims = cosine_similarity(q_vec, X).flatten()
    idx = np.argsort(sims)[::-1][:top_k]
    return [(words[i], float(sims[i])) for i in idx]


def retrieve_tfidf_candidates(query: str, vectorizer, X, words, top_k: int = 25):
    """TF-IDF 召回候选。"""
    q_vec = vectorizer.transform([query])
    sims = cosine_similarity(q_vec, X).flatten()
    idx = np.argsort(sims)[::-1][:top_k]
    return [(words[i], float(sims[i])) for i in idx]


def handle_circulation_product(product_name: str, words_set: set, vectorizer, X, words, min_sim: float = 0.5):
    """处理以'批发'或'零售'结尾的流通产品，直接返回规则化结果，跳过 LLM。

    规则：
    - 上游：去掉'批发'/'零售'后的产品名；优先在映射词库中精确匹配，否则用 TF-IDF 找最近词。
    - 下游：null（流通/服务环节没有制造意义上的直接下游产品）。
    """
    if product_name.endswith("批发"):
        suffix = "批发"
        link_type = "批发业务"
    elif product_name.endswith("零售"):
        suffix = "零售"
        link_type = "零售业务"
    else:
        return None

    base = product_name[:-len(suffix)].strip()
    if not base:
        return None

    if base in words_set:
        upstream_word = base
        upstream_reason = (
            f"{product_name} 是 {base} 的{link_type}，直接以 {base} 为经营对象，"
            f"属于流通环节；{base} 是该{link_type}的直接标的物（上游投入品）。"
        )
    else:
        nearest = find_nearest(base, vectorizer, X, words, top_k=1)
        if nearest and nearest[0][1] >= min_sim:
            upstream_word = nearest[0][0]
            upstream_reason = (
                f"{product_name} 是 {upstream_word} 的{link_type}，直接以 {upstream_word} 为经营对象，"
                f"属于流通环节；{upstream_word} 是映射词库中与 '{base}' 最接近的对应产品（上游投入品）。"
            )
        else:
            upstream_word = base
            upstream_reason = (
                f"{product_name} 是 {base} 的{link_type}，直接以 {base} 为经营对象，"
                f"属于流通环节；映射词库中未找到更接近的匹配项。"
            )

    return {
        "target": product_name,
        "upstream": {"word": upstream_word, "reason": upstream_reason},
        "downstream": {
            "word": None,
            "reason": (
                f"{product_name} 属于流通服务环节（{link_type}），不直接作为原料或关键成分"
                "用于生产其他产品，因此不存在制造意义上的直接下游产品。"
            ),
        },
    }


KEYWORD_EXAMPLES = """示例1：
产品：一缩二丙二醇
上游候选：丙二醇、1,2-丙二醇、多缩丙二醇、聚对苯二甲酸丙二醇酯
下游候选：多缩丙二醇、聚对苯二甲酸丙二醇酯
输出：{"upstream": "丙二醇", "downstream": "多缩丙二醇"}

示例2：
产品：石英系光纤光缆材料
上游候选：石英砂、石英、熔石英、玻璃片
下游候选：光纤预制棒、光缆、光纤跳线
输出：{"upstream": "熔石英", "downstream": "光纤预制棒"}

示例3：
产品：钨阳极
上游候选：钨粉、钨条、氢氧化钨、钨精矿
下游候选：旋转阳极X射线管、整流电子管、X射线管
输出：{"upstream": "钨粉", "downstream": "旋转阳极X射线管"}
"""


def generate_keywords(client: OpenAI, product_name: str, industry: str, category: str, retries: int = 2):
    """调用 qwen-plus 生成可能的上下游关键词。"""
    cat_desc = {
        "out_only": "该行业生产此产品（产出品）",
        "in_only": "该行业消耗此产品（投入品）",
    }.get(category, category)

    prompt = (
        f"你是一位中国国民经济行业分类与产品映射专家。\n\n"
        f"任务：给定目标产品，列出其产业链上直接相邻的上游原料/中间品和下游产品/应用。\n"
        f"\"最近\"指中间没有其他加工过程或中间产品。\n\n"
        f"{KEYWORD_EXAMPLES}\n\n"
        f"现在请处理：\n"
        f"产品：{product_name}\n"
        f"行业：{industry}\n"
        f"类型：{cat_desc}\n\n"
        "请分别列出5-8个上游词和5-8个下游词。\n"
        "要求：\n"
        "1. 使用通用、简短的产品名称\n"
        "2. 只列出产业链上直接相邻的\n"
        "3. 输出必须是合法 JSON\n"
        "4. 格式：{\"upstream\":[\"...\"],\"downstream\":[\"...\"]}\n"
        "5. 只输出 JSON，不要任何其他文字"
    )
    last_error = None
    for attempt in range(retries + 1):
        try:
            resp = client.chat.completions.create(
                model="qwen-plus",
                messages=[{"role": "user", "content": prompt}],
                max_tokens=400,
                temperature=0.0,
            )
            content = resp.choices[0].message.content.strip()
            data = extract_json(content)
            return data.get("upstream", []), data.get("downstream", [])
        except Exception as e:
            last_error = e
            logger.warning("Keyword generation attempt %d failed for %s: %s", attempt + 1, product_name, e)
            time.sleep(0.5)
    logger.warning("Keyword generation failed for %s after %d attempts: %s", product_name, retries + 1, last_error)
    return [], []


def expand_candidates(
    client: OpenAI,
    product_name: str,
    industry: str,
    category: str,
    vectorizer,
    X,
    words,
    gen_top_k: int = 3,
    min_sim: float = 0.35,
):
    """用 LLM 生成的关键词在映射词库中找最近词，扩展候选集。"""
    upstream_kws, downstream_kws = generate_keywords(client, product_name, industry, category)
    expanded = set()
    for kw in upstream_kws + downstream_kws:
        for m, s in find_nearest(kw, vectorizer, X, words, top_k=gen_top_k):
            if s >= min_sim:
                expanded.add((m, s))
    # 按 sim 降序排序：set 顺序受 hash 随机化影响，不排序则截断时随机丢候选
    return sorted(expanded, key=lambda t: -t[1])


def build_candidates(
    client: OpenAI,
    product_name: str,
    industry: str,
    category: str,
    vectorizer,
    X,
    words,
    tfidf_k: int = 25,
    gen_top_k: int = 3,
    min_sim: float = 0.35,
):
    """合并 TF-IDF 候选与 LLM 扩展候选。"""
    tfidf_cands = retrieve_tfidf_candidates(product_name, vectorizer, X, words, top_k=tfidf_k)
    expanded = expand_candidates(
        client, product_name, industry, category, vectorizer, X, words,
        gen_top_k=gen_top_k, min_sim=min_sim,
    )

    seen = set()
    combined = []
    for w, s in tfidf_cands + expanded:
        if w not in seen:
            seen.add(w)
            combined.append((w, s))
    combined.sort(key=lambda t: -t[1])  # 全局按相似度降序，再截断 top40
    return combined[:40]


JUDGE_EXAMPLES = """示例1：
目标产品：一缩二丙二醇
候选列表：丙二醇、1,2-丙二醇、多缩丙二醇、聚对苯二甲酸丙二醇酯、乙二醇、丁二醇
上游判断：丙二醇（两分子丙二醇脱水缩合直接得到一缩二丙二醇）
下游判断：多缩丙二醇（一缩二丙二醇继续与丙二醇缩合得到多缩丙二醇）
输出：{"target": "一缩二丙二醇", "upstream": {"word": "丙二醇", "reason": "直接合成原料"}, "downstream": {"word": "多缩丙二醇", "reason": "直接缩合产物"}}

示例2：
目标产品：石英系光纤光缆材料
候选列表：石英、熔石英、石英砂、光纤预制棒、光缆、光纤跳线
上游判断：熔石英（高纯可熔融加工的石英，直接用于制备光纤材料）
下游判断：光纤预制棒（石英系材料直接用于制造光纤预制棒）
输出：{"target": "石英系光纤光缆材料", "upstream": {"word": "熔石英", "reason": "直接基础原料"}, "downstream": {"word": "光纤预制棒", "reason": "直接制成预制棒"}}

示例3：
目标产品：钨阳极
候选列表：钨粉、钨条、氢氧化钨、钨精矿、旋转阳极X射线管、整流电子管
上游判断：钨粉（钨粉经压延烧结成型直接制成钨阳极）
下游判断：旋转阳极X射线管（钨阳极作为靶材直接装配到X射线管中）
输出：{"target": "钨阳极", "upstream": {"word": "钨粉", "reason": "直接压延成型原料"}, "downstream": {"word": "旋转阳极X射线管", "reason": "直接装配应用"}}
"""


def llm_select_upstream_downstream(
    client: OpenAI,
    product_name: str,
    industry: str,
    category: str,
    candidates,
    retries: int = 1,
):
    """调用 qwen-plus 从候选列表中严格选择最近的上下游词。"""
    cat_desc = {
        "out_only": "该行业生产此产品（产出品）",
        "in_only": "该行业消耗此产品（投入品）",
    }.get(category, category)

    candidate_list = "\n".join([f"{i+1}. {w}" for i, (w, _) in enumerate(candidates)])

    prompt = (
        f"你是一位中国国民经济行业分类与产品映射专家。\n\n"
        f"任务：从候选列表中为给定目标产品选出产业链上直接相邻的最近上游词和最近下游词。\n"
        f"\"最近\"指中间没有其他加工过程或中间产品。\n\n"
        f"{JUDGE_EXAMPLES}\n\n"
        f"现在请处理：\n"
        f"目标产品：{product_name}\n"
        f"所属行业：{industry}\n"
        f"类型：{cat_desc}\n\n"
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

    last_error = None
    for attempt in range(retries + 1):
        try:
            resp = client.chat.completions.create(
                model="qwen-plus",
                messages=[{"role": "user", "content": prompt}],
                max_tokens=600,
                temperature=0.0,
            )
            content = resp.choices[0].message.content.strip()
            return extract_json(content)
        except Exception as e:
            last_error = e
            logger.warning("LLM judgment attempt %d failed for %s: %s", attempt + 1, product_name, e)
            time.sleep(0.5)

    logger.error("LLM judgment failed for %s after %d attempts: %s", product_name, retries + 1, last_error)
    return {
        "target": product_name,
        "upstream": {"word": None, "reason": f"error: {last_error}"},
        "downstream": {"word": None, "reason": f"error: {last_error}"},
    }


def load_targets(csv_path: str):
    """读取 CSV，返回需要处理的 (product_name, category, industry) 列表。"""
    targets = []
    with open(csv_path, "r", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        for row in reader:
            if row["category"] in ("in_only", "out_only"):
                targets.append((row["product_name"], row["category"], row["industry"]))
    return targets


def main():
    parser = argparse.ArgumentParser(description="Find upstream/downstream words for in_only/out_only products")
    parser.add_argument("--csv", default="goods_category_detail.csv", help="Input CSV path")
    parser.add_argument("--excel", default="国统产品对齐_0521_630优化.xlsx", help="Excel mapping source")
    parser.add_argument("--output", default="upstream_downstream_result.csv", help="Output CSV path")
    parser.add_argument("--checkpoint", default="upstream_downstream_checkpoint.jsonl", help="Checkpoint file")
    parser.add_argument("--limit", type=int, default=0, help="Max products to process (0 = all)")
    parser.add_argument("--resume", action="store_true", help="Resume from checkpoint")
    parser.add_argument("--tfidf-k", type=int, default=25, help="TF-IDF top-k candidates")
    parser.add_argument("--gen-top-k", type=int, default=3, help="Nearest matches per generated keyword")
    parser.add_argument("--min-sim", type=float, default=0.35, help="Minimum similarity for expanded candidates")
    parser.add_argument("--sleep", type=float, default=0.5, help="Seconds to sleep between API calls")
    args = parser.parse_args()

    api_key = os.environ.get("QWEN_API_KEY")
    if not api_key:
        logger.error("请设置环境变量 QWEN_API_KEY")
        sys.exit(1)

    client = OpenAI(api_key=api_key, base_url=os.environ.get("QWEN_BASE_URL", DEFAULT_BASE_URL))

    # 准备数据和模型
    words = load_mapping_words(args.excel)
    words_set = set(words)
    vectorizer, X = build_tfidf(words)
    targets = load_targets(args.csv)
    logger.info("Total targets to process: %d", len(targets))

    if args.limit > 0:
        targets = targets[:args.limit]

    # 已完成的集合
    done = set()
    if args.resume and Path(args.checkpoint).exists():
        with open(args.checkpoint, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    done.add(json.loads(line)["target"])
        logger.info("Resumed: %d already processed", len(done))

    output_exists = Path(args.output).exists()
    out_f = open(args.output, "a", newline="", encoding="utf-8-sig")
    ckpt_f = open(args.checkpoint, "a", encoding="utf-8")
    writer = csv.writer(out_f)
    if not output_exists:
        writer.writerow([
            "product_name", "category", "industry",
            "upstream_word", "upstream_reason",
            "downstream_word", "downstream_reason",
        ])

    try:
        for idx, (product_name, category, industry) in enumerate(targets, start=1):
            if product_name in done:
                continue

            logger.info("[%d/%d] Processing: %s (%s)", idx, len(targets), product_name, category)

            # 批发/零售类流通产品直接规则化处理，跳过 LLM
            result = handle_circulation_product(
                product_name, words_set, vectorizer, X, words
            )
            if result is not None:
                logger.info("  Rule-based handling for circulation product")
            else:
                candidates = build_candidates(
                    client, product_name, industry, category,
                    vectorizer, X, words,
                    tfidf_k=args.tfidf_k,
                    gen_top_k=args.gen_top_k,
                    min_sim=args.min_sim,
                )
                time.sleep(args.sleep)

                result = llm_select_upstream_downstream(
                    client, product_name, industry, category, candidates
                )
                time.sleep(args.sleep)

            if not isinstance(result, dict):
                logger.error("Unexpected result type for %s: %s", product_name, type(result))
                result = {
                    "target": product_name,
                    "upstream": {"word": None, "reason": "invalid result type"},
                    "downstream": {"word": None, "reason": "invalid result type"},
                }

            upstream_block = result.get("upstream") or {}
            downstream_block = result.get("downstream") or {}

            upstream_word = upstream_block.get("word") or ""
            upstream_reason = upstream_block.get("reason") or ""
            downstream_word = downstream_block.get("word") or ""
            downstream_reason = downstream_block.get("reason") or ""

            writer.writerow([
                product_name, category, industry,
                upstream_word, upstream_reason,
                downstream_word, downstream_reason,
            ])
            out_f.flush()

            ckpt_record = {
                "target": product_name,
                "category": category,
                "industry": industry,
                "upstream_word": upstream_word,
                "downstream_word": downstream_word,
            }
            ckpt_f.write(json.dumps(ckpt_record, ensure_ascii=False) + "\n")
            ckpt_f.flush()

    finally:
        out_f.close()
        ckpt_f.close()

    logger.info("Done. Results saved to %s", args.output)


if __name__ == "__main__":
    main()
