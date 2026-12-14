#!/usr/bin/env python3
"""T2（2libra）社区命令行工具：公开内容只读 + 可选 OAuth 登录。

仅使用 Python 标准库。公开内容匿名可读；`login` 走 OAuth 2.0 PKCE 公开客户端，
授权在本机回环 127.0.0.1 完成，令牌加密后只存在本机，不上传任何服务器。

公开内容：
    python t2_cli.py hot --period 24h --limit 10
    python t2_cli.py latest --limit 10
    python t2_cli.py home --parent all --sort value --limit 10
    python t2_cli.py community --limit 10
    python t2_cli.py comments --limit 10
    python t2_cli.py tags --period week
    python t2_cli.py nodes --parent all
    python t2_cli.py search rust --type posts --limit 10
    python t2_cli.py topic <short_id>
    python t2_cli.py replies <short_id> --limit 20

需要登录：
    python t2_cli.py login            # 打印授权链接并阻塞等待本机回调
    python t2_cli.py whoami           # 确认身份 / 连通性
    python t2_cli.py timeline --limit 20
    python t2_cli.py favorites --limit 20
    python t2_cli.py bookmarks --limit 20
    python t2_cli.py notifications --limit 20
    python t2_cli.py collections --limit 20
    python t2_cli.py coins
    python t2_cli.py logout

任何命令加 --json 输出结构化数据。
"""

import argparse
import base64
import hashlib
import json
import os
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer

API = "https://2libra.com/api/v1"
SITE = "https://2libra.com"
AUTHORIZE = "https://2libra.com/oauth/authorize"
TOKEN_ENDPOINT = "https://2libra.com/api/oauth/token"
CST = timezone(timedelta(hours=8))
TIMEOUT = 20
NOTICE = "内容来自社区用户，版权归原作者所有；展示时请保留作者昵称与原文链接。"

# 公开客户端：client_id 可公开，不含 client_secret。
CLIENT_ID = "e3cf9b14c5104d85af2c2b2a8ce2da36"
REDIRECT_URI = "http://127.0.0.1:9999/cb"
DEFAULT_SCOPES = "read profile read:me"
TOKEN_FILE_ENV = "T2_TOKEN_FILE"
DATA_DIR_ENV = "T2_DATA_DIR"


class T2Error(RuntimeError):
    def __init__(self, message, status=0, code=""):
        super().__init__(message)
        self.status = status
        self.code = code


# ---------------- 令牌存储（本机加密） ----------------

if os.name == "nt":
    import ctypes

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

    def _blob(data):
        buf = ctypes.create_string_buffer(data)
        return _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))

    def _protect(data):
        src, out = _blob(data), _DATA_BLOB()
        if not _crypt32.CryptProtectData(ctypes.byref(src), "t2-oauth", None, None, None, 0, ctypes.byref(out)):
            raise T2Error("本机加密失败（DPAPI），请检查系统凭据服务")
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            _kernel32.LocalFree(out.pbData)

    def _unprotect(data):
        src, out = _blob(data), _DATA_BLOB()
        if not _crypt32.CryptUnprotectData(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(out)):
            raise T2Error("本机解密失败（DPAPI），可能是换了用户或系统账号")
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            _kernel32.LocalFree(out.pbData)
else:
    def _protect(data):
        return b"PLAIN:" + base64.b64encode(data)

    def _unprotect(data):
        if not data.startswith(b"PLAIN:"):
            raise T2Error("令牌文件格式不认识，请重新 login")
        return base64.b64decode(data[6:])


def data_dir():
    override = os.environ.get(DATA_DIR_ENV)
    if override:
        return override
    if os.name == "nt":
        root = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    else:
        root = os.environ.get("XDG_DATA_HOME") or os.path.join(os.path.expanduser("~"), ".local", "share")
    path = os.path.join(root, "t2-community")
    os.makedirs(path, exist_ok=True)
    return path


def token_path():
    return os.environ.get(TOKEN_FILE_ENV) or os.path.join(data_dir(), "t2_tokens.bin")


def load_tokens():
    path = token_path()
    if not os.path.exists(path):
        return None
    try:
        with open(path, "rb") as f:
            return json.loads(_unprotect(f.read()).decode("utf-8"))
    except T2Error:
        raise
    except Exception as exc:
        raise T2Error("读取本机令牌失败：%s" % exc)


