"""事件聚类离线测试：去重/特征/相似度/决策/灰区裁决/簇记忆/热度。"""

from __future__ import annotations

import json

import pytest

import event_cluster as ec
from event_cluster import (
    ClusterStore,
    Embedder,
    GrayZoneArbiter,
    ItemFeatures,
    cluster_heat,
    cluster_object,
    decide_by_score,
    extract_entities,
    extract_sectors,
    hamming,
    ingest,
    parse_ym,
    prepare_item,
    score_pair,
    simhash64,
)


@pytest.fixture()
def store(tmp_path):
    s = ClusterStore(str(tmp_path / "clusters.sqlite"))
    yield s
    s.close()


@pytest.fixture()
def embedder():
    return Embedder(force_hash=True)


def _item(title, url="https://www.news.cn/a.htm", summary="", date="2026年9月10日",
          site="新华社"):
    return {"title": title, "url": url, "summary": summary, "date": date, "site": site}


# -- 特征 -------------------------------------------------------------------

def test_prepare_item_requires_url_title(embedder):
    assert prepare_item({"title": "只有标题"}, embedder) is None
    assert prepare_item({"url": "https://x.com/a"}, embedder) is None
    feat = prepare_item(_item("国家能源局发布《新型储能行动方案》", summary="涉及 600131.SH"),
                        embedder)
    assert feat.tier == "trusted" and feat.ym == (2026, 9)
    assert feat.vec_kind == "hash" and len(feat.vec) == 512


def test_simhash_and_hamming():
    a = simhash64("国家能源局发布新型储能规模化建设行动方案，明确2030年目标")
    b = simhash64("国家能源局发布新型储能规模化建设行动方案，明确2030年目标！")
    c = simhash64("某餐饮品牌关闭一百家门店并裁员，亏损扩大")
    assert hamming(a, b) <= 3
    assert hamming(a, c) > 10


def test_extract_entities_and_sectors():
    ent = extract_entities("国家能源局与国家发展改革委联合印发《行动方案》，涉及 600131.SH 与华特气体股份有限公司")
    assert any("国家能源局" in e for e in ent)
    assert "《行动方案》" in ent
    assert any(e.endswith(".SH") for e in ent)
    assert "能源电力" in extract_sectors("光伏与储能产业受益")
    assert "金融" in extract_sectors("银行与保险板块")
    assert extract_sectors("今天的天气不错") == set()


def test_parse_ym():
    assert parse_ym("2026年9月10日报道") == (2026, 9)
    assert parse_ym("2026-10-30") == (2026, 10)
    assert parse_ym("无日期") is None


# -- 相似度与决策 -----------------------------------------------------------

def _feat(text, ym=(2026, 9), entities={"国家能源局"}, sectors={"能源电力"},
          vec=None, kind="hash", url="https://www.news.cn/a.htm"):
    return ItemFeatures(
        url=url, title=text, site="新华社", tier="trusted", date="",
        summary="", text=text, simhash=simhash64(text),
        vec=vec if vec is not None else ec._hash_vector(text), vec_kind=kind,
        entities=set(entities), sectors=set(sectors), ym=ym)


def test_score_pair_identical_is_high():
    s, detail = score_pair(_feat("国家能源局印发新型储能行动方案"), _feat("国家能源局印发新型储能行动方案"))
    assert s >= ec.THETA_HIGH and not detail["conflicts"]


def test_score_pair_entity_conflict_forces_gray_not_merge():
    a = _feat("国家能源局印发新型储能行动方案，储能行业迎来政策利好")
    b = _feat("国家能源局印发新型储能行动方案，储能行业迎来政策利好",
              entities={"某餐饮品牌"}, sectors={"食品农业"})
    s, detail = score_pair(a, b)
    # 实体冲突：禁止规则直并，但压入灰区交 LLM 裁决（不再直接新建）
    assert s < ec.THETA_HIGH and "实体无交集" in detail["conflicts"]
    assert decide_by_score(s) == "gray"


