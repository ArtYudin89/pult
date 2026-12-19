"""End-to-end browser tests simulating human workflows in Pult (real Chrome + real server + real MultiRunner)."""
import http.server
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))

import pult_runner
from server import pult_server
from test_runner_gateway_e2e import FakeGatewayHandler, FakeGatewayState, GW_TOKEN, cli


class PultHumanE2E(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "proj").mkdir()

        self._old_work = pult_runner.WORK
        self._old_tick = pult_runner.WATCH_SEC
        pult_runner.WORK = str(self.root / "work")
        pult_runner.WATCH_SEC = 0.05
        self.addCleanup(self._restore_runner)

        # Fake orch-gateway
        self.gw_state = FakeGatewayState()
        self.gw = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeGatewayHandler)
        self.gw.state = self.gw_state
        threading.Thread(target=self.gw.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(self.gw.server_close)
        self.addCleanup(self.gw.shutdown)
        self.gw_url = f"http://127.0.0.1:{self.gw.server_port}"
        self.gw_token_file = self.root / "gw.token"
        self.gw_token_file.write_text(GW_TOKEN, encoding="utf-8")

        # Real Pult server with chat_enabled=True (using a minimal fake chat UI dir)
        chat_ui = self.root / "chat-ui"
        chat_ui.mkdir()
        (chat_ui / "index.html").write_text("<!doctype html><div id='chat-ok'>CHAT OK</div>", encoding="utf-8")
        self.db = pult_server.DB(str(self.root / "pult.db"))
        self.addCleanup(self.db.conn.close)
        self.tokens = {}
        with self.db.tx() as c:
            c.execute("INSERT INTO actors(id,name,kind,role) VALUES ('artem','Артём','person','owner')")
            c.execute("INSERT INTO areas(id,name,prefix) VALUES ('a1','Работа','W')")
            c.execute("INSERT INTO projects(id,area_id,name,path) VALUES ('p1','a1','Проект','proj')")
            for aid, name in (("antigravity", "Antigravity"), ("codex", "Codex"), ("kimi", "Kimi"),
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
        owner = self.db.actor_by_key(self.tokens["artem"])
        self.db.save_settings(owner, {"model": "claude-opus-5-5", "effort": "max"})

        static = pult_server.load_static(ROOT / "server" / "static")
        chat = pult_server.pult_chat.Chat.from_env({
            "PULT_CHAT_UI_DIR": str(chat_ui),
            "PULT_CHAT_HOSTS": json.dumps({
                "pc": {"url": self.gw_url, "token_file": str(self.gw_token_file), "label": "ПК"}
            }),
        })
        self.srv = pult_server.Server(("127.0.0.1", 0), self.db, static, chat=chat)
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"

        # Start real MultiRunner for antigravity + codex (leave kimi intentionally offline!)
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
        self.multi = pult_runner.MultiRunner(loaded)
        self.stop_runners = threading.Event()
        for w in self.multi.runners:
            w.tick(hello=True)  # register online & model catalog immediately
        self.runner_threads = []
        for w in self.multi.runners:
            t = threading.Thread(target=self._run_worker, args=(w,), daemon=True)
            t.start()
            self.runner_threads.append(t)
        self.addCleanup(self._stop_workers)

    def _restore_runner(self):
        pult_runner.WORK = self._old_work
        pult_runner.WATCH_SEC = self._old_tick

    def _stop_workers(self):
        self.stop_runners.set()
        for t in self.runner_threads:
            t.join(timeout=3)

    def _run_worker(self, worker):
        while not self.stop_runners.is_set():
            try:
                worker.tick(hello=False)
            except Exception:
                pass
            time.sleep(0.03)

    def _wait_run_status(self, task_key, expected, timeout=8.0):
        owner = self.db.actor_by_key(self.tokens["artem"])
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            runs = self.db.task(owner, task_key)["runs"]
            if runs:
                last = runs[0]
                if last["status"] in expected:
                    return last
            time.sleep(0.05)
        self.fail(f"Timed out waiting for {task_key} status in {expected}; last={last}")

    def test_all_human_interaction_paths(self):
        page_errors = []
        console_errors = []
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            ctx = browser.new_context(viewport={"width": 1366, "height": 900})
            page = ctx.new_page()
            page.on("pageerror", lambda e: page_errors.append(str(e)))
            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
            page.on("dialog", lambda d: d.accept())

            # Login as Artem
            page.goto(self.url + "/login#k=" + self.tokens["artem"])
            page.wait_for_url(self.url + "/#all")

            # === PATH 1: Create task in UI, test executor/model/effort switching & validation, permission -> blocked -> asked ===
            page.locator("#new-task").click()
            form_new = page.locator("form[data-form='new']")
            form_new.wait_for()
            form_new.locator("input[name='title']").fill("Сквозная задача UI")
            form_new.locator("select[name='project']").select_option("p1")
            form_new.locator("textarea[name='notes']").fill("Описание задачи для проверки")
            form_new.locator("button[type='submit']").click()
            page.locator(".task h2", has_text="Сквозная задача UI").wait_for()
            task1_key = page.locator("#drawer .tid").inner_text().strip()

            # Open run form from card
            page.locator("[data-run]").click()
            rf = page.locator("form[data-form='run']")
            rf.wait_for()

            # Check telegram-control is NOT in executor options, and online executor is preselected
            exec_select = rf.locator("select[name='executor']")
            opt_values = exec_select.locator("option").evaluate_all("els => els.map(e => e.value)")
            self.assertNotIn("telegram-control", opt_values)
            self.assertIn(exec_select.input_value(), ("antigravity", "codex"))
            self.assertEqual(opt_values[-1], "kimi")  # offline sorted last

            # Switch to Codex -> model/effort must switch to gpt-6.3-astra / high
            exec_select.select_option("codex")
            self.assertEqual(rf.locator("input[name='model']").input_value(), "gpt-6.3-astra")
            self.assertEqual(rf.locator("input[name='effort']").input_value(), "high")
            datalist_vals = rf.locator("#run-ai-models option").evaluate_all("els => els.map(e => e.value)")
            self.assertIn("gpt-6.3-astra", datalist_vals)
            self.assertNotIn("claude-opus-5-5", datalist_vals)

            # Switch to offline Kimi -> offline warning shown in #run-week
            exec_select.select_option("kimi")
            self.assertIn("заявка встанет в очередь", rf.locator("#run-week").inner_text().lower())

            # Switch back to Codex, enter incompatible explicit model -> server rejects with 400 toast
            exec_select.select_option("codex")
            rf.locator("input[name='model']").fill("claude-opus-5-5")
            rf.locator("textarea[name='message']").fill("попытка чужой модели")
            rf.locator("button[type='submit']").click()
            expect(page.locator(".toast")).to_contain_text("не поддерживает модель")

            # Switch to Antigravity, submit valid task with permission wait -> blocked -> chat link -> asked
            perm_release = threading.Event()
            self.gw_state.script = [
                {"delay": 0.03, "permission": True, "perm_event": perm_release,
                 "reply": "Анализ готов.\nВОПРОС: Продолжать правку?"},
                {"delay": 0.03, "reply": "Ответил из Сегодня — выполнено!"},
                {"delay": 0.03, "reply": "Продолжил с карточки — финал!"},
            ]
            exec_select.select_option("antigravity")
            rf.locator("textarea[name='message']").fill("Проанализируй и спроси")
            rf.locator("button[type='submit']").click()

            # Wait for runner to hit awaiting_permission -> blocked
            run_blocked = self._wait_run_status(task1_key, ("blocked",))
            sid1 = run_blocked["session"]
            self.assertTrue(sid1.startswith("s_"))
            page.reload()
            page.locator(".runbox").wait_for()
            runbox_text = page.locator(".runbox").inner_text()
            self.assertIn("Открыть в чате", runbox_text)
            self.assertNotIn("claude attach", runbox_text)

            # Check Открыть в чате opens #chat with exact task & session
            page.locator("[data-open-chat-task]").first.click()
            page.wait_for_function("() => location.hash.includes('chat') && location.hash.includes('session=s_')")
            self.assertIn(f"session={sid1}", page.evaluate("() => location.hash"))

            # Approve permission in gateway -> transitions to asked
            perm_release.set()
            self._wait_run_status(task1_key, ("asked",))

            # === PATH 2: Quick reply from #today -> continues EXACT SAME s_... session -> done ===
            page.goto(self.url + "/#today")
            today_form = page.locator("form.today-reply").first
            today_form.wait_for()
            today_form.locator("input[name='text']").fill("Да, ответил из Сегодня")
            today_form.locator("button[type='submit']").click()
            run_done1 = self._wait_run_status(task1_key, ("done",))
            self.assertEqual(run_done1["session"], sid1)
            self.assertIn("выполнено", run_done1["result"])

            # === PATH 3: Continuation from card (Продолжить) -> SAME s_... session -> done ===
            page.goto(self.url + f"/#all&t={task1_key}")
            reply_form = page.locator("form[data-form='runreply']")
            reply_form.wait_for()
            reply_form.locator("textarea[name='message']").fill("Сделай финальный шаг")
            reply_form.locator("button[type='submit']").click()
            # Wait for run #3 to complete
            deadline = time.time() + 8.0
            owner = self.db.actor_by_key(self.tokens["artem"])
            while time.time() < deadline:
                runs = self.db.task(owner, task1_key)["runs"]
                if len(runs) >= 3 and runs[0]["status"] == "done":
                    break
                time.sleep(0.05)
            runs_t1 = self.db.task(owner, task1_key)["runs"]
            self.assertEqual(len(runs_t1), 3)
            self.assertEqual(runs_t1[0]["status"], "done")
            self.assertEqual(runs_t1[0]["session"], sid1)
            self.assertIn("финал", runs_t1[0]["result"])

            # === PATH 3b: Switch executor via «Передать» -> «Выполнить: Codex» starts a fresh Codex session ===
            self.gw_state.script = [{"delay": 0.03, "reply": "Codex подхватил задачу после передачи"}]
            page.goto(self.url + f"/#all&t={task1_key}")
            page.locator("[data-pass]").click()
            page.locator("[data-holder='codex']").click()
            run_codex_btn = page.locator("[data-run]", has_text="Выполнить: Codex")
            run_codex_btn.wait_for()
            run_codex_btn.click()
            rf_sw = page.locator("form[data-form='run']")
            rf_sw.wait_for()
            self.assertEqual(rf_sw.locator("select[name='executor']").input_value(), "codex")
            self.assertEqual(rf_sw.locator("input[name='model']").input_value(), "gpt-6.3-astra")
            rf_sw.locator("textarea[name='message']").fill("Проверь работу Antigravity")
            rf_sw.locator("button[type='submit']").click()
            deadline = time.time() + 8.0
            while time.time() < deadline:
                runs = self.db.task(owner, task1_key)["runs"]
                if len(runs) >= 4 and runs[0]["status"] == "done":
                    break
                time.sleep(0.05)
            runs_t1 = self.db.task(owner, task1_key)["runs"]
            self.assertEqual(len(runs_t1), 4)
            self.assertEqual(runs_t1[0]["executor"], "codex")
            self.assertEqual(runs_t1[0]["status"], "done")
            self.assertNotEqual(runs_t1[0]["session"], sid1)

            # === PATH 4: Quick-run ▶ (data-qrun) under 400ms network latency + rapid double-click on submit ===
            task2 = self.db.create_task(owner, {"project": "p1", "title": "Быстрый запуск под задержкой"})
            task2_key = task2["key"]
            self.gw_state.script = [{"delay": 0.05, "reply": "Быстрый запуск сработал"}]

            def slow_task_route(route):
                time.sleep(0.4)
                route.continue_()

            page.route(f"**/api/task/{task2_key}", slow_task_route)
            page.goto(self.url + "/#all")
            row_t2 = page.locator(f".trow[data-task='{task2_key}']")
            row_t2.wait_for()
            row_t2.hover()
            qrun_btn = page.locator(f"[data-qrun='{task2_key}']")
            qrun_btn.click()
            # Even with 400ms latency (which broke old 220ms setTimeout!), run form MUST open on task2!
            rf2 = page.locator("form[data-form='run']")
            rf2.wait_for(timeout=5000)
            self.assertEqual(page.locator("#drawer .tid").inner_text().strip(), task2_key)
            page.unroute(f"**/api/task/{task2_key}")

            rf2.locator("select[name='executor']").select_option("codex")
            rf2.locator("textarea[name='message']").fill("Запусти по двойному клику")
            submit_btn = rf2.locator("button[type='submit']")
            # Rapid double click -> must create ONLY ONE run!
            submit_btn.dblclick()
            self._wait_run_status(task2_key, ("done",))
            runs_t2 = self.db.task(owner, task2_key)["runs"]
            self.assertEqual(len(runs_t2), 1)
            self.assertEqual(runs_t2[0]["status"], "done")

            # === PATH 5: "Только оставить сообщение" -> then Выполнить prefills and clears prompt ===
            task3 = self.db.create_task(owner, {"project": "p1", "title": "Черновик поручения"})
            task3_key = task3["key"]
            self.gw_state.script = [{"delay": 0.03, "reply": "Сделано по черновику"}]
            page.goto(self.url + f"/#all&t={task3_key}")
            page.locator("[data-run]").click()
            rf3 = page.locator("form[data-form='run']")
            rf3.wait_for()
            rf3.locator("textarea[name='message']").fill("Сохрани это как поручение")
            rf3.locator("[data-askonly]").click()
            page.locator("section.ask", has_text="Сохрани это как поручение").wait_for()
            self.assertEqual(len(self.db.task(owner, task3_key)["runs"]), 0)

            page.locator("[data-run]").click()
            rf3 = page.locator("form[data-form='run']")
            rf3.wait_for()
            self.assertEqual(rf3.locator("textarea[name='message']").input_value(), "Сохрани это как поручение")
            rf3.locator("select[name='executor']").select_option("antigravity")
            rf3.locator("button[type='submit']").click()
            self._wait_run_status(task3_key, ("done",))
            self.assertEqual(self.db.task(owner, task3_key)["task"]["prompt"], "")

            # === PATH 6: #control stop queued (offline Kimi) -> cancelled, and stop working (Codex) -> stopped ===
            task4 = self.db.create_task(owner, {"project": "p1", "title": "Очередь офлайн"})
            r_queued = self.db.create_run(owner, task4["key"], {"executor": "kimi", "message": "жди"})["run"]
            page.goto(self.url + "/#control")
            cform_q = page.locator(f"[data-control-form='{r_queued['id']}']")
            cform_q.wait_for()
            cform_q.locator("select[name='action']").select_option("stop")
            cform_q.locator("button[type='submit']").click()
            self._wait_run_status(task4["key"], ("cancelled",))

            task5 = self.db.create_task(owner, {"project": "p1", "title": "Долгая для остановки"})
            self.gw_state.script = [{"delay": 10.0, "reply": "не должно успеть"}]
            r_work = self.db.create_run(owner, task5["key"], {"executor": "codex", "message": "долгая"})["run"]
            self._wait_run_status(task5["key"], ("working",))
            page.reload()
            cform_w = page.locator(f"[data-control-form='{r_work['id']}']")
            cform_w.wait_for()
            cform_w.locator("select[name='action']").select_option("stop")
            cform_w.locator("button[type='submit']").click()
            self._wait_run_status(task5["key"], ("stopped",))

            # === PATH 7: Two concurrent tabs ===
            task6 = self.db.create_task(owner, {"project": "p1", "title": "Две вкладки"})
            self.gw_state.script = [{"delay": 0.4, "reply": "Вкладка 1 победила"}]
            page2 = ctx.new_page()
            page2.on("pageerror", lambda e: page_errors.append(str(e)))
            page.goto(self.url + f"/#all&t={task6['key']}")
            page2.goto(self.url + f"/#all&t={task6['key']}")
            page.locator("[data-run]").click()
            page2.locator("[data-run]").click()
            rf_p1 = page.locator("form[data-form='run']")
            rf_p2 = page2.locator("form[data-form='run']")
            rf_p1.wait_for()
            rf_p2.wait_for()
            rf_p1.locator("select[name='executor']").select_option("codex")
            rf_p1.locator("textarea[name='message']").fill("Из вкладки 1")
            rf_p1.locator("button[type='submit']").click()
            self._wait_run_status(task6["key"], ("working", "queued"))
            # Tab 2 tries to submit concurrently -> server rejects cleanly with 409 toast, no duplicate run!
            rf_p2.locator("select[name='executor']").select_option("codex")
            rf_p2.locator("textarea[name='message']").fill("Из вкладки 2")
            rf_p2.locator("button[type='submit']").click()
            expect(page2.locator(".toast")).to_be_visible()
            self._wait_run_status(task6["key"], ("done",))
            self.assertEqual(len(self.db.task(owner, task6["key"])["runs"]), 1)

            browser.close()

        self.assertEqual(page_errors, [], f"Unexpected page errors: {page_errors}")
        # Ignore intentional 400/409 network status logs from negative tests; assert no JS ReferenceError/TypeError
        bad_console = [e for e in console_errors if "400" not in e and "409" not in e and "status of 4" not in e]
        self.assertEqual(bad_console, [], f"Unexpected console errors: {bad_console}")


if __name__ == "__main__":
    unittest.main()
