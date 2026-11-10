#!/usr/bin/env python3
"""
企业经营利好与战略突破商业影响分析报告生成脚本（LangChain 框架 + 结构化输出 + 引用索引 + 联网搜索）。

底层实现见 report_langchain_framework.py（ChatPromptTemplate + Pydantic 结构化输出 + DashScope 联网搜索）。
"""

import json
import argparse
import logging
from pathlib import Path

from report_langchain_framework import ReportFramework

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)


def save_report(content: str, output_path: str):
    Path(output_path).parent.mkdir(parents=True, exist_ok=True)
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(content)
    logger.info("Report saved to %s", output_path)


def main():
    parser = argparse.ArgumentParser(description="企业经营利好与战略突破商业影响分析报告生成（LangChain 结构化+引用+搜索）")
    parser.add_argument("--event", type=str, help="事件描述（单行模式）")
    parser.add_argument("--news", type=str, action="append", help="相关舆情/数据信息，可多次使用")
    parser.add_argument("--input", type=str, help="批量输入 JSONL 文件，每行包含 event 和 news 字段")
    parser.add_argument("--output", type=str, default="report_company_benefit.md", help="单行模式输出文件")
    parser.add_argument("--output-dir", type=str, default="./reports", help="批量模式输出目录")
    parser.add_argument("--model", type=str, help="模型名称（默认从环境变量 REPORT_MODEL 读取）")
    parser.add_argument("--search", action="store_true", help="启用联网搜索（enable_search）提升事实来源真实性")
    args = parser.parse_args()

    framework = ReportFramework(model=args.model, search=args.search)

    if args.input:
        out_dir = Path(args.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        with open(args.input, "r", encoding="utf-8") as f:
            for idx, line in enumerate(f, start=1):
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                event = rec["event"]
                news = rec.get("news", [])
                report = framework.generate_company_benefit_report(event, news)
                safe_name = "".join(c if c.isalnum() or c in "_-" else "_" for c in event[:30]).rstrip("_")
                output_path = out_dir / f"{idx:04d}_benefit_{safe_name}.md"
                save_report(report, str(output_path))
        return

    if not args.event:
        parser.error("请提供 --event 或使用 --input 批量输入")

    report = framework.generate_company_benefit_report(args.event, args.news or [])
    save_report(report, args.output)


if __name__ == "__main__":
    main()