def test_entity_sim_neutral_when_one_side_empty():
    # 媒体改写稿常省略机构名：一侧抽不到实体不应按零重叠惩罚
    assert ec._entity_sim({"国家能源局"}, set()) == 0.5
    assert ec._entity_sim(set(), {"国家能源局"}) == 0.5
    assert ec._entities_conflict({"国家能源局"}, set()) is False
    # 包含式命中：《方案（2026—2030年）》 vs 《方案》
    assert ec._entity_hit("《新型储能规模化建设行动方案（2026—2030年）》",
                          "《新型储能规模化建设行动方案》") is True


def test_score_pair_time_gap_caps_merge():
    a = _feat("国家能源局印发新型储能行动方案", ym=(2026, 9))
    b = _feat("国家能源局印发新型储能行动方案", ym=(2024, 9))
    s, detail = score_pair(a, b)
    assert s < ec.THETA_LOW and "时间跨度" in detail["conflicts"][0]


def test_score_pair_vec_kind_mismatch_renormalizes():
    a = _feat("国家能源局印发新型储能行动方案")
    b = _feat("国家能源局印发新型储能行动方案", vec=ec._hash_vector("国家能源局印发新型储能行动方案"),
              kind="api")
    s, detail = score_pair(a, b)
    assert detail["parts"]["vec"] is None and s > 0.5  # 其余分量仍很高


def test_decide_by_score_thresholds():
    assert decide_by_score(0.9) == "merge"
    assert decide_by_score(0.6) == "gray"
    assert decide_by_score(0.3) == "new"


# -- 摄入流水线 ---------------------------------------------------------------

_A = "国家能源局发布《新型储能规模化建设行动方案》，提出2030年新型储能装机达到3亿千瓦"
_B = "国家能源局印发《新型储能规模化建设行动方案》，明确到2030年新型储能装机3亿千瓦目标"
_C = "某餐饮品牌宣布关闭一百家门店并裁员五千人，公司表示将聚焦主业收缩战线"


def test_ingest_merge_new_duplicate(store, embedder):
    decisions = ingest([_item(_A, url="https://www.news.cn/1.htm"), _item(_B, url="https://www.news.cn/2.htm")],
                       store, embedder=embedder)
    assert [d["action"] for d in decisions] == ["new", "merge"]
    clusters = store.load_clusters()
    assert len(clusters) == 1 and clusters[0].id == decisions[1]["cluster_id"]
    # 完全重复（近重复指纹）→ duplicate
    d2 = ingest([_item(_A, url="https://www.news.cn/3.htm")], store, embedder=embedder)
    assert d2[0]["action"] == "duplicate"


def test_ingest_unrelated_creates_new_cluster(store, embedder):
    ingest([_item(_A)], store, embedder=embedder)
    decisions = ingest([_item(_C, url="https://www.news.cn/9.htm", site="财经媒体")],
                       store, embedder=embedder)
    assert decisions[0]["action"] == "new"
    assert len(store.load_clusters()) == 2


class _FakeArbiter:
    def __init__(self, verdict="related", ok=True):
        self.verdict, self.ok = verdict, ok
        self.calls = []

    def judge(self, cluster, feat):
        self.calls.append((cluster.id, feat.url))
        reason = "同主体不同动作" if self.verdict == "related" else "裁决依据"
        return {"verdict": self.verdict, "confidence": "中", "reason": reason, "ok": self.ok}


def test_ingest_gray_related_creates_edge(store, embedder):
    ingest([_item(_A)], store, embedder=embedder)
    fake = _FakeArbiter("related")
    # 抬高阈值把相似条目推进灰区
    decisions = ingest([_item(_B, url="https://www.news.cn/2.htm")], store,
                       embedder=embedder, arbiter=fake, theta_high=0.99, theta_low=0.5)
    assert decisions[0]["action"] == "related" and decisions[0]["method"] == "llm"
    clusters = store.load_clusters()
    assert len(clusters) == 2
    first = next(c for c in clusters if c.id == 1)
    assert first.related == {2}  # 关联边：只建边，不并簇


