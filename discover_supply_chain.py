#!/usr/bin/env python3
"""
Two-stage LLM pipeline for discovering upstream/downstream relationships
between 小类 industries and their products.

Stage 1: For each source 小类, retrieve candidate target 小类 and use LLM to
judge whether target is upstream/downstream/none of source.
Stage 2: For confident upstream/downstream pairs, use LLM to enumerate specific
product pairs that form the relationship.
"""

import os
import sys
import json
import time
import argparse
import logging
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


STAGE1_EXAMPLES = """
示例1：
源小类：0111 稻谷种植
目标小类：1311 稻谷加工
判定：稻谷种植产出的稻谷直接作为稻谷加工的原料，二者存在直接上下游关系。
输出：
{
  "source": "0111 稻谷种植",
  "target": "1311 稻谷加工",
  "relationship": "yes",
  "confidence": "high",
  "reason": "稻谷种植产出的稻谷是稻谷加工的直接原料"
}

示例2：
源小类：0111 稻谷种植
目标小类：0112 小麦种植
判定：两者都是种植业，产品不同，互不作为对方的原料，不存在直接上下游关系。
输出：
{
  "source": "0111 稻谷种植",
  "target": "0112 小麦种植",
  "relationship": "no",
  "confidence": "high",
  "reason": "两者是平行的农作物种植，产品互不直接作为原料"
}
"""

STAGE1_PROMPT = """你是一位中国产业链与国民经济行业分类专家。请严格按照示例格式判断。

判定任务：判断源小类与目标小类之间是否存在直接的生产上下游关系。
- "yes"：存在直接上下游关系——其中一个小类的产品/活动直接作为另一个小类的原料、中间品或关键投入（二者在产业链上直接相邻）。
- "no"：不存在上述直接关系（如平行的种植/制造活动、产品互不直接作为原料，或仅有间接关系）。

注意：本阶段只需要判断"是否存在"，不要判断方向。方向由后续阶段确定。

{STAGE1_EXAMPLES}

现在请判断：
源小类：{source_code} {source_name}
源小类描述：{source_desc}
源小类产品：{source_products}

目标小类：{target_code} {target_name}
目标小类描述：{target_desc}
目标小类产品：{target_products}

请输出JSON，不要任何其他文字：
{{
  "source": "{source_code} {source_name}",
  "target": "{target_code} {target_name}",
  "relationship": "yes|no",
  "confidence": "high|medium|low",
  "reason": "简短理由"
}}
"""

STAGE2_EXAMPLES = """
示例：
小类A：0111 稻谷种植
A产品：早籼稻、晚籼稻、粳稻、糯稻、中籼稻、其他未列明稻谷
小类B：1311 稻谷加工
B产品：籼米精米、粳米精米、糯米精米、籼米糙米、粳米糙米、籼米碎米、粳米碎米、籼米细粉、粳米细粉、粗粉、籼米粗粒
输出：
{
  "upstream": {"code": "0111", "name": "稻谷种植"},
  "downstream": {"code": "1311", "name": "稻谷加工"},
  "pairs": [
    {"upstream_product": "早籼稻", "downstream_product": "籼米精米", "reason": "早籼稻加工成籼米精米"},
    {"upstream_product": "粳稻", "downstream_product": "粳米糙米", "reason": "粳稻加工成粳米糙米"},
    {"upstream_product": "糯稻", "downstream_product": "糯米精米", "reason": "糯稻加工成糯米精米"}
  ]
}
"""

STAGE2_PROMPT = """你是一位中国产业链与产品映射专家。请严格按照示例格式输出。

给定两个小类，请先判断哪一个在上游、哪一个在下游，再枚举具体的产品对。
定义：
- 上游小类：其产品/活动直接作为下游小类的原料、中间品或关键投入。
- 下游小类：直接消耗上游小类的产品进行加工、制造或应用。

{STAGE2_EXAMPLES}

小类A：{a_code} {a_name}
A产品列表：{a_products}

小类B：{b_code} {b_name}
B产品列表：{b_products}

请判断A、B之间是否存在直接上下游关系；若存在，指出上游小类和下游小类，并从两方产品中选出能直接对应的产品对。若不存在或无法确定，pairs 为空列表，upstream/downstream 为 null。

输出JSON，不要任何其他文字：
{{
  "upstream": {{"code": "...", "name": "..."}},
  "downstream": {{"code": "...", "name": "..."}},
  "pairs": [
    {{"upstream_product": "...", "downstream_product": "...", "reason": "..."}}
  ]
}}
"""


