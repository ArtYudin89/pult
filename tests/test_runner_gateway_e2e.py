"""Unit & integration tests for GatewayRunner, MultiRunner, server model catalog, and Orchestra usage fallback."""
import http.server
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import importlib.util
import pult_orchestra
import pult_runner
from server import pult_server


def _load_pult_cli():
    spec = importlib.util.spec_from_file_location("pult_cli_mod", str(ROOT / "pult.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cli = _load_pult_cli()


GW_TOKEN = "0123456789abcdef" * 4


class FakeGatewayState:
    def __init__(self):
        self.lock = threading.Lock()
        self.sessions = {}
        self.messages = {}
        self.idem = {}
        self.next_msg_id = 1
        self.seq = 0
        self.fail_next_post_after_commit = False
        self.busy_409_remaining = 0
        self.interrupt_503_remaining = 0
        self.health_ok = True
        self.fail_get_session = False
        self.script = []  # list of dicts: {"delay": 0.05, "reply": "...", "permission": False, "error": "", "stopped": False}
        self.submitted_calls = []
        self.interrupt_calls = []

    def next_behavior(self):
        with self.lock:
            return self.script.pop(0) if self.script else {"delay": 0.02, "reply": "Готово."}


class FakeGatewayHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def _send(self, status, body):
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _auth_ok(self):
        return self.headers.get("Authorization") == "Bearer " + GW_TOKEN

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}

    def do_GET(self):
        st = self.server.state
        if self.path == "/api/health":
            if not st.health_ok:
                return self._send(503, {"ok": False})
            return self._send(200, {"ok": True, "service": "orch-gateway", "host_id": "pc", "version": "1", "epoch": "g_test"})
        if not self._auth_ok():
            return self._send(401, {"error": "unauthorized"})
        if self.path == "/api/models":
            return self._send(200, {"models": [
                {"provider": "antigravity", "available": True, "pult_key": True,
                 "default_model": "gemini-4-neon", "default_effort": "high",
                 "models": [{"id": "gemini-4-neon", "efforts": ["low", "medium", "high", "xhigh"]},
                            {"id": "claude-opus-5-5", "efforts": ["low", "medium", "high"]}]},
                {"provider": "codex", "available": True, "pult_key": True,
                 "default_model": "gpt-6.3-astra", "default_effort": "high",
                 "models": [{"id": "gpt-6.3-astra", "efforts": ["low", "medium", "high", "xhigh"]},
                            {"id": "gpt-6.2-sol", "efforts": ["low", "medium", "high"]}]},
                {"provider": "kimi", "available": True, "pult_key": True,
                 "default_model": "kimi-code/k3.1-pro", "default_effort": "max",
                 "models": [{"id": "kimi-code/k3.1-pro", "efforts": ["low", "high", "max"]}]},
                {"provider": "qwen", "available": True, "pult_key": True,
                 "default_model": "qwen4-max", "default_effort": "",
                 "models": [{"id": "qwen4-max", "efforts": []}]},
                {"provider": "factory", "available": True, "pult_key": True,
                 "default_model": "deepseek-v4.1-flash", "default_effort": "high",
                 "models": [{"id": "deepseek-v4.1-flash", "efforts": ["low", "high"]}]},
            ]})
        if self.path.startswith("/api/sessions/"):
            if st.fail_get_session:
                return self._send(503, {"error": "temporarily unavailable"})
            sid = self.path.split("/")[3]
            with st.lock:
                sess = st.sessions.get(sid)
                if not sess:
                    return self._send(404, {"error": "not found"})
                return self._send(200, {
                    "session": {k: v for k, v in sess.items() if not k.startswith("_")},
                    "messages": [dict(m) for m in st.messages.get(sid, [])],
                    "pending_permissions": list(sess.get("_perms") or []),
                    "last_error": sess.get("_last_error", ""),
                })
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        st = self.server.state
        if not self._auth_ok():
            return self._send(401, {"error": "unauthorized"})
        body = self._body()
        if self.path == "/api/sessions":
            with st.lock:
                st.seq += 1
                sid = f"s_{st.seq:032x}"
                sess = {
                    "id": sid, "provider": body.get("provider"), "cwd": body.get("cwd"),
                    "model": body.get("model", ""), "effort": body.get("effort", ""),
                    "mode": body.get("mode", "default"), "title": body.get("title", ""),
                    "task_key": body.get("task_key", ""), "status": "idle", "deleted_at": "",
                    "_perms": [], "_last_error": "", "_cancel": threading.Event(),
                }
                st.sessions[sid] = sess
                st.messages[sid] = []
            return self._send(201, {"session": {k: v for k, v in sess.items() if not k.startswith("_")}})
        parts = self.path.strip("/").split("/")
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "sessions" and parts[3] == "messages":
            sid = parts[2]
            key = body.get("idempotency_key") or ""
            with st.lock:
                sess = st.sessions.get(sid)
                if not sess:
                    return self._send(404, {"error": "not found"})
                dup = st.idem.get((sid, key))
                if dup:
                    return self._send(200, {"ok": True, **dup, "duplicate": True})
                if st.busy_409_remaining > 0:
                    st.busy_409_remaining -= 1
                    return self._send(409, {"error": "Провайдер занят живой сессией."})
                mid = st.next_msg_id
                st.next_msg_id += 1
                turn_id = f"t_{mid:08x}"
                st.messages[sid].append({"id": mid, "role": "user", "text": body.get("text", "")})
                st.idem[(sid, key)] = {"turn_id": turn_id, "message_id": mid}
                st.submitted_calls.append((sid, key, body.get("text", "")))
                sess["status"] = "working"
                sess["_cancel"] = threading.Event()
                drop_conn = st.fail_next_post_after_commit
                st.fail_next_post_after_commit = False
            behavior = st.next_behavior()

            def run_turn():
                cancel = sess["_cancel"]
                if behavior.get("permission"):
                    with st.lock:
                        sess["status"] = "awaiting_permission"
                        sess["_perms"] = [{"request_id": "req-1", "title": "run_shell_command"}]
                    ev = behavior.get("perm_event")
                    if ev:
                        ev.wait(5)
                    if cancel.is_set():
                        with st.lock:
                            sess["status"] = "stopped"
                            sess["_perms"] = []
                        return
                    with st.lock:
                        sess["status"] = "working"
                        sess["_perms"] = []
                if cancel.wait(behavior.get("delay", 0.02)):
                    with st.lock:
                        sess["status"] = "stopped"
                    return
                with st.lock:
                    if behavior.get("error"):
                        sess["status"] = "error"
                        sess["_last_error"] = behavior["error"]
                    elif behavior.get("stopped"):
                        sess["status"] = "stopped"
                    else:
                        amid = st.next_msg_id
                        st.next_msg_id += 1
                        st.messages[sid].append({"id": amid, "role": "assistant", "text": behavior.get("reply", "Готово.")})
                        sess["status"] = "idle"

            threading.Thread(target=run_turn, daemon=True).start()
            if drop_conn:
                self.connection.close()
                return
            return self._send(200, {"ok": True, "turn_id": turn_id, "message_id": mid, "duplicate": False})
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "sessions" and parts[3] == "interrupt":
            sid = parts[2]
            with st.lock:
                sess = st.sessions.get(sid)
                if not sess:
                    return self._send(404, {"error": "not found"})
                st.interrupt_calls.append(sid)
                if st.interrupt_503_remaining > 0:
                    st.interrupt_503_remaining -= 1
                    return self._send(503, {"error": "CLI still exiting"})
                sess["_cancel"].set()
                sess["status"] = "stopped"
            return self._send(200, {"ok": True})
        return self._send(404, {"error": "not found"})


class GatewayRunnerE2ETest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.workspace = self.root / "proj"
        self.workspace.mkdir()
        self.runner_dir = self.root / "runner-work"
        self.runner_dir.mkdir()
        self._old_work = pult_runner.WORK
        self._old_tick = pult_runner.WATCH_SEC
        pult_runner.WORK = str(self.runner_dir)
        pult_runner.WATCH_SEC = 0.02
        self.addCleanup(self._restore_runner_globals)

        # Fake gateway
        self.gw_state = FakeGatewayState()
        self.gw = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeGatewayHandler)
        self.gw.state = self.gw_state
        threading.Thread(target=self.gw.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.gw.server_close)
        self.addCleanup(self.gw.shutdown)
        self.gw_token_file = self.root / "gw.token"
        self.gw_token_file.write_text(GW_TOKEN, encoding="utf-8")
        self.gw_url = f"http://127.0.0.1:{self.gw.server_port}"

        # Real Pult server
        self.db = pult_server.DB(str(self.root / "pult.db"))
        self.addCleanup(self.db.conn.close)
        self.tokens = {}
        with self.db.tx() as c:
            c.execute("INSERT INTO actors(id,name,kind,role) VALUES ('artem','Артём','person','owner')")
            c.execute("INSERT INTO areas(id,name,prefix) VALUES ('a1','Тест','T')")
            c.execute("INSERT INTO projects(id,area_id,name,path) VALUES ('p1','a1','Проект','proj')")
            for aid, name in (("antigravity", "Antigravity"), ("codex", "Codex"), ("kimi", "Kimi"),
                              ("qwen", "Qwen"), ("droid", "Droid"), ("orchestra", "Оркестр"),
                              ("telegram-control", "Telegram: управление")):
                c.execute("INSERT INTO actors(id,name,kind,role,owner_id) VALUES (?,?,'model','member','artem')",
                          (aid, name))
                c.execute(
                    "INSERT INTO grants(actor_id,kind,target,level,created_at,created_by) VALUES (?,'all','','edit',?,'artem')",
                    (aid, pult_server.now_iso()),
                )
                tok = f"tok-{aid}-" + "x" * 24
                c.execute("INSERT INTO keys(hash,actor_id,label,created_at) VALUES (?,?,?,?)",
                          (pult_server.sha(tok), aid, aid + "-key", pult_server.now_iso()))
                self.tokens[aid] = tok
            tok_owner = "tok-artem-owner-" + "y" * 24
            c.execute("INSERT INTO keys(hash,actor_id,label,created_at) VALUES (?,?,?,?)",
                      (pult_server.sha(tok_owner), "artem", "web", pult_server.now_iso()))
            self.tokens["artem"] = tok_owner
        static = pult_server.load_static(ROOT / "server" / "static")
        self.srv = pult_server.Server(("127.0.0.1", 0), self.db, static)
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        self.owner_cfg = {"url": self.url, "token": self.tokens["artem"], "session": ""}
        self.task = self.db.create_task(self.db.actor_by_key(self.tokens["artem"]),
                                        {"project": "p1", "title": "Проверка Пульта"})

    def _restore_runner_globals(self):
        pult_runner.WORK = self._old_work
        pult_runner.WATCH_SEC = self._old_tick

    def make_runner(self, actor_id, provider=None):
        prov = provider or actor_id
        gw_prov = pult_runner.GATEWAY_PROVIDERS[prov]
        cfg = {
            "cli": cli,
            "pult": {"url": self.url, "token": self.tokens[actor_id], "session": ""},
            "engine": "gateway",
            "provider": prov,
            "gw_provider": gw_prov,
            "gateway_url": self.gw_url,
            "gateway_token_file": str(self.gw_token_file),
            "gateway_mode": pult_runner.GATEWAY_DEFAULT_MODES[gw_prov],
            "gateway_autostart": None,
            "legacy_resume": False,
            "base": str(self.root),
            "folders": {},
            "poll": 1,
            "name": actor_id,
        }
        return pult_runner.GatewayRunner(cfg)

    def test_system_actor_rejected_and_model_compatibility(self):
        owner = self.db.actor_by_key(self.tokens["artem"])
        # Global default is claude-opus-5-5, max
        self.db.save_settings(owner, {"model": "claude-opus-5-5", "effort": "max"})
        # Reject telegram-control as executor
        with self.assertRaises(pult_server.ApiError) as ctx:
            self.db.create_run(owner, self.task["key"], {"executor": "telegram-control", "message": "тест"})
        self.assertEqual(ctx.exception.status, 400)
        # Codex runner advertises its models via poll
        r_codex = self.make_runner("codex")
        r_codex.tick(hello=True)
        # Inherited global claude-opus-5-5 is auto-replaced with codex default gpt-6.3-astra (high)
        created = self.db.create_run(owner, self.task["key"], {"executor": "codex", "message": "делай"})
        self.assertEqual(created["run"]["model"], "gpt-6.3-astra")
        self.assertEqual(created["run"]["effort"], "high")
        # Stop run so we can test explicit incompatible model rejection
        self.db.stop_run(owner, created["run"]["id"])
        with self.assertRaises(pult_server.ApiError) as ctx2:
            self.db.create_run(owner, self.task["key"], {
                "executor": "codex", "model": "claude-opus-5-5", "message": "явно чужая модель"
            })
        self.assertEqual(ctx2.exception.status, 400)
        self.assertIn("не поддерживает модель", str(ctx2.exception))

    def test_full_lifecycle_question_reply_permission_and_idempotent_recovery(self):
        owner = self.db.actor_by_key(self.tokens["artem"])
        r_ag = self.make_runner("antigravity")
        r_ag.tick(hello=True)

        # 1) Create run -> permission wait -> question -> reply -> same session done
        perm_release = threading.Event()
        self.gw_state.script = [
            {"delay": 0.02, "permission": True, "perm_event": perm_release,
             "reply": "Сделал анализ.\nВОПРОС: Продолжать правку?"},
            {"delay": 0.02, "reply": "Готово, правка применена."},
        ]
        run1 = self.db.create_run(owner, self.task["key"], {"executor": "antigravity", "message": "выполни задачу"})["run"]

        # Claim and hit awaiting_permission -> blocked
        for _ in range(15):
            r_ag.tick()
            row = self.db.task(owner, self.task["key"])["runs"][0]
            if row["status"] == "blocked":
                break
        self.assertEqual(row["status"], "blocked")
        self.assertTrue(row["session"].startswith("s_"))
        self.assertTrue(row["bg"].startswith("gateway:s_"))
        first_sid = row["session"]

        # Release permission -> finishes with asked
        perm_release.set()
        for _ in range(25):
            r_ag.tick()
            row = self.db.task(owner, self.task["key"])["runs"][0]
            if row["status"] == "asked":
                break
        self.assertEqual(row["status"], "asked")
        self.assertIn("Продолжать правку?", row["question"])

        # 2) Reply -> continues EXACT same gateway session, even if first POST drops after commit!
        self.gw_state.fail_next_post_after_commit = True
        run2 = self.db.reply_run(owner, run1["id"], {"message": "Да, продолжай"})["run"]
        self.assertEqual(run2["session"], first_sid)

        for _ in range(30):
            r_ag.tick()
            row = self.db.task(owner, self.task["key"])["runs"][0]
            if row["status"] == "done":
                break
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["session"], first_sid)
        self.assertIn("правка применена", row["result"])
        # Confirm ZERO double execution despite dropped POST response!
        idem_keys = [k for _, k, _ in self.gw_state.submitted_calls]
        self.assertEqual(idem_keys, [f"pult-run-{run1['id']}", f"pult-run-{run2['id']}"])

    def test_adopt_after_runner_restart_and_stop(self):
        owner = self.db.actor_by_key(self.tokens["artem"])
        r1 = self.make_runner("codex")
        r1.tick(hello=True)
        self.gw_state.script = [{"delay": 0.4, "reply": "После рестарта готово."}]
        run = self.db.create_run(owner, self.task["key"], {"executor": "codex", "message": "долгий ход"})["run"]
        r1.tick()
        self.assertIsNotNone(r1.active)
        sid = r1.active["session"]

        # Simulate crash & fresh runner process adopting the live session
        r2 = self.make_runner("codex")
        for i in range(40):
            r2.tick(hello=(i == 0))
            row = self.db.task(owner, self.task["key"])["runs"][0]
            if row["status"] == "done":
                break
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["session"], sid)
        self.assertIn("После рестарта готово", row["result"])
        self.assertEqual(len(self.gw_state.submitted_calls), 1)

        # Now test stop while working
        self.gw_state.script = [{"delay": 5.0, "reply": "не должно дойти"}]
        run_s = self.db.create_run(owner, self.task["key"], {"executor": "codex", "message": "останови меня"})["run"]
        r2.tick()
        self.db.stop_run(owner, run_s["id"])
        for _ in range(20):
            r2.tick()
            row = self.db.task(owner, self.task["key"])["runs"][0]
            if row["status"] == "stopped":
                break
        self.assertEqual(row["status"], "stopped")

    def test_kimi_409_busy_retries_then_succeeds(self):
        owner = self.db.actor_by_key(self.tokens["artem"])
        r_kimi = self.make_runner("kimi")
        r_kimi.tick(hello=True)
        self.gw_state.busy_409_remaining = 1
        self.gw_state.script = [{"delay": 0.02, "reply": "Kimi освободился и сделал."}]
        self.db.create_run(owner, self.task["key"], {"executor": "kimi", "message": "проверь"})
        for _ in range(30):
            r_kimi.tick()
            row = self.db.task(owner, self.task["key"])["runs"][0]
            if row["status"] == "done":
                break
        self.assertEqual(row["status"], "done")
        self.assertIn("Kimi освободился", row["result"])

    def test_orchestra_usage_400_fallback_keeps_polling(self):
        # Verify OrchestraRunner retries poll without global_usage when server returns 400 usage:...
        cfg = {
            "cli": cli,
            "pult": {"url": self.url, "token": self.tokens["orchestra"], "session": ""},
            "engine": "orchestra",
            "base": str(self.root),
            "folders": {},
            "work": str(self.root / "orch"),
            "poll": 1,
            "watch": 1,
            "max_agents": 2,
            "leader": {"provider": "kimi", "model": "kimi-code/k3.1-pro"},
            "workers": {},
            "global_usage": False,
        }
        orch = pult_orchestra.OrchestraRunner(cfg)

        class FakePageUsage:
            def tick(self, _req):
                return {"schema_version": 1, "snapshot": {"collecting": False}, "bad": True}

            def context(self, *_args):
                pass

        orch.page_usage = FakePageUsage()
        calls = []
        real_api = orch.api

        def spy_api(method, path, body=None, timeout=60):
            calls.append(dict(body or {}))
            if path == "/api/runner/poll" and "global_usage" in (body or {}):
                raise cli.PultError(400, "usage: invalid global observation")
            return real_api(method, path, body, timeout=timeout)

        orch.api = spy_api
        orch.tick(hello=True)
        self.assertEqual(len(calls), 2)
        self.assertIn("global_usage", calls[0])
        self.assertNotIn("global_usage", calls[1])
        # Next tick skips global_usage during cooldown and succeeds in 1 call
        calls.clear()
        orch.tick(hello=False)
        self.assertEqual(len(calls), 1)
        self.assertNotIn("global_usage", calls[0])
        # Heartbeat was recorded on server!
        info = self.db.runner_info(self.db.conn, "orchestra")
        self.assertTrue(info and info["online"])

    def test_multirunner_config_and_concurrent_executors(self):
        # Write a real multi-runner JSON config with token files and verify load_cfg + concurrent execution
        ag_tok = self.root / "ag.token"
        cx_tok = self.root / "cx.token"
        ag_tok.write_text(self.tokens["antigravity"], encoding="utf-8")
        cx_tok.write_text(self.tokens["codex"], encoding="utf-8")
        cfg_path = self.root / "runner-all.json"
        cfg_path.write_text(json.dumps({
            "url": self.url,
            "base": str(self.root),
            "folders": {},
            "poll": 1,
            "gateway_url": self.gw_url,
            "gateway_token_file": str(self.gw_token_file),
            "executors": [
                {"name": "antigravity", "engine": "gateway", "provider": "antigravity", "token_file": str(ag_tok)},
                {"name": "codex", "engine": "gateway", "provider": "codex", "token_file": str(cx_tok)},
            ],
        }), encoding="utf-8")
        loaded = pult_runner.load_cfg(str(cfg_path))
        self.assertEqual(loaded["engine"], "multi")
        self.assertEqual([r["name"] for r in loaded["executors"]], ["antigravity", "codex"])
        multi = pult_runner.MultiRunner(loaded)
        self.assertEqual(len(multi.runners), 2)

        owner = self.db.actor_by_key(self.tokens["artem"])
        task2 = self.db.create_task(owner, {"project": "p1", "title": "Вторая задача"})
        self.gw_state.script = [
            {"delay": 0.05, "reply": "Готово от первого"},
            {"delay": 0.05, "reply": "Готово от второго"},
        ]
        # Register catalogs first
        for w in multi.runners:
            w.tick(hello=True)
        self.db.create_run(owner, self.task["key"], {"executor": "antigravity", "message": "делай 1"})
        self.db.create_run(owner, task2["key"], {"executor": "codex", "message": "делай 2"})

        # Run both workers concurrently
        stop = threading.Event()

        def drive(worker):
            for _ in range(30):
                if stop.is_set():
                    return
                worker.tick(hello=False)
                time.sleep(0.01)

        threads = [threading.Thread(target=drive, args=(w,), daemon=True) for w in multi.runners]
        for t in threads:
            t.start()
        deadline = time.time() + 5.0
        while time.time() < deadline:
            r1 = self.db.task(owner, self.task["key"])["runs"][0]
            r2 = self.db.task(owner, task2["key"])["runs"][0]
            if r1["status"] == "done" and r2["status"] == "done":
                break
            time.sleep(0.03)
        stop.set()
        for t in threads:
            t.join(timeout=2)
        self.assertEqual(r1["status"], "done")
        self.assertEqual(r2["status"], "done")

    def test_adopt_stop_requested_and_missing_state_no_leak(self):
        owner = self.db.actor_by_key(self.tokens["artem"])
        r1 = self.make_runner("antigravity")
        r1.tick(hello=True)
        # First turn produces a real reply and asks a question
        self.gw_state.script = [
            {"delay": 0.02, "reply": "Старый ответ 1.\nВОПРОС: Продолжать?"},
            {"delay": 2.0, "reply": "Не должно успеть"},
        ]
        run1 = self.db.create_run(owner, self.task["key"], {"executor": "antigravity", "message": "шаг 1"})["run"]
        for _ in range(25):
            r1.tick()
            if self.db.task(owner, self.task["key"])["runs"][0]["status"] == "asked":
                break
        # Start run2 on the same session, simulate crash + deleted state file + user stop while runner was down
        run2 = self.db.reply_run(owner, run1["id"], {"message": "шаг 2"})["run"]
        r1.tick()
        self.assertIsNotNone(r1.active)
        state_file = r1.active["state_file"]
        if os.path.exists(state_file):
            os.remove(state_file)
        submitted_before = len(self.gw_state.submitted_calls)
        self.db.stop_run(owner, run2["id"])

        # Fresh runner adopts run2 while stop is already pending
        r2 = self.make_runner("antigravity")
        for i in range(20):
            r2.tick(hello=(i == 0))
            row = self.db.task(owner, self.task["key"])["runs"][0]
            if row["status"] == "stopped":
                break
        self.assertEqual(row["status"], "stopped")
        # Must NOT re-submit on stop and must NOT leak turn 1's answer into stopped run2!
        self.assertEqual(len(self.gw_state.submitted_calls), submitted_before)
        self.assertNotIn("Старый ответ 1", row["result"])

    def test_adopt_when_gateway_restarted_marks_stopped(self):
        owner = self.db.actor_by_key(self.tokens["artem"])
        r1 = self.make_runner("codex")
        r1.tick(hello=True)
        self.gw_state.script = [{"delay": 5.0, "reply": "не успеет"}]
        self.db.create_run(owner, self.task["key"], {"executor": "codex", "message": "долгая работа"})
        r1.tick()
        sid = r1.active["session"]
        # Simulate orch-gateway restart: session status becomes "stopped" with last_error, no assistant reply
        with self.gw_state.lock:
            self.gw_state.sessions[sid]["_cancel"].set()
            self.gw_state.sessions[sid]["status"] = "stopped"
            self.gw_state.sessions[sid]["_last_error"] = "Шлюз перезапустился во время хода."
        r2 = self.make_runner("codex")
        for i in range(20):
            r2.tick(hello=(i == 0))
            row = self.db.task(owner, self.task["key"])["runs"][0]
            if row["status"] in ("stopped", "failed", "done"):
                break
        self.assertEqual(row["status"], "stopped")
        self.assertIn("перезапустился", row["reason"])

    def test_telegram_gateway_blocked_notice_and_reply_continuation(self):
        owner = self.db.actor_by_key(self.tokens["artem"])
        bot = pult_server.TelegramBot(self.db, "fake-bot-token", base_url=self.url)
        sent = []
        bot.send = lambda *args, **kw: (sent.append((args, kw)), 777)[1]

        # Bind Telegram chat to owner
        code = self.db.tg_link_code(owner, owner["id"])
        self.db.tg_use_code(code, 55501, "artem_tg")

        # 1) Verify blocked notice for gateway: session mentions #chat, not claude attach
        notice = bot.run_notice_text({
            "kind": "run",
            "title": "Проверка Пульта",
            "executor": "Antigravity",
            "line": "Сессия ИИ ждёт разрешения",
            "run": {"id": 1, "task": self.task["key"], "status": "blocked",
                    "bg": "gateway:s_00000000000000000000000000000001",
                    "question": "Ждёт разрешения в чате (#chat): run_command", "result": ""},
        })
        self.assertIn("чат", notice.lower())
        self.assertNotIn("claude attach", notice)

        # 2) Run -> asked -> record tg message -> reply via Telegram -> continues SAME s_... session!
        r_ag = self.make_runner("antigravity")
        r_ag.tick(hello=True)
        self.gw_state.script = [
            {"delay": 0.02, "reply": "ВОПРОС: Ответь из телеги?"},
            {"delay": 0.02, "reply": "Принял ответ из телеги, готово."},
        ]
        run1 = self.db.create_run(owner, self.task["key"], {"executor": "antigravity", "message": "начинай"})["run"]
        for _ in range(25):
            r_ag.tick()
            row = self.db.task(owner, self.task["key"])["runs"][0]
            if row["status"] == "asked":
                break
        self.assertEqual(row["status"], "asked")
        first_sid = row["session"]
        self.db.tg_note(55501, 9001, run1["id"])

        bot.handle({
            "chat": {"id": 55501, "type": "private"},
            "from": {"username": "artem_tg"},
            "text": "Да, выполняй дальше!",
            "reply_to_message": {"message_id": 9001},
        })
        runs = self.db.task(owner, self.task["key"])["runs"]
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[0]["status"], "queued")
        self.assertEqual(runs[0]["session"], first_sid)

        for _ in range(25):
            r_ag.tick()
            row = self.db.task(owner, self.task["key"])["runs"][0]
            if row["status"] == "done":
                break
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["session"], first_sid)
        self.assertIn("Принял ответ из телеги", row["result"])

    def test_turn_isolation_no_foreign_answer_or_foreign_interrupt(self):
        # Codex BLOCKER #1: subsequent user turn in #chat must NOT overwrite turn 1 result or be interrupted
        owner = self.db.actor_by_key(self.tokens["artem"])
        r = self.make_runner("antigravity")
        r.tick(hello=True)
        self.gw_state.script = [{"delay": 0.02, "reply": "Строго ответ хода 1."}]
        self.db.create_run(owner, self.task["key"], {"executor": "antigravity", "message": "ход 1"})
        r.tick()
        sid = r.active["session"]
        # Wait for turn 1 to finish on gateway, then BEFORE runner polls again, a foreign turn 2 starts in #chat!
        deadline = time.time() + 2.0
        while time.time() < deadline:
            with self.gw_state.lock:
                if self.gw_state.sessions[sid]["status"] == "idle":
                    break
            time.sleep(0.01)
        with self.gw_state.lock:
            u2 = self.gw_state.next_msg_id
            a2 = u2 + 1
            self.gw_state.next_msg_id += 2
            self.gw_state.messages[sid].append({"id": u2, "role": "user", "text": "Чужой ход 2 из чата"})
            self.gw_state.messages[sid].append({"id": a2, "role": "assistant", "text": "ЧУЖОЙ ОТВЕТ 2"})
            self.gw_state.sessions[sid]["status"] = "working"  # turn 2 still working!

        r.tick()
        row = self.db.task(owner, self.task["key"])["runs"][0]
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["result"], "Строго ответ хода 1.")
        self.assertNotIn("ЧУЖОЙ ОТВЕТ 2", row["result"])
        self.assertEqual(self.gw_state.interrupt_calls, [])

    def test_cancel_during_409_busy_never_interrupts_gateway(self):
        # Codex BLOCKER #1b: stopping a run that never submitted (409 busy) must NOT call gw.interrupt()
        owner = self.db.actor_by_key(self.tokens["artem"])
        r = self.make_runner("kimi")
        r.tick(hello=True)
        self.gw_state.busy_409_remaining = 5
        run = self.db.create_run(owner, self.task["key"], {"executor": "kimi", "message": "жди"})["run"]
        r.tick()
        self.assertIsNotNone(r.active)
        self.assertFalse(r.active["submitted"])
        self.db.stop_run(owner, run["id"])
        r.tick()
        row = self.db.task(owner, self.task["key"])["runs"][0]
        self.assertEqual(row["status"], "stopped")
        self.assertEqual(self.gw_state.interrupt_calls, [])

    def test_stop_waits_for_503_confirmation_before_reporting_stopped(self):
        # Codex BLOCKER #2: HTTP 503 on interrupt while gateway still working must NOT falsely report stopped
        owner = self.db.actor_by_key(self.tokens["artem"])
        r = self.make_runner("codex")
        r.tick(hello=True)
        self.gw_state.script = [{"delay": 5.0, "reply": "долго"}]
        self.gw_state.interrupt_503_remaining = 2
        run = self.db.create_run(owner, self.task["key"], {"executor": "codex", "message": "долгая"})["run"]
        r.tick()
        self.db.stop_run(owner, run["id"])
        # First 2 interrupts return 503 -> run MUST remain active & not falsely stopped!
        r.tick()
        self.assertIsNotNone(r.active)
        self.assertTrue(r.active["stopping"])
        self.assertEqual(self.db.task(owner, self.task["key"])["runs"][0]["status"], "working")
        r.tick()
        self.assertIsNotNone(r.active)
        self.assertEqual(self.db.task(owner, self.task["key"])["runs"][0]["status"], "working")
        # Third interrupt succeeds -> gateway transitions to stopped -> NOW Pult receives stopped!
        r.tick()
        self.assertIsNone(r.active)
        self.assertEqual(self.db.task(owner, self.task["key"])["runs"][0]["status"], "stopped")

    def test_lost_poll_response_and_lost_finish_report_recover_cleanly(self):
        # Codex HIGH #3 & #4: lost /poll claim response AND lost final /api/run/{id} report recover cleanly
        owner = self.db.actor_by_key(self.tokens["artem"])
        r = self.make_runner("antigravity")
        r.tick(hello=True)
        self.gw_state.script = [{"delay": 0.02, "reply": "Восстановленный ответ"}]
        self.db.create_run(owner, self.task["key"], {"executor": "antigravity", "message": "не потеряй меня"})

        # Drop the HTTP response of /poll AFTER server already claimed run -> status='started'
        real_api = r.api
        drop_once = [True]

        def drop_poll(method, path, body=None, timeout=60):
            res = real_api(method, path, body, timeout=timeout)
            if path == "/api/runner/poll" and drop_once[0]:
                drop_once[0] = False
                raise OSError("connection reset after claim")
            return res

        r.api = drop_poll
        with self.assertRaises(OSError):
            r.tick(hello=False)
        self.assertTrue(r.retry_recovery)
        self.assertEqual(self.db.task(owner, self.task["key"])["runs"][0]["status"], "started")

        # Restore /poll, now fail the final terminal report once to verify pending_finish outbox!
        fail_finish = [True]

        def flaky_finish(method, path, body=None, timeout=60):
            if path.startswith("/api/run/") and (body or {}).get("status") == "done" and fail_finish[0]:
                fail_finish[0] = False
                raise cli.PultError(502, "bad gateway")
            return real_api(method, path, body, timeout=timeout)

        r.api = flaky_finish
        for _ in range(25):
            r.tick(hello=False)
            if r.active and r.active.get("pending_finish"):
                break
        # Outbox preserved! Run is still working on server until confirmed, state file still on disk!
        self.assertIsNotNone(r.active)
        self.assertIsNotNone(r.active.get("pending_finish"))
        self.assertTrue(os.path.exists(r.active["state_file"]))

        # Even if runner crashes right now, a fresh runner adopts pending_finish and delivers it!
        r2 = self.make_runner("antigravity")
        r2.tick(hello=True)
        row = self.db.task(owner, self.task["key"])["runs"][0]
        self.assertEqual(row["status"], "done")
        self.assertIn("Восстановленный ответ", row["result"])
        self.assertIsNone(r2.active)

    def test_resume_transient_gateway_error_never_spawns_blank_session(self):
        # Codex HIGH #5: transient 503 on get_session during resume must NOT create a blank contextless session
        owner = self.db.actor_by_key(self.tokens["artem"])
        r = self.make_runner("antigravity")
        r.tick(hello=True)
        self.gw_state.script = [{"delay": 0.02, "reply": "ВОПРОС: Продолжать?"}]
        run1 = self.db.create_run(owner, self.task["key"], {"executor": "antigravity", "message": "старт"})["run"]
        for _ in range(20):
            r.tick()
            if self.db.task(owner, self.task["key"])["runs"][0]["status"] == "asked":
                break
        sess_count_before = len(self.gw_state.sessions)
        self.gw_state.fail_get_session = True
        self.db.reply_run(owner, run1["id"], {"message": "Да"})
        r.tick()
        self.gw_state.fail_get_session = False
        row = self.db.task(owner, self.task["key"])["runs"][0]
        self.assertEqual(row["status"], "failed")
        self.assertEqual(len(self.gw_state.sessions), sess_count_before)

    def test_local_timeout_enforced_even_when_pult_unreachable(self):
        # Codex HIGH #6 & MEDIUM #8: timeout interrupts gateway even if /poll fails; unavailable gateway marks ready=False
        owner = self.db.actor_by_key(self.tokens["artem"])
        r = self.make_runner("codex")
        r.tick(hello=True)
        self.gw_state.script = [{"delay": 10.0, "reply": "долго"}]
        self.db.create_run(owner, self.task["key"], {"executor": "codex", "message": "долгая", "minutes": 1})
        r.tick()
        self.assertIsNotNone(r.active)
        r.active["started"] = time.time() - 120  # expired 2 mins ago
        # Make Pult unreachable
        r.api = lambda *a, **k: (_ for _ in ()).throw(OSError("VDS unreachable"))
        with self.assertRaises(OSError):
            r.tick(hello=False)
        # Gateway interrupt MUST have been called locally despite Pult being unreachable!
        self.assertEqual(len(self.gw_state.interrupt_calls), 1)

        # Verify ready=False when gateway health fails
        r_down = self.make_runner("kimi")
        self.gw_state.health_ok = False
        r_down.tick(hello=True)
        self.gw_state.health_ok = True
        info = self.db.runner_info(self.db.conn, "kimi")
        self.assertIs(info["ready"], False)
        self.assertTrue(info["busy"])


if __name__ == "__main__":
    unittest.main()
