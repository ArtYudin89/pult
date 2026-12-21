"""Owner-only chat UI mount, gateway relay and Telegram attention notices.

PULT_CHAT_UI_DIR points to the separately installed orchestra-chat/vscode-ext/ui.
PULT_CHAT_HOSTS_FILE (or PULT_CHAT_HOSTS) maps IDs to loopback tunnel URLs, a
token_file (relative to the JSON file) or token, a label and optional absolute
allowed_cwds on the gateway host. For a forwarded port, set remote_port to the
gateway's listening port (e.g. 47452 for a local tunnel on 47453), or set
host_header to its loopback HTTP authority. Telegram links use Pult serve --url.
"""

import contextlib
import http.client
import ipaddress
import json
import ntpath
import os
from pathlib import Path
import posixpath
import re
import sys
import threading
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlencode, urlsplit


SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_notice_sent (
  recipient TEXT NOT NULL, host_id TEXT NOT NULL, session_id TEXT NOT NULL,
  event_id TEXT NOT NULL, sent_at TEXT NOT NULL,
  PRIMARY KEY (recipient, host_id, session_id, event_id)
);
"""
UNAVAILABLE = "Шлюз хоста недоступен."
MOUNT = "/chat-ui/"
ASSETS = {"index.html": "text/html; charset=utf-8", "app.css": "text/css; charset=utf-8",
          **dict.fromkeys(("app.js", "bridge.js", "render.js"), "text/javascript; charset=utf-8")}
BODY_LIMIT = 2 << 20
RESPONSE_LIMIT = 64 << 20
SNAPSHOT_LIMIT = 16 << 20
NOTICE_TITLE_LIMIT = 180
HOST_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
SESSION_ID = r"s_[a-f0-9]{32}"
SESSION = re.compile(rf"/api/sessions/({SESSION_ID})(/.*)?\Z")
HISTORY = re.compile(r"/api/history/[a-z][a-z0-9-]{0,31}/[A-Za-z0-9_.@-]{1,240}(?:/open)?\Z")
QUEUE = re.compile(r"/queue/q_(?:reroute_t_)?[a-f0-9]{16,32}(/send-now)?\Z")
TOKEN = re.compile(r"[A-Za-z0-9._~+/=-]{1,512}\Z")
MUTATING = {"POST", "PATCH", "DELETE"}
GET_PATHS = {"/api/health", "/api/models", "/api/projects", "/api/projects/git", "/api/search",
             "/api/quotas", "/api/history", "/api/sessions", "/api/events"}
POST_PATHS = {"/api/sessions", "/api/sessions/dismiss-errors", "/api/route", "/api/races", "/api/quotas/refresh"}
SESSION_ACTIONS = {"/trash", "/restore", "/sleep", "/messages", "/handoff", "/permission", "/interrupt",
                   "/diff/comment", "/worktree/remove"}
RAW_PATH = re.compile(r"/[A-Za-z0-9_/.@-]+\Z")


class ChatError(Exception):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def cwd_key(value):
    if not isinstance(value, str) or not value or len(value) > 4096 or "\x00" in value:
        return None
    if ".." in re.split(r"[/\\]", value):
        return None
    if re.match(r"^[A-Za-z]:[/\\]", value) or value.startswith("\\\\"):
        return ntpath.normcase(ntpath.normpath(value))
    return posixpath.normpath(value) if value.startswith("/") else None


@dataclass(frozen=True)
class Host:
    host_id: str
    label: str
    hostname: str
    port: int
    tls: bool
    token: str = field(repr=False)
    allowed_cwds: tuple = None
    host_header: str = ""
    notice_lock: threading.Lock = field(default_factory=threading.Lock, compare=False, repr=False)

    def allows(self, cwd):
        return self.allowed_cwds is None or cwd_key(cwd) in map(cwd_key, self.allowed_cwds)

    def allows_session(self, item):
        return self.allows(item.get("project_cwd") or item.get("worktree_repo_root") or item.get("cwd"))

    @contextlib.contextmanager
    def request(self, method, path, body=None, cursor=None, epoch=None):
        connect = http.client.HTTPSConnection if self.tls else http.client.HTTPConnection
        connection = connect(self.hostname, self.port, timeout=5)
        headers = {"Authorization": "Bearer " + self.token, "Host": self.host_header or f"127.0.0.1:{self.port}"}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if cursor:
            headers["Last-Event-ID"] = cursor
        if epoch:
            headers["X-Expected-Epoch"] = epoch
        try:
            connection.connect()
            connection.sock.settimeout(25)
            connection.request(method, path, body, headers)
            with connection.getresponse() as response:
                yield response
        finally:
            connection.close()


def load_hosts(environ):
    filename = environ.get("PULT_CHAT_HOSTS_FILE")
    config = Path(filename).resolve() if filename else None
    raw = json.loads(config.read_text(encoding="utf-8-sig") if config else environ.get("PULT_CHAT_HOSTS", "{}"))
    if not isinstance(raw, dict):
        raise ValueError
    hosts = {}
    for ident, row in raw.items():
        if not HOST_ID.fullmatch(ident) or not isinstance(row, dict):
            raise ValueError
        endpoint = urlsplit(row["url"])
        if (endpoint.scheme not in {"http", "https"} or endpoint.username is not None or endpoint.password is not None
                or endpoint.path not in ("", "/") or endpoint.query or endpoint.fragment
                or not ipaddress.ip_address(endpoint.hostname).is_loopback):
            raise ValueError
        if ("token" in row) == ("token_file" in row):
            raise ValueError
        if "token_file" in row:
            path = Path(row["token_file"])
            if config:
                path = config.parent / path
            token = path.read_text(encoding="utf-8-sig").strip()
        else:
            token = row["token"]
        label = row.get("label", ident)
        folders = row.get("allowed_cwds")
        if (not isinstance(token, str) or not TOKEN.fullmatch(token)
                or not isinstance(label, str) or not 1 <= len(label) <= 100
                or ("allowed_cwds" in row and (not isinstance(folders, list)
                    or any(cwd_key(path) is None for path in folders)))):
            raise ValueError
        port = endpoint.port if endpoint.port is not None else (443 if endpoint.scheme == "https" else 80)
        if port == 0 or token in ident:
            raise ValueError
        target = row.get("remote_port", port)
        if type(target) is not int or not 1 <= target <= 65535:
            raise ValueError
        authority = row.get("host_header", f"127.0.0.1:{target}")
        match = isinstance(authority, str) and re.fullmatch(r"(?:127\.0\.0\.1|localhost|\[::1\]):([0-9]{1,5})", authority)
        if not match or not 1 <= int(match[1]) <= 65535 or ("remote_port" in row and int(match[1]) != target):
            raise ValueError
        hosts[ident] = Host(ident, label, endpoint.hostname, port, endpoint.scheme == "https", token,
                            None if folders is None else tuple(folders), authority)
    return hosts


def lookup_route(method, path):
    if not RAW_PATH.fullmatch(path) or any(part in ("", ".", "..") for part in path[1:].split("/")):
        raise ChatError(404, "Маршрут чата не найден.")
    match = SESSION.fullmatch(path)
    if method == "GET" and path in GET_PATHS or method == "POST" and path in POST_PATHS:
        return None, path == "/api/events"
    if ((method in {"GET", "PATCH"} and path in {"/api/settings", "/api/chat-layout"})
            or (method == "POST" and path == "/api/chat-groups")
            or (method in {"PATCH", "DELETE"} and re.fullmatch(r"/api/chat-groups/g_[a-f0-9]{32}", path))):
        return None, False
    if HISTORY.fullmatch(path) and method == ("POST" if path.endswith("/open") else "GET"):
        return None, False
    if match:
        ident, action = match.groups()
        queue = QUEUE.fullmatch(action or "")
        if ((action is None and method in {"GET", "PATCH", "DELETE"})
                or (method == "GET" and action in {"/stream", "/diff"})
                or (method == "POST" and action in SESSION_ACTIONS)
                or (queue and method == ("POST" if queue[1] else "DELETE"))):
            return ident, action == "/stream"
    raise ChatError(404, "Маршрут чата не найден.")


def safe_json(host, value):
    # Serialize ourselves so upstream headers, encodings and escaped forms cannot carry the credential.
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")) \
        .replace(host.token, "[redacted]").encode("utf-8")


def read_reply(response):
    if (not 200 <= response.status < 300 and not 400 <= response.status < 500
            or response.headers.get_content_type() != "application/json"):
        raise ChatError(503, UNAVAILABLE)
    body = response.read(RESPONSE_LIMIT + 1)
    if len(body) > RESPONSE_LIMIT or response.length not in (None, 0):
        raise ChatError(503, UNAVAILABLE)
    result = json.loads(body.decode("utf-8"))
    if not isinstance(result, dict):
        raise ChatError(503, UNAVAILABLE)
    return result


UPSTREAM_ERRORS = (OSError, http.client.HTTPException, ValueError, RecursionError)


def get_gateway(host, path):
    with host.request("GET", path) as response:
        result = read_reply(response)
        if response.status >= 400:
            raise ChatError(response.status, str(result.get("error") or "Запрос отклонён шлюзом.")
                            .replace(host.token, "[redacted]"))
        return result


def require_scope(allowed):
    if not allowed:
        raise ChatError(403, "Проект недоступен на этом хосте.")


def configure_scope(host, path, ident, method, query, body):
    if host.allowed_cwds is None:
        return
    if path in {"/api/settings", "/api/chat-layout", "/api/chat-groups"} or path.startswith("/api/chat-groups/"):
        require_scope(False)  # These resources apply to the entire host.
    if ident:
        detail = get_gateway(host, "/api/sessions/" + ident)
        require_scope(host.allows_session(detail.get("session", {})))
    if path in {"/api/sessions", "/api/search", "/api/history"} and method == "GET":
        require_scope(bool(host.allowed_cwds) and all(map(host.allows, query.get("cwd", []))))
        query.setdefault("cwd", list(host.allowed_cwds))
        if path == "/api/history" and len(query["cwd"]) > 1:
            # The gateway accepts one cwd for native-history pagination.
            query["cwd"] = query["cwd"][:1]
    if path == "/api/projects/git":
        require_scope(len(query.get("cwd", [])) == 1 and host.allows(query["cwd"][0]))
    if path in {"/api/sessions", "/api/races"} and method == "POST":
        if "cwd" not in body and body.get("project_id") and path == "/api/sessions":
            projects = get_gateway(host, "/api/projects").get("projects", [])
            body["cwd"] = next((item["cwd"] for item in projects if item.get("project_id") == body["project_id"]), None)
        require_scope(host.allows(body.get("cwd")) and not body.get("parent_native_key"))
        if body.get("parent_session_id"):
            parent = body["parent_session_id"]
            require_scope(isinstance(parent, str) and bool(re.fullmatch(SESSION_ID, parent)))
            require_scope(host.allows_session(get_gateway(host, "/api/sessions/" + parent).get("session", {})))
        worktree = body.get("worktree")
        if path == "/api/races" or worktree is True or isinstance(worktree, dict) and worktree.get("enabled"):
            git = get_gateway(host, "/api/projects/git?" + urlencode({"cwd": body["cwd"]}))
            if git.get("is_git"):
                require_scope(host.allows(git.get("repo_root")))
    if path == "/api/sessions/dismiss-errors":
        # The upstream bulk update compares cwd case-insensitively even on Linux.
        require_scope(False)
    if path == "/api/route" and body.get("cwd"):
        require_scope(host.allows(body.get("cwd")))
    if path.startswith("/api/history/") and method == "POST":
        # Reopening may reuse a gateway session whose project differs from the journal's cwd.
        require_scope(False)


def native_key(row):
    provider = native_provider(row.get("provider"))
    native = row.get("native_session_id")
    return f"{provider}:{native}" if provider and native else ""


def native_provider(provider):
    return "droid" if provider in ("factory", "glm-zai", "workmate") else provider


def hide_external_parent(row, visible, native_keys):
    parents = [row[key] for key in ("parent_gateway_id", "parent_session_id") if row.get(key)]
    native = row.get("parent_native_key")
    if parents and all(parent in visible for parent in parents):
        if native and not any(visible[parent] == native for parent in parents):
            row.pop("parent_native_key", None)
        return
    if not parents and native and native in native_keys:
        return
    for key in ("parent_title", "parent_gateway_id", "parent_native_key", "parent_session_id"):
        row.pop(key, None)


def scoped_sessions(host, payload):
    sessions = [row for row in payload.get("sessions", []) if host.allows_session(row)]
    visible = {row["id"]: native_key(row) for row in sessions}
    native_keys = set(visible.values())
    for row in sessions:
        hide_external_parent(row, visible, native_keys)
    payload["sessions"] = sessions
    return visible


def filter_reply(host, path, method, result):
    if host.allowed_cwds is None:
        return
    if path == "/api/projects":
        projects = {cwd_key(item["cwd"]): item for item in result.get("projects", []) if host.allows(item.get("cwd"))}
        for cwd in host.allowed_cwds:
            # A configured folder may have no indexed sessions yet.
            projects.setdefault(cwd_key(cwd), {"cwd": cwd, "name": ntpath.basename(cwd.rstrip("/\\")) or cwd})
        result["projects"] = list(projects.values())
    if path == "/api/projects/git" and result.get("is_git"):
        require_scope(host.allows(result.get("repo_root")))
    if path.startswith("/api/history/") and method == "GET":
        require_scope(host.allows(result.get("item", {}).get("cwd")))
    if path in {"/api/history", "/api/search"}:
        result["items"] = [item for item in result.get("items", []) if host.allows_session(item)]
    if path == "/api/sessions" and method == "GET":
        scoped_sessions(host, result)
        result.pop("active_peer_runs", None)
    if "session" in result and isinstance(result["session"], dict):
        require_scope(host.allows_session(result["session"]))
        hide_external_parent(result["session"], {}, ())


def read_frames(response):
    # The gateway sends complete SSE records with blank lines and periodic heartbeat comments.
    # Hold one record at a time, never the lifetime of the response.
    if response.status != 200 or response.headers.get_content_type() != "text/event-stream":
        raise ChatError(503, UNAVAILABLE)
    lines, size = [], 0
    for line in iter(lambda: response.readline(SNAPSHOT_LIMIT + 1), b""):
        size += len(line)
        if size > SNAPSHOT_LIMIT:
            raise ChatError(503, UNAVAILABLE)
        if line in (b"\n", b"\r\n"):
            if lines:
                yield lines
            lines, size = [], 0
        else:
            lines.append(line.rstrip(b"\r\n"))


def decoded_event(lines):
    values = [line[5:].lstrip(b" ") for line in lines if line.startswith(b"data:")]
    return json.loads(b"\n".join(values).decode("utf-8")) if values else None


def scoped_event(host, event, visible):
    payload = event["payload"]
    kind = event["type"]
    if kind == "snapshot":
        payload.pop("chat_layout", None)
        payload.pop("settings", None)
        visible.clear()
        visible.update(scoped_sessions(host, payload))
        for prefix in ("archived", "deleted"):
            key = prefix + "_by_cwd"
            payload[key] = {k: v for k, v in payload.get(key, {}).items() if host.allows(k)}
            payload[prefix + "_count"] = sum(payload[key].values())
        payload["pending_permissions"] = [item for item in payload.get("pending_permissions", [])
                                          if item.get("session_id") in visible]
        return True
    if kind == "session_updated":
        item = payload["session"]
        if not host.allows_session(item):
            visible.pop(item["id"], None)
            return False
        hide_external_parent(item, visible, visible.values())
        if item.get("archived") or item.get("deleted_at"):
            visible.pop(item["id"], None)
        else:
            visible[item["id"]] = native_key(item)
        return True
    if kind == "session_deleted":
        visible.pop(payload["session_id"], None)
        return host.allows(payload.get("cwd"))
    return payload.get("session_id") in visible


def stream_frames(host, response, scoped=False):
    visible = {}
    for lines in read_frames(response):
        event = decoded_event(lines)
        if event is None:
            yield b": keepalive\n\n"
        elif not scoped or scoped_event(host, event, visible):
            fields = [line for line in lines if line.startswith((b"id:", b"event:"))]
            prefix = b"\n".join(fields).replace(host.token.encode("ascii"), b"[redacted]")
            yield (prefix + b"\n" if prefix else b"") + b"data: " + safe_json(host, event) + b"\n\n"


class Chat:
    def __init__(self, hosts, root=None):
        self.hosts = hosts
        self.root = root

    @classmethod
    def from_env(cls, environ=None):
        environ = os.environ if environ is None else environ
        try:
            root = environ.get("PULT_CHAT_UI_DIR")
            root = Path(root).resolve(strict=True) if root else None
            if root and not root.is_dir():
                raise ValueError
            return cls(load_hosts(environ), root)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError):
            raise SystemExit("Проверьте конфигурацию PULT_CHAT_HOSTS и PULT_CHAT_UI_DIR.") from None

    def registry(self):
        rows = []
        for host in self.hosts.values():
            meta, online = {}, False
            try:
                result = get_gateway(host, "/api/health")
                online = result.get("ok") is True and result.get("service") == "orch-gateway"
                if online:
                    meta = {key: result[key] for key in ("service", "version", "host_id", "epoch")
                            if isinstance(result.get(key), str) and len(result[key]) <= 128}
            except (ChatError, *UPSTREAM_ERRORS):
                pass
            rows.append({"host_id": host.host_id, "label": host.label.replace(host.token, "[redacted]"),
                         "online": online, "host_meta": json.loads(safe_json(host, meta))})
        return {"hosts": rows}

    def asset(self, name):
        if self.root is None or name not in ASSETS:
            raise ChatError(404, "Интерфейс чата не настроен.")
        try:
            path = (self.root / name).resolve(strict=True)
            if path.parent != self.root or not path.is_file():
                raise OSError
            body = path.read_bytes()
            if name == "index.html":
                for key, value in ((b"CSS", b"app.css"), (b"RENDER", b"render.js"),
                                   (b"BRIDGE", b"bridge.js"), (b"APP", b"app.js")):
                    body = body.replace(b"<!--" + key + b"_URI-->", value)
                body = body.replace(b' nonce="<!--NONCE-->"', b"")
            return ASSETS[name], body
        except (OSError, RuntimeError):
            raise ChatError(404, "Файл интерфейса чата недоступен.") from None

    def relay(self, handler, method, host_id, path, raw_query):
        host = self.hosts.get(host_id)
        if host is None:
            raise ChatError(404, "Хост не найден.")
        ident, stream = lookup_route(method, path)
        if len(raw_query) > 6144:
            raise ChatError(414, "Слишком длинный запрос к чату.")
        query = parse_qs(raw_query, keep_blank_values=True)
        if (query.keys() & {"ticket", "token", "access_token"} or host.token in raw_query
                or any(host.token in text for key, values in query.items() for text in (key, *values))):
            raise ChatError(403, "Учётные данные в URL запрещены.")
        body = handler.read_json(BODY_LIMIT) if method in MUTATING else None
        last_id = handler.headers.get_all("Last-Event-ID", []) if stream else []
        if last_id and (len(last_id) > 1 or not re.fullmatch(r"[0-9]{1,19}", last_id[0])):
            raise ChatError(400, "Неверный Last-Event-ID.")
        epoch = handler.headers.get_all("X-Expected-Epoch", []) if stream else []
        if epoch and (len(epoch) != 1 or not HOST_ID.fullmatch(epoch[0])):
            raise ChatError(400, "Неверный X-Expected-Epoch.")
        started = False
        try:
            configure_scope(host, path, ident, method, query, body)
            target = path + ("?" + urlencode(query, doseq=True) if query else "")
            data = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8") if body is not None else None
            with host.request(method, target, data, last_id[0] if last_id else None, epoch[0] if epoch else None) as response:
                if stream and response.status == 200 and response.headers.get_content_type() == "text/event-stream":
                    handler.send_response(200)
                    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
                    handler.send_header("Cache-Control", "no-store, no-transform")
                    handler.send_header("X-Accel-Buffering", "no")
                    handler.send_header("Connection", "close")
                    handler.common_headers()
                    handler.close_connection = True
                    started = True
                    handler.end_headers()
                    for frame in stream_frames(host, response, path == "/api/events" and host.allowed_cwds is not None):
                        if not handler.chat_stream_authorized():
                            return
                        handler.wfile.write(frame)
                        handler.wfile.flush()
                    return
                result = read_reply(response)
                if response.status < 400:
                    filter_reply(host, path, method, result)
                extra = [("X-History-Indexing", "true")] if response.headers.get("X-History-Indexing") == "true" else []
                started = True
                handler.send_json(response.status, json.loads(safe_json(host, result)), extra)
        except (ChatError, *UPSTREAM_ERRORS) as exc:
            if started:
                handler.close_connection = True
            elif isinstance(exc, ChatError):
                raise
            else:
                raise ChatError(503, UNAVAILABLE) from None

    def start_notices(self, db, bot, now):
        if bot.base_url:
            for host in self.hosts.values():
                threading.Thread(target=notice_loop, args=(db, bot, host, now), daemon=True,
                                 name="chat-notices:" + host.host_id).start()


def personal_session(session, sessions, native_sessions):
    visited = set()
    while session and session["id"] not in visited:
        kind = session.get("link_kind")
        if kind == "peer" or session.get("is_peer"):
            return False
        parent_id = session.get("parent_gateway_id") or session.get("parent_session_id")
        parent_native = session.get("parent_native_key") or ""
        if kind not in ("handoff", "transfer"):
            return not (parent_id or parent_native)
        visited.add(session["id"])
        provider, _, native = parent_native.partition(":")
        session = sessions.get(parent_id) or native_sessions.get(f"{native_provider(provider)}:{native}")
    return False


def attention_items(host, snapshot):
    sessions = {row["id"]: row for row in snapshot.get("sessions", [])
                if re.fullmatch(SESSION_ID, row.get("id", ""))}
    native_sessions = {}
    for row in sessions.values():
        key = native_key(row)
        if key:
            native_sessions.setdefault(key, row)
    eligible = set()
    for ident, session in sessions.items():
        if not host.allows_session(session):
            continue
        last = session.get("last_event_id", 0)
        if (session.get("archived") or session.get("deleted_at") or session.get("attention_dismissed_at")
                and last <= session.get("attention_dismissed_event_id", 0)):
            continue
        if not personal_session(session, sessions, native_sessions):
            continue
        eligible.add(ident)
        reply = session.get("last_reply_event_id") or session.get("unread_reply_event_id", 0)
        if reply > session.get("read_reply_event_id", 0):
            yield ident, f"reply:{reply}", "Готовый ответ", session.get("title")
    for request in snapshot.get("pending_permissions", []):
        ident, request_id = request.get("session_id"), request.get("request_id")
        if ident in eligible and isinstance(request_id, str) and 0 < len(request_id) <= 160:
            yield ident, "permission:" + request_id, "Запрос разрешения", sessions[ident].get("title")


def notice_text(host, reason, title, url):
    def one_line(value):
        return " ".join(value.replace(host.token, "[redacted]").split())

    header = f"{reason} · {one_line(host.label)}"
    title = one_line(title) if isinstance(title, str) else ""
    if len(title) > NOTICE_TITLE_LIMIT:
        title = title[:NOTICE_TITLE_LIMIT - 1].rstrip() + "…"
    return f"{header}\n{title}\n{url}" if title else f"{header}\n{url}"


def send_attention(db, bot, host, snapshot, now):
    if not bot.base_url:
        return
    recipients = db.q("SELECT id FROM actors WHERE kind='person' AND role='owner' AND active=1")
    for ident, event_id, reason, title in attention_items(host, snapshot):
        for row in recipients:
            recipient = row["id"]
            key = (recipient, host.host_id, ident, event_id)
            with host.notice_lock:
                with db.tx() as connection:
                    tg = db.tg_of(recipient) if db.is_owner(connection, recipient) else None
                    if not tg or connection.execute("SELECT 1 FROM chat_notice_sent WHERE recipient=? AND host_id=? "
                                                    "AND session_id=? AND event_id=?", key).fetchone():
                        continue
                url = bot.base_url.split("#", 1)[0] + "#chat?" + urlencode({"host": host.host_id, "session": ident})
                try:
                    bot.call("sendMessage", {"chat_id": tg["chat"], "disable_web_page_preview": "true",
                                             "text": notice_text(host, reason, title, url),
                                             "reply_markup": json.dumps({"inline_keyboard": [
                                                 [{"text": "Открыть в чате", "url": url}]]}, ensure_ascii=False)})
                except RuntimeError:
                    print("chat notices: Telegram delivery unconfirmed", file=sys.stderr)
                    continue
                with db.tx() as connection:
                    connection.execute("INSERT OR IGNORE INTO chat_notice_sent VALUES (?,?,?,?,?)", (*key, now()))


def notice_loop(db, bot, host, now):
    pause = threading.Event()
    while True:
        try:
            with host.request("GET", "/api/events") as response:
                for lines in read_frames(response):
                    event = decoded_event(lines)
                    if event and event.get("type") == "snapshot":
                        send_attention(db, bot, host, event["payload"], now)
                        break
        except (ChatError, *UPSTREAM_ERRORS):
            pass
        pause.wait(15)
