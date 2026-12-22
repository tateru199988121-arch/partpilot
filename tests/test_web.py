"""Exercise the HTTP handler and real service with in-memory HTTP transport."""
from io import BytesIO
import json
from pathlib import Path
import re
import secrets
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from partpilot.config import Config
from partpilot.service import Service
from partpilot.web import Handler, Server

RAW = Path(__file__).resolve().parents[1] / "data/sample"


@pytest.fixture
def web(tmp_path, monkeypatch):
    svc = Service(Config(raw_dir=str(RAW), clean_dir=str(tmp_path / "clean"),
                         state_dir=str(tmp_path / "state"), mode="demo"))
    password = secrets.token_urlsafe(18)
    svc.users.create_user("engineer", password, "component", commodity_group="被動元件")
    svc.users.create_user("planner", password, "plant_control", plant="PLANT-A")
    svc.users.create_user("admin", password, "admin")
    svc.run_clean({"username": "admin", "role": "admin"})
    monkeypatch.setattr(Server, "server_bind", lambda self: None)
    monkeypatch.setattr(Server, "server_activate", lambda self: None)
    server = Server(("127.0.0.1", 0), svc)
    try:
        yield server, password
    finally:
        server.server_close()


def request(server, path, *, method="GET", body="", cookie="", content_type="application/json",
            ip="127.0.0.1"):
    data = body.encode()
    incoming = BytesIO(
        f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nCookie: {cookie}\r\n"
        f"Content-Type: {content_type}\r\nContent-Length: {len(data)}\r\n\r\n".encode() + data)
    outgoing = BytesIO()
    Handler(SimpleNamespace(makefile=lambda *_: incoming, sendall=outgoing.write), (ip, 1234), server)
    head, _, text = outgoing.getvalue().decode().partition("\r\n\r\n")
    status, *headers = head.split("\r\n")
    return int(status.split()[1]), dict(header.split(": ", 1) for header in headers), text


def login(web, user, password=None, **kwargs):
    return request(web[0], "/login", method="POST", content_type="application/x-www-form-urlencoded",
                   body=urlencode({"username": user, "password": web[1] if password is None else password}),
                   **kwargs)


def session(web, user):
    status, headers, _ = login(web, user)
    assert status == 303
    return headers["Set-Cookie"].split(";", 1)[0]


def test_review_renders_structured_options(web):
    """Candidate summaries display the original JSON records under their zero-based indexes."""
    server, _ = web
    cookie = session(web, "engineer")
    user = {"username": "engineer", "role": "component", "commodity_group": "被動元件"}
    item = next(row for row in server.service.review_items(user) if row["Options"])
    status, _, html = request(server, "/review", cookie=cookie)
    assert status == 200
    row = re.search(r'<tr data-id="' + item["ReviewID"] + r'">(.+?)</tr>', html, re.S)[1]
    expected = json.dumps(item["Options"][0], ensure_ascii=False)
    from html import unescape
    assert "0: " + expected in unescape(row.split("<td>")[5])


def test_login_failure_html(web):
    """An invalid password returns the login form with a generic error."""
    status, headers, html = login(web, "planner", "incorrect")
    assert status == 403
    assert headers["Content-Type"].startswith("text/html")
    assert 'action="/login"' in html and "登入失敗" in html


def test_login_rate_limit(web):
    """After five failed attempts within the window the IP and account pair receives HTTP 429."""
    for _ in range(5):
        assert login(web, "planner", "incorrect")[0] == 403
    status, headers, _ = login(web, "PLANNER", "incorrect")
    assert status == 429 and int(headers["Retry-After"]) > 0
    assert login(web, "planner", ip="127.0.0.2")[0] == 303


def test_logout_requires_post_and_csrf(web):
    """Only a POST using the session's form token may clear the session."""
    server, _ = web
    cookie = session(web, "planner")
    assert request(server, "/logout", cookie=cookie)[0] == 405
    assert request(server, "/logout", method="POST", body="csrf=invalid", cookie=cookie)[0] == 403
    status, _, html = request(server, "/", cookie=cookie)
    assert status == 200
    token = re.search(r'name="csrf" value="([^"]+)"', html)[1]
    status, headers, _ = request(server, "/logout", method="POST", cookie=cookie,
                                 body=urlencode({"csrf": token}))
    assert status == 303 and "Max-Age=0" in headers["Set-Cookie"]
    assert request(server, "/", cookie=cookie)[0] == 303


