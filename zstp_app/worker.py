"""worker 子进程入口（源码模式）：`python -m zstp_app.worker <job_id>`。

跑报告管线并由 worker 自己写终态到 jobs.db（单一写者模式，
服务进程重启也不丢任务状态）。冻结模式由 desktop_entry --worker 走同一入口。
"""

from __future__ import annotations

import sys


def main() -> None:
    if len(sys.argv) < 2:
        print("用法: python -m zstp_app.worker <job_id>", file=sys.stderr)
        sys.exit(2)
    from .runner import worker_entry
    sys.exit(worker_entry(sys.argv[1]))


if __name__ == "__main__":
    main()