def test_ingest_gray_same_merges(store, embedder):
    ingest([_item(_A)], store, embedder=embedder)
    fake = _FakeArbiter("same")
    decisions = ingest([_item(_B, url="https://www.news.cn/2.htm")], store,
                       embedder=embedder, arbiter=fake, theta_high=0.99, theta_low=0.5)
    assert decisions[0]["action"] == "merge"
    assert len(store.load_clusters()) == 1


def test_ingest_gray_failure_falls_back_to_different(store, embedder):
    ingest([_item(_A)], store, embedder=embedder)
    fake = _FakeArbiter("same", ok=False)  # 服务不可用 → 即使判 same 也降级 different
    decisions = ingest([_item(_B, url="https://www.news.cn/2.htm")], store,
                       embedder=embedder, arbiter=fake, theta_high=0.99, theta_low=0.5)
    assert decisions[0]["action"] == "new" and decisions[0]["method"] == "llm_fallback"
    assert len(store.load_clusters()) == 2


def test_ingest_skips_invalid_items(store, embedder):
    decisions = ingest([{"title": "无链接"}, {"url": "https://x.com/a"}], store, embedder=embedder)
    assert all(d["action"] == "skipped" for d in decisions)


def test_duplicate_keeps_higher_tier(store, embedder):
    # 先摄入 unknown 来源，再摄入同一新闻的官方转载 → 成员被替换为官方
    ingest([_item(_A + "，据行业消息", url="https://blog.example.com/x.htm",
                  site="行业博客", date="2026年9月10日")], store, embedder=embedder)
    assert store.load_clusters()[0].members[0].tier == "unknown"
    d = ingest([_item(_A + "，据行业消息", url="https://www.nea.gov.cn/p.htm",
                      site="国家能源局", date="2026年9月10日")], store, embedder=embedder)
    assert d[0]["action"] == "duplicate" and "已替换保留" in d[0]["reason"]
    members = store.load_clusters()[0].members
    assert len(members) == 1 and members[0].tier == "official"


# -- 簇记忆 -------------------------------------------------------------------

def test_store_roundtrip(store, embedder):
    ingest([_item(_A)], store, embedder=embedder)
    c0 = store.load_clusters()[0]
    assert c0.seed_vec == c0.centroid  # 单成员簇：种子向量 == 质心
    ingest([_item(_B, url="https://www.news.cn/2.htm")], store, embedder=embedder)
    c = store.get_cluster(c0.id)
    assert len(c.members) == 2 and c.entities and c.centroid != c.seed_vec
    assert store.list_decisions(c.id)[0]["action"] == "new"
    assert store.list_decisions(c.id)[-1]["action"] == "merge"
    obj = cluster_object(c, store)
    assert obj["cluster_id"] == c.id and obj["size"] == 2
    assert {"title", "members", "official_members", "related_ids",
            "heat", "trend", "status"} <= set(obj)


def test_seed_drift_marks_review(store, embedder):
    decisions = ingest([_item(_A)], store, embedder=embedder)
    cid = decisions[0]["cluster_id"]
    c = store.get_cluster(cid)
    c.centroid = [0.0] * len(c.seed_vec)  # 人为制造质心漂移
    drift = ec._drift_check(c)
    assert drift < ec.SEED_DRIFT_FLOOR and c.status == "review"


# -- 热度与趋势 -----------------------------------------------------------------

def test_heat_and_trend(store, embedder, monkeypatch):
    from datetime import datetime
    monkeypatch.setattr(ec, "HAMMING_DUP", 0)  # 关闭近重复拦截，专注热度计算
    ingest([_item(_A)], store, embedder=embedder)
    c = store.load_clusters()[0]
    heat0, _ = cluster_heat(c, now=datetime(2026, 9, 12))
    # 追加同一事件的官方信源成员（并入同簇）→ 来源权重/多样性上升
    ingest([_item(_A + "，国家能源局有关司局负责人就方案答记者问",
                  url="https://www.nea.gov.cn/faq.htm", site="国家能源局", date="2026年9月11日")],
           store, embedder=embedder)
    c = store.get_cluster(c.id)
    assert len(c.members) == 2
    heat1, trend = cluster_heat(c, now=datetime(2026, 9, 12))
    assert heat1 > heat0
    assert trend in ("上升", "持续")