def test_secure_cookie_is_opt_in(web, monkeypatch):
    """TLS deployments mark the cookie Secure; loopback HTTP remains usable by default."""
    monkeypatch.delenv("PARTPILOT_SECURE_COOKIE", raising=False)
    assert "; Secure" not in login(web, "planner")[1]["Set-Cookie"]
    monkeypatch.setenv("PARTPILOT_SECURE_COOKIE", "1")
    assert "; Secure" in login(web, "planner")[1]["Set-Cookie"]


def test_api_roles_and_status(web):
    """The real API keeps role boundaries and successful demo responses intact."""
    server, _ = web
    assert request(server, "/review")[1]["Location"] == "/login"
    planner = session(web, "planner")
    admin = session(web, "admin")
    engineer = session(web, "engineer")
    assert request(server, "/review", cookie=planner)[0] == 403
    assert request(server, "/api/review", method="POST", cookie=planner, body="{}")[0] == 403
    assert request(server, "/api/review", method="POST", cookie=engineer, body="{}")[0] == 400
    assert request(server, "/api/clean", method="POST", cookie=planner, body="{}")[0] == 403
    assert request(server, "/api/clean", method="POST", cookie=admin, body="{}")[0] == 200
    assert request(server, "/api/ask", method="POST", cookie=admin, body="{}")[0] == 403
    assert request(server, "/absent", cookie=planner)[0] == 404
    query = json.dumps({"question": "PLANT-A CAP-000101 庫存"})
    status, _, body = request(server, "/api/ask", method="POST", cookie=planner, body=query)
    assert status == 200 and json.loads(body)["raw_results"][0]["result"]["qty"] == 140


def test_malformed_json_is_localized(web):
    """Malformed JSON returns a localized 400 message without parser internals."""
    cookie = session(web, "planner")
    status, _, body = request(web[0], "/api/ask", method="POST", cookie=cookie, body="{")
    assert status == 400 and "JSON 格式無效" in body


def test_internal_error_and_request_log(web, monkeypatch, caplog):
    """Unexpected failures return 500 and correlate to a structured log without exception text."""
    server, _ = web
    cookie = session(web, "planner")

    def broken(_user):
        raise RuntimeError("internal diagnostic only")

    monkeypatch.setattr(server.service, "agent", broken)
    status, headers, body = request(server, "/api/ask", method="POST", cookie=cookie, body="{}")
    assert status == 500 and "internal diagnostic only" not in body
    event = next(json.loads(record.getMessage()) for record in caplog.records
                 if record.name == "partpilot.web" and record.levelname == "ERROR")
    assert event["request_id"] == headers["X-Request-ID"]
    assert event["error_type"] == "RuntimeError" and "internal diagnostic only" not in str(event)


def test_health_public_without_data(web):
    """Container liveness is available without a session and only returns status."""
    status, _, body = request(web[0], "/health")
    assert status == 200 and json.loads(body) == {"status": "ok"}


def test_login_per_ip_failure_cap_and_isolation(web):
    """同一 IP 輪換帳號噴灑有 per-IP 失敗上限；另一 IP 的合法登入不受影響。"""
    for i in range(20):
        assert login(web, f"nobody{i}", "x", ip="10.0.0.9")[0] == 403
    assert login(web, "nobody-extra", "x", ip="10.0.0.9")[0] == 429
    assert login(web, "planner", ip="10.0.0.10")[0] == 303


def test_login_table_full_evicts_oldest_instead_of_locking(web, monkeypatch):
    """追蹤表滿時淘汰最舊的 key，新來源的合法登入不得被 429。"""
    monkeypatch.setattr("partpilot.web.LOGIN_TRACKED_PAIRS", 3)
    for i in range(3):
        assert login(web, f"u{i}", "x", ip=f"10.1.0.{i}")[0] == 403
    assert login(web, "planner", ip="10.1.0.99")[0] == 303
    assert len(web[0].login_attempts) <= 3


def test_missing_llm_model_is_clear_chinese_error_not_500(web, monkeypatch):
    """真實模式缺 LLM_MODEL：回中文 503，不洩漏 SDK 細節，也不是籠統 500。"""
    server, _ = web
    cookie = session(web, "planner")
    server.service.cfg.mode = "real"
    server.service.cfg.api_key = "k" * 20
    server.service.cfg.model = ""
    status, _, body = request(server, "/api/ask", method="POST", cookie=cookie,
                              body=json.dumps({"question": "CAP-000101 庫存"}))
    assert status == 503
    msg = json.loads(body)["error"]
    assert "LLM_MODEL" in msg and "anthropic" not in msg.lower() and "Traceback" not in msg
