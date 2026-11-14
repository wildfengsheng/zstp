"""桌面客户端入口（PyInstaller 打包用）：

- 双击/无参数：启动本地服务（127.0.0.1:8765，占用自动回退）并打开浏览器；
- `--worker <job_id>`：报告任务子进程（冻结态下 runner 用 sys.executable 回调自身）。
"""

import sys
from pathlib import Path


def _prep_frozen_dirs() -> None:
    """冻结态修复：python-docx 用 os.path.join(dirname(__file__),"..","templates")
    拼模板路径，要求中间目录真实存在；打包后代码在 PYZ 内、磁盘上没有 docx/parts/，
    即便 templates 已随包分发也会 FileNotFoundError——此处预创建中间目录。"""
    if not getattr(sys, "frozen", False):
        return
    meip = Path(getattr(sys, "_MEIPASS"))
    for sub in ("docx/parts",):
        try:
            (meip / sub).mkdir(parents=True, exist_ok=True)
        except OSError:
            pass


def _selftest() -> int:
    """离线自检：导入全管线 + 渲染最小 docx/pdf（不调 LLM）。

    打包遗漏（数据文件/动态导入）在这里几秒内暴露，CI 出包前必跑。
    """
    import tempfile, os  # noqa: E401
    import report_event_impact, report_langchain_framework  # noqa: F401
    import report_gates, report_renderer, report_websearch, event_cluster  # noqa: F401
    import report_graph, report_deep  # noqa: F401
    from report_export import export_report
    md = ("# 自检\n\n中文渲染测试：知识产权保险产品征集，2026年11月。\n\n"
          "|列1|列2|\n|---|---|\n|甲|乙|\n")
    with tempfile.TemporaryDirectory() as td:
        export_report(md, os.path.join(td, "t.docx"), "docx", {})
        export_report(md, os.path.join(td, "t.pdf"), "pdf", {})
    print("SELFTEST OK")
    return 0


def main() -> None:
    _prep_frozen_dirs()
    if "--selftest" in sys.argv:
        sys.exit(_selftest())
    if len(sys.argv) >= 3 and sys.argv[1] == "--worker":
        from zstp_app.runner import run_worker_job
        sys.exit(run_worker_job(sys.argv[2]))
    sys.argv = [sys.argv[0], "--open"]
    from zstp_app.__main__ import main as serve
    serve()


if __name__ == "__main__":
    main()
