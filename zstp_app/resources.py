"""冻结（PyInstaller）环境下的资源与可写目录解析。

- 只读资源（静态页、字体资产）冻结后位于 sys._MEIPASS 包内临时目录；
- 可写数据（配置、任务产物、簇库）始终落在用户目录，绝不写安装目录。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def is_frozen() -> bool:
    """是否运行在 PyInstaller 打包后的二进制中。"""
    return getattr(sys, "frozen", False)


def resource_root() -> Path:
    """只读资源根目录（report_*.py、zstp_app/static、assets 所在）。"""
    if is_frozen():
        return Path(getattr(sys, "_MEIPASS"))  # PyInstaller 解包目录
    return Path(__file__).resolve().parent.parent


def resource_path(rel: str) -> Path:
    return resource_root() / rel


def default_runs_dir() -> Path:
    """任务产物目录：env 覆盖 > 冻结态 ~/.zstp/runs > 开发态仓库 runs/。"""
    env = os.environ.get("ZSTP_RUNS_DIR")
    if env:
        return Path(env)
    if is_frozen():
        return Path.home() / ".zstp" / "runs"
    return resource_root() / "runs"
