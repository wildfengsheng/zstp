# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project overview

A data + analysis project with two halves:

1. **Data mapping** — links Chinese national statistical product categories to the GB/T 4754-2017 national economic industry classification (国民经济行业分类). Excel/CSV/PDF/HTML artifacts, no build system.
2. **Report pipeline** — LangChain/LangGraph based analysis report generation over DashScope `qwen-plus` (event impact reports and company deep research), with fact-checking, charts, and md/docx/pdf export. Python, dependencies in `requirements.txt`.

API access: `QWEN_API_KEY` env var (loaded from `.env` via `~/.zshenv`). All scripts read env vars only; never hardcode keys.

## File inventory

### Report pipeline (active development)

| File | Purpose |
|------|---------|
| `report_langchain_framework.py` | Core framework: default 9-section evidence template (7 sections generated in parallel per-section + skeleton call, map-reduce with claim dedup/global renumbering; `--single-call` falls back to one big call); legacy 24-module registry path via `--template modules`; claims post-processing, fact-check (batched), deterministic scrubbing (forbidden speculation terms, unsourced numbers in inference sections). |
| `report_graph.py` | LangGraph orchestration: event graph (Send fan-out + factcheck rewrite loop ≤2 rounds) and deep-research graph; SqliteSaver checkpoints in `~/.zstp/graph_checkpoints.sqlite`. |
| `report_event_impact.py` | Event report CLI (single/batch/compare). `--template auto\|evidence\|modules`, `--core-source NAME\|URL\|QUOTE` to inject verified authoritative sources, `--graph` engine (modules template only), `--resume-thread TID` to resume. |
| `report_deep.py` | Company deep research (basic+market search → writer → local Python valuation tables). `--graph` engine. |
| `report_gates.py` | Deterministic publication gates (9): core-event authenticity (1 official OR 2 independent authoritative sources; external `--core-source` URLs are fetched and quote-verified), timeliness, source whitelist (official share <60% blocks, <80% warns), fact/inference layering, citation closure (threshold 0 — any unsourced number blocks), calculation/unit checks, table-text consistency (every table number must appear in claims; matrix 原文依据 needs `[n]`), consistency, human approval. Failed gates block export (`.BLOCKED.md` + `.gates.json`). |
| `report_renderer.py` | Markdown rendering (event + deep research). Text markers 【注意】【核查】 instead of emoji (PDF font has no emoji glyphs). |
| `report_export.py` | docx (python-docx) + PDF (xhtml2pdf) export. CJK font extracted from PingFang.ttc to `assets/`; tables need `-pdf-word-wrap: CJK`. |
| `report_charts.py` | Supply-chain chart (largest connected component only, ≥4 nodes). |
| `report_eval.py` | Rule-based quality eval + LLM judge; `--engine legacy\|graph`. |
| `eval_events.jsonl` | 12-event eval set (synthetic events; grounding scores are naturally low since search finds no sources). |

Key CLI examples:

```bash
# Event report — default evidence template, per-section parallel generation, 9 gates.
# For recent events (DashScope search index lags), inject verified sources via --core-source:
python3 report_event_impact.py --event "..." --news "..." --search \
  --core-source "中国政府网|https://www.gov.cn/...|官方原文逐字摘录（须为页面逐字子串）" \
  --core-source "新华社|https://www.news.cn/...|第二信源摘录" \
  --org "产业研究院" --export all --output report.md

# Resume an interrupted graph run
python3 report_event_impact.py --event "..." --graph --resume-thread <TID> --output report.md

# Company deep research
python3 report_deep.py --stock "紫光股份 000938.SZ" --export all

# Quality eval, both engines
python3 report_eval.py --limit 6 --engine graph --outdir eval_out_graph
```

When generating a report: craft `--core-source` quotes by fetching the page and copying a verbatim
sentence (quotes are validated as normalized substrings of the fetched page, fail-closed); run
`--export md` first and review the markdown line-by-line before exporting PDF/docx deliverables.

### Data mapping

| File | Purpose |
|------|---------|
| `国民经济行业分类.pdf` | Official GB/T 4754-2017 standard reference (222 pages). |
| `国统产品对齐_0521_630优化.xlsx` | Master mapping workbook. Two sheets: `最终版` (final mappings) and `匹配明细` (matching details). |
| `goods_category_detail.csv` | Categorized product list derived from the mapping. Columns: `category`, `product_name`, `industry`. |
| `生产力3.html` | Standalone browser viewer (`行业产品表`) for the industry-product hierarchy. Embeds all data in a `<script>` (`groupData`) and renders a searchable table. |

### Supply-chain graph batch scripts

| File | Purpose |
|------|---------|
| `dashscope_batch.py` | DashScope batch client; workdir reuse guarded by a request fingerprint (model + payload hash) — mismatch aborts instead of silently returning stale results. |
| `discover_supply_chain.py` | Local retrieval + Stage1/Stage2 judge logic; `CROSS_SECTOR_LINKS` sector-code heuristics (GB/T 4754-2017 codes; rewritten 2026-10 after a systematic 41–53 misalignment). |
| `batch_discover_supply_chain.py` | Batch version producing `supply_chain_pairs_batch.csv` (consumed by reports via `--use-graph`). |
| `batch_upstream_downstream.py` / `find_upstream_downstream.py` | Product-level nearest upstream/downstream words. |
| `上下游词匹配方法说明.md`, `图谱构建结果说明.md` | Method docs. |