def extract_json(text: str):
    """Extract JSON from LLM output."""
    text = text.strip()
    if text.startswith("```"):
        lines = text.split("\n")
        text = "\n".join(lines[1:-1]).strip()
        if text.startswith("json"):
            text = text[4:].strip()
    try:
        return repair_loads(text)
    except Exception:
        pass
    try:
        return json.loads(text, strict=False)
    except Exception:
        pass
    raise ValueError(f"Cannot extract JSON from: {repr(text[:500])}")


def load_xiaolei_data(excel_path: str):
    """Load 小类 data from merged Excel."""
    logger.info("Loading 小类 data from %s", excel_path)
    wb = openpyxl.load_workbook(excel_path, data_only=True)
    ws = wb.active

    xiaolei = {}
    for row in ws.iter_rows(min_row=2, values_only=True):
        code = row[6]
        if not code:
            continue
        if code not in xiaolei:
            xiaolei[code] = {
                "menlei_code": row[0] or "",
                "menlei_name": row[1] or "",
                "dalei_code": str(row[2]).zfill(2) if row[2] is not None else "",
                "dalei_name": row[3] or "",
                "zhonglei_code": str(row[4]).zfill(3) if row[4] is not None else "",
                "zhonglei_name": row[5] or "",
                "xiaolei_code": code,
                "xiaolei_name": row[7] or "",
                "desc": row[9] or "",
                "products": set(),
            }
        if row[10]:
            xiaolei[code]["products"].add(str(row[10]).strip())

    for code, x in xiaolei.items():
        x["products"] = sorted(x["products"])

    logger.info("Loaded %d 小类 records", len(xiaolei))
    return xiaolei


def build_xiaolei_tfidf(xiaolei: dict):
    """Build TF-IDF vectors for 小类 using name + desc + products."""
    logger.info("Building TF-IDF model for 小类...")
    codes = sorted(xiaolei.keys())
    corpus = []
    for code in codes:
        x = xiaolei[code]
        text = " ".join([
            x["xiaolei_name"],
            x["desc"],
            " ".join(x["products"]),
        ])
        corpus.append(text)

    vectorizer = TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 4), max_features=50000)
    X = vectorizer.fit_transform(corpus)
    logger.info("TF-IDF matrix shape: %s", X.shape)
    return vectorizer, X, codes


NAME_SUFFIXES = [
    "种植", "加工", "制造", "生产", "开采", "洗选", "冶炼", "铸造", "锻造",
    "批发", "零售", "仓储", "运输", "服务",
]

