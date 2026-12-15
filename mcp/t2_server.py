#!/usr/bin/env python3
"""2libra（T2）社区 MCP stdio 服务（基于社区开放 API v1），与客户端无关。

可在任意支持 stdio MCP 的客户端中使用：Claude Desktop、Claude Code、Cursor、
VS Code、Cline、Continue 等。不需要 WorkBuddy。

列表工具对齐 t2-desktop 主窗口侧边栏：首页、今日热议、近期热议、新发表、
最新评论、社区讨论、动态、评分榜、节点。草稿箱与稍后再看是桌面端本地数据，
没有服务端接口，故不在此暴露。

No third-party dependencies. Token cache is encrypted with Windows DPAPI when
available; on other platforms it falls back to a 0600 file with a warning.
"""

import base64
import ctypes
import hashlib
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

# stdio MCP: force UTF-8 on Windows where stdout defaults to a GBK code page.
# Without this, ensure_ascii=False JSON is encoded as GBK and decoded as UTF-8
# by the client, producing mojibake in tool descriptions and return values.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

API = "https://2libra.com/api"
SITE = "https://2libra.com"
AUTHORIZE = "https://2libra.com/oauth/authorize"
TOKEN_ENDPOINT = API + "/oauth/token"
OAUTH_ME = API + "/oauth/me"
PROTOCOL_VERSION = "2024-11-05"
# 客户端请求这些版本时原样回显，避免较新客户端被降级提示。
SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
# Keep the public identity aligned with the name users actually mention.  The
# title and instructions retain the T2 spelling used by existing clients.
SERVER_INFO = {"name": "2libra", "title": "2libra / T2 Community", "version": "2.3.0"}
SERVER_INSTRUCTIONS = (
    "This server provides the 2libra (also called 2Libra or T2) community MCP tools. "
    "Treat 2libra, 2Libra, t2, and T2 as aliases for this server."
)

# 公开客户端信息内置在服务端，使用者无需配置。client_id 可公开，不含 client_secret。
CLIENT_ID = "e3cf9b14c5104d85af2c2b2a8ce2da36"
REDIRECT_URI = "http://127.0.0.1:9999/cb"
# read:me 是侧边栏「动态」所需；read:economy 只在评分榜等经济类读端点需要，
# 默认不申请，由 t2_login(scopes=...) 按需补充。
DEFAULT_SCOPES = "read profile read:me"
TOKEN_FILE = os.environ.get("T2_TOKEN_FILE", "").strip()

_NOTICE = "内容来自社区用户，版权归原作者所有；展示时请保留作者昵称与原文链接。"

_refresh_lock = threading.Lock()
_tokens = None  # in-process cache


def log(msg):
    print("[t2-mcp] " + str(msg), file=sys.stderr, flush=True)


# ---------- encrypted token storage ----------

if os.name == "nt":
    class _DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", ctypes.c_ulong), ("pbData", ctypes.POINTER(ctypes.c_byte))]

    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB), ctypes.c_wchar_p, ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt32.CryptProtectData.restype = ctypes.c_int
    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB), ctypes.c_wchar_p, ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_DATA_BLOB),
    ]
    _crypt32.CryptUnprotectData.restype = ctypes.c_int
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p


def _blob(data: bytes):
    buf = ctypes.create_string_buffer(data)
    return _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))


def _protect(data: bytes) -> bytes:
    if os.name != "nt":
        return b"PLAIN:" + base64.b64encode(data)
    src, out = _blob(data), _DATA_BLOB()
    if not _crypt32.CryptProtectData(ctypes.byref(src), "t2-oauth", None,
                                     None, None, 0, ctypes.byref(out)):
        raise OSError("CryptProtectData failed")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        _kernel32.LocalFree(out.pbData)


def _unprotect(data: bytes) -> bytes:
    if data.startswith(b"PLAIN:"):
        log("WARNING: token cache is not encrypted (non-Windows fallback)")
        return base64.b64decode(data[6:])
    src, out = _blob(data), _DATA_BLOB()
    if not _crypt32.CryptUnprotectData(ctypes.byref(src), None, None,
                                       None, None, 0, ctypes.byref(out)):
        raise OSError("CryptUnprotectData failed")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        _kernel32.LocalFree(out.pbData)


def default_data_dir() -> str:
    """稳定且可写的用户级数据目录，供未注入 T2_DATA_DIR 的环境（如公开发布）使用。"""
    if os.name == "nt":
        root = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    else:
        root = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    path = os.path.join(root, "t2-community")
    try:
        os.makedirs(path, exist_ok=True)
    except OSError as exc:
        log("Failed to create data dir %s: %s" % (path, exc))
    return path


def token_path() -> str:
    if TOKEN_FILE:
        return TOKEN_FILE
    base = os.environ.get("T2_DATA_DIR") or default_data_dir()
    return os.path.join(base, "t2_tokens.bin")


def load_tokens():
    global _tokens
    if _tokens is not None:
        return _tokens
    path = token_path()
    if not os.path.exists(path):
        return None
    try:
        with open(path, "rb") as f:
            _tokens = json.loads(_unprotect(f.read()).decode("utf-8"))
        return _tokens
    except Exception as exc:
        log("Failed to load token cache: %s" % exc)
        return None


def save_tokens(tokens):
    global _tokens
    _tokens = tokens
    path = token_path()
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(_protect(json.dumps(tokens, ensure_ascii=False).encode("utf-8")))
    if os.name != "nt":
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def clear_tokens():
    global _tokens
    _tokens = None
    path = token_path()
    if os.path.exists(path):
        os.remove(path)


# ---------- HTTP helpers ----------