Legacy one-off scripts (PDF parse chain, superseded single-machine paths): `parse_industry_pdf.py`, `extract_pdf_text.py`, `merge_pdf_html.py`, `parse_html_groupdata.py`.

### Upstream/downstream matching

The pipeline uses TF-IDF + `qwen-plus` to find the nearest upstream and downstream product words for items in `goods_category_detail.csv` whose `category` is `in_only` or `out_only`. See `上下游词匹配方法说明.md` for details. Full-scale output: `upstream_downstream_batch.csv`.

### CSV details

- `goods_category_detail.csv` is UTF-8 with a BOM; open with `encoding="utf-8-sig"` in Python.
- `category` values: `both_in_out`, `in_only`, `out_only`.
- ~20,036 rows, ~653 unique industries.

### Excel details

- Sheets: `最终版` and `匹配明细` (each ~45k rows).
- Key columns:
  - `lv4_code`: 4-digit GB/T 4754-2017 class code.
  - `门类` / `industry_lv1_name`, `大类` / `industry_lv2_name`, `中类` / `industry_lv3_name`, `小类` / `industry_lv4_name`: Industry hierarchy.
  - `映射词` / `gather_product_category_name`: Product name being mapped.
  - `word_match_status`: `已匹配` or `已补充`.
  - `匹配类型` / `matched_level`: match level (`-1` no match, `1`–`5` hierarchical depth).
  - `国统1级词`…`国统5级词` / `product_sub_lv1_name`…`product_sub_lv5_name`: National statistical product hierarchy.

### HTML viewer details

- `生产力3.html` is self-contained: no server or build step needed.
- Search filters rows by matching the concatenated text of each `data-g` group stored in `groupData`.
- To use it, open the file directly in a browser.

## Common commands

There are no build/lint/test commands. Use the commands below to inspect and manipulate the data.

### View the HTML mapping table

```bash
open 生产力3.html
```

### Inspect the CSV

```bash
python3 - <<'PY'
import csv
from collections import Counter

with open('goods_category_detail.csv', 'r', encoding='utf-8-sig') as f:
    rows = list(csv.DictReader(f))

print('Rows:', len(rows))
print('Categories:', Counter(r['category'] for r in rows))
print('Industries:', len({r['industry'] for r in rows}))
PY
```

### Inspect the Excel workbook

```bash
python3 - <<'PY'
import openpyxl
wb = openpyxl.load_workbook('国统产品对齐_0521_630优化.xlsx', data_only=True)
print('Sheets:', wb.sheetnames)
for name in wb.sheetnames:
    ws = wb[name]
    print(f'{name}: {ws.max_row} rows x {ws.max_column} cols')
PY
```

### Convert the Excel sheet to CSV

```bash
python3 - <<'PY'
import openpyxl
import csv

wb = openpyxl.load_workbook('国统产品对齐_0521_630优化.xlsx', data_only=True)
ws = wb['最终版']
with open('最终版.csv', 'w', newline='', encoding='utf-8') as f:
    writer = csv.writer(f)
    for row in ws.iter_rows(values_only=True):
        writer.writerow(row)
PY
```

### Extract text from the PDF standard

```bash
# Requires pdftotext (poppler)
pdftotext 国民经济行业分类.pdf 国民经济行业分类.txt
```

## Data architecture

The authoritative source is the GB/T 4754-2017 PDF standard. The Excel workbook captures the manual/automated alignment between that standard's 4-level industry hierarchy and the national statistical product hierarchy. The CSV is a downstream extract that labels each product as `both_in_out`, `in_only`, or `out_only` relative to its mapped industry. The HTML is a presentation layer that flattens the hierarchy into a searchable table.

When editing, keep these three artifacts consistent: changes to the Excel mapping should generally be reflected in the CSV and HTML if those are regenerated; the HTML and CSV are derived outputs, while the Excel workbook is the working source.

The report pipeline consumes `goods_category_detail.csv` (product-level word matching) and `supply_chain_pairs_batch.csv` (subclass-level supply chain, injected into the supply_chain module via `--use-graph`). Regenerating either CSV changes downstream report content.

### Report pipeline architecture notes

- Two engines coexist: sequential (`generate_event_report`, default per-module map-reduce) and LangGraph (`--graph`, adds factcheck rewrite loop + checkpoint resume). Both share `ReportFramework` as the LLM toolbox.
- Claim discipline: high-confidence claims require URL + verbatim quote; anything else is demoted with a note (`_postprocess_claims` rules are independent, strictest-wins).
- All rendered numbers/valuation tables in deep research are computed locally in Python, never LLM-restated.
- Deliverables must be visually verified (Read the PDF/PNG) — exit codes and file sizes are not evidence of correctness.
