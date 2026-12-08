"""Real Chrome desktop/mobile control flows, isolated database and synthetic executor."""
import json
from pathlib import Path
import sqlite3
import unittest
from playwright.sync_api import expect, sync_playwright
from test_pult import Base


class ControlCenterUI(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.seed_tasks([])

    def test_mobile_desktop_continuation_and_pending_control(self):
        out = Path(__file__).resolve().parents[2] / "evidence" / "control-ui"
        out.mkdir(parents=True, exist_ok=True)
        evidence=[]
        for width in (1280,400):
            task=self.api('POST','/api/task',{'project':'lab','title':'Проверка управления '+str(width)})['task']
            run=self.api('POST','/api/task/'+task['key']+'/run',{'executor':'claude','message':'Initial'},who='artem')['run']
            with sqlite3.connect(self.db) as c:
                c.execute("UPDATE runs SET status='done',session='' WHERE id=?",(run['id'],))
                c.execute('INSERT INTO run_orchestra VALUES(?,?,?)',(run['id'],'2026-11-14T10:00:00Z',json.dumps({'phase':'done'})))
            with sync_playwright() as p:
                browser=p.chromium.launch(channel='chrome',headless=True)
                page=browser.new_page(viewport={'width':width,'height':950})
                errors=[]; page.on('pageerror',lambda e:errors.append(str(e)))
                page.goto(self.url+'/login#k='+self.tok['artem'])
                page.wait_for_url(self.url+'/#all')
                page.goto(self.url+'/#control')
                form=page.locator('[data-control-form="'+str(run['id'])+'"]')
                form.wait_for()
                self.assertIn('Нет свежей связи',form.locator('..').inner_text())
                form.locator('textarea').fill('Продолжи согласованный вариант A')
                page.locator('h1').click()
                page.wait_for_timeout(5500)
                self.assertEqual(form.locator('textarea').input_value(),'Продолжи согласованный вариант A')
                form.locator('button').click()
                expect(page.locator(".toast").filter(has_text="Принята заявка")).to_be_visible()
                latest=self.api('GET','/api/task/'+task['key'])['runs'][0]
                self.assertEqual(latest['resume_of'],run['id'])
                self.assertEqual(latest['status'],'queued')
                with sqlite3.connect(self.db) as c:
                    c.execute("UPDATE runs SET status='working' WHERE id=?",(latest['id'],))
                    c.execute('INSERT INTO run_orchestra VALUES(?,?,?)',(latest['id'],'2026-11-14T10:05:00Z',json.dumps({'phase':'working'})))
                page.reload()
                current=page.locator('[data-control-form="'+str(latest['id'])+'"]')
                current.wait_for()
                current.locator('textarea').fill('Уточнение именно этой группе')
                current.locator('button').click()
                expect(page.locator(".toast").filter(has_text="Команда принята")).to_be_visible()
                with sqlite3.connect(self.db) as c:
                    stored=c.execute('SELECT kind,text,status FROM run_controls WHERE run_id=? ORDER BY id DESC LIMIT 1',(latest['id'],)).fetchone()
                self.assertEqual(stored,('message','Уточнение именно этой группе','pending'))
                snapshot = {
                    "phase": "working", "leader": "test-leader",
                    "agents": [{"id": "test-leader", "provider": "codex", "model": "fixture-model",
                                "role": "leader", "status": "permission", "delivery": "confirmed",
                                "screen_sha": "a" * 64, "terminal": "PRIVATE_NATIVE_FIXTURE"}],
                    "questions": [{"agent": "test-leader", "text": "Подтвердить следующий шаг?"}],
                }
                self.api("POST", f"/api/run/{latest['id']}/orchestra", {"snapshot": snapshot})
                page.reload()
                current.wait_for()
                self.assertIn('в очереди',current.locator('..').inner_text())
                self.assertIn("Запрос разрешения", page.locator(".control-native").inner_text())
                self.assertIn("Подтвердить следующий шаг?", page.locator("#main").inner_text())
                self.assertNotIn("PRIVATE_NATIVE_FIXTURE", page.locator("#main").inner_text())
                current.locator("..").locator("summary").click()
                self.assertIn("временный ведущий", current.locator("..").inner_text())
                self.assertIn("доставка подтверждена", current.locator("..").inner_text())
                self.assertEqual(page.get_by_role("link", name="Окна и обновление").get_attribute("href"), "#usage")
                page.screenshot(path=str(out/('control-'+str(width)+'.png')),full_page=True)
                overflow=page.evaluate('document.documentElement.scrollWidth > window.innerWidth')
                self.assertFalse(overflow)
                self.assertEqual(errors,[])
                evidence.append({'width':width,'page_errors':errors,'overflow':overflow,'new_run_queued':True,'resume_of_retained':True,'live_message_pending':True,'pending_visible':True,'monitor_visible':True})
                browser.close()
        (out/'ui-checks.json').write_text(json.dumps(evidence,indent=2),encoding='utf-8')


if __name__=='__main__':
    unittest.main()
