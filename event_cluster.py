#!/usr/bin/env python3
"""事件在线聚类（事件簇架构的确定性落地：归并层 → 灰区裁决 → 簇记忆/热度）。

流水线（对应架构图环节）：
0. 预处理：清洗 + 特征（实体/时间/行业标签）+ 文本向量
   —— DashScope text-embedding 可用时用真实向量；不可用时回退本地
   feature-hashing 向量（确定性、离线，跨批次空间稳定，适合增量质心）。
1. 转轮去重：SimHash 64-bit 指纹，汉明距离 ≤3 视为转载/重复，保留信源层级更高的一条。
2. 多路候选召回：新条目 vs 活跃簇，先廉价预筛（词汇/实体重叠）取 top-K。
3. 加权相似度（融合公式）：
   S = 0.45·S_vec + 0.15·S_lex + 0.20·S_ent + 0.10·S_time + 0.10·S_ind
   硬约束（架构图"关键实体冲突/时间跨度超限检查"）：实体完全无交集或时间跨度
   ≥12 个月 → S 封顶到 θ_low 以下（禁止合并，确定性新建簇）。
4. 决策：S ≥ θ_high 并入已有簇；S < θ_low 新建簇；灰区交给 LLM 三分类裁决
   （same / related / different；related 只建关联边**不并簇**；不确定判 different——
   宁拆不误并：错误合并会污染簇记忆，错误拆分只多一个簇）。
5. 簇记忆：sqlite（种子向量、成员、增量质心、决策记录、关联边）。
   增量质心带**漂移上限**：并入后质心与种子向量相似度低于下限 → 簇标记 review，
   防止簇漂移吞并相邻事件（补原架构未定义的缺陷）。
6. 热度与趋势：来源权重(source_tier) × 来源多样性 × 传播速度 × 时间衰减 → Heat；
   趋势按近 7 天成员增量分 上升/持续/回落/长尾。

用法：
    python3 event_cluster.py --input news.jsonl            # 摄入新闻条目并聚类
    python3 event_cluster.py --list                        # 列出簇（含热度/趋势）
    python3 event_cluster.py --dump 3                      # 导出事件簇对象（对接报告/UI）
输入 JSONL 每行：{"title","url","summary","date","site"}（url/title 必填）。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from report_gates import source_tier, url_domain

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 参数（融合权重/阈值来自架构图；冷启动用经验值，待人工反馈样本积累后标定）
# ---------------------------------------------------------------------------

THETA_HIGH = 0.78   # S ≥ θ_high 直接并入
THETA_LOW = 0.55    # S < θ_low 新建簇；中间为灰区
WEIGHTS = {"vec": 0.45, "lex": 0.15, "ent": 0.20, "time": 0.10, "ind": 0.10}
HAMMING_DUP = 3     # SimHash 汉明距离 ≤3 视为重复/转载
TOPK = 5            # 候选召回保留簇数
SEED_DRIFT_FLOOR = 0.60   # 增量质心相对种子向量的相似度下限（防簇漂移）
HEAT_DECAY_LAMBDA = 0.10  # 热度时间衰减（每天）
TIER_WEIGHT = {"official": 1.0, "trusted": 0.6, "unknown": 0.25}

_YM_RE = re.compile(r"(20\d{2})\s*[-年/.]\s*(\d{1,2})(?:\s*[-月/.]\s*(\d{1,2}))?")


def default_db_path() -> str:
    return os.environ.get("ZSTP_CLUSTER_DB") or str(Path.home() / ".zstp" / "event_clusters.sqlite")


# ---------------------------------------------------------------------------
# 特征抽取（Phase 1：确定性）
# ---------------------------------------------------------------------------

def _char_ngrams(text: str, n: int) -> list[str]:
    t = re.sub(r"\s+", "", text or "")
    return [t[i:i + n] for i in range(max(0, len(t) - n + 1))]


def simhash64(text: str) -> int:
    """64-bit SimHash（字符 3-gram，剔除标点）。转载/改写通常汉明距离很小。"""
    t = re.sub(r"[\s。，、；：！？!?,.;:…《》【】（）()\"'“”‘’\-]+", "", text or "")
    v = [0] * 64
    for gram in _char_ngrams(t, 3):
        h = int(hashlib.md5(gram.encode("utf-8")).hexdigest(), 16)
        for i in range(64):
            v[i] += 1 if (h >> i) & 1 else -1
    out = 0
    for i, x in enumerate(v):
        if x > 0:
            out |= 1 << i
    return out


def hamming(a: int, b: int) -> int:
    return bin((a ^ b) & ((1 << 64) - 1)).count("1")


def _signed64(h: int) -> int:
    """SQLite INTEGER 为有符号 64 位，SimHash 存取需转换。"""
    return h - (1 << 64) if h >= (1 << 63) else h


def _unsigned64(v: int) -> int:
    return v + (1 << 64) if v < 0 else v


def _hash_vector(text: str, dim: int = 512) -> list[float]:
    """feature-hashing 文本向量：无需训练、跨批次空间稳定（增量质心的前提）。"""
    v = [0.0] * dim
    for gram in _char_ngrams(text, 3):
        h = int(hashlib.md5(gram.encode("utf-8")).hexdigest(), 16)
        idx = h % dim
        sign = 1.0 if (h >> 16) & 1 else -1.0
        v[idx] += sign
    norm = math.sqrt(sum(x * x for x in v)) or 1.0
    return [round(x / norm, 6) for x in v]


def cosine(a: list[float] | None, b: list[float] | None) -> float | None:
    if not a or not b or len(a) != len(b):
        return None
    dot = sum(x * y for x, y in zip(a, b))
    return round(max(0.0, min(1.0, dot)), 6)  # 输入已归一化


# 实体抽取（org 后缀 ≥2 字的用 2 字前缀；单字后缀（局/部/委/署）用 2 字前缀 + 功能词过滤；
# 不收单字"会"——"例行吹风会/座谈会"类会议词会污染实体冲突判定）
_ORG_RE = re.compile(
    r"([\u4e00-\u9fff]{2,10}(?:公司|集团|银行|大学|研究院|研究所|中心|协会|联合会|委员会|"
    r"工作室|事务所|办公室|交易所|出版社)"
    r"|[\u4e00-\u9fff]{2,10}(?:局|部|委|署))(?!的)")
# 截断/虚词噪声（"工信部等部""记者从有关部"这类不是机构名）
_ORG_JUNK_RE = re.compile(
    r"等|记者|有关|该|各|某|或|的|了|在|与|和|并|把|被|从|向|于|对|将|已|拟|据|称|部门")


def _clean_org(name: str) -> str | None:
    return None if _ORG_JUNK_RE.search(name) else name
_DOC_RE = re.compile(r"《([^》]{2,40})》")
_STOCK_RE = re.compile(r"\b\d{6}[.．]?(?:SH|SZ|HK|BJ)\b", re.I)


def extract_entities(text: str) -> set[str]:
    """机构名 / 文件名 / 证券代码（确定性启发式，供实体相似度与冲突检查）。"""
    out: set[str] = set()
    for m in _ORG_RE.finditer(text or ""):
        org = _clean_org(m.group(1))
        if org:
            out.add(org)
    for m in _DOC_RE.finditer(text or ""):
        out.add(f"《{m.group(1)}》")
    for m in _STOCK_RE.finditer(text or ""):
        out.add(m.group(0).upper())
    return out


_SECTOR_KEYWORDS = {
    "能源电力": ("电网", "电源", "储能", "光伏", "风电", "核电", "水电", "煤炭", "油气", "变压器", "充电", "电力"),
    "半导体电子": ("芯片", "半导体", "晶圆", "封装", "面板", "存储器", "光刻", "电子元件"),
    "计算机通信": ("软件", "云计算", "算力", "大模型", "人工智能", "5G", "6G", "通信", "数据中心", "服务器", "互联网"),
    "钢铁建材": ("钢铁", "钢材", "水泥", "玻璃", "铝材", "建材", "电解铝"),
    "化工化纤": ("化工", "化学制品", "涂料", "橡胶", "塑料", "化纤", "磷化工", "氟化工"),
    "汽车": ("汽车", "整车", "新能源车", "车企", "零部件", "车企"),
    "医药健康": ("医药", "药企", "疫苗", "医疗器械", "创新药", "医院"),
    "食品农业": ("食品", "农产品", "粮食", "种植", "养殖", "乳业", "种业"),
    "金融": ("银行", "证券", "基金", "保险", "期货", "信贷", "信托", "券商"),
    "房地产建筑": ("房地产", "房企", "地产", "建筑施工", "基建", "物业"),
    "交通运输": ("物流", "航运", "港口", "快递", "铁路", "航空", "公路"),
    "纺织服装": ("纺织", "服装", "面料", "鞋服"),
    "传媒文娱": ("传媒", "影视", "游戏", "出版", "广告", "视频平台"),
    "国防军工": ("军工", "国防", "航天", "兵器", "船舶"),
    "环保": ("环保", "污水", "固废", "垃圾处理", "碳排放", "环境治理"),
}


def extract_sectors(text: str) -> set[str]:
    t = text or ""
    out = set()
    for name, kws in _SECTOR_KEYWORDS.items():
        if any(k.lower() in t.lower() for k in kws):
            out.add(name)
    return out


def parse_ym(text: str) -> tuple[int, int] | None:
    for m in _YM_RE.finditer(text or ""):
        try:
            year, month = int(m.group(1)), int(m.group(2))
        except ValueError:
            continue
        if 1 <= month <= 12:
            return year, month
    return None


def _dice(a, b) -> float:
    a, b = set(a or ()), set(b or ())
    if not a and not b:
        return 0.0
    inter = len(a & b)
    return 2 * inter / (len(a) + len(b)) if (a or b) else 0.0


def _jaccard(a, b) -> float:
    a, b = set(a or ()), set(b or ())
    if not a and not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / union if union else 0.0


_ENT_STRIP_RE = re.compile(r"[《》\"'“”‘’（）()【】\[\]]")


def _entity_hit(x: str, y: str) -> bool:
    """实体包含式命中：处理《方案（2026—2030年）》vs《方案》、长机构名 vs 短机构名。"""
    if x == y:
        return True
    nx, ny = _ENT_STRIP_RE.sub("", x), _ENT_STRIP_RE.sub("", y)
    return (len(nx) >= 6 and nx in ny) or (len(ny) >= 6 and ny in nx)


def _entity_sim(a, b) -> float:
    """实体相似度：一侧抽不到实体时给中性值 0.5（媒体改写稿常省略机构名，
    按零重叠惩罚会把同事件误拆）。"""
    a, b = set(a or ()), set(b or ())
    if not a or not b:
        return 0.5
    hits = sum(1 for x in a if any(_entity_hit(x, y) for y in b))
    if not hits:
        return 0.0
    return hits / max(len(a), len(b))


def _entities_conflict(a, b) -> bool:
    """实体冲突（两边都有实体但无任何包含式命中）——只阻断规则直并，交灰区裁决。"""
    a, b = set(a or ()), set(b or ())
    if not a or not b:
        return False
    return not any(_entity_hit(x, y) for x in a for y in b)


def _time_sim(a: tuple[int, int] | None, b: tuple[int, int] | None) -> float:
    if a is None or b is None:
        return 0.5  # 无时间信息时给中性值，不奖不罚
    gap = abs(a[0] - b[0]) * 12 + abs(a[1] - b[1])
    if gap == 0:
        return 1.0
    if gap == 1:
        return 0.6
    if gap == 2:
        return 0.3
    return 0.1 if gap < 12 else 0.0


@dataclass
class ItemFeatures:
    url: str
    title: str
    site: str
    tier: str
    date: str
    summary: str
    text: str
    simhash: int
    vec: list[float]
    vec_kind: str
    entities: set[str] = field(default_factory=set)
    sectors: set[str] = field(default_factory=set)
    ym: tuple[int, int] | None = None


def prepare_item(raw: dict, embedder: "Embedder") -> ItemFeatures | None:
    """清洗 + 特征抽取。url/title 缺失的条目直接丢弃（无法追溯）。"""
    title = re.sub(r"\s+", " ", str(raw.get("title") or "")).strip()
    url = str(raw.get("url") or "").strip()
    if not title or not url.lower().startswith(("http://", "https://")):
        return None
    summary = re.sub(r"\s+", " ", str(raw.get("summary") or raw.get("snippet") or "")).strip()
    text = f"{title}。{summary}"
    vec, kind = embedder.embed(text)
    return ItemFeatures(
        url=url, title=title,
        site=str(raw.get("site") or raw.get("source") or url_domain(url)).strip(),
        tier=source_tier(url),
        date=str(raw.get("date") or "").strip(),
        summary=summary[:400],
        text=text,
        simhash=simhash64(text),
        vec=vec, vec_kind=kind,
        entities=extract_entities(text),
        sectors=extract_sectors(text),
        ym=parse_ym(raw.get("date") or text),
    )


# ---------------------------------------------------------------------------
# 加权相似度 + 硬约束（Phase 1 核心）
# ---------------------------------------------------------------------------

def score_pair(a: ItemFeatures, b: ItemFeatures,
               *, theta_low: float = THETA_LOW, theta_high: float = THETA_HIGH,
               ) -> tuple[float, dict]:
    """综合相似度 S 与分量明细。硬约束冲突时 S 封顶到 θ_low 以下（禁止合并）。"""
    parts: dict[str, float | None] = {}
    s_vec = cosine(a.vec, b.vec) if a.vec_kind == b.vec_kind else None
    s_lex = _dice(_char_ngrams(a.text, 2), _char_ngrams(b.text, 2))
    s_ent = _entity_sim(a.entities, b.entities)
    s_time = _time_sim(a.ym, b.ym)
    s_ind = _jaccard(a.sectors, b.sectors)
    parts.update(vec=s_vec, lex=round(s_lex, 4), ent=round(s_ent, 4),
                 time=s_time, ind=round(s_ind, 4))
    # 缺向量（向量空间不兼容）时按剩余权重归一化
    total_w = 0.0
    acc = 0.0
    for key, val in (("vec", s_vec), ("lex", s_lex), ("ent", s_ent),
                     ("time", s_time), ("ind", s_ind)):
        if val is None:
            continue
        acc += WEIGHTS[key] * val
        total_w += WEIGHTS[key]
    s = acc / total_w if total_w else 0.0
    # 约束：实体冲突只禁止"规则直并"（压入灰区交 LLM 裁决）；
    # 时间跨度超 12 个月是事实不可能，直接禁合并。
    conflicts = []
    if _entities_conflict(a.entities, b.entities):
        conflicts.append("实体无交集")
        s = min(s, theta_high - 0.01)
    if a.ym and b.ym and abs(a.ym[0] - b.ym[0]) * 12 + abs(a.ym[1] - b.ym[1]) >= 12:
        conflicts.append("时间跨度≥12个月")
        s = min(s, theta_low - 0.01)
    return round(s, 4), {"parts": parts, "conflicts": conflicts}


def decide_by_score(s: float, *, theta_low: float = THETA_LOW,
                    theta_high: float = THETA_HIGH) -> str:
    if s >= theta_high:
        return "merge"
    if s < theta_low:
        return "new"
    return "gray"


# ---------------------------------------------------------------------------
# 簇记忆存储（Phase 1：sqlite）
# ---------------------------------------------------------------------------

@dataclass
class Member:
    url: str
    title: str
    site: str
    tier: str
    date: str
    summary: str
    simhash: int
    vec: list[float]
    vec_kind: str
    added_at: str = ""


@dataclass
class Cluster:
    id: int
    title: str
    summary: str
    entities: set[str]
    sectors: set[str]
    seed_vec: list[float]
    centroid: list[float]
    vec_kind: str
    created_at: str
    updated_at: str
    status: str = "active"
    members: list[Member] = field(default_factory=list)
    related: set[int] = field(default_factory=set)

    def representative(self) -> ItemFeatures:
        """簇代表特征（用于与候选簇的相似度计算/LLM 裁决文本）。"""
        text = f"{self.title}。{self.summary}"
        ym = parse_ym(text)
        if ym is None:
            for m in self.members:  # 标题/概要无日期时回退成员发布时间
                ym = parse_ym(m.date or "")
                if ym:
                    break
        return ItemFeatures(
            url="", title=self.title, site="", tier="", date="", summary=self.summary,
            text=text, simhash=0, vec=self.centroid, vec_kind=self.vec_kind,
            entities=self.entities, sectors=self.sectors, ym=ym)


class ClusterStore:
    """sqlite 簇记忆：种子向量、成员、增量质心、决策记录、关联边。"""

    def __init__(self, path: str | None = None):
        self.path = path or default_db_path()
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        cur = self.conn.cursor()
        cur.executescript("""
        CREATE TABLE IF NOT EXISTS clusters(
          id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, summary TEXT,
          entities TEXT, sectors TEXT, seed_vec TEXT, centroid TEXT, vec_kind TEXT,
          created_at TEXT, updated_at TEXT, status TEXT DEFAULT 'active',
          heat REAL DEFAULT 0, trend TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS members(
          id INTEGER PRIMARY KEY AUTOINCREMENT, cluster_id INTEGER, url TEXT UNIQUE,
          title TEXT, site TEXT, tier TEXT, date TEXT, summary TEXT,
          simhash INTEGER, vec TEXT, vec_kind TEXT, added_at TEXT);
        CREATE TABLE IF NOT EXISTS edges(
          src INTEGER, dst INTEGER, kind TEXT, reason TEXT, created_at TEXT,
          PRIMARY KEY(src, dst));
        CREATE TABLE IF NOT EXISTS decisions(
          id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, item_url TEXT,
          action TEXT, cluster_id INTEGER, score REAL, method TEXT, reason TEXT);
        CREATE TABLE IF NOT EXISTS feedback(
          id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, cluster_id INTEGER,
          kind TEXT, note TEXT);
        """)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # -- 读取 ---------------------------------------------------------------

    def load_clusters(self, status: str | None = "active") -> list[Cluster]:
        cur = self.conn.execute(
            "SELECT * FROM clusters" + (" WHERE status=?" if status else ""),
            (status,) if status else ())
        out: list[Cluster] = []
        for row in cur.fetchall():
            c = Cluster(
                id=row["id"], title=row["title"] or "", summary=row["summary"] or "",
                entities=set(json.loads(row["entities"] or "[]")),
                sectors=set(json.loads(row["sectors"] or "[]")),
                seed_vec=json.loads(row["seed_vec"] or "[]"),
                centroid=json.loads(row["centroid"] or "[]"),
                vec_kind=row["vec_kind"] or "hash",
                created_at=row["created_at"] or "", updated_at=row["updated_at"] or "",
                status=row["status"] or "active")
            c.related = {r["dst"] for r in self.conn.execute(
                "SELECT dst FROM edges WHERE src=?", (c.id,)).fetchall()}
            for m in self.conn.execute(
                    "SELECT * FROM members WHERE cluster_id=? ORDER BY id", (c.id,)):
                c.members.append(Member(
                    url=m["url"], title=m["title"] or "", site=m["site"] or "",
                    tier=m["tier"] or "unknown", date=m["date"] or "",
                    summary=m["summary"] or "", simhash=m["simhash"] or 0,
                    vec=json.loads(m["vec"] or "[]"), vec_kind=m["vec_kind"] or "hash",
                    added_at=m["added_at"] or ""))
            out.append(c)
        return out

    def all_simhashes(self) -> dict[int, int]:
        rows = self.conn.execute("SELECT id, simhash FROM members").fetchall()
        return {_unsigned64(int(r["simhash"] or 0)): int(r["id"])
                for r in rows if r["simhash"]}

    def find_member_by_simhash(self, h: int) -> dict | None:
        row = self.conn.execute(
            "SELECT id, cluster_id, url, tier FROM members WHERE simhash=?",
            (_signed64(h),)).fetchone()
        return dict(row) if row else None

    def replace_member(self, member_id: int, feat: ItemFeatures, now: str) -> None:
        """重复新闻保留信源层级更高的一条：原地替换成员记录。"""
        self.conn.execute(
            "UPDATE members SET url=?,title=?,site=?,tier=?,date=?,summary=?,simhash=?,"
            "vec=?,vec_kind=?,added_at=? WHERE id=?",
            (feat.url, feat.title, feat.site, feat.tier, feat.date, feat.summary,
             _signed64(feat.simhash), json.dumps(feat.vec), feat.vec_kind, now, member_id))
        self.conn.commit()

    # -- 写入 ---------------------------------------------------------------

    def create_cluster(self, feat: ItemFeatures, now: str) -> Cluster:
        cur = self.conn.execute(
            "INSERT INTO clusters(title,summary,entities,sectors,seed_vec,centroid,vec_kind,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (feat.title, feat.summary, json.dumps(sorted(feat.entities), ensure_ascii=False),
             json.dumps(sorted(feat.sectors), ensure_ascii=False),
             json.dumps(feat.vec), json.dumps(feat.vec), feat.vec_kind, now, now))
        cid = int(cur.lastrowid)
        self.conn.commit()
        c = Cluster(id=cid, title=feat.title, summary=feat.summary,
                    entities=set(feat.entities), sectors=set(feat.sectors),
                    seed_vec=list(feat.vec), centroid=list(feat.vec),
                    vec_kind=feat.vec_kind, created_at=now, updated_at=now)
        self.add_member(cid, feat, now)
        c.members.append(Member(url=feat.url, title=feat.title, site=feat.site,
                                tier=feat.tier, date=feat.date, summary=feat.summary,
                                simhash=feat.simhash, vec=list(feat.vec),
                                vec_kind=feat.vec_kind, added_at=now))
        return c

    def add_member(self, cluster_id: int, feat: ItemFeatures, now: str) -> bool:
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO members(cluster_id,url,title,site,tier,date,summary,"
            "simhash,vec,vec_kind,added_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (cluster_id, feat.url, feat.title, feat.site, feat.tier, feat.date,
             feat.summary, _signed64(feat.simhash), json.dumps(feat.vec),
             feat.vec_kind, now))
        self.conn.commit()
        return cur.rowcount > 0

    def update_cluster(self, cluster: Cluster) -> None:
        self.conn.execute(
            "UPDATE clusters SET title=?,summary=?,entities=?,sectors=?,centroid=?,"
            "vec_kind=?,updated_at=?,status=?,heat=?,trend=? WHERE id=?",
            (cluster.title, cluster.summary,
             json.dumps(sorted(cluster.entities), ensure_ascii=False),
             json.dumps(sorted(cluster.sectors), ensure_ascii=False),
             json.dumps(cluster.centroid), cluster.vec_kind, cluster.updated_at,
             cluster.status, float(getattr(cluster, "heat", 0.0) or 0.0),
             str(getattr(cluster, "trend", "") or ""), cluster.id))
        self.conn.commit()

    def set_heat(self, cluster_id: int, heat: float, trend: str) -> None:
        self.conn.execute("UPDATE clusters SET heat=?, trend=? WHERE id=?",
                          (float(heat), trend, cluster_id))
        self.conn.commit()

    def add_edge(self, src: int, dst: int, kind: str, reason: str, now: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO edges(src,dst,kind,reason,created_at) VALUES(?,?,?,?,?)",
            (src, dst, kind, reason, now))
        self.conn.commit()

    def record_decision(self, item_url: str, action: str, cluster_id: int | None,
                        score: float, method: str, reason: str, now: str) -> None:
        self.conn.execute(
            "INSERT INTO decisions(ts,item_url,action,cluster_id,score,method,reason) "
            "VALUES(?,?,?,?,?,?,?)",
            (now, item_url, action, cluster_id, float(score), method, reason))
        self.conn.commit()

    def get_cluster(self, cid: int) -> Cluster | None:
        for c in self.load_clusters(status=None):
            if c.id == cid:
                return c
        return None

    def list_decisions(self, cluster_id: int) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM decisions WHERE cluster_id=? ORDER BY id", (cluster_id,)).fetchall()
        return [dict(r) for r in rows]

    # -- 管理操作（UI 簇管理页） ----------------------------------------------

    CLUSTER_STATUSES = ("active", "review", "archived")
    FEEDBACK_KINDS = ("useful", "should_split", "should_merge")

    def set_status(self, cluster_id: int, status: str) -> None:
        if status not in self.CLUSTER_STATUSES:
            raise ValueError(f"非法状态：{status}（可选 {self.CLUSTER_STATUSES}）")
        cur = self.conn.execute("UPDATE clusters SET status=? WHERE id=?",
                                (status, cluster_id))
        self.conn.commit()
        if cur.rowcount == 0:
            raise KeyError(f"事件簇 {cluster_id} 不存在")

    def delete_cluster(self, cluster_id: int) -> bool:
        """删除簇及其成员与关联边；决策/反馈记录保留作审计。"""
        cur = self.conn.execute("DELETE FROM clusters WHERE id=?", (cluster_id,))
        self.conn.execute("DELETE FROM members WHERE cluster_id=?", (cluster_id,))
        self.conn.execute("DELETE FROM edges WHERE src=? OR dst=?",
                          (cluster_id, cluster_id))
        self.conn.commit()
        return cur.rowcount > 0

    def add_feedback(self, cluster_id: int, kind: str, note: str, now: str) -> None:
        if kind not in self.FEEDBACK_KINDS:
            raise ValueError(f"非法反馈类型：{kind}（可选 {self.FEEDBACK_KINDS}）")
        if self.get_cluster(cluster_id) is None:
            raise KeyError(f"事件簇 {cluster_id} 不存在")
        self.conn.execute(
            "INSERT INTO feedback(ts,cluster_id,kind,note) VALUES(?,?,?,?)",
            (now, cluster_id, kind, (note or "")[:500]))
        self.conn.commit()

    def list_feedback(self, cluster_id: int | None = None) -> list[dict]:
        if cluster_id is None:
            rows = self.conn.execute("SELECT * FROM feedback ORDER BY id").fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM feedback WHERE cluster_id=? ORDER BY id",
                (cluster_id,)).fetchall()
        return [dict(r) for r in rows]

    def reset(self) -> None:
        self.conn.executescript(
            "DELETE FROM members; DELETE FROM clusters; DELETE FROM edges; DELETE FROM decisions;")
        self.conn.commit()


# ---------------------------------------------------------------------------
# 灰区 LLM 裁决（Phase 2：same / related / different 三分类）
# ---------------------------------------------------------------------------

ARBITER_PROMPT = """你是新闻事件聚类裁决员。判断两条事件线索是否指向**同一现实事件**。

判定三分类：
- same：同一事件（主体、核心动作、时间一致；同一事件的不同媒体报道/转载算 same）
- related：相关但**不是**同一事件（同一主体的不同动作、同一政策的不同批次、同主题不同地区/不同企业）
- different：无关事件

裁决纪律：
1. **时间的使用规则**：只有**双方都给出了明确时间、且相差超过 1 个月**时，才能以时间为由判
   related/different。一方显示"未识别"只表示输入未含日期，**不代表时间冲突**，严禁以
   "时间锚点冲突/相差超1个月"为由判 different。同一新闻事件的不同媒体报道通常发生在
   同一两天内，时间措辞不同不算冲突。
2. 核心主体或文件名/项目名不同 → related 或 different；**禁止**仅因主题相似判 same。
3. **同一事件的不同媒体报道判 same**：标题措辞不同，但核心事实/数字/主体动作一致
   （如同一投票结果的两种表述、同一官员同一表态的两种报道），判 same；评论/分析文章
   （无新事实）与新闻报道判 related 或 different。
4. 数字/金额/规模明显不同且无解释 → 倾向 related 或 different。
5. **不确定时判 different**（宁拆不误并：错误合并会污染簇记忆与下游报告，错误拆分只多一个簇）。
6. 不要被相同媒体风格或相同关键词迷惑，逐项核对主体、动作、时间、数字。

只输出 JSON，不要任何其他文字：
{{"verdict": "same|related|different", "confidence": "高|中|低", "reason": "一句话依据（中文）"}}

【事件线索 A（已有簇代表）】
{cluster_text}

【事件线索 B（新输入条目）】
{item_text}
"""

_VALID_VERDICTS = {"same", "related", "different"}


class GrayZoneArbiter:
    """灰区 LLM 裁决器。LLM 不可用/输出非法时按 different 处理（fail-closed）。"""

    def __init__(self, api_key: str | None = None, base_url: str | None = None,
                 model: str | None = None):
        self.api_key = api_key
        self.base_url = base_url
        self.model = model

    def _cluster_text(self, cluster: Cluster) -> str:
        sources = sorted({m.site or url_domain(m.url) for m in cluster.members})
        ym = cluster.representative().ym  # 标题无日期时回退成员发布时间
        time_text = f"{ym[0]}年{ym[1]}月" if ym else "未识别（输入未含日期，不代表时间冲突）"
        return (f"标题：{cluster.title}\n概要：{cluster.summary}\n"
                f"实体：{'、'.join(sorted(cluster.entities)) or '无'}\n"
                f"时间：{time_text}\n"
                f"成员来源：{('、'.join(sources)) or '无'}（{len(cluster.members)} 条）")

    def _item_text(self, feat: ItemFeatures) -> str:
        time_text = f"{feat.ym[0]}年{feat.ym[1]}月" if feat.ym else "未识别（输入未含日期，不代表时间冲突）"
        return (f"标题：{feat.title}\n概要：{feat.summary}\n"
                f"实体：{'、'.join(sorted(feat.entities)) or '无'}\n"
                f"时间：{time_text}\n来源：{feat.site or url_domain(feat.url)}")

    def judge(self, cluster: Cluster, feat: ItemFeatures) -> dict:
        """返回 {"verdict","confidence","reason","ok"}。ok=False 表示 LLM 不可用已降级。"""
        from report_llm_client import generate_json

        prompt = (ARBITER_PROMPT
                  .replace("{cluster_text}", self._cluster_text(cluster))
                  .replace("{item_text}", self._item_text(feat)))
        try:
            data = generate_json(prompt, api_key=self.api_key, base_url=self.base_url,
                                 model=self.model, temperature=0.0,
                                 max_tokens=400, num_predict=600)
        except Exception as e:  # noqa: BLE001 - 裁决失败按 different 降级
            logger.warning("灰区裁决失败，按 different 处理：%s", e)
            return {"verdict": "different", "confidence": "低", "ok": False,
                    "reason": f"裁决服务不可用：{e}"}
        verdict = str((data or {}).get("verdict") or "").strip().lower()
        if verdict not in _VALID_VERDICTS:
            return {"verdict": "different", "confidence": "低", "ok": False,
                    "reason": f"裁决输出非法（{verdict!r}），按 different 降级"}
        return {"verdict": verdict,
                "confidence": str((data or {}).get("confidence") or "中"),
                "reason": str((data or {}).get("reason") or ""),
                "ok": True}


# ---------------------------------------------------------------------------
# 聚类主流程（Phase 1+2 串接）
# ---------------------------------------------------------------------------

def _now_str() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _update_centroid(cluster: Cluster) -> None:
    vecs = [m.vec for m in cluster.members if m.vec and m.vec_kind == cluster.vec_kind]
    if not vecs:
        return
    n = len(vecs)
    centroid = [round(sum(v[i] for v in vecs) / n, 6) for i in range(len(vecs[0]))]
    cluster.centroid = centroid


def _drift_check(cluster: Cluster, floor: float = SEED_DRIFT_FLOOR) -> float:
    """增量质心漂移检查：返回质心与种子向量的相似度，低于下限标记 review。"""
    sim = cosine(cluster.seed_vec, cluster.centroid) or 0.0
    if sim < floor and cluster.status == "active":
        cluster.status = "review"
        logger.warning("簇 %d 质心漂移（%.3f < %.2f），标记 review", cluster.id, sim, floor)
    return sim


def _merge(cluster: Cluster, feat: ItemFeatures, now: str,
           score: float, method: str, reason: str) -> dict:
    note = reason
    if any(m.url == feat.url for m in cluster.members):
        return {"action": "duplicate", "cluster_id": cluster.id, "score": score,
                "method": method, "reason": "URL 已在簇内"}
    cluster.members.append(Member(
        url=feat.url, title=feat.title, site=feat.site, tier=feat.tier,
        date=feat.date, summary=feat.summary, simhash=feat.simhash,
        vec=list(feat.vec), vec_kind=feat.vec_kind, added_at=now))
    cluster.entities |= feat.entities
    cluster.sectors |= feat.sectors
    _update_centroid(cluster)
    drift = _drift_check(cluster)
    cluster.updated_at = now
    note += f"；质心-种子相似度 {drift:.3f}"
    return {"action": "merge", "cluster_id": cluster.id, "score": score,
            "method": method, "reason": note}


def ingest(items: list[dict], store: ClusterStore, *, embedder: "Embedder | None" = None,
           arbiter: GrayZoneArbiter | None = None,
           theta_high: float = THETA_HIGH, theta_low: float = THETA_LOW,
           embedder_force_hash: bool = False) -> list[dict]:
    """把一批新闻条目摄入簇记忆，返回逐条决策记录。"""
    embedder = embedder or Embedder(force_hash=embedder_force_hash)
    clusters = store.load_clusters(status="active")
    simhashes = store.all_simhashes()
    decisions: list[dict] = []
    for raw in items:
        now = _now_str()
        feat = prepare_item(raw, embedder)
        if feat is None:
            decisions.append({"action": "skipped", "reason": "缺少 title/url",
                              "url": str(raw.get("url") or ""), "score": 0.0,
                              "method": "rule"})
            continue
        # 1) 转轮去重：与全体成员的 SimHash 比对；重复时保留信源层级更高的一条
        dup_mid = next((mid for h, mid in simhashes.items()
                        if hamming(feat.simhash, h) <= HAMMING_DUP), None)
        if dup_mid is not None:
            note = f"与成员 #{dup_mid} 汉明距离≤{HAMMING_DUP}"
            existing = store.find_member_by_simhash(
                next(h for h, mid in simhashes.items() if hamming(feat.simhash, h) <= HAMMING_DUP))
            rank = {"official": 2, "trusted": 1, "unknown": 0}
            if existing and rank.get(feat.tier, 0) > rank.get(existing.get("tier") or "unknown", 0):
                store.replace_member(existing["id"], feat, now)
                store.record_decision(feat.url, "duplicate", existing["cluster_id"], 0.0,
                                      "simhash", note + "；新条目信源层级更高，已替换保留", now)
                decisions.append({"action": "duplicate", "url": feat.url, "score": 0.0,
                                  "method": "simhash",
                                  "reason": note + "（信源层级更高，已替换保留）"})
                continue
            store.record_decision(feat.url, "duplicate", None, 0.0, "simhash", note, now)
            decisions.append({"action": "duplicate", "url": feat.url, "score": 0.0,
                              "method": "simhash", "reason": note})
            continue
        # 2) 多路候选召回：廉价预筛（词汇/实体重叠）取 top-K
        cand: list[tuple[float, Cluster]] = []
        for c in clusters:
            rep = c.representative()
            prescore = max(_dice(_char_ngrams(feat.text, 2), _char_ngrams(rep.text, 2)),
                           _jaccard(feat.entities, rep.entities))
            if prescore >= 0.15:
                cand.append((prescore, c))
        cand.sort(key=lambda t: t[0], reverse=True)
        candidates = [c for _, c in cand[:TOPK]]
        # 3) 加权相似度
        best: tuple[float, Cluster] | None = None
        best_detail: dict = {}
        for c in candidates:
            s, detail = score_pair(feat, c.representative(),
                                   theta_low=theta_low, theta_high=theta_high)
            if best is None or s > best[0]:
                best, best_detail = (s, c), detail
        action = decide_by_score(best[0], theta_low=theta_low, theta_high=theta_high) \
            if best else "new"
        # 4) 决策（灰区走 LLM 三分类）
        if best and action == "gray" and arbiter is not None:
            verdict = arbiter.judge(best[1], feat)
            method = "llm" if verdict.get("ok") else "llm_fallback"
            if not verdict.get("ok"):
                action = "new"  # 裁决不可用/输出非法 → 宁拆不误并
            elif verdict["verdict"] == "same":
                action = "merge"
            elif verdict["verdict"] == "related":
                action = "related"
            else:
                action = "new"
            reason = verdict.get("reason", "")
        else:
            method = "rule"
            reason = "；".join(best_detail.get("conflicts") or [])
            if best:
                reason = f"S={best[0]}（{json.dumps(best_detail.get('parts'), ensure_ascii=False)}）{reason}"
        # 5) 落库
        if best and action == "merge":
            rec = _merge(best[1], feat, now, best[0], method, reason)
            store.add_member(best[1].id, feat, now)
            store.update_cluster(best[1])
            store.record_decision(feat.url, "merge", best[1].id, best[0], method, reason, now)
        elif best and action == "related":
            new_c = store.create_cluster(feat, now)
            clusters.append(new_c)
            store.add_edge(best[1].id, new_c.id, "related", reason, now)
            store.record_decision(feat.url, "related", new_c.id, best[0], method, reason, now)
            rec = {"action": "related", "cluster_id": new_c.id, "score": best[0],
                   "method": method, "reason": f"与簇 {best[1].id} 建立关联边：{reason}"}
        else:
            new_c = store.create_cluster(feat, now)
            clusters.append(new_c)
            store.record_decision(feat.url, "new", new_c.id, best[0] if best else 0.0,
                                  method, reason or "无候选簇", now)
            rec = {"action": "new", "cluster_id": new_c.id,
                   "score": best[0] if best else 0.0, "method": method, "reason": reason}
        # 摄入后把成员指纹并入内存去重表
        simhashes[feat.simhash] = new_c.id if action in ("new", "related") else best[1].id
        decisions.append({"url": feat.url, **rec})
    # 热度刷新（触及的簇 + 全部活跃簇轻量重算）
    refresh_heat(store)
    return decisions


# ---------------------------------------------------------------------------
# 热度与趋势（Phase 3）
# ---------------------------------------------------------------------------

def _parse_ts(text: str) -> datetime | None:
    t = (text or "").strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(t[:len(fmt) + 2].strip(), fmt)
        except ValueError:
            continue
    m = re.search(r"(20\d{2})年(\d{1,2})月(\d{1,2})日", t)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass
    m = _YM_RE.search(t)
    if m:
        try:
            return datetime(int(m.group(1)), int(m.group(2)), 1)
        except ValueError:
            return None
    return None


def cluster_heat(cluster: Cluster, now: datetime | None = None) -> tuple[float, str]:
    """Heat = (1+lnΣ来源权重) × 多样性 × 广度 × 传播速度 × 时间衰减；趋势分四档。

    广度 = 1-exp(-成员数/2)：成员 1/2/3/5 → 0.39/0.63/0.78/0.92，
    防止单成员聚合页靠新鲜度压过多方证实的正式事件簇。
    """
    now = now or datetime.now()
    if not cluster.members:
        return 0.0, "长尾"
    weight = sum(TIER_WEIGHT.get(m.tier, 0.25) for m in cluster.members)
    sites = {m.site or url_domain(m.url) for m in cluster.members}
    diversity = min(2.0, 1.0 + 0.25 * max(0, len(sites) - 1))
    times = [t for t in (_parse_ts(m.date or m.added_at) for m in cluster.members) if t]
    total = len(cluster.members)
    breadth = 1.0 - math.exp(-total / 2.0)
    recent3 = sum(1 for t in times if (now - t).days <= 3)
    speed = 1.0 + min(1.0, recent3 / max(1, total))
    newest = max(times) if times else None
    decay = math.exp(-HEAT_DECAY_LAMBDA * (now - newest).days) if newest else 0.5
    heat = round((1.0 + math.log1p(weight)) * diversity * breadth * speed * decay, 4)
    last7 = sum(1 for t in times if (now - t).days <= 7)
    prev7 = sum(1 for t in times if 7 < (now - t).days <= 14)
    age_newest = (now - newest).days if newest else 999
    if age_newest >= 14:
        trend = "长尾"
    elif last7 > prev7 and last7 > 0:
        trend = "上升"
    elif prev7 > 0 and last7 < prev7 * 0.6:
        trend = "回落"
    else:
        trend = "持续"
    return heat, trend


def refresh_heat(store: ClusterStore) -> None:
    for c in store.load_clusters(status="active"):
        heat, trend = cluster_heat(c)
        store.set_heat(c.id, heat, trend)


# ---------------------------------------------------------------------------
# 文本向量（DashScope embedding，可选；失败/未配置回退 hashing）
# ---------------------------------------------------------------------------

class Embedder:
    """优先 DashScope text-embedding；首个请求失败即永久回退 hashing（避免反复超时）。"""

    def __init__(self, api_key: str | None = None, base_url: str | None = None,
                 model: str | None = None, force_hash: bool = False):
        self.api_key = (api_key or os.environ.get("QWEN_API_KEY")
                        or os.environ.get("OPENAI_API_KEY") or "").strip()
        base = (base_url or os.environ.get("QWEN_BASE_URL")
                or os.environ.get("OPENAI_BASE_URL")
                or "https://dashscope.aliyuncs.com/compatible-mode/v1").strip()
        try:
            from urllib.parse import urlparse
            u = urlparse(base)
            origin = f"{u.scheme}://{u.netloc}" if u.scheme and u.netloc else ""
        except ValueError:
            origin = ""
        self.endpoint = (f"{origin}/compatible-mode/v1/embeddings"
                         if origin and "/compatible-mode" not in base
                         else (base.rstrip("/") + "/embeddings" if base else ""))
        self.model = (model or os.environ.get("REPORT_EMBED_MODEL")
                      or "text-embedding-v3").strip()
        self.force_hash = force_hash or not self.api_key or not self.endpoint
        self.kind: str | None = "hash" if self.force_hash else None
        self._cache: dict[str, list[float]] = {}

    def _api_embed(self, text: str) -> list[float]:
        import requests
        resp = requests.post(
            self.endpoint,
            headers={"Authorization": f"Bearer {self.api_key}"},
            json={"model": self.model, "input": [text[:2048]]},
            timeout=20)
        resp.raise_for_status()
        data = resp.json()
        return [round(float(x), 6) for x in data["data"][0]["embedding"]]

    def embed(self, text: str) -> tuple[list[float], str]:
        key = hashlib.sha1(text.encode("utf-8")).hexdigest()
        if self.kind == "hash":
            return _hash_vector(text), "hash"
        cached = self._cache.get(key)
        if cached is not None:
            return cached, "api"
        try:
            vec = self._api_embed(text)
            self.kind = "api"
            self._cache[key] = vec
            return vec, "api"
        except Exception as e:  # noqa: BLE001 - 一次失败即降级 hashing
            logger.warning("embedding 不可用（%s），回退本地 hashing 向量", e)
            self.kind = "hash"
            self.force_hash = True
            return _hash_vector(text), "hash"


# ---------------------------------------------------------------------------
# 事件簇对象导出（对接报告管线 / zstp_app）
# ---------------------------------------------------------------------------

def cluster_object(cluster: Cluster, store: ClusterStore | None = None,
                   now: datetime | None = None) -> dict:
    """业务输出契约：事件簇对象（供报告生成与商机挖掘）。"""
    heat, trend = cluster_heat(cluster, now)
    official = [m for m in cluster.members if m.tier == "official"]
    obj = {
        "cluster_id": cluster.id,
        "title": cluster.title,
        "summary": cluster.summary,
        "entities": sorted(cluster.entities),
        "industries": sorted(cluster.sectors),
        "size": len(cluster.members),
        "official_members": [
            {"title": m.title, "url": m.url, "site": m.site, "date": m.date}
            for m in official],
        "members": [
            {"title": m.title, "url": m.url, "site": m.site, "date": m.date,
             "tier": m.tier, "summary": m.summary}
            for m in cluster.members],
        "related_ids": sorted(cluster.related),
        "heat": heat,
        "trend": trend,
        "status": cluster.status,
        "created_at": cluster.created_at,
        "updated_at": cluster.updated_at,
    }
    if store is not None:
        obj["decisions"] = store.list_decisions(cluster.id)[-20:]
    return obj


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _load_jsonl(path: str) -> list[dict]:
    items = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    items.append(json.loads(line))
                except ValueError:
                    logger.warning("跳过非法 JSON 行：%s", line[:60])
    return items


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    parser = argparse.ArgumentParser(description="事件在线聚类（事件簇归并层）")
    parser.add_argument("--input", help="新闻 JSONL 文件（title/url/summary/date/site）")
    parser.add_argument("--db", default=None, help="簇记忆 sqlite 路径（默认 ~/.zstp/event_clusters.sqlite）")
    parser.add_argument("--list", action="store_true", help="列出全部活跃簇")
    parser.add_argument("--dump", type=int, default=None, metavar="ID", help="导出事件簇对象 JSON")
    parser.add_argument("--no-llm", action="store_true", help="灰区不做 LLM 裁决（按规则阈值处理）")
    parser.add_argument("--theta-high", type=float, default=THETA_HIGH)
    parser.add_argument("--theta-low", type=float, default=THETA_LOW)
    parser.add_argument("--reset", action="store_true", help="清空簇记忆（慎用）")
    parser.add_argument("--json", action="store_true", help="决策记录以 JSON 输出")
    args = parser.parse_args()

    store = ClusterStore(args.db)
    if args.reset:
        store.reset()
        print("簇记忆已清空。")
        if not args.input:
            return
    if args.list:
        refresh_heat(store)
        clusters = store.load_clusters(status="active")
        for c in clusters:
            heat, trend = cluster_heat(c)
            print(f"[{c.id}] {c.title[:36]}｜成员 {len(c.members)}｜热度 {heat:.3f}｜{trend}"
                  f"｜状态 {c.status}｜更新 {c.updated_at}")
        return
    if args.dump is not None:
        c = store.get_cluster(args.dump)
        if c is None:
            print(f"簇 {args.dump} 不存在")
            raise SystemExit(1)
        print(json.dumps(cluster_object(c, store), ensure_ascii=False, indent=1))
        return
    if not args.input:
        parser.print_help()
        return

    arbiter = None if args.no_llm else GrayZoneArbiter()
    decisions = ingest(_load_jsonl(args.input), store, arbiter=arbiter,
                       theta_high=args.theta_high, theta_low=args.theta_low)
    if args.json:
        print(json.dumps(decisions, ensure_ascii=False, indent=1))
    else:
        for d in decisions:
            print(f"{d.get('action','?'):10s} 簇={d.get('cluster_id')} "
                  f"S={d.get('score', 0):.3f} [{d.get('method')}] "
                  f"{(d.get('url') or '')[:60]} {d.get('reason', '')[:60]}")


if __name__ == "__main__":
    main()
