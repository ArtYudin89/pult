"""Real Chrome UI check using a temporary Pult database and synthetic agent data only."""
import json
from pathlib import Path
import sys
import unittest
import uuid

from playwright.sync_api import sync_playwright
from test_pult import Base


class OrchestraView(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.seed_tasks([])

    def test_chat_send_stays_above_navigation_without_scrolling(self):
        def enable_chat(route):
            response = route.fetch()
            route.fulfill(response=response, json={**response.json(), "chat_enabled": True})

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page()
                page.goto(self.url + "/login#k=" + self.tok["artem"])
                page.wait_for_url(self.url + "/#all")
                page.route("**/api/state", enable_chat)
                # The chat UI is installed separately. Model its bottom-pinned send button.
                page.route("**/chat-ui/**", lambda route: route.fulfill(
                    content_type="text/html", body='<button style="position:fixed;bottom:8px;right:8px">Send</button>'))
                for width, height in [(390, 844), (1366, 768)]:
                    page.set_viewport_size({"width": width, "height": height})
                    for theme in ("clear", "claude", "signal"):
                        with self.subTest(width=width, theme=theme):
                            page.goto(self.url + "/?design=" + theme + "#chat?host=pc&session=s_test")
                            button = page.frame_locator(".chat-frame").get_by_role("button", name="Send")
                            rect = button.bounding_box(timeout=5000)
                            nav = page.locator(".mobile-nav").bounding_box()
                            self.assertLessEqual(rect["y"] + rect["height"], nav["y"] if nav else height)
                            self.assertEqual(page.evaluate("window.scrollY"), 0)
            finally:
                browser.close()

    def test_default_executor_and_changed_holder_start_new_run(self):
        """Repeat the reported failure without manually choosing an executor."""
        from test_pult import cli
        self.api('PATCH', '/api/settings', {'budget': 5, 'minutes': 120})

        self.api("POST", "/api/actor", {"id": "orchestra", "name": "Оркестр", "kind": "model", "owner": "artem",
            "grants": [{"kind": "project", "target": "lab", "level": "edit"}]}, who="artem")
        token = self.api("POST", "/api/actor/orchestra/key", {}, who="artem")["token"]
        cli.request({"url": self.url, "token": token}, "POST", "/api/runner/poll", {
            "engine": "orchestra", "busy": False, "wait": 0,
            "default_model": "gpt-6.1-sol", "default_effort": "high"})
        t = self.api("POST", "/api/task", {"project": "lab", "title": "Выбор исполнителя",
            "holder": "orchestra", "prompt": "Проверить источники лимитов"})["task"]
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            try:
                page = browser.new_page()
                page.goto(self.url + "/login#k=" + self.tok["artem"])
                page.wait_for_url(self.url + "/#all")
                page.goto(self.url + "/#t=" + t["key"])
                page.locator('[data-run]').click()
                self.assertEqual(page.locator('[name="executor"]').input_value(), "orchestra")
                self.assertEqual(page.locator('[name="model"]').input_value(), "gpt-6.1-sol")
                self.assertEqual(page.locator('[name="effort"]').input_value(), "high")
                self.assertEqual(page.locator('[name="minutes"]').input_value(), "120")
                self.assertEqual(page.locator('[name="budget"]').input_value(), "5")
                self.assertTrue(page.locator('[name="budget"]').is_visible())
                self.assertIn('ожидает обновления',page.locator('#run-limit-hint').inner_text())
                cli.request({"url":self.url,"token":token},'POST','/api/runner/poll',{
                    'engine':'orchestra','version':'orchestra-4','busy':True,'wait':0,
                    'default_model':'gpt-6.1-sol','default_effort':'high'})
                page.reload()
                page.wait_for_selector('[data-run]')
                page.locator('[data-run]').click()
                self.assertIn('Расход аккаунтов суммируется',page.locator('#run-limit-hint').inner_text())
                page.locator('[name="minutes"]').fill('180')
                page.locator('[name="budget"]').fill('7')
                page.select_option('[name="executor"]', 'claude')
                page.select_option('[name="executor"]', 'orchestra')
                self.assertEqual(page.locator('[name="minutes"]').input_value(), '180')
                self.assertEqual(page.locator('[name="budget"]').input_value(), '7')
                page.locator('[name="minutes"]').fill('120')
                page.locator('[name="budget"]').fill('5')
                page.locator('form[data-form="run"] button[type="submit"]').click()
                page.wait_for_selector('.runbox')
                started = self.api("GET", f"/api/task/{t['key']}")["runs"][0]
                self.assertEqual((started["executor"], started["model"], started["minutes"], started["budget"]),
                                 ("orchestra", "gpt-6.1-sol", 120, 5))
                self.api("POST", f"/api/run/{started['id']}/stop", {}, who="artem")

                # The first wrong Claude run had the complete message; its reply only said 'continue'.
                wrong = self.api("POST", f"/api/task/{t['key']}/run", {
                    "executor": "claude", "message": "Полное исходное поручение"}, who="artem")["run"]
                self.assertEqual(self.api("POST", "/api/runner/poll", {"engine": "claude", "busy": False, "wait": 0})["run"]["id"], wrong["id"])
                self.api("POST", f"/api/run/{wrong['id']}/report", {"status": "stopped", "session": "old-claude"})
                reply = self.api("POST", f"/api/run/{wrong['id']}/reply", {"message": "продолжить"}, who="artem")["run"]
                self.assertEqual(self.api("POST", "/api/runner/poll", {"engine": "claude", "busy": False, "wait": 0})["run"]["id"], reply["id"])
                self.api("POST", f"/api/run/{reply['id']}/report", {"status": "stopped"})
                self.api("PATCH", f"/api/task/{t['key']}", {"holder": "orchestra"}, who="artem")
                with self.assertRaises(cli.PultError) as caught:
                    self.api("POST", f"/api/run/{reply['id']}/reply", {"message": "продолжить"}, who="artem")
                self.assertEqual(caught.exception.status, 409)
                page.reload()
                page.wait_for_selector('[data-run]')
                self.assertIn("Оркестр", page.locator('[data-run]').inner_text())
                self.assertEqual(page.locator('[data-form="runreply"]').count(), 0)
                page.locator('[data-run]').click()
                self.assertEqual(page.locator('[name="executor"]').input_value(), "orchestra")
                self.assertEqual(page.locator('[name="message"]').input_value(), "Полное исходное поручение")
                page.locator('form[data-form="run"] button[type="submit"]').click()
                page.wait_for_selector('.runbox')
                resumed = self.api("GET", f"/api/task/{t['key']}")["runs"][0]
                self.assertEqual(resumed["executor"], "orchestra")
                self.assertIsNone(resumed["resume_of"])
                self.assertEqual(resumed["message"], "Полное исходное поручение")
                self.api("POST", f"/api/run/{resumed['id']}/stop", {}, who="artem")
            finally:
                browser.close()

    def test_stopped_run_overrides_stale_working_snapshot(self):
        t = self.api('POST', '/api/task', {'project':'lab','title':'Stopped snapshot'})['task']
        r = self.api('POST', f"/api/task/{t['key']}/run", {'executor':'claude','message':'fixture'}, who='artem')['run']
        self.api('POST', '/api/runner/poll', {'engine':'orchestra','busy':False,'wait':0})
        self.api('POST', f"/api/run/{r['id']}/orchestra", {'snapshot':{
            'phase':'working', 'agents':[{'id':str(uuid.uuid4()), 'provider':'Codex', 'role':'leader',
            'status':'working', 'ended':False, 'terminal':'Old working screen'}]}})
        self.api('POST', f"/api/run/{r['id']}/report", {'status':'stopped','reason':'time limit',
                 'result':'Исследования сохранены. Подключение сводки не завершено.'})
        with sync_playwright() as p:
            browser = p.chromium.launch(channel='chrome', headless=True)
            try:
                page = browser.new_page()
                page.goto(self.url+'/login#k='+self.tok['artem'])
                page.wait_for_url(self.url+'/#all')
                page.goto(self.url+'/#t='+t['key'])
                page.wait_for_selector('.orch-agent')
                self.assertEqual(page.locator('.orch-head .pill').inner_text(), 'остановлено')
                self.assertIn('остановлено', page.locator('.orch-agent > summary').inner_text())
                self.assertNotIn('работает', page.locator('.orch-agent > summary').inner_text())
                self.assertIn('time limit', page.locator('.orch-outcome').inner_text())
                self.assertIn('Подключение сводки не завершено', page.locator('.orch-outcome').inner_text())
                self.assertIn('ожидает отправки', page.locator('.orch-delivery').inner_text())
                page.locator('.orch-agent > summary').click()
                self.assertIn('Последний снимок', page.locator('.orch-agent').inner_text())
                self.assertEqual(page.locator('.orch-control').count(), 0)
            finally:
                browser.close()

    def test_task_view_answers_controls_and_phone(self):
        t = self.api("POST", "/api/task", {"project": "lab", "title": "Оркестр: проверка интерфейса"})["task"]
        r = self.api("POST", f"/api/task/{t['key']}/run", {"executor": "claude", "message": "Изолированная проверка"}, who="artem")["run"]
        self.api("POST", "/api/runner/poll", {"engine": "orchestra", "busy": False, "wait": 0,
                                              "default_model": "gpt-6.1-sol", "default_effort": "high"})
        lead, peer = str(uuid.uuid4()), str(uuid.uuid4())
        snapshot = {"phase": "awaiting_answer", "reeves_run": str(uuid.uuid4()), "leader": lead,
                    "questions": [{"id": "q1", "agent": lead, "text": "Показывать остатки за неделю и за пять часов отдельно?"}],
                    "budget_note": "Действует предел времени; остатки пока не измеряются.",
                    "agents": [
                        {"id": lead, "provider": "Codex", "model": "gpt-6.1-sol", "effort": "high", "role": "leader", "status": "asked",
                         "task": "Определить способы получения данных и критерии проверки.",
                         "summary": "Сначала сверю единицы и время обновления с первичным источником.",
                         "terminal": "Read provider documentation\nTool result: three quota windows\n› ", "screen_sha": "a"*64},
                        {"id": peer, "provider": "Qwen", "model": "qwen4.0-max-preview", "effort": "", "role": "review", "status": "permission",
                         "task": "Независимо проверить, что неизвестное не показано нулём.", "summary": "Проверяю контрольные случаи и источник каждого значения.",
                         "terminal": "Would you like to run this command?\n" + "Control fixture output\n"*45 + "› Yes, allow once", "screen_sha": "b"*64}]}
        self.api("POST", f"/api/run/{r['id']}/report", {"status": "working"})
        self.api("POST", f"/api/run/{r['id']}/orchestra", {"snapshot": snapshot,
            "events": [{"source": "fixture", "seq": 1, "kind": "summary", "agent": lead, "text": "Сначала первичные источники."},
                       {"source": "fixture", "seq": 2, "kind": "tool", "agent": peer, "text": "Read: quota-contract.json\nResult: unknown remains unknown"}]})
        out = Path(__file__).resolve().parents[1] / ".local" / "orchestra-check"
        out.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            try:
                for phone in (False, True):
                    context = browser.new_context(viewport={"width":400 if phone else 1280,"height":900}, is_mobile=phone)
                    page = context.new_page()
                    errors = []
                    page.on("pageerror", lambda err: errors.append(str(err)))
                    page.goto(self.url + "/login#k=" + self.tok["artem"])
                    page.wait_for_url(self.url + "/#all")
                    page.goto(self.url + "/#t=" + t["key"])
                    page.wait_for_selector(".orch-question")
                    self.assertEqual(page.locator(".orch-agent").count(),2)
                    page.locator(".orch-agent").first.locator("summary").first.click()
                    self.assertIn("единицы",page.locator(".orch-agent").first.inner_text())
                    page.locator(".orch-agent").nth(1).locator("summary").first.click()
                    native=page.locator(f'[data-section="terminal-{peer}"]')
                    native.locator('summary').click()
                    native.locator('pre').evaluate('(el) => {el.scrollTop=70;}')
                    page.locator('.orchestra-view').evaluate('(el) => {el.dataset.fixturePreserved="yes";}')
                    # Cover two widget refreshes and the parent card's ten-second refresh.
                    page.wait_for_timeout(11500)
                    self.assertTrue(native.evaluate('(el) => el.open'))
                    self.assertEqual(native.locator('pre').evaluate('(el) => el.scrollTop'),70)
                    self.assertEqual(page.locator('.orchestra-view').get_attribute('data-fixture-preserved'),'yes')
                    page.locator('[data-section="events"] > summary').click()
                    page.select_option('[data-orch-filter]', peer)
                    self.assertEqual(page.locator(".orch-events li").count(),1)
                    page.locator('.orch-events summary').click()
                    self.assertIn("quota-contract",page.locator('.orch-events').inner_text())
                    self.assertLessEqual(page.evaluate("document.documentElement.scrollWidth"), 400 if phone else 1280)
                    page.locator('.orch-head').scroll_into_view_if_needed()
                    page.screenshot(path=str(out / ("phone.png" if phone else "desktop.png")),full_page=True)
                    if not phone:
                        page.locator('.orch-control textarea').fill("Да, окна показывать отдельно")
                        page.locator('.orch-control button[type="submit"]').click()
                        page.wait_for_selector('.orch-pending li')
                        controls = self.api("GET", f"/api/run/{r['id']}/orchestra")["controls"]
                        self.assertEqual(controls[0]["text"],"Да, окна показывать отдельно")
                        page.locator('[data-orch-key="escape"]').click()
                        self.assertTrue(page.locator('[data-orch-key="enter"]').is_disabled())
                        page.wait_for_timeout(200)
                        controls = self.api("GET", f"/api/run/{r['id']}/orchestra")["controls"]
                        self.assertEqual((controls[0]["kind"],controls[0]["screen_sha"]),("key","b"*64))
                        snapshot['agents'][1]['screen_sha']='c'*64
                        self.api("POST", f"/api/run/{r['id']}/orchestra", {"snapshot":snapshot,
                            "updates":[{"id":controls[0]['id'],"status":"delivered","result":"Передано"}]})
                        page.wait_for_selector('[data-orch-key="enter"]:not([disabled])')
                    self.assertEqual(errors,[])
                    context.close()
            finally:
                browser.close()
        print("Chrome desktop/400px: agents, question/answer, event filter, native key fingerprint and no JS errors verified.")


if __name__ == "__main__":
    unittest.main()
