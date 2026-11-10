"""python -m zstp_app [--host 127.0.0.1] [--port 8765] [--open]"""

from __future__ import annotations

import argparse
import os
import socket
import threading
import webbrowser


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
