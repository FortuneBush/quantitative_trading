"""命令行入口。

    python -m quant_monitor                 启动服务并打开浏览器
    python -m quant_monitor --provider mock 用离线模拟数据启动
    python -m quant_monitor sync            只执行一次采集（不启动服务）
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import webbrowser
from dataclasses import replace
from threading import Timer

from quant_monitor.config import ENV_PREFIX, PROVIDERS, Settings, load_settings

STATUS_MARK = {"ok": "✓", "skipped": "-", "failed": "✗", "pending": "·", "running": "…"}


def _settings(args: argparse.Namespace) -> Settings:
    if args.provider:
        os.environ[ENV_PREFIX + "DATA_PROVIDER"] = args.provider
    settings = load_settings(args.config)
    overrides = {}
    if args.host:
        overrides["host"] = args.host
    if args.port:
        overrides["port"] = args.port
    return replace(settings, **overrides) if overrides else settings


def _serve(args: argparse.Namespace, settings: Settings) -> None:
    import uvicorn

    from quant_monitor.api.app import create_app

    if settings.host not in ("127.0.0.1", "localhost", "::1"):
        logging.getLogger(__name__).warning(
            "正在监听 %s：服务没有鉴权，请确认已在外层配置认证、TLS 和访问控制", settings.host)
    if not args.no_browser:
        url = "http://{}:{}".format("127.0.0.1" if settings.host == "0.0.0.0" else settings.host, settings.port)
        Timer(1.2, lambda: webbrowser.open(url)).start()
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port,
                log_level=settings.log_level.lower(), access_log=False)


def _sync_once(args: argparse.Namespace, settings: Settings) -> int:
    from quant_monitor.container import Container

    container = Container(settings)
    try:
        state = container.sync.run(force=args.force)
    finally:
        container.close()
    print("交易日 {}  结果 {}".format(state["trade_day"], state["status"]))
    for step in state["steps"]:
        print("  {} {:<8} {:>6}s  {}".format(
            STATUS_MARK.get(step["status"], "?"), step["name"], step["seconds"] or 0, step["detail"]))
    return 0 if state["status"] in ("ok", "partial") else 1


def cli() -> None:
    parser = argparse.ArgumentParser(prog="quant_monitor", description="A 股复盘台：每日复盘、消息收集与次日展望")
    parser.add_argument("command", nargs="?", default="serve", choices=["serve", "sync"],
                        help="serve：启动服务（默认）；sync：只执行一次采集")
    parser.add_argument("--config", help="JSON 配置文件路径")
    parser.add_argument("--provider", choices=PROVIDERS, help="数据源（覆盖配置）")
    parser.add_argument("--host", help="监听地址，默认仅本机 127.0.0.1")
    parser.add_argument("--port", type=int, help="监听端口")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    parser.add_argument("--force", action="store_true", help="sync：即使已采集也重新采集")
    args = parser.parse_args()

    for stream in (sys.stdout, sys.stderr):  # Windows 控制台默认编码可能不是 UTF-8
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    settings = _settings(args)
    logging.basicConfig(level=getattr(logging, settings.log_level.upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if args.command == "sync":
        raise SystemExit(_sync_once(args, settings))
    _serve(args, settings)


if __name__ == "__main__":
    cli()
