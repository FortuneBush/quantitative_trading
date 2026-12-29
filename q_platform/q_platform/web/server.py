"""只绑定本机回环地址的小型 HTTP 服务（标准库）。没有登录，通过 SSH 端口转发访问；不要改成对外监听，公网访问走 gateway.py。

* 只接受 Host 为 127.0.0.1 / localhost 的请求（防 DNS 重绑定）；
* 写操作只有两个：自选股名单、自动更新的开关和间隔，都要求 JSON 且 Origin 与 Host 同源；
* 静态文件只从 static/ 目录取。
"""

from __future__ import annotations

import gzip
import json
import logging
import mimetypes
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, unquote, urlsplit

from q_platform.web.api import Api, ApiError

LOG = logging.getLogger(__name__)
STATIC = Path(__file__).with_name("static").resolve()
CSP = "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"


def make_handler(api: Api) -> type:
    routes = {"/api/live": api.live, "/api/news": api.news, "/api/mood": api.mood, "/api/atlas": api.atlas, "/api/paper": api.paper,
              "/api/strategies": api.strategies, "/api/factors": api.factors, "/api/system": api.system, "/api/watchlist": api.watchlist, "/api/auto": api.auto}
    changes = {"/api/watchlist": lambda body: api.change_watchlist(str(body.get("action")), str(body.get("symbol"))),
               "/api/auto": lambda body: api.set_auto(body.get("enabled"), body.get("minutes"))}

    class Handler(BaseHTTPRequestHandler):
        server_version, sys_version = "QuantDesk", ""

        def log_message(self, *_args: Any) -> None:
            pass

        def _allowed(self) -> bool:
            return bool(re.fullmatch(r"(127\.0\.0\.1|localhost)(:\d+)?", self.headers.get("Host", "")))

        def _send(self, status: int, body: bytes, kind: str, cache: str = "no-store") -> None:
            if len(body) > 1024 and "gzip" in self.headers.get("Accept-Encoding", "") and not kind.startswith("image/"):
                body, encoding = gzip.compress(body, 5), "gzip"
            else:
                encoding = None
            self.send_response(status)
            for k, v in (("Content-Type", kind), ("Content-Length", str(len(body))), ("Cache-Control", cache), ("X-Content-Type-Options", "nosniff"),
                         ("Content-Security-Policy", CSP), ("Referrer-Policy", "no-referrer")):
                self.send_header(k, v)
            if encoding:
                self.send_header("Content-Encoding", encoding)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, value: Any, status: int = 200) -> None:
            self._send(status, json.dumps(value, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _answer(self, build: Any) -> None:
            try:
                self._json(build())
            except ApiError as exc:
                self._json({"error": str(exc)}, exc.status)
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception:  # noqa: BLE001
                LOG.exception("%s 失败", self.path)
                self._json({"error": "读取失败，详见服务器日志"}, 500)

        def do_GET(self) -> None:  # noqa: N802
            if not self._allowed():
                return self._json({"error": "不允许的 Host"}, 403)
            url = urlsplit(self.path)
            path = unquote(url.path)
            if path in routes:
                return self._answer(routes[path])
            if path == "/api/pulse":
                days = parse_qs(url.query).get("days", ["1"])[0]
                return self._answer(lambda: api.pulse(int(days))) if days in ("1", "5") else self._json({"error": "days 只能是 1 或 5"}, 400)
            if path == "/api/replay":
                day = parse_qs(url.query).get("day", [None])[0]
                return self._answer(lambda: api.replay(day))
            if path == "/api/search":
                return self._answer(lambda: api.search(parse_qs(url.query).get("q", [""])[0][:20]))
            found = re.fullmatch(r"/api/strategies/([a-z0-9_]{1,40})", path)
            if found:
                return self._answer(lambda: api.strategy(found.group(1)))
            if path.startswith("/api/"):
                return self._json({"error": "没有这个接口"}, 404)
            return self._static("index.html" if path == "/" else path.lstrip("/"))

        do_HEAD = do_GET

        def do_POST(self) -> None:  # noqa: N802
            origin = self.headers.get("Origin")
            if not self._allowed() or (origin and urlsplit(origin).netloc != self.headers.get("Host")):
                return self._json({"error": "只接受同源请求"}, 403)
            change = changes.get(self.path)
            if change is None or not self.headers.get("Content-Type", "").startswith("application/json"):
                return self._json({"error": "没有这个接口"}, 404)
            try:
                body = json.loads(self.rfile.read(min(4096, int(self.headers.get("Content-Length") or 0))) or b"{}")
                if not isinstance(body, dict):
                    raise ValueError("要一个对象")
            except ValueError:
                return self._json({"error": "请求内容不是 JSON"}, 400)
            return self._answer(lambda: change(body))

        def _static(self, name: str) -> None:
            target = (STATIC / name).resolve()
            if STATIC not in target.parents or not target.is_file():
                return self._send(404, "没有这个页面".encode("utf-8"), "text/plain; charset=utf-8")
            kind = {".js": "text/javascript", ".css": "text/css", ".html": "text/html", ".svg": "image/svg+xml"}.get(target.suffix) or mimetypes.guess_type(name)[0] or "application/octet-stream"
            self._send(200, target.read_bytes(), kind + ("; charset=utf-8" if kind.startswith("text/") else ""), "max-age=86400" if "vendor" in target.parts else "no-cache")

    return Handler


def serve(data: Path, port: int, ready: Optional[Any] = None) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(Api(data)))
    server.daemon_threads = True
    LOG.info("界面在 http://127.0.0.1:%d", server.server_address[1])
    if ready:
        ready(server)
    else:                                                                    # 常驻运行时顺便守着采集和自动更新（测试里传了 ready 的不守）
        import threading

        from q_platform.guard import Guard

        threading.Thread(target=Guard(Path.cwd(), "web").watch, daemon=True).start()
    server.serve_forever()