# Cross-sector supply-chain heuristics: source 大类代码 -> set of likely upstream/downstream 大类代码
# 代码依据 GB/T 4754-2017：31 黑色冶炼 32 有色冶炼 33 金属制品 34 通用设备 35 专用设备
# 36 汽车 37 铁路船舶航空航天 38 电气机械 39 计算机通信电子 40 仪器仪表 41 其他制造
# 42 废弃资源综合利用 43 金属制品/机械和设备修理 44 电力热力 45 燃气 46 水
# 47 房屋建筑 48 土木工程 49 建筑安装 50 建筑装饰 51 批发 52 零售 53+ 运输业
# 原表曾把 41 当建筑、53 当零售使用，41-53 整段错位，已按标准重写（宁缺毋滥）。
CROSS_SECTOR_LINKS = {
    "01": {"13", "14"},           # 农业 -> 农副食品加工/食品制造
    "02": {"13", "14"},           # 林业 -> 食品/木材加工
    "03": {"13", "14"},           # 畜牧业 -> 食品制造
    "04": {"13", "14"},           # 渔业 -> 食品制造
    "06": {"25", "31", "32", "44"},  # 煤炭开采 -> 石油煤炭加工(炼焦)/钢铁/有色/电力
    "07": {"25", "44"},           # 石油和天然气开采 -> 石油煤炭加工(炼油)/电力
    "08": {"31"},                 # 黑色金属矿采选 -> 黑色冶炼
    "09": {"32"},                 # 有色金属矿采选 -> 有色冶炼
    "10": {"30"},                 # 非金属矿采选 -> 非金属矿物制品
    "11": {"06", "07", "08", "09", "10"},  # 开采专业及辅助性活动 -> 服务各类采矿
    "13": {"14", "15"},           # 农副食品加工 -> 食品制造/酒水饮料
    "14": {"15", "51", "52"},     # 食品制造 -> 酒水饮料/批发/零售
    "15": {"51", "52"},           # 酒水饮料 -> 批发/零售
    "16": {"51", "52"},           # 烟草制品 -> 批发/零售
    "17": {"18", "19"},           # 纺织 -> 服装/皮革毛皮制鞋
    "18": {"19", "51", "52"},     # 服装 -> 皮革制鞋/批发/零售
    "19": {"51", "52"},           # 皮革毛皮制鞋 -> 批发/零售
    "20": {"21", "22"},           # 木材加工 -> 家具/造纸(纸浆)
    "21": {"51", "52"},           # 家具 -> 批发/零售
    "22": {"23", "24", "51", "52"},  # 造纸 -> 印刷/纸制品/批发/零售
    "23": {"51", "52"},           # 印刷 -> 批发/零售
    "24": {"51", "52"},           # 文教工美体育娱乐用品 -> 批发/零售
    "25": {"26", "28", "29", "31", "44"},  # 石油煤炭加工 -> 化工/化纤/橡塑/钢铁(焦炭)/电力
    "26": {"27", "28", "29", "30", "32", "35", "36", "37", "38", "39", "40"},  # 化学原料 -> 医药/化纤/橡塑/建材/有色/专用设备/汽车/船舶/电气/电子/仪器
    "27": {"51", "52"},           # 医药 -> 批发/零售
    "28": {"17", "18"},           # 化纤 -> 纺织/服装
    "29": {"19", "36", "37", "38", "39", "40", "47", "48", "49", "50"},  # 橡胶塑料 -> 制鞋/汽车/船舶/电气/电子/仪器/建筑
    "30": {"44", "47", "48", "49", "50"},  # 非金属矿物制品(水泥玻璃陶瓷) -> 电力(电杆)/建筑业
    "31": {"33", "34", "35", "36", "37", "38", "39", "40", "43", "44", "47", "48", "49", "50"},  # 钢铁 -> 金属制品/各类设备/汽车/船舶/电气/电子/仪器/修理/电力(铁塔)/建筑
    "32": {"33", "34", "35", "36", "37", "38", "39", "40", "43", "47", "48", "49", "50"},  # 有色 -> 金属制品/各类设备/汽车/船舶/电气/电子/仪器/修理/建筑
    "33": {"34", "35", "36", "37", "38", "39", "40", "43", "47", "48", "49", "50"},  # 金属制品 -> 各类设备/修理/建筑
    "34": {"35", "36", "37", "38", "39", "40", "43", "47", "48", "49", "50", "51", "52"},  # 通用设备 -> 专用设备/汽车/船舶/电气/电子/仪器/修理/建筑/批发零售
    "35": {"36", "37", "38", "39", "40", "43", "44", "47", "48", "49", "50", "51", "52"},  # 专用设备 -> 汽车/船舶/电气/电子/仪器/修理/电力/建筑/批发零售
    "36": {"37", "38", "39", "43", "51", "52"},  # 汽车 -> 船舶(零部件)/电气/电子/修理/批发零售
    "37": {"38", "39", "40", "43", "51", "52"},  # 铁路船舶航空航天 -> 电气/电子/仪器/修理/批发零售
    "38": {"39", "40", "43", "44", "51", "52"},  # 电气机械 -> 电子/仪器/修理/电力(输配电)/批发零售
    "39": {"40", "43", "51", "52"},  # 计算机通信电子 -> 仪器/修理/批发零售
    "40": {"43", "51", "52"},     # 仪器仪表 -> 修理/批发零售
    "41": {"51", "52"},           # 其他制造业 -> 批发/零售
    "42": {"31", "32"},           # 废弃资源综合利用 -> 黑色/有色冶炼(再生金属)
    "44": {"31", "32"},           # 电力热力 -> 高耗能冶炼
    "45": {"31", "32", "44"},     # 燃气 -> 冶炼/电力
    "46": {"31", "32", "44"},     # 水 -> 冶炼/电力
    "51": {"52", "54", "55", "56"},  # 批发 -> 零售/道路/水上/航空运输
}


