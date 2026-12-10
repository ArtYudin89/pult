import concurrent.futures
import http.client
import http.server
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock

from server import pult_chat, pult_server


TOKEN = "private-gateway-token-for-test"
PREFIX = "/api/chat/v1/hosts"
SID = "s_" + "a" * 32
OTHER = "s_" + "b" * 32
WORKING = "s_" + "c" * 32
ERROR = "s_" + "d" * 32
READ = "s_" + "e" * 32


class Gateway(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def send_json(self, status, body):
        encoded = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Set-Cookie", "gateway=" + TOKEN)
        self.send_header("X-Test-Upstream", TOKEN)
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def capture(self):
        self.server.requests.append((self.command, self.path, dict(self.headers)))

    def do_GET(self):
        self.capture()
        if self.path == "/api/health":
            self.send_json(200, {"ok": True, "service": "orch-gateway", "host_id": "pc", "version": "1",
                                 "epoch": TOKEN, "token": TOKEN, "token_file": "/private/path"})
        elif self.path == "/api/models":
            self.send_json(200, {"models": [], "echo": self.headers.get("Authorization")})
        elif self.path == "/api/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            snapshot = {"event_id": 7, "type": "snapshot", "payload": {"sessions": [
                {"id": SID, "cwd": "C:/work/one", "title": TOKEN, "status": "awaiting_permission"},
                {"id": OTHER, "cwd": "C:/work/two", "title": "hidden project"}],
                "pending_permissions": [{"session_id": OTHER, "request_id": "hidden-permission"}]}}
            self.wfile.write(b"id: 7\nevent: snapshot\ndata: " + json.dumps(snapshot).encode() + b"\n\n")
            self.wfile.flush()
            self.server.release.wait(4)
            self.wfile.write(b": keepalive\n\n")
        elif self.path == f"/api/sessions/{OTHER}":
            self.send_json(200, {"session": {"id": OTHER, "cwd": "C:/work/two"}})
        else:
            self.send_json(404, {"error": "unknown"})

    def do_POST(self):
        self.capture()
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.send_json(200, {"saved": body})