def test_heat_longtail_for_old_cluster(store, embedder):
    ingest([_item(_A, date="2026年6月1日")], store, embedder=embedder)
    c = store.load_clusters()[0]
    for m in c.members:
        m.added_at = "2026-06-01T08:00:00"
        m.date = "2026年6月1日"
    heat, trend = cluster_heat(c, now=__import__("datetime").datetime(2026, 9, 10))
    assert trend == "长尾" and heat < 1.0


def test_cluster_object_official_members(store, embedder):
    ingest([_item(_A, url="https://www.nea.gov.cn/p.htm", site="国家能源局")], store, embedder=embedder)
    c = store.load_clusters()[0]
    obj = cluster_object(c)
    assert obj["official_members"] and obj["official_members"][0]["site"] == "国家能源局"


# -- 管理操作（UI 簇管理页） ----------------------------------------------------

def test_store_set_status_delete_feedback(store, embedder):
    decisions = ingest([_item(_A)], store, embedder=embedder)
    cid = decisions[0]["cluster_id"]

    store.set_status(cid, "review")
    assert store.load_clusters(status="active") == []
    assert store.get_cluster(cid).status == "review"
    store.set_status(cid, "active")
    assert store.get_cluster(cid).status == "active"
    with pytest.raises(ValueError):
        store.set_status(cid, "bogus")
    with pytest.raises(KeyError):
        store.set_status(9999, "active")

    store.add_feedback(cid, "should_merge", "两条同事件被拆开", "2026-11-10T09:00:00")
    fb = store.list_feedback(cid)
    assert len(fb) == 1 and fb[0]["kind"] == "should_merge"
    with pytest.raises(ValueError):
        store.add_feedback(cid, "bogus", "", "2026-11-10T09:00:00")
    with pytest.raises(KeyError):
        store.add_feedback(9999, "useful", "", "2026-11-10T09:00:00")

    assert store.delete_cluster(cid) is True
    assert store.get_cluster(cid) is None
    assert store.load_clusters(status=None) == []
    assert store.delete_cluster(cid) is False
    # 决策/反馈记录保留作审计
    assert store.list_decisions(cid)
    assert store.list_feedback(cid)



# -- 灰区裁决器（离线，mock LLM） ---------------------------------------------

def test_arbiter_prompt_discipline():
    assert "宁拆不误并" in ec.ARBITER_PROMPT
    assert "{{" in ec.ARBITER_PROMPT and "{cluster_text}" in ec.ARBITER_PROMPT


def test_arbiter_judge_validates_output(monkeypatch):
    import report_llm_client as rlc

    arb = GrayZoneArbiter(api_key="sk-x")
    monkeypatch.setattr(rlc, "generate_json",
                        lambda *a, **k: {"verdict": "related", "confidence": "高", "reason": "r"})
    store = None
    cluster = ec.Cluster(id=1, title="t", summary="s", entities=set(), sectors=set(),
                         seed_vec=[], centroid=[], vec_kind="hash",
                         created_at="", updated_at="")
    feat = _feat("某条新闻标题")
    assert arb.judge(cluster, feat)["verdict"] == "related"

    monkeypatch.setattr(rlc, "generate_json", lambda *a, **k: {"verdict": "unclear"})
    res = arb.judge(cluster, feat)
    assert res["verdict"] == "different" and res["ok"] is False

    def boom(*a, **k):
        raise RuntimeError("服务不可用")

    monkeypatch.setattr(rlc, "generate_json", boom)
    assert arb.judge(cluster, feat)["ok"] is False