def build_name_keyword_index(xiaolei: dict):
    """Extract core keywords from each 小类 name by stripping common suffixes."""
    keywords = {}
    for code, x in xiaolei.items():
        kws = set()
        name = x["xiaolei_name"]
        for suffix in NAME_SUFFIXES:
            if name.endswith(suffix):
                kw = name[: -len(suffix)]
                if len(kw) >= 2:
                    kws.add(kw)
        kws.add(name)
        keywords[code] = kws
    return keywords


def generate_candidate_pairs(xiaolei: dict, X, codes, source_codes=None, top_k: int = 15):
    """For each source 小类, find top-K candidate target 小类.

    Retrieval strategy:
    1. TF-IDF char_wb similarity over name + desc + products.
    2. Boost candidates that share name core keywords (e.g. 稻谷种植 -> 稻谷加工).
    3. Boost candidates whose name/description/products contain source products or vice versa.
    4. Boost candidates in same 大类 and likely upstream/downstream 大类 (CROSS_SECTOR_LINKS).
    5. Filter out self.
    """
    logger.info("Generating candidate pairs (top_k=%d)...", top_k)
    pairs = []
    code_to_idx = {c: i for i, c in enumerate(codes)}
    sources = source_codes if source_codes else codes
    name_keywords = build_name_keyword_index(xiaolei)

    for source_code in sources:
        src_idx = code_to_idx[source_code]
        src_vec = X[src_idx]
        src = xiaolei[source_code]
        sims = cosine_similarity(src_vec, X).flatten()
        sims[src_idx] = -1.0

        likely_dalei = CROSS_SECTOR_LINKS.get(src["dalei_code"], set())

        for i, code in enumerate(codes):
            if i == src_idx:
                continue
            tgt = xiaolei[code]

            # Same-sector / cross-sector heuristics
            if tgt["dalei_code"] == src["dalei_code"]:
                sims[i] += 0.10
            elif tgt["dalei_code"] in likely_dalei:
                sims[i] += 0.15
            elif tgt["zhonglei_code"][:2] == src["zhonglei_code"][:2]:
                sims[i] += 0.05

            # Name keyword overlap (strong signal for upstream/downstream pairs)
            overlap = name_keywords[source_code] & name_keywords[code]
            sims[i] += 0.50 * len(overlap)

            # Product-to-name/description bridge
            for prod in src["products"]:
                if prod in tgt["xiaolei_name"] or prod in tgt["desc"]:
                    sims[i] += 0.30
                    break
            if src["xiaolei_name"] in tgt["desc"] or src["xiaolei_name"] in " ".join(tgt["products"]):
                sims[i] += 0.30

        top_idx = np.argsort(sims)[::-1][:top_k]
        for idx in top_idx:
            if sims[idx] <= 0:
                continue
            pairs.append((source_code, codes[idx], float(sims[idx])))

    logger.info("Generated %d candidate pairs", len(pairs))
    return pairs