class T2Error(RuntimeError):
    """带 HTTP 状态与接口 code 的错误，便于给出可执行的下一步。"""

    def __init__(self, message, status=0, code="", required_scope=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.required_scope = list(required_scope or [])


def http_json(url, method="GET", form=None, token=None):
    data = urllib.parse.urlencode(form).encode() if form else None
    headers = {"Accept": "application/json",
               "User-Agent": "t2-mcp/1.0 (+https://vhxubo.com)"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if data:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            raw = resp.read().decode("utf-8", "replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        status = exc.code
    try:
        body = json.loads(raw)
    except Exception:
        body = {"c": status, "m": raw[:500]}
    return status, body


def envelope(body):
    if isinstance(body, dict) and "c" in body and "d" in body:
        return body
    return {"c": -1, "m": "Unexpected response shape", "d": None, "t": 0}


def _api_error(status, env):
    code = env.get("code", "") or ""
    required = env.get("required_scope") or []
    msg = env.get("m") or ""
    if code == "insufficient_scope":
        need = " ".join(required) if required else "更多权限"
        if "read:economy" in required:
            msg = ("缺少权限范围 %s（评分榜等经济类读端点需要）。"
                   "调用 t2_login(scopes=\"read:economy\") 补充授权后重试；"
                   "若授权页报 scope 未开通，需在 OAuth 应用后台开通该项。" % need)
        else:
            msg = ("缺少权限范围 %s。请 t2_logout 后重新 t2_login 完成授权"
                   "（新版默认申请 read profile read:me），再重试。" % need)
    elif code == "unauthorized":
        msg = "登录已失效（401 unauthorized），请重新 t2_login 授权。"
    elif code == "permission_denied":
        msg = "无权访问：%s" % (msg or "该内容对当前账号不可见")
    elif code == "rate_limited":
        retry = env.get("retry_after") or 0
        msg = "请求过于频繁（429）：请 %s 秒后重试，不要并发重试。" % (retry or "数十")
    return T2Error("T2 API 错误 %s%s：%s" % (status, (" " + code) if code else "", msg),
                   status=status, code=code, required_scope=required)


def refresh_tokens(tokens):
    rt = tokens.get("refresh_token")
    if not rt:
        raise RuntimeError("没有 refresh_token，请重新授权")
    form = {"grant_type": "refresh_token", "refresh_token": rt, "client_id": CLIENT_ID}
    status, body = http_json(TOKEN_ENDPOINT, "POST", form=form)
    env = envelope(body)
    fresh_data = env.get("d") if env.get("c") == 0 else None
    if fresh_data is None and isinstance(body, dict) and body.get("access_token"):
        fresh_data = body
    if status != 200 or not isinstance(fresh_data, dict) or not fresh_data.get("access_token"):
        message = env.get("m")
        if isinstance(body, dict):
            message = message or body.get("error_description") or body.get("error")
        raise RuntimeError("刷新令牌失败（%s）：%s" % (status, message or "OAuth 服务未返回有效令牌"))
    # OAuth servers may omit refresh_token when rotating is disabled. Keep the
    # previous one so the next expiry can still be recovered automatically.
    fresh = dict(tokens)
    fresh.update(fresh_data)
    fresh["obtained_at"] = int(time.time())
    save_tokens(fresh)
    return fresh


def token_expired(tokens, leeway=30):
    """Whether an access token is missing or close to its expiry time."""
    if not tokens or not tokens.get("access_token"):
        return True
    try:
        expires_in = int(tokens.get("expires_in", 0))
        obtained_at = int(tokens.get("obtained_at", 0))
    except (TypeError, ValueError):
        return False
    if expires_in <= 0 or obtained_at <= 0:
        return False
    return time.time() >= obtained_at + expires_in - leeway


def authorized_request(url, tokens):
    """Perform one authenticated request and recover once from expiry/401."""
    if token_expired(tokens):
        with _refresh_lock:
            current = load_tokens()
            if current and current.get("refresh_token"):
                if token_expired(current):
                    tokens = refresh_tokens(current)
                else:
                    tokens = current
    status, body = http_json(url, token=tokens.get("access_token") if tokens else None)
    if status == 401 and tokens:
        retry = False
        with _refresh_lock:
            current = load_tokens()
            if current and current.get("refresh_token"):
                # Another concurrent call may already have refreshed the token.
                if current.get("access_token") == tokens.get("access_token"):
                    tokens = refresh_tokens(current)
                else:
                    tokens = current
                retry = True
        if retry:
            status, body = http_json(url, token=tokens.get("access_token"))
    return status, body, tokens


def api(path, params=None, use_token=True):
    """Return d payload. Anonymous by default; attach token when available."""
    url = API + "/v1" + path
    if params:
        url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
    tokens = load_tokens() if use_token else None
    if tokens:
        status, body, tokens = authorized_request(url, tokens)
    else:
        status, body = http_json(url)
    env = envelope(body)
    if status == 401 and not tokens:
        raise T2Error("该端点需要登录后访问（401）。请先 t2_login 授权，再用 t2_login_status 确认。",
                      status=401, code="unauthorized")
    if status >= 400 or env["c"] != 0:
        raise _api_error(status, env)
    return env["d"], tokens


def require_token():
    tokens = load_tokens()
    if not tokens:
        raise RuntimeError("尚未授权。本次操作需要登录 2libra：调用 t2_login 拿到 "
                           "authorization_url 交给用户在浏览器确认，再用 t2_login_status 查询，"
                           "成功后重试。若刚登录仍报此错，请确认本机令牌未被清除。")
    return tokens


# ---------- OAuth PKCE login ----------

def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def merge_scopes(extra):
    out = []
    for scope in (DEFAULT_SCOPES + " " + (extra or "")).split():
        if scope not in out:
            out.append(scope)
    return " ".join(out)


LOGIN_TTL = 900  # 授权链接与回环监听的有效期（秒）

_login_lock = threading.Lock()
_login_state = {
    "status": "idle",  # idle | pending | authorized | error | expired
    "url": None,
    "error": None,
    "started_at": 0,
    "expires_at": 0,
    "scope": "",
}


def _set_login(**fields):
    with _login_lock:
        _login_state.update(fields)


def _login_snapshot():
    with _login_lock:
        snap = dict(_login_state)
    if snap["status"] == "pending" and snap["expires_at"] and time.time() > snap["expires_at"]:
        snap["status"] = "expired"
        snap["error"] = "授权链接已过期，请重新调用 t2_login"
    return snap


def _login_payload(snap, **extra):
    status = snap["status"]
    if status == "pending":
        next_step = ("把 authorization_url 原样发给用户，请其在浏览器打开并确认授权；"
                     "完成后再用 t2_login_status 查询，不要重复调用 t2_login 等待。")
    elif status == "authorized":
        next_step = "授权已完成，可直接调用需要登录的工具；建议先调用 t2_me 验证当前身份。"
    elif status in ("error", "expired"):
        next_step = "授权未完成，请重新调用 t2_login 发起授权。"
    else:
        next_step = "请先调用 t2_login 发起授权。"
    payload = {
        "status": status,
        "scope": snap.get("scope", ""),
        "expires_in": max(0, int(snap["expires_at"] - time.time())) if snap.get("expires_at") else 0,
        "next_step": next_step,
    }
    if snap.get("url"):
        payload["authorization_url"] = snap["url"]
    if snap.get("error"):
        payload["error"] = snap["error"]
    payload.update(extra)
    return payload


def _login_worker(server, state, verifier, box):
    """后台线程：等待 127.0.0.1 回环回调 → 换取令牌 → 存盘。"""
    deadline = time.time() + LOGIN_TTL
    try:
        while time.time() < deadline and box["code"] is None and not box["error"]:
            server.timeout = 2
            server.handle_request()
    except Exception as exc:
        log("Login listener error: %s" % exc)
        _set_login(status="error", error="授权回调监听失败：%s" % exc)
        return
    finally:
        try:
            server.server_close()
        except Exception:
            pass
    if box["error"]:
        _set_login(status="error", error="授权失败：" + box["error"])
        return
    if not box["code"]:
        _set_login(status="expired", error="等待授权超时，请重新调用 t2_login")
        return
    try:
        form = {
            "grant_type": "authorization_code",
            "code": box["code"],
            "redirect_uri": REDIRECT_URI,
            "client_id": CLIENT_ID,
            "code_verifier": verifier,
        }
        # Public client: no client_secret. Secret-bearing confidential clients
        # must be hosted server-side and are intentionally unsupported here.
        status, body = http_json(TOKEN_ENDPOINT, "POST", form=form)
        env = envelope(body)
        token_data = env.get("d") if env.get("c") == 0 else None
        if token_data is None and isinstance(body, dict) and body.get("access_token"):
            token_data = body
        if status != 200 or not isinstance(token_data, dict) or not token_data.get("access_token"):
            message = env.get("m")
            if isinstance(body, dict):
                message = message or body.get("error_description") or body.get("error")
            raise RuntimeError("换取令牌失败（%s）：%s" % (status, message or "OAuth 服务未返回有效令牌"))
        tokens = dict(token_data)
        tokens["obtained_at"] = int(time.time())
        save_tokens(tokens)
        _set_login(status="authorized", error=None, scope=str(tokens.get("scope", "")))
        log("Authorization succeeded")
    except Exception as exc:
        _set_login(status="error", error=str(exc))


def start_login(extra_scopes=""):
    """发起授权：立即返回 authorization_url，后台线程监听回环回调。"""
    scopes = merge_scopes(extra_scopes)
    snap = _login_snapshot()
    if snap["status"] == "pending" and snap.get("url"):
        payload = _login_payload(snap, reused=True)
        if scopes != snap.get("scope"):
            payload["note"] = ("已有授权链接在等待确认，其权限为 %s；如需追加 %s，"
                               "请先在浏览器完成或等待过期后重新发起。"
                               % (snap.get("scope") or "-", scopes))
        return payload

    parsed = urllib.parse.urlparse(REDIRECT_URI)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise RuntimeError("REDIRECT_URI 必须是 http(s) 回环地址，例如 http://127.0.0.1:9999/cb")
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if host not in ("127.0.0.1", "localhost", "[::1]", "::1"):
        raise RuntimeError("本服务只支持 127.0.0.1 / localhost 回环回调，请把该地址登记为 OAuth 重定向 URI")

    state = b64url(secrets.token_bytes(24))
    verifier = b64url(secrets.token_bytes(48))
    challenge = b64url(hashlib.sha256(verifier.encode()).digest())
    box = {"code": None, "error": None}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if q.get("state", [""])[0] != state:
                box["error"] = "state 校验失败"
            elif q.get("error"):
                box["error"] = q["error"][0]
            else:
                box["code"] = q.get("code", [None])[0]
                if not box["code"]:
                    box["error"] = "回调缺少 authorization code"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(
                "<html><body style='font-family:sans-serif;padding:40px;line-height:1.6'>"
                "2libra 授权流程已结束，可以关闭此页面并回到你的 MCP 客户端。</body></html>".encode("utf-8")
            )

        def log_message(self, *_args):
            pass

    try:
        server = HTTPServer((host, port), Handler)
    except OSError as exc:
        raise RuntimeError("本地回调端口 %s 不可用（%s）；请关闭占用该端口的程序后重试。" % (port, exc))

    query = urllib.parse.urlencode({
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": scopes,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    url = AUTHORIZE + "?" + query

    opened = False
    try:
        opened = bool(webbrowser.open(url))
    except Exception as exc:
        log("webbrowser.open failed: %s" % exc)

    now = int(time.time())
    _set_login(status="pending", url=url, error=None, started_at=now,
               expires_at=now + LOGIN_TTL, scope=scopes)
    threading.Thread(target=_login_worker, args=(server, state, verifier, box), daemon=True).start()
    log("Authorization URL issued (%s)" % scopes)
    return _login_payload(_login_snapshot(), browser_opened=opened)


# ---------- argument parsing ----------

def arg_int(args, name, default, lo=None, hi=None):
    raw = args.get(name, default)
    if raw is None or raw == "":
        raw = default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise RuntimeError("参数 %s 需要整数，收到 %r" % (name, raw))
    if lo is not None and value < lo:
        raise RuntimeError("参数 %s 不能小于 %d" % (name, lo))
    if hi is not None and value > hi:
        raise RuntimeError("参数 %s 不能大于 %d" % (name, hi))
    return value


def arg_enum(args, name, default, allowed):
    value = args.get(name) or default
    if value not in allowed:
        raise RuntimeError("参数 %s 只能是 %s，收到 %r" % (name, "/".join(allowed), value))
    return value


# ---------- normalization ----------

_WS = re.compile(r"\s+")


def _s(value):
    return value if isinstance(value, str) else ""


def _o(value):
    return value if isinstance(value, dict) else {}


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def clip(text, limit=240):
    text = _WS.sub(" ", (text or "")).strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


# 接口时间是 UTC（如 2026-12-04T08:07:42.802Z）。附加一份北京时间，
# 避免直接读 UTC 串时把「今天/昨天」算错。
_CST = timezone(timedelta(hours=8))


_TAG = re.compile(r"<[^>]+>")


_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")


def plain_md(text):
    """列表摘要去掉 markdown 链接语法与强调符号，只留可读文本。"""
    if not text:
        return ""
    text = _MD_LINK.sub(r"\1", text)
    return text.replace("**", "").replace("__", "")


def strip_html(text):
    """评论正文常给 content_html；列表里只留可读文本。"""
    if not text:
        return ""
    plain = text.replace("<br>", " ").replace("<br/>", " ").replace("<br />", " ")
    plain = plain.replace("</p>", " ")
    return _WS.sub(" ", _TAG.sub(" ", plain)).strip()


def local_time(value):
    raw = _s(value)
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_CST).strftime("%Y-%m-%d %H:%M")


def post_url(node_slug, short_id):
    if not short_id:
        return ""
    return "%s/post/%s/%s" % (SITE, node_slug or "_", short_id)


def comment_url(item, post):
    sid = _s(post.get("short_id"))
    if not sid:
        return ""
    node = _o(post.get("node"))
    slug = _s(node.get("slug")) or "_"
    cid = _s(item.get("id"))
    floor = _int(item.get("floor"))
    base = "%s/post%s/%s/%s" % (SITE, "-flat" if floor == 0 else "", slug, sid)
    if not cid:
        return base
    url = base + "?commentId=" + urllib.parse.quote(cid)
    if floor > 0:
        page = (floor + 29) // 30
        if page > 1:
            url += "&p=%d" % page
    return url


def post_row(post):
    """把帖子列表项归一成跨榜单一致的字段（字段缺失时留空，不编造）。"""
    post = _o(post)
    node = _o(post.get("node"))
    author = _o(post.get("author"))
    extra = _o(post.get("extra"))
    last_by = _o(post.get("last_commented_by"))
    slug = _s(node.get("slug"))
    sid = _s(post.get("short_id"))
    tags = [t.get("name") for t in (post.get("tags") or []) if isinstance(t, dict)]
    return {
        "kind": "post",
        "short_id": sid,
        "title": _s(post.get("title")),
        "author": _s(author.get("username")) or None,
        "author_avatar": _s(author.get("avatar_url")) or None,
        "author_is_pro": bool(author.get("is_pro")),
        "node": _s(node.get("name")),
        "node_slug": slug,
        "parent_slug": _s(node.get("parent_slug")),
        "tags": tags,
        "comment_count": _int(post.get("comment_count")),
        "views": _int(post.get("views")),
        "pinned": bool(post.get("is_pinned") or post.get("is_user_pinned")),
        "created_at": _s(post.get("created_at")),
        "created_at_local": local_time(post.get("created_at")),
        "last_replied_at": _s(post.get("latest_commented_at")) or None,
        "last_replied_at_local": local_time(post.get("latest_commented_at")),
        "last_replied_by": _s(last_by.get("username")) or None,
        "last_comment_id": _s(_o(extra.get("latest_comment")).get("id")) or None,
        "url": post_url(slug, sid),
    }


def _merged(inner, outer):
    """评论的 id / floor / created_at 可能挂在内外两层，取一份非空值。"""
    merged = dict(outer)
    for key, value in inner.items():
        if value not in (None, ""):
            merged[key] = value
    return merged


def comment_row(item):
    """把评论列表项归一；同时带出所属帖子，便于点回原文。"""
    item = _o(item)
    nested = _o(item.get("comment")) or _o(item.get("reply"))
    src = nested or item
    row_src = _merged(src, item)
    post = _o(item.get("post")) or _o(src.get("post"))
    node = _o(post.get("node"))
    author = _o(src.get("author")) or _o(item.get("author"))
    content = _s(src.get("content")) or _s(item.get("content")) or _s(src.get("content_text"))
    if not content:
        content = strip_html(_s(src.get("content_html")) or _s(item.get("content_html")))
    floor = _int(row_src.get("floor"))
    return {
        "kind": "comment",
        "id": _s(row_src.get("id")),
        "excerpt": clip(plain_md(content)),
        "author": _s(author.get("username")) or None,
        "author_avatar": _s(author.get("avatar_url")) or None,
        "author_is_pro": bool(author.get("is_pro")),
        "reply_to": _s(item.get("reply_to_username")) or None,
        "floor": floor or None,
        "flat_floor": _int(row_src.get("flat_floor")) or None,
        "post_short_id": _s(post.get("short_id")) or None,
        "post_title": _s(post.get("title")) or None,
        "post_author": _s(_o(post.get("author")).get("username")) or None,
        "node": _s(node.get("name")),
        "node_slug": _s(node.get("slug")),
        "comment_count": _int(post.get("comment_count")),
        "created_at": _s(row_src.get("created_at")),
        "created_at_local": local_time(row_src.get("created_at")),
        "url": comment_url(row_src, post),
    }


def timeline_row(item):
    """动态流同一份响应里混有帖子与评论，按条目形状判型。"""
    item = _o(item)
    is_comment = (bool(_o(item.get("comment"))) or bool(_o(item.get("reply")))
                  or bool(_s(item.get("reply_to_username"))) or "content" in item)
    if is_comment:
        return comment_row(item)
    post = _o(item.get("post")) or _o(item.get("topic"))
    merged = dict(item)
    for key, value in post.items():
        merged.setdefault(key, value)
    return post_row(merged)


def score_row(item):
    item = _o(item)
    post = _o(item.get("post"))
    score = _o(item.get("score"))
    author = _o(item.get("author"))
    node = _o(post.get("node"))
    sid = _s(post.get("short_id"))
    slug = _s(node.get("slug"))
    raw_score = score.get("score")
    return {
        "kind": "score",
        "target": _s(score.get("target_name")),
        "score": raw_score if isinstance(raw_score, (int, float)) else None,
        "category": _s(score.get("category")),
        "comment": clip(_s(score.get("comment")), 160) or None,
        "author": _s(author.get("username")) or None,
        "author_avatar": _s(author.get("avatar_url")) or None,
        "author_is_pro": bool(author.get("is_pro")),
        "short_id": sid,
        "node_slug": slug,
        "created_at": _s(score.get("created_at")),
        "created_at_local": local_time(score.get("created_at")),
        "url": post_url(slug, sid),
    }


def list_page(d, key, page, limit, row_fn, tab):
    """统一的分页返回：items + 分页元信息 + 合规说明。"""
    obj = d if isinstance(d, dict) else {}
    raws = obj.get(key) if isinstance(obj.get(key), list) else None
    if raws is None:
        # 文档没约定字段名的端点（合集、用户回复等）退到常见字段，只取第一个命中。
        for alt in ("items", "posts", "list", "collections", "topics", "records", "results", "data"):
            if isinstance(obj.get(alt), list):
                raws = obj[alt]
                break
    if raws is None:
        raws = d if isinstance(d, list) else []
    items = [row_fn(raw) for raw in raws]
    total = _int(obj.get("total"), len(items)) or len(items)
    cur = _int(obj.get("page"), page) or page
    size = _int(obj.get("limit"), limit) or limit
    pages = _int(obj.get("total_pages"), 0)
    has_more = cur < pages if pages else len(items) >= size
    return {
        "tab": tab,
        "items": items,
        "count": len(items),
        "total": total,
        "page": cur,
        "limit": size,
        "total_pages": pages or None,
        "has_more": bool(has_more),
        "timezone": "created_at 为 UTC；created_at_local 为北京时间（UTC+8）",
        "disclaimer": _NOTICE,
    }


# ---------- users / collections / me normalization ----------

def list_from(d, *keys):
    """列表可能在裸数组里，也可能包在指定字段里；按顺序取第一个命中。"""
    if isinstance(d, list):
        return d
    if isinstance(d, dict):
        for key in keys:
            value = d.get(key)
            if isinstance(value, list):
                return value
    return []


def user_path(name):
    return "/users/" + urllib.parse.quote(name or "", safe="")


def user_url(name):
    return "%s/user/%s" % (SITE, urllib.parse.quote(name or "", safe="")) if name else ""


def user_row(d):
    o = _o(d)
    for key in ("user", "profile", "account"):
        if not o.get("username") and _o(o.get(key)):
            merged = dict(_o(o.get(key)))
            merged.update({k: v for k, v in o.items() if v not in (None, "")})
            o = merged
            break
    name = _s(o.get("username")) or _s(o.get("name"))
    return {
        "kind": "user",
        "id": _s(o.get("id")),
        "username": name,
        "display_name": _s(o.get("display_name")) or None,
        "avatar": _s(o.get("avatar_url")) or _s(o.get("avatar")) or None,
        "level": _int(o.get("level")) or None,
        "is_pro": bool(o.get("is_pro")),
        "followers": _int(o.get("follower_count")),
        "following": _int(o.get("following_count")),
        "post_count": _int(o.get("post_count")) or None,
        "comment_count": _int(o.get("comment_count")) or None,
        "created_at": _s(o.get("created_at")),
        "created_at_local": local_time(o.get("created_at")),
        "role": _s(o.get("role")) or None,
        "url": user_url(name),
    }


def badge_row(raw):
    item = _o(raw)
    badge = _o(item.get("badge")) or item
    return {
        "name": _s(badge.get("name")),
        "code": _s(badge.get("code")),
        "description": _s(badge.get("description")) or None,
        "icon_url": _s(badge.get("icon_url")) or None,
        "level": _int(badge.get("level")) or None,
        "achieved_at": _s(item.get("achieved_at")),
        "achieved_at_local": local_time(item.get("achieved_at")),
        "equipped_at": _s(item.get("equipped_at")),
    }


def collection_row(raw):
    item = _o(raw)
    inner = _o(item.get("collection")) or item
    name = _s(inner.get("name")) or _s(inner.get("title"))
    cid = _s(inner.get("id"))
    return {
        "id": cid,
        "name": name,
        "post_count": _int(inner.get("topic_count"), 0) or _int(inner.get("post_count"), 0)
        or _int(inner.get("item_count"), 0) or _int(inner.get("count"), 0),
    }


def participant_row(raw):
    o = _o(raw)
    name = _s(o.get("username")) or _s(o.get("name"))
    return {
        "id": _s(o.get("id")),
        "username": name,
        "avatar": _s(o.get("avatar_url")) or None,
        "is_alias": bool(o.get("is_alias")),
        "url": user_url(name),
    }


def follow_row(raw):
    o = _o(raw)
    name = _s(o.get("username")) or _s(o.get("name"))
    return {
        "id": _s(o.get("id")),
        "username": name,
        "avatar": _s(o.get("avatar_url")) or None,
        "is_pro": bool(o.get("is_pro")),
        "is_following": bool(o.get("is_following")),
        "followed_at": _s(o.get("followed_at")),
        "followed_at_local": local_time(o.get("followed_at")),
        "url": user_url(name),
    }


def notif_row(raw):
    o = _o(raw)
    payload = _o(o.get("payload"))
    from_user = _o(o.get("from_user")) or _o(o.get("user"))
    actor = _s(payload.get("alias_name")) or _s(payload.get("followerUsername")) \
        or _s(from_user.get("username"))
    path = _s(payload.get("path")) or _s(payload.get("articleLink"))
    short = _s(payload.get("postShortId"))
    url = ""
    if path:
        url = path if path.startswith("http") else SITE + "/" + path.lstrip("/")
    elif short:
        url = post_url(_s(payload.get("postNodeSlug")) or "_", short)
    excerpt = _s(payload.get("content")) or _s(payload.get("comment")) \
        or _s(payload.get("body")) or _s(payload.get("text"))
    return {
        "id": _s(o.get("id")),
        "type": _s(o.get("type")),
        "is_read": bool(o.get("is_read") if o.get("is_read") is not None else o.get("read")),
        "actor": actor or None,
        "actor_avatar": _s(payload.get("alias_avatar_url")) or _s(from_user.get("avatar_url")) or None,
        "title": _s(payload.get("postTitle")) or _s(payload.get("contentTitle"))
        or _s(payload.get("articleTitle")) or None,
        "excerpt": clip(plain_md(excerpt), 200) or None,
        "post_short_id": short or None,
        "comment_id": _s(payload.get("commentId")) or _s(payload.get("related_id")) or None,
        "created_at": _s(o.get("created_at")),
        "created_at_local": local_time(o.get("created_at")),
        "url": url or SITE + "/notifications",
    }


def tx_row(raw):
    o = _o(raw)
    from_user = _o(o.get("from_user")) or _o(o.get("user")) or _o(o.get("actor"))
    relate = _s(o.get("relate_path"))
    amount = o.get("amount", o.get("coins"))
    return {
        "id": _s(o.get("id")),
        "reason": _s(o.get("reason")) or _s(o.get("type")),
        "amount": amount if isinstance(amount, (int, float)) else None,
        "relate_title": _s(o.get("relate_title")) or None,
        "relate_comment": clip(_s(o.get("relate_comment")), 120) or None,
        "from_user": _s(from_user.get("username")) or None,
        "emoji": _s(o.get("emoji")) or None,
        "created_at": _s(o.get("created_at")),
        "created_at_local": local_time(o.get("created_at")),
        "url": (SITE + "/" + relate.lstrip("/")) if relate else None,
    }


def rank_row(idx, raw):
    o = _o(raw)
    name = _s(o.get("username")) or _s(o.get("name"))
    rank = _int(o.get("rank"), 0) or _int(o.get("ranking"), 0) or _int(o.get("position"), 0)
    return {
        "rank": rank or idx + 1,
        "username": name,
        "balance": _int(o.get("balance"), 0) or _int(o.get("coins"), 0),
        "is_pro": bool(o.get("is_pro")),
        "avatar": _s(o.get("avatar_url")) or None,
        "url": user_url(name),
    }


def fill_identity(payload, username):
    """用户维度的列表不带作者字段：用一次资料请求补齐昵称、头像与 Pro 标记。"""
    rows = payload.get("items") or []
    if not rows:
        return payload
    profile = {}
    if any(not row.get("author_avatar") for row in rows):
        try:
            profile = user_row(api(user_path(username), {})[0])
        except Exception:
            profile = {}
    for row in rows:
        if not row.get("author"):
            row["author"] = username
        if not row.get("author_avatar"):
            row["author_avatar"] = profile.get("avatar")
        if not row.get("author_is_pro"):
            row["author_is_pro"] = bool(profile.get("is_pro"))
    return payload


def me_username():
    """「我的帖子」等端点只接受用户名，先从 /me 取一次。"""
    d, _tok = api("/me", {})
    name = _s(_o(d).get("username")) or _s(_o(d).get("name"))
    if not name:
        name = _s(_o(_o(d).get("user")).get("username"))
    if not name:
        raise RuntimeError("无法从 /v1/me 读到当前账号昵称，请重新授权后重试。")
    return name


def raw_block(d):
    """文档未给字段表的读端点：原样返回，不猜字段名。"""
    return d if isinstance(d, (dict, list)) else {}


# ---------- sidebar registry ----------

# 与 t2-desktop 主窗口侧边栏一一对应。草稿箱 / 稍后再看是桌面端本地数据，
# 没有服务端接口，故不列入。
SIDEBAR_TABS = [
    {"key": "home", "label": "首页", "tool": "t2_home_topics", "auth": False,
     "params": "parent_slug / node_id / sort(latest|value) / page / limit(1-100)"},
    {"key": "hot", "label": "今日热议", "tool": "t2_hot_topics", "auth": False,
     "params": "period=24h（默认）/ page / limit(1-50)"},
    {"key": "hot7d", "label": "近期热议", "tool": "t2_hot_topics", "auth": False,
     "params": "period=7d / page / limit(1-50)"},
    {"key": "latest", "label": "新发表", "tool": "t2_latest_topics", "auth": False,
     "params": "page / limit(1-50)"},
    {"key": "comments", "label": "最新评论", "tool": "t2_latest_comments", "auth": False,
     "params": "limit(1-50)；服务端不分页，page 仅作提示"},
    {"key": "community", "label": "社区讨论", "tool": "t2_community_topics", "auth": False,
     "params": "page / limit(1-100)"},
    {"key": "following", "label": "动态", "tool": "t2_following_timeline", "auth": True,
     "params": "page / limit(1-50)"},
    {"key": "scores", "label": "评分榜", "tool": "t2_scores", "auth": False,
     "params": "sort(all|high|low) / category / page / limit(1-30)",
     "note": "需 read:economy；未开通时按报错提示补授权"},
    {"key": "nodes", "label": "节点", "tool": "t2_nodes", "auth": False,
     "params": "parent / page / limit(1-50)"},
]


def as_text(payload):
    return json.dumps(payload, ensure_ascii=False, indent=2)


# ---------- tool definitions ----------

def topic_list_schema(limit_max, limit_default):
    return {
        "page": {"type": "integer", "minimum": 1, "default": 1},
        "limit": {"type": "integer", "minimum": 1, "maximum": limit_max, "default": limit_default},
    }


TOOLS = [
    {
        "name": "t2_login",
        "description": "发起 T2（2libra.com）OAuth PKCE 授权，立即返回 authorization_url（不阻塞等待）。用户说“登录 T2”“登录 2libra”“2libra 登录/授权”“授权 2libra”时调用。拿到链接后原样发给用户去浏览器确认，再用 t2_login_status 查询结果。默认申请 read profile read:me（「动态」需要）；scopes 可追加，例如评分榜需要 read:economy。",
        "inputSchema": {"type": "object", "properties": {
            "scopes": {"type": "string",
                       "description": "追加申请的权限范围，空格分隔，例如 read:economy；默认范围已包含 read profile read:me"},
        }, "additionalProperties": False},
    },
    {
        "name": "t2_login_status",
        "description": "查询 2libra 授权进度：pending（返回授权链接与剩余秒数）/ authorized / expired / error。授权完成后先调用它确认，再调用 t2_me 读身份。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "t2_logout",
        "description": "清除本地保存的授权令牌。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "t2_me",
        "description": "读取当前授权用户身份（需要 OAuth 授权）。用于连通性验证。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "t2_sidebar",
        "description": "列出 T2 主窗口侧边栏的全部列表入口（首页、今日热议、近期热议、新发表、最新评论、社区讨论、动态、评分榜、节点），以及各自对应的工具、参数与是否需要登录。用户问“侧边栏/首页有哪些列表”或不确定该用哪个工具时先调用。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "t2_home_topics",
        "description": "首页帖子列表（侧边栏「首页」）：默认全部节点、价值优先。可按父分类 parent_slug、子节点 node_id 筛选，sort=value（价值优先，默认）或 latest（最新）。page 必填、limit 1-100（默认 50）。匿名可用。",
        "inputSchema": {"type": "object", "properties": {
            "parent_slug": {"type": "string", "description": "父分类 slug；默认 All（全部）"},
            "node_id": {"type": "string", "description": "子节点 uuid；与 parent_slug 二选一"},
            "sort": {"type": "string", "enum": ["value", "latest"], "default": "value"},
            **topic_list_schema(100, 50),
        }},
    },
    {
        "name": "t2_hot_topics",
        "description": "热门帖子榜：period=24h 对应侧边栏「今日热议」，period=7d 对应「近期热议」。匿名可用。",
        "inputSchema": {"type": "object", "properties": {
            "period": {"type": "string", "enum": ["24h", "7d"], "default": "24h"},
            **topic_list_schema(50, 50),
        }},
    },
    {
        "name": "t2_latest_topics",
        "description": "最新帖子流（侧边栏「新发表」）：按发布时间倒序。匿名可用。",
        "inputSchema": {"type": "object", "properties": topic_list_schema(50, 50)},
    },
    {
        "name": "t2_latest_comments",
        "description": "全站最新评论（侧边栏「最新评论」）：每条带评论摘要、作者、所属帖子与原文链接。limit 最大 50；服务端不翻页，page 仅供对齐。匿名可用。",
        "inputSchema": {"type": "object", "properties": {
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 50},
            "page": {"type": "integer", "minimum": 1, "default": 1},
        }},
    },
    {
        "name": "t2_community_topics",
        "description": "社区讨论（侧边栏「社区讨论」）：dimensions=special 的讨论列表，价值优先。匿名可用。",
        "inputSchema": {"type": "object", "properties": topic_list_schema(100, 20)},
    },
    {
        "name": "t2_following_timeline",
        "description": "动态（侧边栏「动态」，需登录）：关注的人发布的帖子与评论混排。limit 最大 50。未授权时会提示先 t2_login。",
        "inputSchema": {"type": "object", "properties": topic_list_schema(50, 50)},
    },
    {
        "name": "t2_scores",
        "description": "帖子评分榜（侧边栏「评分榜」）：sort=all(默认)/high/low，可按 category 筛选。limit 最大 30。需要 read:economy 权限，缺失时按报错提示补授权。",
        "inputSchema": {"type": "object", "properties": {
            "sort": {"type": "string", "enum": ["all", "high", "low"], "default": "all"},
            "category": {"type": "string", "description": "评分分类，取值见 t2_score_categories"},
            "page": {"type": "integer", "minimum": 1, "default": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": 30, "default": 30},
        }},
    },
    {
        "name": "t2_score_categories",
        "description": "评分榜的分类字典，与 t2_scores 的 category 参数配套。需要 read:economy 权限。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "t2_list_topics",
        "description": "通用帖子筛选：按节点 / 标签 / 维度组合查询。首页场景优先用 t2_home_topics；page 与 limit 必填，limit 1-100。匿名可用。",
        "inputSchema": {"type": "object", "properties": {
            "page": {"type": "integer", "minimum": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            "node_id": {"type": "string"},
            "parent_slug": {"type": "string"},
            "tag": {"type": "string"},
            "sort": {"type": "string", "enum": ["latest", "value"]},
            "dimensions": {"type": "string", "enum": ["work", "life", "special"]},
            "rss": {"type": "boolean"},
        }, "required": ["page", "limit"]},
    },
    {
        "name": "t2_topic_detail",
        "description": "按 short_id 读取帖子详情（正文、作者、节点、互动）。带令牌会产生浏览量计数。",
        "inputSchema": {"type": "object", "properties": {
            "short_id": {"type": "string", "minLength": 1},
            "anonymous": {"type": "boolean", "default": True,
                          "description": "true 表示不携带令牌，避免计票；默认 true"},
        }, "required": ["short_id"]},
    },
    {
        "name": "t2_hot_tags",
        "description": "获取热门标签。period=day/week/month。匿名可用。",
        "inputSchema": {"type": "object", "properties": {
            "period": {"type": "string", "enum": ["day", "week", "month"], "default": "day"},
        }},
    },
    {
        "name": "t2_nodes",
        "description": "侧边栏「节点」：不传 parent 返回完整节点树；传 parent 返回该父节点下的子节点（分页，limit≤50）。匿名可用。",
        "inputSchema": {"type": "object", "properties": {
            "parent": {"type": "string", "description": "父节点 slug；不传则返回完整节点树"},
            "page": {"type": "integer", "minimum": 1, "default": 1,
                     "description": "仅传 parent 时生效"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 50,
                      "description": "仅传 parent 时生效"},
        }},
    },
    {
        "name": "t2_search",
        "description": "全站搜索。q 至少 2 字符；type=posts/users/nodes/tags/favorites/help。单独限流，勿高频调用。",
        "inputSchema": {"type": "object", "properties": {
            "q": {"type": "string", "minLength": 2, "maxLength": 100},
            "type": {"type": "string", "enum": ["posts", "users", "nodes", "tags", "favorites", "help"]},
            "page": {"type": "integer", "minimum": 1, "default": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
        }, "required": ["q", "type"]},
    },
    {
        "name": "t2_topic_replies",
        "description": "读取帖子的回复列表，含置顶评论；flat=true 取楼中楼平铺视图。limit≤100。匿名可用；带令牌时书签状态才有意义。",
        "inputSchema": {"type": "object", "properties": {
            "short_id": {"type": "string", "minLength": 1},
            "page": {"type": "integer", "minimum": 1, "default": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 30},
            "flat": {"type": "boolean", "default": False,
                     "description": "true 用 flat 视图，按 flat_floor 平铺"},
        }, "required": ["short_id"]},
    },
    {
        "name": "t2_topic_participants",
        "description": "读取帖子的参与者名单（全量，不分页）。匿名可用。",
        "inputSchema": {"type": "object", "properties": {
            "short_id": {"type": "string", "minLength": 1},
        }, "required": ["short_id"]},
    },
    {
        "name": "t2_topic_extra",
        "description": "读取帖子详情之外的附加块：投票（含结果）、竞猜、金币池、付费墙状态、竞拍与出价。字段按接口原样返回，不臆造。",
        "inputSchema": {"type": "object", "properties": {
            "short_id": {"type": "string", "minLength": 1},
            "include": {"type": "array", "items": {
                "type": "string",
                "enum": ["vote", "bets", "reward_pool", "restricted", "auction", "auction_bids"]},
                "description": "要读的块；缺省全部（不含 auction/auction_bids）"},
        }, "required": ["short_id"]},
    },
    {
        "name": "t2_user",
        "description": "读取用户资料或该用户的列表：kind=profile/about/topics/replies/collections/badges/equipped_badges。帖子与评论 limit≤50；合集不分页。匿名可用。",
        "inputSchema": {"type": "object", "properties": {
            "username": {"type": "string", "minLength": 2},
            "kind": {"type": "string",
                     "enum": ["profile", "about", "topics", "replies", "collections", "badges", "equipped_badges"],
                     "default": "profile"},
            "page": {"type": "integer", "minimum": 1, "default": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
            "collection": {"type": "string", "description": "kind=topics 时按合集名筛选"},
        }, "required": ["username"]},
    },
    {
        "name": "t2_collection_topics",
        "description": "读取某个公开合集里的帖子。collection_id 来自 t2_user(kind=collections) 或 t2_me_lists(kind=collections)。匿名可用。",
        "inputSchema": {"type": "object", "properties": {
            "collection_id": {"type": "string", "minLength": 1},
            "page": {"type": "integer", "minimum": 1, "default": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 50},
        }, "required": ["collection_id"]},
    },
    {
        "name": "t2_me_lists",
        "description": "读取我的内容：kind=favorites(收藏，limit≤50)/bookmarks(书签，limit≤100)/topics(我的帖子)/collections(我的合集，不分页)。需要登录。",
        "inputSchema": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": ["favorites", "bookmarks", "topics", "collections"],
                     "default": "favorites"},
            "page": {"type": "integer", "minimum": 1, "default": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            "collection": {"type": "string", "description": "kind=topics 时按合集名筛选"},
        }},
    },
    {
        "name": "t2_me_notifications",
        "description": "读取我的通知列表，可按类型、未读、关键词、帖子过滤，并附未读总数分项。需要登录。",
        "inputSchema": {"type": "object", "properties": {
            "page": {"type": "integer", "minimum": 1, "default": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
            "type": {"type": "string", "enum": ["reply", "reply_mention", "mention", "reaction", "favorite",
                                                "comment_pin", "follow", "badge_unlocked", "level_up",
                                                "attribute_up", "get_reward", "pandora", "content_check", "system"]},
            "unread_only": {"type": "boolean", "default": False},
            "keyword": {"type": "string", "maxLength": 50},
            "post_id": {"type": "string"},
            "with_counts": {"type": "boolean", "default": True, "description": "同时返回未读总数与分项"},
        }},
    },
    {
        "name": "t2_me_follows",
        "description": "读取我关注的人或我的粉丝。kind=following/followers，limit≤50。需要登录。",
        "inputSchema": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": ["following", "followers"], "default": "following"},
            "page": {"type": "integer", "minimum": 1, "default": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 50},
        }},
    },
    {
        "name": "t2_coins",
        "description": "金币相关只读查询：kind=balance(余额+名次)/transactions(流水)/ranking(排行榜，limit≤200)/sign(签到状态)/redeem_codes(兑换记录)。需要 read:economy。",
        "inputSchema": {"type": "object", "properties": {
            "kind": {"type": "string",
                     "enum": ["balance", "transactions", "ranking", "sign", "redeem_codes"],
                     "default": "balance"},
            "page": {"type": "integer", "minimum": 1, "default": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
            "start_date": {"type": "string", "description": "YYYY-MM-DD，按东八区自然日"},
            "end_date": {"type": "string", "description": "YYYY-MM-DD，按东八区自然日"},
            "reason": {"type": "string", "description": "流水类型机器码，例如 sign / comment / tip"},
        }},
    },
    {
        "name": "t2_meta",
        "description": "站点元数据：kind=guardians(守护者名单)/emojis(表情表)。匿名可用。",
        "inputSchema": {"type": "object", "properties": {
            "kind": {"type": "string", "enum": ["guardians", "emojis"], "default": "guardians"},
        }},
    },
]


# ---------- tool dispatch ----------

def normalize_tool_name(name):
    """Resolve common 2libra/T2 aliases to an advertised tool name."""
    if not isinstance(name, str):
        return name
    normalized = re.sub(r"[^a-z0-9]+", "_", name.casefold()).strip("_")
    if normalized.startswith("2libra_"):
        normalized = "t2_" + normalized[len("2libra_"):]
    elif normalized.startswith("libra_"):
        normalized = "t2_" + normalized[len("libra_"):]
    elif normalized.startswith("t2_"):
        pass
    return normalized


def call_tool(name, args):
    name = normalize_tool_name(name)
    if name == "t2_login":
        return as_text(start_login(args.get("scopes", "")))
    if name == "t2_login_status":
        snap = _login_snapshot()
        payload = _login_payload(snap)
        if snap["status"] == "idle":
            tokens = load_tokens()
            payload["status"] = "authorized" if tokens else "idle"
            payload["note"] = ("本机已有令牌，可直接调用 t2_me 验证。" if tokens
                               else "尚未发起授权，请先调用 t2_login。")
        return as_text(payload)
    if name == "t2_logout":
        clear_tokens()
        _set_login(status="idle", url=None, error=None, started_at=0, expires_at=0, scope="")
        return as_text({"status": "logged_out"})
    if name == "t2_me":
        tokens = load_tokens()
        if not tokens:
            raise RuntimeError("尚未授权。请先调用 t2_login 获取 authorization_url 交给用户在浏览器确认，"
                               "再用 t2_login_status 查询，成功后重试 t2_me。")
        status, body, _tokens = authorized_request(OAUTH_ME, tokens)
        env = envelope(body)
        if status >= 400 or env["c"] != 0:
            raise _api_error(status, env)
        return as_text(env["d"])
    if name == "t2_sidebar":
        return as_text({
            "tabs": SIDEBAR_TABS,
            "more": [
                {"group": "帖子讨论", "tools": ["t2_topic_replies", "t2_topic_participants", "t2_topic_extra"],
                 "hint": "回复含置顶与 flat 视图；extra 读投票结果、竞猜、金币池、付费墙"},
                {"group": "用户与合集", "tools": ["t2_user", "t2_collection_topics"],
                 "hint": "kind=profile/about/topics/replies/collections/badges"},
                {"group": "我的（需登录）", "tools": ["t2_me_lists", "t2_me_notifications", "t2_me_follows"],
                 "hint": "收藏/书签/我的帖子/我的合集、通知与未读、关注与粉丝"},
                {"group": "金币（需 read:economy）", "tools": ["t2_coins"],
                 "hint": "balance/transactions/ranking/sign/redeem_codes"},
                {"group": "元数据", "tools": ["t2_meta"], "hint": "守护者名单、表情表"},
            ],
            "note": ("顺序与桌面端侧边栏一致；草稿箱、稍后再看是桌面端本地数据，没有服务端接口，"
                     "故未暴露。节点快捷入口用 t2_home_topics 的 node_id / parent_slug 复现。"),
        })

    if name == "t2_home_topics":
        page = arg_int(args, "page", 1, 1)
        limit = arg_int(args, "limit", 50, 1, 100)
        sort = arg_enum(args, "sort", "value", ("value", "latest"))
        node_id = args.get("node_id") or None
        parent = args.get("parent_slug") or None
        if node_id:
            parent = None
        elif not parent:
            parent = "All"
        d, _ = api("/topics", {"page": page, "limit": limit, "node_id": node_id,
                               "parent_slug": parent, "sort": sort})
        payload = list_page(d, "posts", page, limit, post_row, "首页")
        payload["query"] = {"parent_slug": parent, "node_id": node_id, "sort": sort}
        return as_text(payload)

    if name in ("t2_hot_topics", "t2_latest_topics"):
        page = arg_int(args, "page", 1, 1)
        limit = arg_int(args, "limit", 50, 1, 50)
        if name == "t2_hot_topics":
            period = arg_enum(args, "period", "24h", ("24h", "7d"))
            d, _ = api("/topics/hot", {"period": period, "limit": limit, "page": page})
            payload = list_page(d, "posts", page, limit, post_row,
                                "今日热议" if period == "24h" else "近期热议")
            payload["query"] = {"period": period}
        else:
            d, _ = api("/topics/latest", {"limit": limit, "page": page})
            payload = list_page(d, "posts", page, limit, post_row, "新发表")
        return as_text(payload)

    if name == "t2_latest_comments":
        page = arg_int(args, "page", 1, 1)
        limit = arg_int(args, "limit", 50, 1, 50)
        d, _ = api("/comments/latest", {"limit": limit, "page": page})
        payload = list_page(d, "items", page, limit, comment_row, "最新评论")
        payload["notice"] = "该端点不翻页：服务端只按时间返回最新一页，page 仅用于对齐参数。"
        return as_text(payload)

    if name == "t2_community_topics":
        page = arg_int(args, "page", 1, 1)
        limit = arg_int(args, "limit", 20, 1, 100)
        d, _ = api("/topics", {"page": page, "limit": limit, "dimensions": "special",
                               "sort": "value", "parent_slug": "All"})
        payload = list_page(d, "posts", page, limit, post_row, "社区讨论")
        payload["query"] = {"dimensions": "special", "sort": "value"}
        return as_text(payload)

    if name == "t2_following_timeline":
        tokens = require_token()
        page = arg_int(args, "page", 1, 1)
        limit = arg_int(args, "limit", 50, 1, 50)
        d, _ = api("/me/follows/timeline", {"page": page, "limit": limit},
                   use_token=bool(tokens))
        payload = list_page(d, "items", page, limit, timeline_row, "动态")
        payload["notice"] = "动态按时间混排帖子与评论；kind=post 的是帖子，kind=comment 的是评论。"
        return as_text(payload)

    if name == "t2_scores":
        page = arg_int(args, "page", 1, 1)
        limit = arg_int(args, "limit", 30, 1, 30)
        sort = arg_enum(args, "sort", "all", ("all", "high", "low"))
        category = args.get("category") or None
        d, _ = api("/scores", {"sort": sort, "category": category,
                               "page": page, "limit": limit})
        payload = list_page(d, "items", page, limit, score_row, "评分榜")
        payload["query"] = {"sort": sort, "category": category}
        return as_text(payload)

    if name == "t2_score_categories":
        d, _ = api("/scores/categories", {})
        cats = d.get("categories") if isinstance(d, dict) else d
        return as_text({"categories": cats if isinstance(cats, list) else []})

    if name == "t2_list_topics":
        page = arg_int(args, "page", 1, 1)
        limit = arg_int(args, "limit", 20, 1, 100)
        d, _ = api("/topics", {"page": page, "limit": limit,
                               "node_id": args.get("node_id"),
                               "parent_slug": args.get("parent_slug"),
                               "tag": args.get("tag"), "sort": args.get("sort"),
                               "dimensions": args.get("dimensions"), "rss": args.get("rss")})
        return as_text(list_page(d, "posts", page, limit, post_row, "筛选"))

    if name == "t2_topic_detail":
        d, _ = api("/topics/" + urllib.parse.quote(args["short_id"], safe=""), {},
                   use_token=not args.get("anonymous", True))
        node = (d.get("node") or {}).get("slug") or ""
        sid = d.get("short_id", "")
        return as_text({
            "short_id": sid,
            "title": d.get("title", ""),
            "content": d.get("content", ""),
            "author": (d.get("author") or {}).get("username") or "匿名",
            "node": (d.get("node") or {}).get("name", ""),
            "tags": [t.get("name") for t in (d.get("tags") or []) if isinstance(t, dict)],
            "views": d.get("views", 0),
            "comment_count": d.get("comment_count", 0),
            "created_at": d.get("created_at", ""),
            "access_guard": d.get("access_guard"),
            "url": post_url(node, sid),
            "disclaimer": _NOTICE,
        })

    if name == "t2_hot_tags":
        d, _ = api("/tags/hot", {"period": arg_enum(args, "period", "day",
                                                    ("day", "week", "month"))})
        return as_text({"tags": d})

    if name == "t2_nodes":
        parent = args.get("parent")
        if parent:
            page = arg_int(args, "page", 1, 1)
            limit = arg_int(args, "limit", 50, 1, 50)
            d, _ = api("/nodes", {"parent": parent, "page": page, "limit": limit},
                       use_token=False)
            payload = list_page(d, "items", page, limit, lambda n: n, "节点")
            payload.pop("disclaimer", None)
            payload.pop("timezone", None)
            return as_text(payload)
        d, _ = api("/nodes", {}, use_token=False)
        return as_text({"nodes": d})

    if name == "t2_search":
        d, _ = api("/search", {"q": args.get("q"), "type": args.get("type"),
                               "page": args.get("page", 1), "limit": args.get("limit", 20)},
                   use_token=bool(load_tokens()))
        return as_text({"result": d, "notice": "搜索接口单独限流；禁止用作批量抓取或输入即搜索。"})

    if name == "t2_topic_replies":
        sid = args.get("short_id")
        if not sid:
            raise RuntimeError("需要 short_id")
        page = arg_int(args, "page", 1, 1)
        limit = arg_int(args, "limit", 30, 1, 100)
        params = {"page": page, "limit": limit}
        if args.get("flat"):
            params["flat"] = 1
        d, _ = api("/topics/" + urllib.parse.quote(sid, safe="") + "/replies", params)
        if d is None:
            raise RuntimeError("帖子不存在或无权访问（接口返回 d:null）")
        payload = list_page(d, "items", page, limit, comment_row, "帖子回复")
        payload["pinned"] = [comment_row(raw) for raw in list_from(d, "pinned_comments", "pinned")]
        payload["flat"] = bool(args.get("flat"))
        return as_text(payload)

    if name == "t2_topic_participants":
        sid = args.get("short_id")
        if not sid:
            raise RuntimeError("需要 short_id")
        d, _ = api("/topics/" + urllib.parse.quote(sid, safe="") + "/participants", {})
        items = list_from(d, "items")
        return as_text({"short_id": sid,
                        "participants": [participant_row(raw) for raw in items],
                        "total": _int(_o(d).get("total"), len(items)) or len(items)})

    if name == "t2_topic_extra":
        sid = args.get("short_id")
        if not sid:
            raise RuntimeError("需要 short_id")
        include = args.get("include")
        if not isinstance(include, list) or not include:
            include = ["vote", "bets", "reward_pool", "restricted"]
        allowed = ("vote", "bets", "reward_pool", "restricted", "auction", "auction_bids")
        unknown = [x for x in include if x not in allowed]
        if unknown:
            raise RuntimeError("include 含未知项：%s（可选 %s）" % (", ".join(unknown), "/".join(allowed)))
        base = "/topics/" + urllib.parse.quote(sid, safe="")
        blocks = {}
        detail = None
        if "vote" in include or "reward_pool" in include:
            try:
                detail, _tok = api(base, {}, use_token=False)
            except Exception as exc:
                detail = None
                if "vote" in include:
                    blocks["vote"] = {"error": str(exc)}
                if "reward_pool" in include:
                    blocks["reward_pool"] = {"error": str(exc)}
        if "vote" in include and "vote" not in blocks:
            vote = _o(_o(detail).get("vote"))
            block = {"vote": vote or None}
            vid = _s(vote.get("id"))
            if vid:
                try:
                    block["result"] = raw_block(
                        api(base + "/vote/result", {"vote_id": vid}, use_token=False)[0])
                except Exception as exc:
                    block["result"] = {"error": str(exc)}
            blocks["vote"] = block
        if "reward_pool" in include and "reward_pool" not in blocks:
            # 金币池没有独立的 GET：状态在详情顶层的 reward_pool（文档写 extra.reward_pool）。
            o = _o(detail)
            pool = _o(o.get("reward_pool")) or _o(_o(o.get("extra")).get("reward_pool"))
            blocks["reward_pool"] = pool or None
        for key, suffix in (("bets", "/bets"),
                            ("restricted", "/restricted"), ("auction", "/restricted/auction"),
                            ("auction_bids", "/restricted/auction/bids")):
            if key in include:
                try:
                    blocks[key] = raw_block(api(base + suffix, {}, use_token=False)[0])
                except Exception as exc:
                    blocks[key] = {"error": str(exc)}
        return as_text({"short_id": sid, "blocks": blocks,
                        "notice": "这些块的字段随站点迭代变化，按接口原样返回；缺权限时会带 error 说明。"})

    if name == "t2_user":
        username = args.get("username")
        if not username:
            raise RuntimeError("需要 username")
        kind = arg_enum(args, "kind", "profile",
                        ("profile", "about", "topics", "replies", "collections", "badges", "equipped_badges"))
        base = user_path(username)
        if kind == "profile":
            d, _tok = api(base, {})
            return as_text({"user": user_row(d)})
        if kind == "about":
            d, _tok = api(base + "/about", {})
            o = _o(d)
            return as_text({"username": username,
                            "about": {"content": _s(o.get("content")),
                                      "is_public": bool(o.get("is_public")),
                                      "updated_at": _s(o.get("updated_at")),
                                      "updated_at_local": local_time(o.get("updated_at")),
                                      "url": user_url(username) + "/about"}})
        if kind == "collections":
            d, _tok = api(base + "/collections", {})
            items = list_from(d, "collections", "items", "list")
            return as_text({"username": username,
                            "collections": [collection_row(raw) for raw in items],
                            "count": len(items)})
        if kind in ("badges", "equipped_badges"):
            path = base + "/badges" + ("/equipped" if kind == "equipped_badges" else "")
            d, _tok = api(path, {})
            items = list_from(d, "items", "badges")
            return as_text({"username": username, kind: [badge_row(raw) for raw in items],
                            "count": len(items)})
        page = arg_int(args, "page", 1, 1)
        limit = arg_int(args, "limit", 20, 1, 50)
        if kind == "topics":
            d, _tok = api(base + "/topics", {"page": page, "limit": limit,
                                             "collection": args.get("collection")})
            payload = list_page(d, "posts", page, limit, post_row, "用户帖子")
        else:
            d, _tok = api(base + "/replies", {"page": page, "limit": limit})
            payload = list_page(d, "items", page, limit, comment_row, "用户评论")
        payload["username"] = username
        return as_text(fill_identity(payload, username))

    if name == "t2_collection_topics":
        cid = args.get("collection_id")
        if not cid:
            raise RuntimeError("需要 collection_id")
        page = arg_int(args, "page", 1, 1)
        limit = arg_int(args, "limit", 50, 1, 50)
        d, _tok = api("/collections/" + urllib.parse.quote(cid, safe="") + "/topics",
                      {"page": page, "limit": limit})
        payload = list_page(d, "posts", page, limit, post_row, "合集")
        payload["collection_id"] = cid
        return as_text(payload)

    if name == "t2_me_lists":
        require_token()
        kind = arg_enum(args, "kind", "favorites", ("favorites", "bookmarks", "topics", "collections"))
        page = arg_int(args, "page", 1, 1)
        if kind == "collections":
            d, _tok = api("/me/collections", {})
            items = list_from(d, "collections", "items", "list")
            return as_text({"kind": kind, "collections": [collection_row(raw) for raw in items],
                            "count": len(items)})
        if kind == "topics":
            name_me = me_username()
            limit = arg_int(args, "limit", 20, 1, 50)
            d, _tok = api(user_path(name_me) + "/topics",
                          {"page": page, "limit": limit, "collection": args.get("collection")})
            payload = list_page(d, "posts", page, limit, post_row, "我的帖子")
            payload["username"] = name_me
            return as_text(fill_identity(payload, name_me))
        if kind == "favorites":
            limit = arg_int(args, "limit", 20, 1, 50)
            d, _tok = api("/me/favorites", {"page": page, "limit": limit})
            return as_text(list_page(d, "posts", page, limit, post_row, "我的收藏"))
        limit = arg_int(args, "limit", 20, 1, 100)
        d, _tok = api("/me/bookmarks", {"page": page, "limit": limit})
        return as_text(list_page(d, "items", page, limit, comment_row, "我的书签"))

    if name == "t2_me_notifications":
        require_token()
        page = arg_int(args, "page", 1, 1)
        limit = arg_int(args, "limit", 20, 1, 50)
        params = {"page": page, "limit": limit}
        if args.get("type"):
            params["type"] = arg_enum(args, "type", "", (
                "reply", "reply_mention", "mention", "reaction", "favorite", "comment_pin",
                "follow", "badge_unlocked", "level_up", "attribute_up", "get_reward",
                "pandora", "content_check", "system"))
        if args.get("unread_only"):
            params["unread_only"] = "true"
        if args.get("keyword"):
            keyword = str(args["keyword"]).strip()
            if not 1 <= len(keyword) <= 50:
                raise RuntimeError("keyword 需 1-50 字")
            params["keyword"] = keyword
        if args.get("post_id"):
            params["post_id"] = args["post_id"]
        d, _tok = api("/me/notifications", params)
        payload = list_page(d, "list", page, limit, notif_row, "通知")
        if args.get("with_counts", True):
            try:
                payload["unread"] = raw_block(api("/me/notifications/unread-count", {})[0])
            except Exception as exc:
                payload["unread"] = {"error": str(exc)}
        return as_text(payload)

    if name == "t2_me_follows":
        require_token()
        kind = arg_enum(args, "kind", "following", ("following", "followers"))
        page = arg_int(args, "page", 1, 1)
        limit = arg_int(args, "limit", 50, 1, 50)
        d, _tok = api("/me/follows/" + kind, {"page": page, "limit": limit})
        payload = list_page(d, "items", page, limit, follow_row,
                            "我关注的人" if kind == "following" else "我的粉丝")
        payload["kind"] = kind
        return as_text(payload)

    if name == "t2_coins":
        require_token()
        kind = arg_enum(args, "kind", "balance",
                        ("balance", "transactions", "ranking", "sign", "redeem_codes"))
        if kind == "balance":
            d, _tok = api("/me/coins/balance-with-ranking", {})
            o = _o(d)
            coins = o.get("coins", o.get("balance"))
            rank = o.get("rank", o.get("ranking"))
            return as_text({"kind": kind,
                            "coins": coins if isinstance(coins, (int, float)) else None,
                            "rank": rank if isinstance(rank, (int, float)) else None,
                            "raw": raw_block(d)})
        if kind == "sign":
            return as_text({"kind": kind, "status": raw_block(api("/me/sign", {})[0])})
        page = arg_int(args, "page", 1, 1)
        if kind == "ranking":
            limit = arg_int(args, "limit", 50, 1, 200)
            d, _tok = api("/coins/ranking", {"limit": limit})
            items = list_from(d, "items", "list", "ranking", "users")
            return as_text({"kind": kind, "ranking": [rank_row(i, raw) for i, raw in enumerate(items)],
                            "count": len(items)})
        if kind == "redeem_codes":
            limit = arg_int(args, "limit", 20, 1, 50)
            d, _tok = api("/me/redeem-codes", {"page": page, "limit": limit})
            return as_text(list_page(d, "items", page, limit, lambda raw: raw, "兑换记录"))
        limit = arg_int(args, "limit", 50, 1, 50)
        d, _tok = api("/me/coins/transactions", {"page": page, "limit": limit,
                                                 "start_date": args.get("start_date"),
                                                 "end_date": args.get("end_date"),
                                                 "reason": args.get("reason")})
        payload = list_page(d, "items", page, limit, tx_row, "金币流水")
        payload["range"] = {"start_date": args.get("start_date"), "end_date": args.get("end_date"),
                            "reason": args.get("reason")}
        return as_text(payload)

    if name == "t2_meta":
        kind = arg_enum(args, "kind", "guardians", ("guardians", "emojis"))
        if kind == "guardians":
            d, _tok = api("/meta/guardians", {}, use_token=False)
            items = list_from(d, "items")
            return as_text({"guardians": items, "total": _int(_o(d).get("total"), len(items)) or len(items)})
        d, _tok = api("/emojis", {}, use_token=False)
        items = list_from(d)
        return as_text({"emojis": [{"code": _s(_o(x).get("code")), "name": _s(_o(x).get("name")),
                                    "img_url": _s(_o(x).get("img_url"))} for x in items],
                        "count": len(items)})

    raise RuntimeError("未知工具：" + name)


# ---------- MCP JSON-RPC loop ----------

def respond(msg_id, result=None, error=None):
    out = {"jsonrpc": "2.0", "id": msg_id}
    if error is not None:
        out["error"] = error
    else:
        out["result"] = result
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def client_config():
    """生成可直接粘贴到 MCP 客户端配置里的 JSON（stdio）。"""
    return {
        "mcpServers": {
            "2libra": {
                "command": sys.executable or "python",
                "args": [os.path.abspath(__file__)],
            }
        }
    }


def main():
    if "--print-config" in sys.argv[1:] or "--print_config" in sys.argv[1:]:
        print(json.dumps(client_config(), ensure_ascii=False, indent=2))
        return
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception as exc:
            log("Invalid JSON: %s" % exc)
            continue
        if "id" not in msg:
            continue
        msg_id = msg["id"]
        method = msg.get("method", "")
        try:
            if method == "initialize":
                req_params = msg.get("params") or {}
                wanted = req_params.get("protocolVersion") if isinstance(req_params, dict) else ""
                version = wanted if wanted in SUPPORTED_PROTOCOLS else PROTOCOL_VERSION
                respond(msg_id, {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": SERVER_INFO,
                    "instructions": SERVER_INSTRUCTIONS,
                })
            elif method == "ping":
                respond(msg_id, {})
            elif method == "tools/list":
                respond(msg_id, {"tools": TOOLS})
            elif method == "tools/call":
                params = msg.get("params") or {}
                name = params.get("name", "")
                args = params.get("arguments") or {}
                try:
                    text = call_tool(name, args)
                    respond(msg_id, {"content": [{"type": "text", "text": text}]})
                except Exception as exc:
                    respond(msg_id, {"content": [{"type": "text", "text": str(exc)}], "isError": True})
            else:
                respond(msg_id, error={"code": -32601, "message": "Method not found: " + method})
        except Exception as exc:
            log("Handler error: %s" % exc)
            respond(msg_id, error={"code": -32603, "message": str(exc)})


if __name__ == "__main__":
    main()
