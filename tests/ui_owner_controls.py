"""Owner controls in real Chrome at both supported viewports, using an isolated Pult."""
import os
from unittest import mock

from playwright.sync_api import expect, sync_playwright
from test_pult import Base


class OwnerControlsUI(Base):
    @classmethod
    def setUpClass(cls):
        env = mock.patch.dict(os.environ, {"PULT_HANDOFFS": "1"})
        env.start()
        cls.addClassCleanup(env.stop)
        super().setUpClass()
        cls.seed_tasks([])

    def test_card_rights_and_leader_in_card_and_control_center(self):
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel="chrome", headless=True)
            try:
                for width in (1280, 400):
                    with self.subTest(width=width):
                        self.check_viewport(browser, width)
            finally:
                browser.close()

    def check_viewport(self, browser, width):
        task = self.api("POST", "/api/task", {"project": "lab", "title": f"Owner controls {width}"})["task"]
        endpoint = "/api/task/" + task["key"]
        run = self.api("POST", endpoint + "/run", {"executor": "claude", "message": "Fixture"}, who="artem")["run"]
        self.api("POST", "/api/runner/poll", {"host": "fixture", "engine": "orchestra",
                                           "handoff_protocol": 1, "leader_owner_protocol": 1})
        rid = run["id"]
        self.api("POST", f"/api/run/{rid}/orchestra", {"snapshot": {
            "phase": "working", "leader": "lead", "decision_sha": "a" * 64,
            "agents": [{"id": "lead", "provider": "codex", "role": "leader", "delivery": "confirmed"},
                       {"id": "peer", "provider": "kimi", "role": "review", "delivery": "confirmed"}]}})
        ctx = browser.new_context(viewport={"width": width, "height": 950})
        try:
            page = ctx.new_page()
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(self.url + "/login#k=" + self.tok["artem"])
            page.wait_for_url(self.url + "/#all")
            page.goto(self.url + "/#t=" + task["key"])
            rights = page.locator("[data-owner-rights-task]")
            rights.get_by_text("Права модели по карточке").click()
            rights.locator("select").select_option("claude")
            rights.locator('[value="leader"]').check()
            rights.get_by_role("button", name="Сохранить права").click()
            expect(rights.get_by_role("status")).to_have_text("Права сохранены.")
            self.assertFalse(page.evaluate("document.documentElement.scrollWidth > window.innerWidth"))
            if width == 400:
                page.goto(self.url + "/#control")
                page.reload()
            container = "#main" if width == 400 else "#drawer"
            form = page.locator(f'{container} [data-owner-lead="{rid}"]')
            form.locator("select").select_option("peer")
            with page.expect_response(lambda response: response.url.endswith(f"/api/run/{rid}/owner-leader")) as sent:
                form.get_by_role("button", name="Сменить ведущего").click()
            self.assertEqual(sent.value.status, 200)
            self.assertEqual(sent.value.json()["status"], "preparing")
            self.assertFalse(page.evaluate("document.documentElement.scrollWidth > window.innerWidth"))
            self.assertEqual(errors, [])
        finally:
            ctx.close()
            self.api("POST", f"/api/run/{rid}/report", {"status": "stopped", "reason": "fixture cleanup"})
