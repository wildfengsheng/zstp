#!/usr/bin/env python3
"""报告图表生成：只绘制输入数据中的真实内容，绝不编造数值。

- render_supply_chain_chart: 产业链上下游有向图（networkx + matplotlib）

CJK 字体：优先 Arial Unicode.ttf（macOS 自带，覆盖中文），找不到则回退
font.sans-serif 并 warning（图中中文可能显示为方块）。

设计约束：图谱检索会命中多个互不相关的模糊簇（农产品/半导体/泵阀等），
直接全画会变成散落杂图。因此只画**最大连通分量**（union-find 选出），
且要求节点数 >=4，否则返回 None 不生成图。
"""

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

_CJK_FONT_CANDIDATES = [
    "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Supplemental/Songti.ttc",
]

_font_ready = False
_font_name: str = ""


def _setup_cjk_font() -> str:
    """注册中文字体到 matplotlib（幂等），返回字体族名（未找到返回空串）。"""
    global _font_ready, _font_name
    if _font_ready:
        return _font_name
    import matplotlib
    matplotlib.use("Agg")
    from matplotlib import font_manager

    for path in _CJK_FONT_CANDIDATES:
        if Path(path).exists():
            try:
                font_manager.fontManager.addfont(path)
                name = font_manager.FontProperties(fname=path).get_name()
                import matplotlib.pyplot as plt
                plt.rcParams["font.family"] = name
                plt.rcParams["font.sans-serif"] = [name] + list(plt.rcParams.get("font.sans-serif", []))
                plt.rcParams["axes.unicode_minus"] = False
                _font_ready = True
                _font_name = name
                return name
            except Exception as e:  # noqa: BLE001 - 单个字体失败尝试下一个
                logger.warning("CJK font %s failed: %s", path, e)
    logger.warning("未找到可用 CJK 字体，图表中文可能显示为方块")
    _font_ready = True
    return ""


def _largest_component_edges(edges: set[tuple[str, str]]) -> set[tuple[str, str]]:
    """union-find 找出最大连通分量，返回其中所有边。"""
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for a, b in edges:
        parent.setdefault(a, a)
        parent.setdefault(b, b)
    for a, b in edges:
        union(a, b)

    comp_edges: dict[str, set[tuple[str, str]]] = {}
    for e in edges:
        comp_edges.setdefault(find(e[0]), set()).add(e)
    return max(comp_edges.values(), key=len) if comp_edges else set()


def render_supply_chain_chart(pairs: list[dict], out_path: str, top_n: int = 12) -> str | None:
    """产业链上下游有向图。

    pairs: 图谱 CSV 行（source_name/target_name/relationship/confidence），
    relationship 从源视角：upstream=源是上游（边 source→target），downstream 反之。
    顶点配色：仅流出=蓝（上游）、仅流入=橙（下游）、双向=绿。
    只画最大连通分量；边数 <3 或分量节点数 <4 返回 None，不生成图。
    """
    if len(pairs) < 3:
        return None
    _setup_cjk_font()
    import matplotlib.pyplot as plt
    import networkx as nx

    edges: set[tuple[str, str]] = set()
    for row in pairs[:top_n]:
        s = (row.get("source_name") or "").strip()
        t = (row.get("target_name") or "").strip()
        if not s or not t or s == t:
            continue
        if row.get("relationship") == "downstream":
            s, t = t, s
        edges.add((s, t))
    if len(edges) < 3:
        return None

    edges = _largest_component_edges(edges)
    if len({n for e in edges for n in e}) < 4:
        return None

    font = _setup_cjk_font()
    g = nx.DiGraph()
    g.add_edges_from(edges)
    out_deg = dict(g.out_degree())
    in_deg = dict(g.in_degree())
    colors = []
    for node in g.nodes():
        has_out, has_in = out_deg.get(node, 0) > 0, in_deg.get(node, 0) > 0
        if has_out and has_in:
            colors.append("#2ca02c")  # 双向：绿
        elif has_out:
            colors.append("#1f77b4")  # 上游：蓝
        else:
            colors.append("#ff7f0e")  # 下游：橙

    fig, ax = plt.subplots(figsize=(9.5, 6.5))
    pos = nx.spring_layout(g, seed=42, k=1.0)
    nx.draw_networkx_edges(g, pos, ax=ax, edge_color="#999999", arrows=True,
                           arrowsize=12, width=1.2, alpha=0.75)
    nx.draw_networkx_nodes(g, pos, ax=ax, node_color=colors, node_size=1700, alpha=0.92)
    nx.draw_networkx_labels(g, pos, ax=ax, font_size=10, font_family=font or "sans-serif",
                            bbox=dict(facecolor="white", alpha=0.85, edgecolor="none", pad=1.5))
    ax.set_title("产业链上下游关系图（蓝=上游 / 橙=下游 / 绿=双向，数据源自图谱检索）", fontsize=12)
    ax.axis("off")
    fig.tight_layout()
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, dpi=150, bbox_inches="tight")
    plt.close(fig)
    logger.info("supply chain chart saved: %s", out_path)
    return str(out_path)


