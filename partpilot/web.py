"""標準庫 HTTP 入口；所有資料操作交由 Service 授權。"""
from collections import OrderedDict
from html import escape
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import math
import os
import secrets
import threading
import time
from urllib.parse import parse_qs, urlsplit

from .llm import LLMError

LOG = logging.getLogger(__name__)
LOGIN_WINDOW = 300
LOGIN_ATTEMPTS = 5
LOGIN_IP_ATTEMPTS = 20
LOGIN_TRACKED_PAIRS = 4096
LOGIN_TRACKED_IPS = 4096


def _e(value):
    return escape(str(value), quote=True)


def _llm_hint(exc):
    """只回我們自己寫的中文設定提示；SDK 或套件的原始訊息一律不外露。"""
    text = str(exc)
    return text if text.startswith(("請設定", "請明確設定")) else "模型服務設定或連線異常。"


def _table(headers, rows):
    return "<table><thead><tr>" + "".join("<th>" + _e(h) + "</th>" for h in headers) + "</tr></thead><tbody>" + "".join(
        "<tr>" + "".join("<td>" + _e(cell) + "</td>" for cell in row) + "</tr>" for row in rows) + "</tbody></table>"


SCRIPT = """
async function post(path, data) {
  const r = await fetch(path, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(data)});
  if(r.redirected){location.href='/login'; throw new Error('請重新登入');}
  const body = await r.json();
  if(!r.ok) throw new Error(body.error || '操作失敗');
  return body;
}
"""


def _page(title, body, user=None, script="", csrf=""):
    nav = ""
    if user:
        links = '<a href="/admin">管理</a>' if user["role"] == "admin" else '<a href="/">問答</a>'
        if user["role"] == "component":
            links += ' <a href="/review">待確認資料</a>'
        nav = ('<nav>' + _e(user["username"]) + '（' + _e(user["role"]) + '） ' + links
               + ' <form method="post" action="/logout" class="logout">'
               + '<input type="hidden" name="csrf" value="' + _e(csrf) + '">'
               + '<button>登出</button></form></nav>')
    return ('<!doctype html><html lang="zh-Hant"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>' + _e(title) + '</title><style>'
            'body{font:16px system-ui,sans-serif;max-width:1200px;margin:32px auto;padding:0 20px;color:#172b40}'
            'nav{padding:12px;background:#eef3f8}a{margin:0 8px}button,input,select,textarea{font:inherit;padding:8px;margin:4px}'
            '.logout{display:inline}.logout button{color:#0000ee;text-decoration:underline;background:none;border:0;padding:0;margin:0 8px}'
            'textarea{width:95%;min-height:90px}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f5f7fa;padding:16px}'
            'table{border-collapse:collapse;width:100%;margin:16px 0}th,td{border:1px solid #ccd6df;padding:8px;text-align:left;vertical-align:top;overflow-wrap:anywhere}'
            '.error{color:#ac2430}button{cursor:pointer}button:disabled{cursor:default}small{display:block}</style>'
            + nav + '<h1>' + _e(title) + '</h1>' + body
            + ('<script>' + SCRIPT + script + '</script>' if script else '') + '</html>')


class Server(ThreadingHTTPServer):
    request_queue_size = 128
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address, service):
        self.service = service
        self.sessions = {}
        self.session_lock = threading.RLock()
        self.login_attempts = OrderedDict()
        self.login_ip_attempts = OrderedDict()
        self.login_lock = threading.Lock()
        super().__init__(address, Handler)

    def reserve_login(self, key):
        """key 為 (來源 IP, 帳號)。同時套用「IP＋帳號」與「單一 IP 全部帳號」兩種計數（各自獨立的表）。"""
        ip = key[0]
        with self.login_lock:
            now = time.monotonic()
            for table in (self.login_attempts, self.login_ip_attempts):
                for expired in [k for k, (until, _) in table.items() if until <= now]:
                    del table[expired]
            pair_until, pair_count = self.login_attempts.get(key, (now + LOGIN_WINDOW, 0))
            ip_until, ip_count = self.login_ip_attempts.get(ip, (now + LOGIN_WINDOW, 0))
            if pair_count >= LOGIN_ATTEMPTS:
                return math.ceil(pair_until - now)
            if ip_count >= LOGIN_IP_ATTEMPTS:
                return math.ceil(ip_until - now)
            for table, k, entry, cap in ((self.login_attempts, key, (pair_until, pair_count + 1), LOGIN_TRACKED_PAIRS),
                                         (self.login_ip_attempts, ip, (ip_until, ip_count + 1), LOGIN_TRACKED_IPS)):
                table[k] = entry
                table.move_to_end(k)
                while len(table) > cap:
                    table.popitem(last=False)
            return 0

    def release_login(self, key):
        """登入成功：清除該帳號的失敗計數，並讓來源 IP 的計數退一次。"""
        with self.login_lock:
            self.login_attempts.pop(key, None)
            if key[0] in self.login_ip_attempts:
                until, count = self.login_ip_attempts[key[0]]
                if count <= 1:
                    del self.login_ip_attempts[key[0]]
                else:
                    self.login_ip_attempts[key[0]] = (until, count - 1)


