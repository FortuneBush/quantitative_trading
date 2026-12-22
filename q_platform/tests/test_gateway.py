"""登录网关测试：本机回环上的真实 HTTP，上游是一个只认本机 Host 的假界面。"""

import http.client
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlencode

import pytest

from q_platform.web import gateway

PASSWORD = "test-password-1"
HOST = "desk.example.ts.net:8443"
ORIGIN = "https://" + HOST


@pytest.fixture
def gate(tmp_path):
    seen, now = [], [1_800_000_000.0]

    class Desk(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):  # noqa: N802
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.command, self.path, dict(self.headers), body))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        do_POST = do_GET

    desk = ThreadingHTTPServer(("127.0.0.1", 0), Desk)
    guard = gateway.Guard(tmp_path / "gateway.json", clock=lambda: now[0])
    front = ThreadingHTTPServer(("127.0.0.1", 0), gateway.make_handler(guard, desk.server_address[1]))
    for s in (desk, front):
        threading.Thread(target=s.serve_forever, daemon=True).start()

    def call(method, path, body=None, **headers):
        conn = http.client.HTTPConnection("127.0.0.1", front.server_address[1], timeout=10)
        conn.request(method, path, body=body, headers={"Host": HOST, **{k.replace("_", "-"): v for k, v in headers.items()}})
        r = conn.getresponse()
        out = r.status, r.headers, r.read().decode("utf-8")
        conn.close()
        return out

    def login(password=PASSWORD, client="203.0.113.1"):
        return call("POST", "/login", urlencode({"password": password}), Origin=ORIGIN, X_Forwarded_For=client)

    yield call, login, seen, now, guard, desk
    front.shutdown()
    desk.shutdown()


def cookie(answer):
    return answer[1]["Set-Cookie"].split(";")[0]


def test_closed_until_a_password_is_set(gate):
    call, login, seen, _, _, _ = gate
    assert [call("GET", p)[0] for p in ("/", "/api/paper", "/login")] == [503] * 3 and login("")[0] == 503 and seen == []


def test_nothing_is_served_without_login(gate):
    call, _, seen, _, guard, _ = gate
    gateway.save_password(PASSWORD, guard.path)
    assert PASSWORD not in guard.path.read_text(encoding="utf-8")
    status, headers, _ = call("GET", "/")
    assert status == 303 and headers["Location"] == "/login"
    assert headers["Referrer-Policy"] == "same-origin"                          # no-referrer 会让浏览器的表单 POST 发 Origin: null，登录会被拒
    assert call("GET", "/api/paper")[0] == 401 and call("GET", "/js/main.js")[0] == 303
    assert call("POST", "/api/watchlist", "{}", Origin=ORIGIN)[0] == 401
    for forged in ("x", "9999999999." + "0" * 64, "٣." + "0" * 64):
        assert call("GET", "/api/paper", Cookie=(gateway.COOKIE + "=" + forged).encode("utf-8"))[0] == 401
    assert seen == []


def test_login_then_forward(gate):
    call, login, seen, now, guard, desk = gate
    gateway.save_password(PASSWORD, guard.path)
    assert login("wrong-password")[0] == 401
    answer = login()
    assert answer[0] == 303 and all(x in answer[1]["Set-Cookie"] for x in ("Secure", "HttpOnly", "SameSite=Lax", "Path=/"))
    token = cookie(answer)
    assert call("GET", "/api/search?q=a", Cookie=token)[0] == 200
    method, path, headers, _ = seen[-1]
    assert (method, path, headers["Host"]) == ("GET", "/api/search?q=a", "127.0.0.1:%d" % desk.server_address[1]) and "Cookie" not in headers
    body = json.dumps({"action": "add"})
    assert call("POST", "/api/watchlist", body, Cookie=token, Origin=ORIGIN, Content_Type="application/json")[0] == 200
    assert seen[-1][3].decode() == body and seen[-1][2]["Origin"] == "http://" + seen[-1][2]["Host"]
    count = len(seen)
    assert call("POST", "/api/watchlist", body, Cookie=token, Origin="https://evil.example")[0] == 403
    assert call("POST", "/api/watchlist", body, Cookie=token)[0] == 403
    assert call("POST", "/api/watchlist", "x" * 5000, Cookie=token, Origin=ORIGIN)[0] == 413 and len(seen) == count
    now[0] += gateway.SESSION_SECONDS + 1
    assert call("GET", "/api/live", Cookie=token)[0] == 401                      # 过期


def test_changing_password_signs_everyone_out(gate):
    call, login, _, _, guard, _ = gate
    gateway.save_password(PASSWORD, guard.path)
    token = cookie(login())
    gateway.save_password("another-password", guard.path)
    assert call("GET", "/api/live", Cookie=token)[0] == 401
    with pytest.raises(ValueError):
        gateway.save_password("short", guard.path)


def test_attempts_are_limited(gate):
    _, login, _, now, guard, _ = gate
    gateway.save_password(PASSWORD, guard.path)
    assert [login("bad-password")[0] for _ in range(gateway.PER_CLIENT)] == [401] * gateway.PER_CLIENT
    assert login()[0] == 429 and login(client="203.0.113.2")[0] == 303            # 只挡这个来源
    now[0] += gateway.WINDOW + 1
    assert login()[0] == 303


def test_unreachable_desk_is_reported(gate):
    call, login, _, _, guard, desk = gate
    gateway.save_password(PASSWORD, guard.path)
    token = cookie(login())
    desk.shutdown()
    desk.server_close()
    assert call("GET", "/api/live", Cookie=token)[0] == 502


def test_open_mode_is_read_only(gate, tmp_path):
    _, _, seen, _, _, desk = gate
    front = ThreadingHTTPServer(("127.0.0.1", 0), gateway.make_handler(gateway.Guard(tmp_path / "none.json"), desk.server_address[1], public=True))
    threading.Thread(target=front.serve_forever, daemon=True).start()

    def status(method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", front.server_address[1], timeout=10)
        conn.request(method, path, body=body, headers={"Host": HOST, "Origin": ORIGIN, "Content-Type": "application/json"})
        code = conn.getresponse().status
        conn.close()
        return code

    assert status("GET", "/") == 200 and status("GET", "/api/paper") == 200 and status("GET", "/login") == 303
    assert status("POST", "/api/watchlist", "{}") == 403 and status("DELETE", "/api/watchlist") == 501
    assert [s[0] for s in seen] == ["GET", "GET"]                                # 写请求到不了界面
    front.shutdown()