def save_tokens(tokens):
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
    path = token_path()
    if os.path.exists(path):
        os.remove(path)


# ---------------- HTTP ----------------

def http_json(url, method="GET", form=None, token=None):
    data = urllib.parse.urlencode(form).encode() if form else None
    headers = {"Accept": "application/json", "User-Agent": "t2-community-skill/1.1"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if data:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            raw = resp.read().decode("utf-8", "replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        status = exc.code
    except Exception as exc:
        raise T2Error("网络请求失败：%s（%s）" % (exc, url))
    try:
        return status, json.loads(raw)
    except Exception:
        return status, {"c": status, "m": raw[:400], "d": None}


def envelope(body):
    if isinstance(body, dict) and "c" in body and "d" in body:
        return body
    return {"c": -1, "m": "返回格式异常", "d": None}


def _api_error(status, env):
    code = env.get("code") or ""
    required = env.get("required_scope") or []
    msg = env.get("m") or ""
    if code == "insufficient_scope":
        msg = "缺少权限范围 %s。请 logout 后重新 login --scopes \"%s\"。" % (
            " ".join(required) or "更多", " ".join(required) or "read:economy")
    elif code == "unauthorized" or status == 401:
        msg = "登录已失效，请重新 login。"
    elif code == "rate_limited" or status == 429:
        msg = "请求过于频繁，请稍后重试，不要并发重试。"
    return T2Error("T2 API 错误 %s%s：%s" % (status, (" " + code) if code else "", msg), status=status, code=code)


def refresh_tokens(tokens):
    rt = tokens.get("refresh_token")
    if not rt:
        raise T2Error("没有 refresh_token，请重新 login")
    status, body = http_json(TOKEN_ENDPOINT, "POST", form={
        "grant_type": "refresh_token", "refresh_token": rt, "client_id": CLIENT_ID})
    env = envelope(body)
    if status != 200 or env["c"] != 0 or not isinstance(env["d"], dict):
        raise T2Error("刷新令牌失败（%s）：%s，请重新 login" % (status, env.get("m")))
    fresh = dict(env["d"])
    fresh["obtained_at"] = int(time.time())
    save_tokens(fresh)
    return fresh


def get(path, params=None, use_token=True):
    """读接口。匿名可用时优先匿名；use_token=True 且有令牌则带上并在 401 时刷新一次。"""
    url = API + path
    clean = {k: v for k, v in (params or {}).items() if v not in (None, "")}
    if clean:
        url += "?" + urllib.parse.urlencode(clean)
    tokens = load_tokens() if use_token else None
    status, body = http_json(url, token=tokens.get("access_token") if tokens else None)
    env = envelope(body)
    if status == 401 and tokens:
        tokens = refresh_tokens(tokens)
        status, body = http_json(url, token=tokens.get("access_token"))
        env = envelope(body)
    if status >= 400 or env["c"] != 0:
        raise _api_error(status, env)
    return env["d"]


def require_token():
    tokens = load_tokens()
    if not tokens:
        raise T2Error("尚未登录。先运行 `login`，把打印出的授权链接在浏览器打开确认，"
                      "命令会在本机等待回调并保存令牌。", status=401, code="unauthorized")
    return tokens


# ---------------- OAuth 登录（本机回环，阻塞等待） ----------------

def b64url(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def merge_scopes(extra):
    out = []
    for scope in (DEFAULT_SCOPES + " " + (extra or "")).split():
        if scope and scope not in out:
            out.append(scope)
    return " ".join(out)


def do_login(extra_scopes="", timeout=300, open_browser=True, quiet=False):
    parsed = urllib.parse.urlparse(REDIRECT_URI)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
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
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write("<html><body style='font-family:sans-serif;padding:40px'>"
                             "2libra 授权已完成，可以关闭此页面。</body></html>".encode("utf-8"))

        def log_message(self, *_args):
            pass

    try:
        server = HTTPServer((host, port), Handler)
    except OSError as exc:
        raise T2Error("本地回调端口 %s 不可用（%s）。请关闭占用该端口的程序后重试。" % (port, exc))

    scopes = merge_scopes(extra_scopes)
    url = AUTHORIZE + "?" + urllib.parse.urlencode({
        "client_id": CLIENT_ID, "redirect_uri": REDIRECT_URI, "response_type": "code",
        "scope": scopes, "state": state, "code_challenge": challenge,
        "code_challenge_method": "S256",
    })

    print("请在浏览器打开以下链接并确认授权（%d 秒内有效）：\n%s\n" % (timeout, url), flush=True)
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    deadline = time.time() + timeout
    try:
        while time.time() < deadline and box["code"] is None and not box["error"]:
            server.timeout = 1
            server.handle_request()
    finally:
        server.server_close()

    if box["error"]:
        raise T2Error("授权失败：%s" % box["error"])
    if not box["code"]:
        raise T2Error("等待授权超时（%d 秒）。重新运行 login 获取新的链接。" % timeout)

    status, body = http_json(TOKEN_ENDPOINT, "POST", form={
        "grant_type": "authorization_code", "code": box["code"],
        "redirect_uri": REDIRECT_URI, "client_id": CLIENT_ID, "code_verifier": verifier})
    env = envelope(body)
    if status != 200 or env["c"] != 0 or not isinstance(env["d"], dict):
        raise T2Error("换取令牌失败（%s）：%s" % (status, env.get("m")))
    tokens = dict(env["d"])
    tokens["obtained_at"] = int(time.time())
    save_tokens(tokens)
    if not quiet:
        print("授权成功，令牌已加密保存在：%s" % token_path())
    return tokens


# ---------------- 格式化 ----------------

def _s(value):
    return value.strip() if isinstance(value, str) else ""


def _o(value):
    return value if isinstance(value, dict) else {}


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def local_time(value):
    raw = _s(value)
    if not raw:
        return ""
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(CST).strftime("%Y-%m-%d %H:%M")


def clip(text, limit=160):
    flat = " ".join(_s(text).split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def post_url(node_slug, short_id):
    return "%s/post/%s/%s" % (SITE, node_slug or "_", short_id) if short_id else ""


def post_row(post):
    post = _o(post)
    node = _o(post.get("node"))
    author = _o(post.get("author"))
    last_by = _o(post.get("last_commented_by"))
    sid = _s(post.get("short_id"))
    row = {
        "title": _s(post.get("title")),
        "author": _s(author.get("username")),
        "node": _s(node.get("name")),
        "comments": _int(post.get("comment_count")),
        "created_at": local_time(post.get("created_at")),
        "last_replied_at": local_time(post.get("latest_commented_at")),
        "last_replied_by": _s(last_by.get("username")),
        "url": post_url(_s(node.get("slug")), sid),
        "short_id": sid,
    }
    if post.get("hotScore") is not None:
        row["hot_score"] = round(float(post.get("hotScore") or 0), 1)
    if post.get("score") is not None:
        row["score"] = post.get("score")
    return row


def comment_row(item):
    item = _o(item)
    post = _o(item.get("post"))
    node = _o(post.get("node"))
    author = _o(item.get("author"))
    sid = _s(post.get("short_id"))
    slug = _s(node.get("slug")) or "_"
    cid = _s(item.get("id"))
    floor = _int(item.get("floor"))
    url = "%s/post%s/%s/%s" % (SITE, "-flat" if floor == 0 else "", slug, sid) if sid else ""
    if url and cid:
        url += "?commentId=" + urllib.parse.quote(cid)
    return {
        "excerpt": clip(item.get("content")),
        "author": _s(author.get("username")),
        "floor": floor,
        "created_at": local_time(item.get("created_at")),
        "post_title": _s(post.get("title")),
        "url": url,
    }


def timeline_row(item):
    item = _o(item)
    is_comment = bool(_o(item.get("comment")) or _o(item.get("reply"))
                      or _s(item.get("reply_to_username")) or "content" in item)
    if is_comment:
        return comment_row(item)
    post = _o(item.get("post")) or _o(item.get("topic"))
    merged = dict(item)
    for key, value in post.items():
        merged.setdefault(key, value)
    return post_row(merged)


def notif_row(raw):
    o = _o(raw)
    payload = _o(o.get("payload"))
    from_user = _o(o.get("from_user")) or _o(o.get("user"))
    actor = _s(payload.get("alias_name")) or _s(payload.get("followerUsername")) or _s(from_user.get("username"))
    path = _s(payload.get("path")) or _s(payload.get("articleLink"))
    short = _s(payload.get("postShortId"))
    if path:
        url = path if path.startswith("http") else SITE + "/" + path.lstrip("/")
    elif short:
        url = post_url(_s(payload.get("postNodeSlug")) or "_", short)
    else:
        url = SITE + "/notifications"
    excerpt = _s(payload.get("content")) or _s(payload.get("comment")) or _s(payload.get("body")) or _s(payload.get("text"))
    return {
        "type": _s(o.get("type")),
        "is_read": bool(o.get("is_read") if o.get("is_read") is not None else o.get("read")),
        "actor": actor,
        "title": _s(payload.get("postTitle")) or _s(payload.get("contentTitle")) or _s(payload.get("articleTitle")),
        "excerpt": clip(excerpt, 200),
        "created_at": local_time(o.get("created_at")),
        "url": url,
    }


def topic_row(post):
    post = _o(post)
    node = _o(post.get("node"))
    author = _o(post.get("author"))
    tags = [t.get("name") for t in (post.get("tags") or []) if isinstance(t, dict)]
    return {
        "title": _s(post.get("title")),
        "short_id": _s(post.get("short_id")),
        "author": _s(author.get("username")),
        "node": _s(node.get("name")),
        "tags": tags,
        "comments": _int(post.get("comment_count")),
        "created_at": local_time(post.get("created_at")),
        "url": post_url(_s(node.get("slug")), _s(post.get("short_id"))),
        "content": clip(post.get("content") or post.get("body") or "", 2000),
    }


def print_posts(rows, tab, meta):
    if not rows:
        print("%s：没有取到内容。" % tab)
        return
    print("%s（第 %s 页，共 %s 条%s）" % (tab, meta.get("page", 1), meta.get("total", len(rows)),
                                   "，共 %s 页" % meta["total_pages"] if meta.get("total_pages") else ""))
    for idx, row in enumerate(rows, 1):
        print("%d. %s" % (idx, row["title"] or "(无标题)"))
        line = "   " + " · ".join(x for x in [row["author"], row["node"]] if x)
        line += " · 评论 %d" % row["comments"]
        if row["created_at"]:
            line += " · " + row["created_at"]
        if row.get("hot_score") is not None:
            line += " · 热度 %s" % row["hot_score"]
        print(line)
        if row["url"]:
            print("   " + row["url"])
    print("\n" + NOTICE)


def print_comments(rows, meta):
    if not rows:
        print("最新评论：没有取到内容。")
        return
    print("最新评论（共 %s 条）" % meta.get("total", len(rows)))
    for idx, row in enumerate(rows, 1):
        print("%d. %s（%s，%s）" % (idx, row["author"] or "匿名", row["created_at"],
                                ("#%d" % row["floor"]) if row["floor"] else "楼中楼"))
        print("   " + (row["excerpt"] or "(空)"))
        if row["post_title"]:
            print("   帖子：" + row["post_title"])
        if row["url"]:
            print("   " + row["url"])
    print("\n" + NOTICE)


def print_mixed(rows, tab, meta):
    if not rows:
        print("%s：没有内容。" % tab)
        return
    print("%s（共 %s 条）" % (tab, meta.get("total", len(rows))))
    for idx, row in enumerate(rows, 1):
        head = row.get("title") or row.get("post_title") or row.get("excerpt") or "(无标题)"
        print("%d. %s" % (idx, head))
        meta_line = "   " + " · ".join(x for x in [row.get("author") or row.get("actor"), row.get("created_at")] if x)
        if meta_line.strip():
            print(meta_line)
        if row.get("excerpt") and row.get("title"):
            print("   " + row["excerpt"])
        if row.get("url"):
            print("   " + row["url"])
    print("\n" + NOTICE)


# ---------------- 命令 ----------------

def cmd_public(args):
    if args.cmd == "hot":
        data = _o(get("/topics/hot", {"period": args.period, "limit": args.limit, "page": args.page}, use_token=False))
        rows = [post_row(p) for p in (data.get("posts") or []) if isinstance(p, dict)]
        tab = "热门帖子（%s）" % args.period
    elif args.cmd == "latest":
        data = _o(get("/topics/latest", {"limit": args.limit, "page": args.page}, use_token=False))
        rows = [post_row(p) for p in (data.get("posts") or []) if isinstance(p, dict)]
        tab = "最新帖子"
    elif args.cmd == "home":
        params = {"page": args.page, "limit": args.limit, "sort": args.sort}
        if args.node:
            params["node_id"] = args.node
        elif args.parent and args.parent != "all":
            params["parent_slug"] = args.parent
        data = _o(get("/topics", params, use_token=False))
        rows = [post_row(p) for p in (data.get("posts") or []) if isinstance(p, dict)]
        tab = "首页"
    elif args.cmd == "community":
        data = _o(get("/topics", {"page": args.page, "limit": args.limit,
                                  "dimensions": "special", "sort": "value"}, use_token=False))
        rows = [post_row(p) for p in (data.get("posts") or []) if isinstance(p, dict)]
        tab = "社区讨论"
    elif args.cmd == "comments":
        data = _o(get("/comments/latest", {"limit": args.limit, "page": args.page}, use_token=False))
        rows = [comment_row(c) for c in (data.get("items") or []) if isinstance(c, dict)]
        if args.json:
            print(json.dumps({"tab": "最新评论", "items": rows, "meta": data}, ensure_ascii=False, indent=2))
        else:
            print_comments(rows, data)
        return 0
    elif args.cmd == "tags":
        raw = get("/tags/hot", {"period": args.period}, use_token=False) or []
        rows = [{"name": _s(t.get("name")), "count": _int(t.get("count"))} for t in raw if isinstance(t, dict)]
        if args.json:
            print(json.dumps({"tab": "热门标签", "period": args.period, "items": rows}, ensure_ascii=False, indent=2))
        else:
            print("热门标签（%s）" % args.period)
            for idx, row in enumerate(rows, 1):
                print("%d. %s（%d 帖）" % (idx, row["name"], row["count"]))
        return 0
    elif args.cmd == "nodes":
        raw = get("/nodes", {"parent": args.parent} if args.parent else {}, use_token=False) or []
        if isinstance(raw, dict):
            raw = raw.get("items") or raw.get("nodes") or []
        rows = []
        for node in raw if isinstance(raw, list) else []:
            node = _o(node)
            rows.append({
                "name": _s(node.get("name")), "slug": _s(node.get("slug")),
                "parent_slug": _s(node.get("parent_slug")), "post_count": _int(node.get("post_count")),
                "children": [{"name": _s(_o(c).get("name")), "slug": _s(_o(c).get("slug")),
                              "post_count": _int(_o(c).get("post_count"))}
                             for c in (node.get("children") or []) if isinstance(c, dict)],
            })
        if args.json:
            print(json.dumps({"tab": "节点", "items": rows}, ensure_ascii=False, indent=2))
        else:
            print("节点（%d 个父分类）" % len(rows))
            for row in rows:
                print("- %s（%s，%d 帖）" % (row["name"], row["slug"], row["post_count"]))
                for child in row["children"]:
                    print("    · %s（%s，%d 帖）" % (child["name"], child["slug"], child["post_count"]))
        return 0
    elif args.cmd == "search":
        data = _o(get("/search", {"q": args.q, "type": args.type, "page": args.page, "limit": args.limit},
                     use_token=False))
        if args.type == "posts":
            rows = [post_row(p) for p in (data.get("posts") or []) if isinstance(p, dict)]
        else:
            rows = data.get(args.type) or data.get("items") or []
        if args.json:
            print(json.dumps({"tab": "搜索「%s」" % args.q, "type": args.type, "items": rows, "meta": data},
                             ensure_ascii=False, indent=2))
        elif args.type == "posts":
            print_posts(rows, "搜索「%s」的帖子" % args.q, data)
        else:
            print("搜索「%s」的 %s：%d 条" % (args.q, args.type, len(rows)))
            for idx, item in enumerate(rows, 1):
                if isinstance(item, dict):
                    print("%d. %s" % (idx, _s(item.get("name")) or _s(item.get("username")) or clip(item.get("title"), 60)))
                else:
                    print("%d. %s" % (idx, clip(item, 60)))
        return 0
    elif args.cmd == "topic":
        data = _o(get("/topics/" + urllib.parse.quote(args.short_id, safe=""), use_token=False))
        data = data.get("post") if isinstance(data.get("post"), dict) else data
        row = topic_row(data)
        if args.json:
            print(json.dumps({"tab": "帖子详情", "post": row}, ensure_ascii=False, indent=2))
        else:
            print(row["title"] or "(无标题)")
            print("作者 %s · 节点 %s · 评论 %d · %s" % (row["author"], row["node"], row["comments"], row["created_at"]))
            if row["tags"]:
                print("标签：" + "、".join(row["tags"]))
            print(row["url"])
            print("\n" + (row["content"] or "(正文为空)") + "\n\n" + NOTICE)
        return 0
    elif args.cmd == "replies":
        data = _o(get("/topics/" + urllib.parse.quote(args.short_id, safe="") + "/replies",
                      {"page": args.page, "limit": args.limit}, use_token=False))
        raw = data.get("replies") or data.get("items") or data.get("comments") or []
        rows = []
        for item in raw if isinstance(raw, list) else []:
            item = _o(item)
            author = _o(item.get("author"))
            rows.append({"floor": _int(item.get("floor")), "author": _s(author.get("username")),
                         "created_at": local_time(item.get("created_at")), "content": clip(item.get("content"), 400)})
        if args.json:
            print(json.dumps({"tab": "回复", "items": rows, "meta": data}, ensure_ascii=False, indent=2))
        else:
            print("回复（%d 条）" % len(rows))
            for idx, row in enumerate(rows, 1):
                print("%d. %s（%s，%s 楼）" % (idx, row["author"] or "匿名", row["created_at"], row["floor"] or 0))
                print("   " + (row["content"] or "(空)"))
            print("\n" + NOTICE)
        return 0

    if args.json:
        print(json.dumps({"tab": tab_of(args), "items": rows, "meta": data}, ensure_ascii=False, indent=2))
    else:
        print_posts(rows, tab_of(args), data)
    return 0


def tab_of(args):
    return {"hot": "热门帖子（%s）" % getattr(args, "period", ""), "latest": "最新帖子",
            "home": "首页", "community": "社区讨论"}.get(args.cmd, args.cmd)


def cmd_auth(args):
    if args.cmd == "login":
        do_login(args.scopes or "", args.timeout, not args.no_browser)
        tokens = load_tokens() or {}
        scopes = tokens.get("scope") or ""
        print("权限范围：%s" % (scopes or "(未返回)"))
        try:
            me = _o(get("/oauth/me"))
            me = me.get("user") if isinstance(me.get("user"), dict) else me
            name = _s(me.get("username")) or _s(me.get("nickname"))
            if name:
                print("当前账号：%s（%s）" % (name, SITE + "/u/" + name))
        except T2Error as exc:
            print("身份校验暂不可用：%s" % exc, file=sys.stderr)
        return 0

    if args.cmd == "logout":
        existed = os.path.exists(token_path())
        clear_tokens()
        print("已清除本机令牌：%s" % token_path() if existed else "本机没有令牌，无需退出。")
        return 0

    if args.cmd == "whoami":
        require_token()
        me = _o(get("/oauth/me"))
        me = me.get("user") if isinstance(me.get("user"), dict) else me
        if args.json:
            print(json.dumps(me, ensure_ascii=False, indent=2))
        else:
            name = _s(me.get("username")) or _s(me.get("nickname"))
            print("已登录：%s" % (name or "(接口未返回用户名)"))
            if name:
                print(SITE + "/u/" + name)
            for key in ("bio", "created_at"):
                if me.get(key):
                    print("%s: %s" % (key, me.get(key)))
        return 0

    if args.cmd == "coins":
        require_token()
        data = _o(get("/me/coins/balance-with-ranking"))
        if args.json:
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            balance = data.get("balance") if data.get("balance") is not None else data.get("coins")
            rank = data.get("rank") if data.get("rank") is not None else data.get("ranking")
            print("金币余额：%s" % (balance if balance is not None else "(接口未返回)"))
            if rank is not None:
                print("排名：%s" % rank)
        return 0

    # 其余为列表类
    endpoints = {
        "timeline": ("/me/follows/timeline", timeline_row, "动态"),
        "favorites": ("/me/favorites", post_row, "我的收藏"),
        "bookmarks": ("/me/bookmarks", post_row, "我的书签"),
        "notifications": ("/me/notifications", notif_row, "通知"),
        "collections": ("/me/collections", None, "我的合集"),
        "following": ("/me/follows/following", None, "我关注的人"),
    }
    path, row_fn, tab = endpoints[args.cmd]
    require_token()
    data = _o(get(path, {"page": args.page, "limit": args.limit}))
    raw = data.get("items") or data.get("posts") or data.get("replies") or []
    rows = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        rows.append(row_fn(item) if row_fn else {
            "title": _s(item.get("name")) or _s(item.get("title")) or _s(item.get("username")),
            "author": _s(_o(item.get("user")).get("username")),
            "created_at": local_time(item.get("created_at")),
            "url": _s(item.get("url")),
        })
    if args.json:
        print(json.dumps({"tab": tab, "items": rows, "meta": data}, ensure_ascii=False, indent=2))
    else:
        print_mixed(rows, tab, data)
    return 0


def build_parser():
    parser = argparse.ArgumentParser(prog="t2_cli", description="T2（2libra）社区：公开内容只读 + 可选登录")
    parser.add_argument("--json", action="store_true", help="输出结构化 JSON")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("hot", help="热门帖子（24h=今日热议，7d=近期热议）")
    p.add_argument("--period", default="24h", choices=["24h", "7d"])
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--page", type=int, default=1)

    p = sub.add_parser("latest", help="最新发表的帖子")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--page", type=int, default=1)

    p = sub.add_parser("home", help="首页列表，可按父分类或节点筛选")
    p.add_argument("--parent", default="all")
    p.add_argument("--node", default="")
    p.add_argument("--sort", default="value", choices=["value", "latest"])
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--page", type=int, default=1)

    p = sub.add_parser("community", help="社区讨论列表")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--page", type=int, default=1)

    p = sub.add_parser("comments", help="全站最新评论")
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--page", type=int, default=1)

    p = sub.add_parser("tags", help="热门标签")
    p.add_argument("--period", default="day", choices=["day", "week", "month"])

    p = sub.add_parser("nodes", help="节点（板块）列表，不传 --parent 返回完整树")
    p.add_argument("--parent", default="")

    p = sub.add_parser("search", help="全站搜索，q 至少 2 个字符")
    p.add_argument("q")
    p.add_argument("--type", default="posts", choices=["posts", "users", "nodes", "tags"])
    p.add_argument("--limit", type=int, default=10)
    p.add_argument("--page", type=int, default=1)

    p = sub.add_parser("topic", help="按 short_id 读取帖子详情")
    p.add_argument("short_id")

    p = sub.add_parser("replies", help="读取帖子回复")
    p.add_argument("short_id")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--page", type=int, default=1)

    p = sub.add_parser("login", help="OAuth 登录：打印授权链接并在本机等待回调")
    p.add_argument("--scopes", default="", help="追加权限，如 read:economy（评分榜用）")
    p.add_argument("--timeout", type=int, default=300, help="等待回调秒数，默认 300")
    p.add_argument("--no-browser", action="store_true", help="不自动打开浏览器，只打印链接")

    sub.add_parser("logout", help="清除本机令牌")
    sub.add_parser("whoami", help="确认当前登录身份")

    for name, desc in [("timeline", "动态（关注的人）"), ("favorites", "我的收藏"),
                       ("bookmarks", "我的书签"), ("notifications", "通知"),
                       ("collections", "我的合集"), ("following", "我关注的人")]:
        p = sub.add_parser(name, help=desc)
        p.add_argument("--limit", type=int, default=20)
        p.add_argument("--page", type=int, default=1)

    sub.add_parser("coins", help="金币余额与排名")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    public = {"hot", "latest", "home", "community", "comments", "tags", "nodes", "search", "topic", "replies"}
    try:
        if args.cmd in public:
            return cmd_public(args)
        return cmd_auth(args)
    except T2Error as exc:
        print("T2 失败：%s" % exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
