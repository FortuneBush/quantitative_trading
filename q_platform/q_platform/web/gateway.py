"""公网入口的登录网关（标准库）：外网 → Tailscale Funnel（TLS）→ 本网关（密码）→ 127.0.0.1:8899 的界面。

* 界面本身没有登录，绝不能直接对外发布；对外只发布本网关，而本网关也只绑定 127.0.0.1；
* 没设密码时一律拒绝。密码由使用者自己输入，磁盘上只存 scrypt 哈希（用户目录，不在仓库里）；
* `--open` 是免密码模式：任何人都能看，但只读，改不了自选股名单；
* 登录后发带签名的 Cookie，重设密码会让所有已登录设备失效；输错密码按来源和总量限次。
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import hmac
import http.client
import json
import logging
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
from collections import deque
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Deque, Dict, Optional
from urllib.parse import parse_qs, urlsplit

LOG = logging.getLogger(__name__)
SECRET_FILE = Path.home() / ".quant-desk" / "gateway.json"
COOKIE, SESSION_SECONDS = "__Host-quantdesk", 30 * 86400
WINDOW, PER_CLIENT, OVERALL = 900, 5, 50          # 15 分钟内：同一来源最多错 5 次，全部来源合计最多错 50 次
MIN_LENGTH, MAX_BODY = 10, 4096
CSP = "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
PAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#0b1524"><meta name="robots" content="noindex"><title>量化研究台</title><style>
*{box-sizing:border-box}body{margin:0;min-height:100svh;display:grid;place-items:center;padding:24px;background:linear-gradient(#0b1524,#1a2d49);color:#f4efe6;
font:400 16px/1.65 "Noto Sans SC","PingFang SC","Microsoft YaHei UI",sans-serif}form{width:min(340px,100%)}
h1{font:600 38px/1.2 "Noto Serif SC","Songti SC",serif;margin:0 0 28px;letter-spacing:.02em}label{display:block;color:#c5cddb;margin-bottom:8px}
input,button{width:100%;font:inherit;border-radius:9px;padding:12px 14px}input{border:1px solid #ffffff40;background:#0b1524;color:inherit}
button{margin-top:16px;border:0;background:#ffd89c;color:#2b2016;font-weight:600;cursor:pointer}p{color:#ffae72;margin:16px 0 0}
:focus-visible{outline:2px solid #ffd89c;outline-offset:3px}</style></head>
<body><form method="post" action="/login"><h1>量化研究台</h1><label for="p">访问密码</label>
<input id="p" name="password" type="password" autocomplete="current-password" required autofocus><button>进入</button>%s</form></body></html>"""


# ---- 密码与会话 ----
def digest(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)


def save_password(password: str, path: Path = SECRET_FILE) -> None:
    if len(password) < MIN_LENGTH:
        raise ValueError(f"密码至少 {MIN_LENGTH} 个字符")
    salt = secrets.token_bytes(16)
    path.parent.mkdir(parents=True, exist_ok=True)
    value = {"salt": salt.hex(), "hash": digest(password, salt).hex(), "signing_key": secrets.token_hex(32)}
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value), encoding="utf-8")
    os.replace(temp, path)