def stage1_judge_pair(client: OpenAI, source: dict, target: dict, retries: int = 2):
    """LLM judge whether target is upstream/downstream/none of source."""
    prompt = STAGE1_PROMPT.format(
        STAGE1_EXAMPLES=STAGE1_EXAMPLES,
        source_code=source["xiaolei_code"],
        source_name=source["xiaolei_name"],
        source_desc=source["desc"][:400],
        source_products="、".join(source["products"][:30]) or "无",
        target_code=target["xiaolei_code"],
        target_name=target["xiaolei_name"],
        target_desc=target["desc"][:400],
        target_products="、".join(target["products"][:30]) or "无",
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
            return extract_json(content)
        except Exception as e:
            last_error = e
            logger.warning("Stage1 attempt %d failed for %s->%s: %s", attempt + 1,
                           source["xiaolei_code"], target["xiaolei_code"], e)
            time.sleep(0.5)
    logger.error("Stage1 failed for %s->%s: %s", source["xiaolei_code"], target["xiaolei_code"], last_error)
    return {
        "source": f"{source['xiaolei_code']} {source['xiaolei_name']}",
        "target": f"{target['xiaolei_code']} {target['xiaolei_name']}",
        "relationship": "error",
        "confidence": "low",
        "reason": f"error: {last_error}",
    }


def stage2_judge_pair(client: OpenAI, a: dict, b: dict, retries: int = 2):
    """LLM determine direction (which side is upstream/downstream) and enumerate product pairs.

    Returns dict: {"upstream": {...}, "downstream": {...}, "pairs": [...]}.
    """
    prompt = STAGE2_PROMPT.format(
        STAGE2_EXAMPLES=STAGE2_EXAMPLES,
        a_code=a["xiaolei_code"],
        a_name=a["xiaolei_name"],
        a_products="、".join(a["products"][:40]) or "无",
        b_code=b["xiaolei_code"],
        b_name=b["xiaolei_name"],
        b_products="、".join(b["products"][:40]) or "无",
    )
    last_error = None
    for attempt in range(retries + 1):
        try:
            resp = client.chat.completions.create(
                model="qwen-plus",
                messages=[{"role": "user", "content": prompt}],
                max_tokens=800,
                temperature=0.0,
            )
            content = resp.choices[0].message.content.strip()
            return extract_json(content)
        except Exception as e:
            last_error = e
            logger.warning("Stage2 attempt %d failed for %s->%s: %s", attempt + 1,
                           a["xiaolei_code"], b["xiaolei_code"], e)
            time.sleep(0.5)
    logger.error("Stage2 failed for %s->%s: %s", a["xiaolei_code"], b["xiaolei_code"], last_error)
    return {"upstream": None, "downstream": None, "pairs": []}


def derive_relationship(source: dict, target: dict, stage2: dict) -> str:
    """Derive source-relative relationship label from Stage2 direction output.

    Returns "upstream" if 源小类是上游（源产品流入目标）,
            "downstream" if 源小类是下游（目标产品流入源）,
            else "none" (direction not confirmed).
    """
    up = stage2.get("upstream") or {}
    down = stage2.get("downstream") or {}
    if up.get("code") == source["xiaolei_code"] and down.get("code") == target["xiaolei_code"]:
        return "upstream"
    if up.get("code") == target["xiaolei_code"] and down.get("code") == source["xiaolei_code"]:
        return "downstream"
    return "none"


def main():
    parser = argparse.ArgumentParser(description="Two-stage supply chain discovery")
    parser.add_argument("--excel", default="国民经济行业分类_含国统.xlsx", help="Merged Excel path")
    parser.add_argument("--output", default="supply_chain_pairs.csv", help="Output CSV path")
    parser.add_argument("--checkpoint", default="supply_chain_checkpoint.jsonl", help="Checkpoint file")
    parser.add_argument("--limit", type=int, default=0, help="Max source 小类 to process (0 = all)")
    parser.add_argument("--top-k", type=int, default=15, help="Candidate pairs per source 小类")
    parser.add_argument("--min-confidence", default="medium", choices=["high", "medium", "low"],
                        help="Minimum confidence to proceed to stage 2")
    parser.add_argument("--sleep", type=float, default=0.5, help="Seconds between API calls")
    parser.add_argument("--resume", action="store_true", help="Resume from checkpoint")
    args = parser.parse_args()

    api_key = os.environ.get("QWEN_API_KEY")
    if not api_key:
        logger.error("请设置环境变量 QWEN_API_KEY")
        sys.exit(1)

    client = OpenAI(api_key=api_key, base_url=os.environ.get("QWEN_BASE_URL", DEFAULT_BASE_URL))

    xiaolei = load_xiaolei_data(args.excel)
    vectorizer, X, codes = build_xiaolei_tfidf(xiaolei)

    source_codes = codes[:args.limit] if args.limit > 0 else codes
    logger.info("Processing %d source 小类", len(source_codes))

    all_pairs = generate_candidate_pairs(xiaolei, X, codes, source_codes=source_codes, top_k=args.top_k)
    logger.info("Total candidate pairs to evaluate: %d", len(all_pairs))

    done = set()
    if args.resume and Path(args.checkpoint).exists():
        with open(args.checkpoint, "r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    rec = json.loads(line)
                    done.add((rec["source_code"], rec["target_code"]))
        logger.info("Resumed: %d pairs already evaluated", len(done))

    confidence_rank = {"high": 3, "medium": 2, "low": 1}
    min_conf = confidence_rank[args.min_confidence]

    output_exists = Path(args.output).exists()
    out_f = open(args.output, "a", newline="", encoding="utf-8-sig")
    ckpt_f = open(args.checkpoint, "a", encoding="utf-8")
    writer = csv.writer(out_f)
    if not output_exists:
        writer.writerow([
            "source_code", "source_name", "target_code", "target_name",
            "relationship", "confidence", "reason",
            "upstream_product", "downstream_product", "product_reason",
        ])

    try:
        for idx, (src_code, tgt_code, sim) in enumerate(all_pairs, start=1):
            if (src_code, tgt_code) in done:
                continue

            source = xiaolei[src_code]
            target = xiaolei[tgt_code]
            logger.info("[%d/%d] Stage1: %s -> %s (sim=%.3f)",
                        idx, len(all_pairs), src_code, tgt_code, sim)

            result = stage1_judge_pair(client, source, target)
            time.sleep(args.sleep)

            rel = result.get("relationship", "no")
            conf = result.get("confidence", "low")
            reason = result.get("reason", "")

            product_pairs = []
            rel_label = rel
            if rel in ("yes", "true", "positive", "upstream", "downstream") and confidence_rank.get(conf, 0) >= min_conf:
                logger.info("  -> Stage2: 判定方向与产品对 (confidence=%s)", conf)
                product_result = stage2_judge_pair(client, source, target)
                rel_label = derive_relationship(source, target, product_result)
                for p in product_result.get("pairs", []):
                    product_pairs.append({
                        "upstream_product": p.get("upstream_product", ""),
                        "downstream_product": p.get("downstream_product", ""),
                        "reason": p.get("reason", ""),
                    })
                time.sleep(args.sleep)

            if not product_pairs:
                writer.writerow([
                    src_code, source["xiaolei_name"],
                    tgt_code, target["xiaolei_name"],
                    rel_label, conf, reason,
                    "", "", "",
                ])
            else:
                for p in product_pairs:
                    writer.writerow([
                        src_code, source["xiaolei_name"],
                        tgt_code, target["xiaolei_name"],
                        rel_label, conf, reason,
                        p["upstream_product"], p["downstream_product"], p["reason"],
                    ])
            out_f.flush()

            ckpt_record = {
                "source_code": src_code,
                "source_name": source["xiaolei_name"],
                "target_code": tgt_code,
                "target_name": target["xiaolei_name"],
                "relationship": rel,
                "confidence": conf,
                "similarity": sim,
            }
            ckpt_f.write(json.dumps(ckpt_record, ensure_ascii=False) + "\n")
            ckpt_f.flush()

    finally:
        out_f.close()
        ckpt_f.close()

    logger.info("Done. Results saved to %s", args.output)


if __name__ == "__main__":
    main()
