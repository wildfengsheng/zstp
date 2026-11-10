"""python -m zstp_app [--host 127.0.0.1] [--port 8765] [--open]"""

from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import webbrowser
from pathlib import Path


def _ensure_stdio() -> None:
    """PyInstaller windowed 模式（console=False）下 sys.stdout/stderr 为 None，
    uvicorn 配置日志会 `sys.stderr.isatty()` 崩溃；print 也会 AttributeError。
    重定向到 ~/.zstp/app.log，既防崩又留启动日志。"""
    if sys.stdout is not None and sys.stderr is not None:
        return
    log_dir = Path.home() / ".zstp"
    log_dir.mkdir(parents=True, exist_ok=True)
    stream = open(log_dir / "app.log", "a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


def _find_port(preferred: int, host: str, tries: int = 5) -> int:
    """端口被占时向后探测（8765 → 8766…），避免双击图标起不来。"""
    for p in range(preferred, preferred + tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((host if host != "0.0.0.0" else "127.0.0.1", p))
                return p
            except OSError:
                continue
    return preferred  # 全占用则原样交给 uvicorn 报错


def main() -> None:
    parser = argparse.ArgumentParser(description="zstp 报告工具本地服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("ZSTP_PORT", "8765")))
    parser.add_argument("--open", action="store_true", help="启动后自动打开浏览器")
    args = parser.parse_args()

    _ensure_stdio()  # 必须在首次 print/uvicorn 之前

    import uvicorn

    from .server import app

    port = _find_port(args.port, args.host)
    if port != args.port:
        print(f"端口 {args.port} 被占用，改用 {port}")
    url = f"http://{'127.0.0.1' if args.host == '0.0.0.0' else args.host}:{port}/"
    if args.open:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()
    print(f"zstp 报告工具已启动：{url}")
    uvicorn.run(app, host=args.host, port=port, log_level="info")


if __name__ == "__main__":
    main()