class Guard:
    """校验密码、签发会话、限制试错。每次都重新读文件，改密码不用重启。"""

    def __init__(self, path: Path = SECRET_FILE, clock: Callable[[], float] = time.time) -> None:
        self.path, self.clock = path, clock
        self._lock, self._failures = threading.Lock(), deque()  # type: threading.Lock, Deque[Any]

    def _secret(self) -> Optional[Dict[str, bytes]]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            value = {k: bytes.fromhex(raw[k]) for k in ("salt", "hash", "signing_key")}
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return value if all(value.values()) else None

    @property
    def ready(self) -> bool:
        return self._secret() is not None

    @staticmethod
    def _sign(secret: Dict[str, bytes], expires: str) -> str:
        return hmac.new(secret["signing_key"], expires.encode("ascii"), hashlib.sha256).hexdigest()

    def login(self, password: str, client: str) -> Optional[str]:
        """密码正确返回会话令牌，错误返回 None；试错太多抛 PermissionError。"""
        with self._lock:                                       # 串行化：scrypt 每次要 16 MB 内存，也避免并发绕过限次
            now, secret = self.clock(), self._secret()
            while self._failures and self._failures[0][0] <= now - WINDOW:
                self._failures.popleft()
            if len(self._failures) >= OVERALL or sum(c == client for _, c in self._failures) >= PER_CLIENT:
                raise PermissionError("too many attempts")
            if secret is None or not hmac.compare_digest(digest(password, secret["salt"]), secret["hash"]):
                self._failures.append((now, client))
                return None
            expires = str(int(now) + SESSION_SECONDS)
            return expires + "." + self._sign(secret, expires)

    def valid(self, token: str) -> bool:
        secret, found = self._secret(), re.fullmatch(r"([0-9]{1,12})\.([0-9a-f]{64})", token)
        return bool(secret and found and hmac.compare_digest(self._sign(secret, found.group(1)), found.group(2)) and int(found.group(1)) > self.clock())


