"""桌面客户端入口（PyInstaller 打包用）：

- 双击/无参数：启动本地服务（127.0.0.1:8765，占用自动回退）并打开浏览器；
- `--worker <job_id>`：报告任务子进程（冻结态下 runner 用 sys.executable 回调自身）。
"""

import sys


def main() -> None:
    if len(sys.argv) >= 3 and sys.argv[1] == "--worker":
        from zstp_app.runner import run_worker_job
        sys.exit(run_worker_job(sys.argv[2]))
    sys.argv = [sys.argv[0], "--open"]
    from zstp_app.__main__ import main as serve
    serve()


if __name__ == "__main__":
    main()