class ChatC2(unittest.TestCase):
    def serve(self, server):
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        return server

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        (root / "access.secret").write_text(TOKEN, encoding="utf-8")
        ui = root / "ui"
        ui.mkdir()
        (ui / "index.html").write_text('<link rel="stylesheet" href="<!--CSS_URI-->">'
                                      '<script nonce="<!--NONCE-->" src="<!--BRIDGE_URI-->"></script>', encoding="utf-8")
        self.gateway = self.serve(http.server.ThreadingHTTPServer(("127.0.0.1", 0), Gateway))
        self.gateway.requests = []
        self.gateway.release = threading.Event()
        self.addCleanup(self.gateway.release.set)
        endpoint = f"http://127.0.0.1:{self.gateway.server_port}"
        hosts = root / "hosts.json"
        hosts.write_text(json.dumps({"pc": {"url": endpoint, "token_file": "access.secret", "label": "Мой ПК"},
                                     "scoped": {"url": endpoint, "token": TOKEN, "allowed_cwds": ["C:/work/one"]}}),
                         encoding="utf-8")
        self.chat = pult_chat.Chat.from_env({"PULT_CHAT_HOSTS_FILE": str(hosts), "PULT_CHAT_UI_DIR": str(ui)})
        self.db = pult_server.DB(str(root / "pult.db"))
        self.addCleanup(self.db.conn.close)
        self.cookies = {}
        for person, role in (("owner", "owner"), ("member", "member")):
            key = "test-login-key-for-" + person
            with self.db.tx() as conn:
                conn.execute("INSERT INTO actors(id,name,kind,role) VALUES (?,?,'person',?)", (person, person, role))
                conn.execute("INSERT INTO keys(hash,actor_id,created_at) VALUES (?,?,?)",
                             (pult_server.sha(key), person, pult_server.now_iso()))
            sid = self.db.create_session(self.db.actor_by_key(key), "ChatC2 fixture")
            self.cookies[person] = f"{pult_server.COOKIE}={sid}"
            self.db.meta_set("tg:" + person, {"chat": person})
        static = pult_server.load_static(Path(__file__).resolve().parents[1] / "server" / "static")
        self.pult = self.serve(pult_server.Server(("127.0.0.1", 0), self.db, static, chat=self.chat))
        self.origin = f"http://127.0.0.1:{self.pult.server_port}"

    def open(self, method, path, body=None, actor="owner", headers=None, timeout=2):
        connection = http.client.HTTPConnection("127.0.0.1", self.pult.server_port, timeout=timeout)
        self.addCleanup(connection.close)
        request_headers = dict(headers or {})
        if actor:
            request_headers["Cookie"] = self.cookies[actor]
        if body is not None:
            request_headers["Content-Type"] = "application/json"
        connection.request(method, path, json.dumps(body) if body is not None else None, request_headers)
        return connection.getresponse()

    def test_owner_acl_for_registry_proxy_and_mount(self):
        for path in (PREFIX, PREFIX + "/pc/api/models", PREFIX + "/pc/api/events", "/chat-ui/"):
            for actor, status in ((None, 401), ("member", 403)):
                with self.subTest(path=path, actor=actor):
                    with self.open("GET", path, actor=actor) as response:
                        self.assertEqual(response.status, status)
        self.assertEqual(self.gateway.requests, [])
        for actor, expected in (("owner", True), ("member", False)):
            with self.open("GET", "/api/state", actor=actor) as response:
                self.assertEqual(json.load(response)["chat_enabled"], expected)

    def test_mutations_require_exact_origin_and_header(self):
        path = PREFIX + "/pc/api/sessions"
        bad_headers = [{"X-Pult": "1"}, {"Origin": self.origin}, {"X-Pult": "0", "Origin": self.origin}]
        bad_headers += [{"X-Pult": "1", "Origin": origin} for origin in
                        ("", "null", "https://example.invalid", self.origin.replace("http:", "https:"), self.origin + "/")]
        for method, target in (("POST", path), ("PATCH", path + "/" + SID), ("DELETE", path + "/" + SID)):
            for headers in bad_headers:
                with self.subTest(method=method, headers=headers):
                    with self.open(method, target, {}, headers=headers) as response:
                        self.assertEqual(response.status, 403)
        self.assertEqual(self.gateway.requests, [])
        with self.open("POST", path, {"title": "test"}, headers={"Origin": self.origin, "X-Pult": "1"}) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(json.load(response), {"saved": {"title": "test"}})
        headers = self.gateway.requests[0][2]
        self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
        self.assertNotIn("Cookie", headers)
        self.assertNotIn("X-Pult", headers)
        self.assertNotIn("Origin", headers)

    def test_registry_proxy_and_mount_disclose_no_credentials(self):
        with self.open("GET", PREFIX) as response:
            hosts = json.load(response)["hosts"]
        self.assertEqual(set(hosts[0]), {"host_id", "label", "online", "host_meta"})
        self.assertTrue(hosts[0]["online"])
        self.assertNotIn(TOKEN, json.dumps(hosts))
        self.assertNotIn("access.secret", json.dumps(hosts))
        self.assertNotIn("/private/path", json.dumps(hosts))
        with self.open("GET", PREFIX + "/pc/api/models") as response:
            self.assertEqual(response.status, 200)
            self.assertNotIn(TOKEN, response.read().decode())
            self.assertIsNone(response.getheader("Set-Cookie"))
            self.assertIsNone(response.getheader("X-Test-Upstream"))
        with self.open("GET", "/chat-ui/") as response:
            html = response.read().decode()
            self.assertIn('src="bridge.js"', html)
            self.assertIn('href="app.css"', html)
            self.assertNotIn(TOKEN, html)
            self.assertEqual(response.getheader("X-Frame-Options"), "SAMEORIGIN")
            self.assertIn("frame-ancestors 'self'", response.getheader("Content-Security-Policy"))
            self.assertNotIn("unsafe-inline", response.getheader("Content-Security-Policy"))

    def test_route_whitelist_and_project_scope(self):
        for path in ("/api/unknown", "/api/../sessions", "/api/%2e%2e/sessions", "/api//sessions", "/api/events/stream-ticket"):
            with self.open("GET", PREFIX + "/pc" + path) as response:
                self.assertEqual(response.status, 404)
        self.assertEqual(self.gateway.requests, [])
        with self.open("GET", "/chat-ui/../access.secret") as response:
            self.assertEqual(response.status, 404)
        with self.open("GET", PREFIX + "/scoped/api/sessions/" + OTHER) as response:
            self.assertEqual(response.status, 403)
            self.assertNotIn(b"work/two", response.read())
        with self.open("GET", PREFIX + "/scoped/api/sessions?cwd=C%3A%2Fwork%2Ftwo") as response:
            self.assertEqual(response.status, 403)
        with self.open("POST", PREFIX + "/scoped/api/sessions", {"cwd": "C:/work/one/../two"},
                       headers={"Origin": self.origin, "X-Pult": "1"}) as response:
            self.assertEqual(response.status, 403)
        self.assertEqual(len(self.gateway.requests), 1)

    def test_sse_delivers_a_frame_before_the_upstream_ends(self):
        try:
            with self.open("GET", PREFIX + "/scoped/api/events", headers={"Last-Event-ID": "6"}) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.getheader("X-Accel-Buffering"), "no")
                self.assertEqual(response.readline(), b"id: 7\n")
                self.assertEqual(response.readline(), b"event: snapshot\n")
                data = response.readline()
                self.assertNotIn(TOKEN.encode(), data)
                self.assertNotIn(b"hidden", data)
                payload = json.loads(data.removeprefix(b"data: "))["payload"]
                self.assertEqual([row["id"] for row in payload["sessions"]], [SID])
                self.assertEqual(response.readline(), b"\n")
                self.assertFalse(self.gateway.release.is_set())
                self.assertEqual(self.gateway.requests[0][2]["Last-Event-ID"], "6")
                self.gateway.release.set()
                self.assertEqual(response.readline(), b": keepalive\n")
        finally:
            self.gateway.release.set()

    def test_sse_stops_before_next_frame_when_owner_is_demoted(self):
        try:
            with self.open("GET", PREFIX + "/pc/api/events") as response:
                for _ in range(4):
                    self.assertTrue(response.readline())
                with self.db.tx() as conn:
                    conn.execute("UPDATE actors SET role='member' WHERE id='owner'")
                self.gateway.release.set()
                self.assertEqual(response.readline(), b"")
        finally:
            self.gateway.release.set()

    def test_stopped_tunnel_returns_clean_503_for_http_and_sse(self):
        self.gateway.shutdown()
        self.gateway.server_close()
        for target in ("models", "events"):
            with self.open("GET", PREFIX + "/pc/api/" + target, timeout=8) as response:
                self.assertEqual(response.status, 503)
                self.assertEqual(json.load(response), {"error": "Шлюз хоста недоступен."})

    def test_telegram_deduplicates_only_current_attention_items(self):
        snapshot = {"sessions": [
            {"id": SID, "status": "idle", "last_reply_event_id": 5, "read_reply_event_id": 3},
            {"id": OTHER, "status": "awaiting_permission", "last_event_id": 6},
            {"id": WORKING, "status": "working", "last_event_id": 8},
            {"id": ERROR, "status": "error", "last_event_id": 9},
            {"id": READ, "status": "idle", "last_reply_event_id": 10, "read_reply_event_id": 10},
            {"id": "s_" + "f" * 32, "status": "starting", "last_event_id": 11},
        ], "pending_permissions": [{"session_id": OTHER, "request_id": "request-1"}]}
        bot = Mock(base_url=self.origin)
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as threads:
            deliveries = [threads.submit(pult_chat.send_attention, self.db, bot, self.chat.hosts["pc"], snapshot,
                                         pult_server.now_iso) for _ in range(2)]
            for delivery in deliveries:
                delivery.result()
        self.assertEqual(bot.call.call_count, 3)
        actual = {(row["recipient"], row["session_id"], row["event_id"]) for row in
                  self.db.q("SELECT * FROM chat_notice_sent")}
        self.assertEqual(actual, {("owner", SID, "reply:5"), ("owner", OTHER, "permission:request-1"),
                                  ("owner", ERROR, "error:9")})
        for delivery in bot.call.call_args_list:
            method, params = delivery.args
            self.assertEqual(method, "sendMessage")
            self.assertEqual(params["chat_id"], "owner")
            self.assertTrue(params["text"].endswith("#chat"))


if __name__ == "__main__":
    unittest.main()