# ---- 转发 ----
def make_handler(guard: Guard, upstream: int, public: bool = False) -> type:
    class Handler(BaseHTTPRequestHandler):
        server_version, sys_version, timeout = "QuantDesk", "", 30

        def log_message(self, *_args: Any) -> None:
            pass

        def _send(self, status: int, body: bytes, headers: Dict[str, str]) -> None:
            self.send_response(status)
            for k, v in {"Content-Length": str(len(body)), "Strict-Transport-Security": "max-age=31536000", "X-Content-Type-Options": "nosniff",
                         "Referrer-Policy": "same-origin", "X-Robots-Tag": "noindex", **headers}.items():
                self.send_header(k, v)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, status: int, message: str) -> None:
            self._send(status, json.dumps({"error": message}, ensure_ascii=False).encode("utf-8"), {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store"})

        def _page(self, status: int, message: str = "") -> None:      # message 只来自本文件的固定文字
            body = PAGE.replace("%s", f'<p role="alert">{message}</p>' if message else "").encode("utf-8")
            self._send(status, body, {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store", "Content-Security-Policy": CSP})

        def _redirect(self, where: str, **headers: str) -> None:
            self._send(303, b"", {"Location": where, "Cache-Control": "no-store", **{k.replace("_", "-"): v for k, v in headers.items()}})

        def _signed_in(self) -> bool:
            try:
                item = SimpleCookie(self.headers.get("Cookie", "")).get(COOKIE)
            except CookieError:
                return False
            return bool(item and guard.valid(item.value))

        def _body(self) -> Optional[bytes]:
            try:
                size = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return None
            return self.rfile.read(size) if 0 <= size <= MAX_BODY else None

        def _client(self) -> str:                              # Tailscale 会覆盖外来的 X-Forwarded-For，取最后一段
            return self.headers.get("X-Forwarded-For", "").split(",")[-1].strip() or self.client_address[0]

        def do_GET(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            if public:
                return self._redirect("/") if path == "/login" else self._forward()
            if not guard.ready:
                return self._page(503, "还没有设置访问密码，暂不开放。")
            if self._signed_in():
                return self._redirect("/") if path == "/login" else self._forward()
            if path == "/login":
                return self._page(200)
            return self._json(401, "登录已过期，请刷新页面重新登录") if path.startswith("/api/") else self._redirect("/login")

        do_HEAD = do_GET

        def do_POST(self) -> None:  # noqa: N802
            if public:
                return self._json(403, "公网访问是只读的，请在电脑上修改")
            if urlsplit(self.headers.get("Origin", "")).netloc != self.headers.get("Host"):   # 浏览器的 POST 都带 Origin；没有也拒绝
                return self._json(403, "只接受同源请求")
            body = self._body()
            if body is None:
                return self._json(413, "请求内容过大")
            if urlsplit(self.path).path == "/login":
                return self._login(body)
            return self._forward(body) if self._signed_in() else self._json(401, "登录已过期，请刷新页面重新登录")

        def _login(self, body: bytes) -> None:
            if not guard.ready:
                return self._page(503, "还没有设置访问密码，暂不开放。")
            password = parse_qs(body.decode("utf-8", "replace")).get("password", [""])[0]
            try:
                token = guard.login(password, self._client())
            except PermissionError:
                return self._page(429, "尝试次数过多，请 15 分钟后再试。")
            if token is None:
                LOG.warning("密码错误，来源 %s", self._client())
                return self._page(401, "密码不对。")
            LOG.info("登录成功，来源 %s", self._client())
            return self._redirect("/", Set_Cookie=f"{COOKIE}={token}; Path=/; Max-Age={SESSION_SECONDS}; Secure; HttpOnly; SameSite=Lax")

        def _forward(self, body: Optional[bytes] = None) -> None:
            local = f"127.0.0.1:{upstream}"                    # 界面只认本机 Host；Cookie 不往后传
            headers = {k: self.headers[k] for k in ("Accept", "Accept-Encoding", "Content-Type") if self.headers.get(k)}
            headers["Host"] = local
            if body is not None:
                headers["Origin"] = "http://" + local
            conn = http.client.HTTPConnection("127.0.0.1", upstream, timeout=30)
            try:
                conn.request(self.command, self.path, body=body, headers=headers)
                answer = conn.getresponse()
                content = answer.read()
            except (OSError, http.client.HTTPException):
                return self._json(502, "暂时连不上研究台，稍后再试")
            finally:
                conn.close()
            keep = ("Content-Type", "Content-Encoding", "Cache-Control", "Content-Security-Policy")
            self._send(answer.status, content, {k: answer.headers[k] for k in keep if answer.headers.get(k)})

    return Handler


# ---- SSH 转发 ----
def keep_tunnel(alias: str, port: int) -> None:
    """界面在服务器上：本机端口没有监听时补一条 SSH 转发，断了就重连。"""
    ssh = shutil.which("ssh") or "ssh"
    command = [ssh, "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=30",
               "-N", "-L", f"127.0.0.1:{port}:127.0.0.1:{port}", alias]
    while True:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=5).close()
        except OSError:
            LOG.info("本机 %d 端口没有监听，建立 SSH 转发", port)
            try:
                code = subprocess.run(command, stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).returncode
                LOG.warning("SSH 转发断开，退出码 %s", code)
            except OSError:
                LOG.exception("无法启动 ssh")
        time.sleep(15)


def main(argv: Any = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m q_platform.web.gateway", description="研究台公网入口的登录网关（只绑定 127.0.0.1）")
    parser.add_argument("--set-password", action="store_true", help="设置或更换访问密码，然后退出")
    parser.add_argument("--open", action="store_true", help="免密码、只读：任何知道链接的人都能看")
    parser.add_argument("--port", type=int, default=8898)
    parser.add_argument("--upstream", type=int, default=8899, help="界面在本机的端口")
    parser.add_argument("--ssh", metavar="别名", help="上游端口没有监听时，用这个 SSH 别名建立转发")
    parser.add_argument("--log", type=Path, help="日志文件；默认输出到终端")
    args = parser.parse_args(argv)
    if args.set_password:
        first = getpass.getpass(f"新的访问密码（至少 {MIN_LENGTH} 个字符，输入时不显示）：")
        if first != getpass.getpass("再输入一次："):
            print("两次输入不一致，没有保存。")
            return 1
        try:
            save_password(first)
        except ValueError as exc:
            print(exc)
            return 1
        print("已保存，立即生效；之前登录过的设备需要重新登录。")
        return 0
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", filename=args.log, encoding="utf-8" if args.log else None)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(Guard(), args.upstream, args.open))
    server.daemon_threads = True
    if args.ssh:
        threading.Thread(target=keep_tunnel, args=(args.ssh, args.upstream), daemon=True).start()
    LOG.info("网关在 http://127.0.0.1:%d，转发到 %d，%s", args.port, args.upstream, "免密码只读" if args.open else "需要密码")
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