class Handler(BaseHTTPRequestHandler):
    server: Server
    def log_request(self, code="-", size="-"):
        LOG.info(json.dumps({"event": "http_request", "request_id": getattr(self, "request_id", None),
                             "method": self.command, "status": int(code) if code != "-" else None}))

    def _reply(self, status, content, content_type="application/json; charset=utf-8", headers=None):
        data = content.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Request-ID", self.request_id)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, status, value):
        self._reply(status, json.dumps(value, ensure_ascii=False))

    def _html(self, content, status=200, headers=None):
        self._reply(status, content, "text/html; charset=utf-8", headers)

    def _login_form(self, status=200, error="", headers=None):
        notice = '<p class="error" role="alert">' + _e(error) + '</p>' if error else ""
        self._html(_page("PartPilot 登入", notice + '<form method="post" action="/login">'
                         '<label>帳號 <input name="username" autocomplete="username" required></label><br>'
                         '<label>密碼 <input name="password" type="password" autocomplete="current-password" required></label>'
                         '<button>登入</button></form>'), status, headers)

    @staticmethod
    def _session_cookie(token, max_age):
        secure = os.getenv("PARTPILOT_SECURE_COOKIE", "").lower() in {"1", "true", "yes"}
        return f"partpilot_session={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}" + (
            "; Secure" if secure else "")

    def _redirect(self, destination, cookie=None):
        headers = {"Location": destination}
        if cookie:
            headers["Set-Cookie"] = cookie
        self._reply(303, "", headers=headers)

    def _token(self):
        cookie = SimpleCookie()
        cookie.load(self.headers.get("Cookie", ""))
        return cookie["partpilot_session"].value if "partpilot_session" in cookie else None

    def _session(self):
        token = self._token()
        with self.server.session_lock:
            now = time.monotonic()
            for key in [key for key, row in self.server.sessions.items() if row[1] < now]:
                del self.server.sessions[key]
            return self.server.sessions.get(token)

    def _body(self, form=False):
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 65536:
            raise ValueError("請求內容大小無效（上限 65536 bytes）")
        try:
            body = self.rfile.read(length).decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("請求內容須為 UTF-8") from None
        if form:
            return {key: values[0] for key, values in parse_qs(body).items()}
        if self.headers.get_content_type() != "application/json":
            raise ValueError("請使用 application/json")
        try:
            result = json.loads(body)
        except (json.JSONDecodeError, RecursionError):
            raise ValueError("JSON 格式無效") from None
        if not isinstance(result, dict):
            raise ValueError("請求必須為 JSON 物件")
        return result

    def _guard(self, user, roles, action):
        self.server.service._require(user, roles, action)

    def do_GET(self):
        self._handle(False)

    def do_POST(self):
        self._handle(True)

    def _handle(self, post):
        self.request_id = secrets.token_hex(16)
        try:
            path = urlsplit(self.path).path
            svc = self.server.service
            if not post and path == "/health":
                self._json(200, {"status": "ok"})
                return
            if post:
                origin = self.headers.get("Origin")
                if origin and urlsplit(origin).netloc != self.headers.get("Host"):
                    raise PermissionError("不接受外部來源的操作")
            if path == "/login":
                if not post:
                    self._login_form()
                else:
                    try:
                        data = self._body(form=True)
                    except ValueError as exc:
                        self._login_form(400, str(exc))
                        return
                    username = data.get("username", "")
                    key = (self.client_address[0], username.casefold()[:256])
                    retry = self.server.reserve_login(key)
                    if retry:
                        self._login_form(429, "登入嘗試次數過多，請稍後再試。", {"Retry-After": str(retry)})
                        return
                    user = svc.login(username, data.get("password", ""))
                    if user is None:
                        self._login_form(403, "登入失敗：帳號或密碼錯誤")
                        return
                    self.server.release_login(key)
                    token = secrets.token_urlsafe(32)
                    with self.server.session_lock:
                        self.server.sessions[token] = (user, time.monotonic() + 43200, secrets.token_urlsafe(32))
                    self._redirect("/admin" if user["role"] == "admin" else "/",
                                   self._session_cookie(token, 43200))
                return
            if path == "/logout" and not post:
                self._reply(405, json.dumps({"error": "請使用 POST 登出"}, ensure_ascii=False),
                            headers={"Allow": "POST"})
                return
            session = self._session()
            if not session:
                self._redirect("/login")
                return
            user, _, csrf = session
            if path == "/logout":
                token = self._body(form=True).get("csrf", "")
                if not secrets.compare_digest(token.encode("utf-8"), csrf.encode("ascii")):
                    raise PermissionError("登出驗證失敗，請重新整理頁面再試。")
                with self.server.session_lock:
                    self.server.sessions.pop(self._token(), None)
                self._redirect("/login", self._session_cookie("", 0))
            elif not post and path == "/":
                self._guard(user, {"supply_chain", "product_line", "plant_control", "component"}, "ask")
                self._html(_page("物料問答", '<p>內部系統，不提供外寄服務。資料基準日：2026-11-06。</p>'
                    '<p>目前 conv_id：<code id="conv">（新對話）</code> <button id="new">新對話</button></p>'
                    '<div id="history"></div><form id="ask"><textarea id="question" required placeholder="輸入問題"></textarea>'
                    '<button id="send">送出</button></form><p id="error" class="error"></p>', user, """
let conv=null;
document.getElementById('new').onclick=()=>{conv=null;document.getElementById('conv').textContent='（新對話）';document.getElementById('history').replaceChildren();};
document.getElementById('ask').onsubmit=async(e)=>{e.preventDefault(); const q=document.getElementById('question');const send=document.getElementById('send');
send.disabled=true;document.getElementById('error').textContent='';
try{const r=await post('/api/ask',{question:q.value,conv_id:conv});conv=r.conv_id;document.getElementById('conv').textContent=conv;
const box=document.createElement('section');const question=document.createElement('p');question.textContent=q.value;const answer=document.createElement('pre');answer.textContent=r.summary;
const details=document.createElement('details');const label=document.createElement('summary');label.textContent='原始 JSON';const raw=document.createElement('pre');raw.textContent=JSON.stringify(r.raw_results,null,2);details.append(label,raw);
const usage=document.createElement('small');usage.textContent='本題 tokens：'+JSON.stringify(r.usage)+'；工具次數：'+r.tool_calls;
box.append(question,answer,details,usage);document.getElementById('history').append(box);q.value='';}
catch(err){document.getElementById('error').textContent=err.message;}finally{send.disabled=false;}};
""", csrf=csrf))
            elif not post and path == "/review":
                self._guard(user, {"component"}, "review")
                rows = []
                for item in svc.review_items(user):
                    rid = _e(item["ReviewID"])
                    raw_options = item.get("Options", [])
                    options_html = ''.join('<option value="' + str(i) + '">' + _e(str(i) + ': ' + json.dumps(option, ensure_ascii=False)[:500]) + '</option>' for i, option in enumerate(raw_options))
                    action = '<select class="choice"><option value="">選擇候選索引</option>' + options_html + '</select>' if item.get("Kind", "").endswith("conflict") else ''
                    if item.get("can_approve"):
                        action += '<button type="button" data-decision="approve">核准</button><button type="button" data-decision="reject">駁回</button>'
                    else:
                        action = _e(item.get("approval_note", "不可核准"))
                    cells = [item["ReviewID"], item["Kind"], item["Key"], item["Reason"],
                             '\n'.join(str(i) + ': ' + json.dumps(c, ensure_ascii=False)[:800] for i, c in enumerate(raw_options))]
                    rows.append('<tr data-id="' + rid + '">' + ''.join('<td>' + _e(c) + '</td>' for c in cells) + '<td>' + action + '</td></tr>')
                table = '<table><tr>' + ''.join('<th>' + h + '</th>' for h in ["ReviewID", "Kind", "Key", "Reason", "Options 摘要（索引從 0 開始）", "決定"]) + '</tr>' + ''.join(rows) + '</table>'
                records = svc.own_approvals(user)
                body = '<p id="error" class="error"></p>' + table + '<h2>我的核准紀錄</h2>' + _table(
                    ["ReviewID", "決定", "候選", "核准者", "時間"],
                    [[r["ReviewID"], r["decision"], r.get("choice"), r["by"], r["at"]] for r in records])
                self._html(_page("待人工確認", body, user, """
document.querySelectorAll('button[data-decision]').forEach(b=>b.onclick=async()=>{const row=b.closest('tr');const select=row.querySelector('.choice');
row.querySelectorAll('button').forEach(x=>x.disabled=true);
try{await post('/api/review',{review_id:row.dataset.id,decision:b.dataset.decision,choice:select&&select.value!==''?Number(select.value):null});location.reload();}
catch(err){document.getElementById('error').textContent=err.message;row.querySelectorAll('button').forEach(x=>x.disabled=false);}});
""", csrf=csrf))
            elif not post and path == "/admin":
                self._guard(user, {"admin"}, "admin")
                audit = svc.audit_view(user)
                usage = svc.usage_summary(user)
                body = '<button id="clean">執行資料清理</button><pre id="status"></pre><h2>Token 用量彙總</h2><pre>' + _e(json.dumps(usage, ensure_ascii=False, indent=2)) + '</pre><h2>稽核紀錄</h2>' + _table(
                    ["時間", "帳號", "角色", "事件", "細節"],
                    [[r["ts"], r["username"], r["role"], r["event"], json.dumps(r["detail"], ensure_ascii=False)] for r in audit])
                self._html(_page("系統管理", body, user, """
document.getElementById('clean').onclick=async()=>{const b=document.getElementById('clean');b.disabled=true;
try{const r=await post('/api/clean',{});document.getElementById('status').textContent=JSON.stringify(r,null,2);}
catch(err){document.getElementById('status').textContent=err.message;}finally{b.disabled=false;}};
""", csrf=csrf))
            elif post and path == "/api/ask":
                self._guard(user, {"supply_chain", "product_line", "plant_control", "component"}, "ask")
                data = self._body()
                self._json(200, svc.agent(user).ask(data.get("question"), data.get("conv_id")))
            elif post and path == "/api/review":
                self._guard(user, {"component"}, "review")
                data = self._body()
                self._json(200, svc.decide(user, data.get("review_id"), data.get("decision"), data.get("choice")))
            elif post and path == "/api/clean":
                self._guard(user, {"admin"}, "clean")
                self._body()
                self._json(200, svc.run_clean(user))
            else:
                self._json(404, {"error": "找不到此頁面或操作"})
        except LLMError as exc:
            LOG.error(json.dumps({"event": "llm_unavailable", "request_id": self.request_id}))
            self._json(503, {"error": "模型服務尚未就緒：" + _llm_hint(exc) + "。請洽系統管理員。"})
        except Exception as exc:
            if isinstance(exc, PermissionError) and exc.errno is None:
                self._json(403, {"error": str(exc)})
            elif isinstance(exc, ValueError) and not isinstance(exc, (json.JSONDecodeError, UnicodeError)):
                self._json(400, {"error": str(exc)})
            else:
                LOG.error(json.dumps({"event": "http_error", "request_id": self.request_id,
                                      "error_type": type(exc).__name__}))
                self._json(500, {"error": "操作失敗，請洽系統管理員查看錯誤紀錄"})


def serve(service, host="127.0.0.1", port=18765):
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    with Server((host, port), service) as server:
        LOG.info(json.dumps({"event": "http_listening", "url": f"http://{host}:{port}"}))
        server.serve_forever()
