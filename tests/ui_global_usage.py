"""Global subscription page in real Chrome; isolated server/synthetic account data."""
import json
import os
from pathlib import Path
import sqlite3
import time
import unittest
from playwright.sync_api import sync_playwright
from test_pult import Base
from test_global_usage_api import envelope
import pult_usage as usage
from usage_fixture import boundary_snapshot, visible_qwen_snapshot


class UsageView(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.seed_tasks([])

    def setUp(self):
        with sqlite3.connect(self.db) as c:
            c.execute("DELETE FROM meta WHERE k LIKE 'usage-%' OR k LIKE 'runner:%'")
            c.execute("UPDATE runs SET status='stopped' WHERE status IN ('queued','started','working','blocked')")
        self.context=self.poll()['usage_context']
        self.out=Path(os.environ.get('PULT_USAGE_SCREENSHOTS',str(Path(__file__).resolve().parents[2]/'claude-setup/orchestra/evidence/p2-20261117/ui')))
        self.out.mkdir(parents=True,exist_ok=True)

    def poll(self, raw=None, host='fixture-pc'):
        body={'wait':0,'busy':True,'host':host,'engine':'orchestra','usage_enabled':True}
        if raw is not None:body['global_usage']=raw
        return self.api('POST','/api/runner/poll',body)

    def open(self,browser,width=400,locale='ru-RU'):
        p=browser.new_page(locale=locale,viewport={'width':width,'height':950})
        p.goto(self.url+'/login#k='+self.tok['artem'])
        p.wait_for_url(self.url+'/#all')
        p.goto(self.url+'/#usage')
        p.get_by_role('heading',name='Лимиты подписок',exact=True).wait_for()
        return p

    def test_percent_and_ratio_boundaries_en_and_ru(self):
        self.poll(envelope(self.context,snapshot=boundary_snapshot()))
        with sync_playwright() as playwright:
            browser=playwright.chromium.launch(channel='chrome',headless=True)
            try:
                for locale,width,decimal in (('en-US',1280,'.'),('ru-RU',400,',')):
                    p=self.open(browser,width,locale)
                    p.wait_for_selector('.orch-provider')
                    remaining=['0%',f'<0{decimal}01%',f'>99{decimal}99%','100%','нет данных']
                    used=['100%',f'>99{decimal}99%',f'<0{decimal}01%','0%','нет данных']
                    for provider in ('codex','kimi'):
                        windows=p.locator(f'[data-usage-provider="{provider}"] .orch-window')
                        self.assertEqual(windows.count(),5)
                        for index in range(5):
                            self.assertEqual(windows.nth(index).locator('dd').nth(0).inner_text().split('\n')[0],remaining[index])
                            self.assertEqual(windows.nth(index).locator('dd').nth(1).inner_text().split('\n')[0],used[index])
                    self.assertFalse(p.evaluate('document.documentElement.scrollWidth > window.innerWidth'))
                    p.close()
            finally:browser.close()

    def test_desktop_phone_sources_xss_refresh_and_offline(self):
        snap=visible_qwen_snapshot()
        snap['providers'][3]=usage.normalize_factory({'version':1,'source_mode':'standard','model_turns':0,'fetched_at':usage.stamp(),
            'windows':[{'label':label,'used_percent':value,'reset_text':'3 days'} for label,value in [('5-hour',100),('Weekly',35),('Monthly',18)]]})
        raw=envelope(self.context,snapshot=snap);self.poll(raw)
        evidence=[]
        with sync_playwright() as playwright:
            browser=playwright.chromium.launch(channel='chrome',headless=True)
            try:
                for width in (1280,400):
                    p=self.open(browser,width)
                    errors=[];p.on('pageerror',lambda error:errors.append(str(error)))
                    p.wait_for_selector('.orch-provider')
                    self.assertEqual(p.locator('.orch-provider').count(),7)
                    self.assertIn('0%',p.locator('[data-usage-provider="codex"] .orch-remaining').inner_text())
                    kimi=p.locator('[data-usage-provider="kimi"]')
                    self.assertIn('75%',kimi.locator('.orch-remaining').first.inner_text())
                    self.assertIn('нет данных',kimi.locator('.orch-remaining').nth(1).inner_text())
                    self.assertIn('Последнее известное',kimi.inner_text())
                    self.assertIn('≈0%',p.locator('[data-usage-provider="factory"] .orch-remaining').first.inner_text())
                    self.assertIn('Диапазон сброса:',p.locator('[data-usage-provider="qwen"] .orch-reset').inner_text())
                    self.assertEqual(p.locator('.usage-page img, .usage-page script').count(),0)
                    self.assertIsNone(p.evaluate('window.usageXSS'))
                    p.locator('[data-section="usage-kimi"] summary').click()
                    self.assertFalse(p.evaluate('document.documentElement.scrollWidth > window.innerWidth'))
                    p.evaluate('() => document.fonts.ready')
                    p.evaluate('() => window.scrollTo(0,0)')
                    p.screenshot(path=str(self.out/f'usage-{width}.png'),full_page=True)
                    p.screenshot(path=str(self.out/f'usage-viewport-{width}.png'))
                    review=Path(__file__).resolve().parents[1]/'.impeccable/review'
                    review.mkdir(parents=True,exist_ok=True)
                    p.screenshot(path=str(review/('desktop.png' if width==1280 else 'mobile.png')))
                    if width==1280:
                        p.locator('[data-usage-refresh]').click()
                        p.locator('.usage-source-state').filter(has_text='Запрошено').wait_for()
                        source=self.api('GET','/api/usage',who='artem')['sources'][0]
                        request=source['request']
                        collecting=envelope(self.context,2,snapshot=snap)
                        collecting.update(request_id=request['id'],request_state='collecting')
                        collecting['snapshot']['collecting']=True
                        self.poll(collecting)
                        p.locator('.usage-source-state').filter(has_text='Собирается').wait_for()
                        complete=envelope(self.context,3,snapshot=snap)
                        complete.update(request_id=request['id'],request_state='received')
                        complete['snapshot']['collecting']=False
                        self.poll(complete)
                        p.locator('.usage-source-state').filter(has_text='Получено').wait_for()
                        p.locator('#usage-note').filter(has_text='Лимиты обновлены.').wait_for()
                        self.assertNotIn('Ожидаю',p.locator('#usage-note').inner_text())
                        p.screenshot(path=str(self.out/'usage-refresh-1280.png'),full_page=True)
                    self.assertEqual(errors,[])
                    evidence.append({'width':width,'six_clients':True,'xss':False,'overflow':False,'errors':errors})
                    p.close()
                source=self.api('GET','/api/usage',who='artem')['sources'][0]
                with sqlite3.connect(self.db) as c:
                    rec=json.loads(c.execute('SELECT v FROM meta WHERE k=?',('usage-source:'+source['id'],)).fetchone()[0])
                    rec['last_seen']=time.time()-200
                    rec['observation']['snapshot']['providers'][0]['fetched_at']=usage.stamp(time.time()-4000)
                    c.execute('UPDATE meta SET v=? WHERE k=?',(json.dumps(rec),'usage-source:'+source['id']))
                p=self.open(browser)
                p.get_by_text('Нет связи со сборщиком',exact=False).wait_for()
                self.assertIn('Данные устарели',p.locator('[data-usage-provider="codex"]').inner_text())
                self.assertEqual(p.locator('[data-usage-provider="codex"] meter').count(),0)
                p.locator('[data-usage-provider="codex"] .quota-details summary').click()
                self.assertIn('лимит исчерпан',p.locator('[data-usage-provider="codex"]').inner_text())
                p.screenshot(path=str(self.out/'usage-offline-stale-400.png'),full_page=True)
                p.close()
            finally:browser.close()
        (self.out/'checks.json').write_text(json.dumps(evidence,ensure_ascii=False,indent=2),encoding='utf-8')

    def test_contrast_both_themes_and_partial_multi_source_refresh_feedback(self):
        self.poll(envelope(self.context,snapshot=visible_qwen_snapshot()))
        other=self.poll(host='second-pc')['usage_context']
        self.poll(envelope(other,snapshot=visible_qwen_snapshot()),host='second-pc')
        with sync_playwright() as playwright:
            browser=playwright.chromium.launch(channel='chrome',headless=True)
            try:
                p=self.open(browser)
                p.wait_for_selector('.usage-source')
                for theme,color in [('light','rgb(88, 99, 114)'),('dark','rgb(162, 172, 185)')]:
                    p.emulate_media(color_scheme=theme)
                    self.assertEqual(p.locator('.usage-page .hint').first.evaluate('(el) => getComputedStyle(el).color'),color)
                    p.evaluate('() => window.scrollTo(0,0)')
                    p.screenshot(path=str(self.out/f'usage-{theme}-400.png'))
                    self.assertFalse(p.evaluate('document.documentElement.scrollWidth > innerWidth'))
                p.emulate_media(color_scheme='light')
                p.locator('[data-usage-refresh]').click()
                p.locator('#usage-note').filter(has_text='Запрошено: 2').wait_for()
                sources=self.api('GET','/api/usage',who='artem')['sources']
                for source in sources:
                    context=self.context if source['host']=='fixture-pc' else other
                    snapshot=visible_qwen_snapshot() if source['host']=='fixture-pc' else {
                        'version':1,'providers':[usage.unknown(name) for name in usage.PROVIDERS]}
                    raw=envelope(context,2,snapshot=snapshot)
                    raw.update(request_id=source['request']['id'],request_state='received' if source['host']=='fixture-pc' else 'unavailable')
                    self.poll(raw,host=source['host'])
                p.locator('#usage-note').filter(has_text='Получено: 1 · Источник недоступен: 1.').wait_for()
                self.assertNotIn('Ожидаю',p.locator('#usage-note').inner_text())
                p.evaluate('() => window.scrollTo(0,0)')
                p.screenshot(path=str(self.out/'usage-partial-400.png'))
                p.close()
            finally:browser.close()

    def test_empty_denied_and_task_usage_panel_removed_but_spent_and_weekline_remain(self):
        with sync_playwright() as playwright:
            browser=playwright.chromium.launch(channel='chrome',headless=True)
            try:
                p=self.open(browser)
                p.get_by_text('Общих снимков пока нет.',exact=False).wait_for()
                self.assertLess(p.get_by_role('heading',name='Лимиты подписок',exact=True).bounding_box()['y'],230)
                self.assertTrue(p.locator('[data-usage-refresh]').is_disabled())
                p.screenshot(path=str(self.out/'usage-empty-400.png'),full_page=True)
                p.route('**/api/usage',lambda route:route.fulfill(status=403,content_type='application/json',body='{"error":"Нет доступа к снимкам"}'))
                p.reload();p.get_by_role('alert').filter(has_text='Нет доступа к снимкам').wait_for()
                self.assertLess(p.get_by_role('heading',name='Лимиты подписок',exact=True).bounding_box()['y'],230)
                p.screenshot(path=str(self.out/'usage-denied-400.png'),full_page=True)
                p.close()
                task=self.api('POST','/api/task',{'project':'lab','title':'P2 preserved budget UI'})['task']
                run=self.api('POST','/api/task/'+task['key']+'/run',{'executor':'claude','message':'fixture','budget':7,'minutes':91},who='artem')['run']
                self.api('POST','/api/runner/poll',{'wait':0,'busy':False,'engine':'orchestra'})
                self.api('POST',f"/api/run/{run['id']}/orchestra",{'snapshot':{'phase':'working','agents':[],'usage':visible_qwen_snapshot()}})
                self.api('POST',f"/api/run/{run['id']}/report",{'status':'working','week_start':20,'week_now':23})
                p=self.open(browser)
                p.goto(self.url+'/#t='+task['key'])
                p.wait_for_selector('.orch-head')
                self.assertEqual(p.locator('.orchestra-view .orch-usage').count(),0)
                self.assertIn('3% недели',p.locator('.runhead').inner_text())
                p.close()
                self.api('POST',f"/api/run/{run['id']}/report",{'status':'stopped'})
                self.api('POST','/api/runner/poll',{'wait':0,'busy':True,'engine':'codex','week':23,'usage_at':int(time.time())})
                other=self.api('POST','/api/task',{'project':'lab','title':'Week line preserved','holder':'claude'})['task']
                p=self.open(browser)
                p.goto(self.url+'/#t='+other['key']);p.locator('[data-run]').click()
                self.assertIn('неделя израсходована на 23%',p.locator('#run-week').inner_text())
                self.assertIn('потолок',p.locator('#run-week').inner_text())
                p.close()
            finally:browser.close()


if __name__=='__main__':unittest.main()
