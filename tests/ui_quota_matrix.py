"""Approved window matrix: responsive Chrome and native-data edge cases."""
from datetime import datetime,timedelta,timezone
import json
from pathlib import Path
import sqlite3
import unittest
from playwright.sync_api import sync_playwright
from test_pult import Base
from test_global_usage_api import envelope
from ui_quota_timeline import timeline_snapshot
import pult_usage as usage

ROOT=Path(__file__).resolve().parents[1]
OUT=ROOT/'.local/quota-matrix-time-20261117'

def matrix_snapshot():
    snap=timeline_snapshot()
    now=datetime.now(timezone.utc)
    records={item['provider']:item for item in snap['providers']}
    for item in records['codex']['windows']:item['id']='codex:'+item['id']
    records['codex']['windows'].append(usage.window('codex:secondary','codex · secondary',None,('used','reset')))
    for ident,label,value in [('monthTotal','Месяц · всего',68),('monthCode','Месяц · код',42)]:
        records['kimi']['windows'].append(dict(id=ident,label=label,window_minutes=None,remaining=dict(value=value,unit='percent',basis='source'),reset_at=(now+timedelta(days=18)).isoformat()))
    records['google']['windows'].append(dict(id='daily',label='Gemini · Сутки',window_minutes=1440,remaining=dict(value=76,unit='percent',basis='source'),reset_at=(now+timedelta(hours=22)).isoformat()))
    records['claude'].update(status='stale',stale=True,fetched_at=(now-timedelta(hours=2)).isoformat(),windows=[dict(id='week',label='Неделя',window_minutes=10080,remaining=dict(value=54,unit='percent',basis='source'),reset_at=(now+timedelta(days=3)).isoformat())])
    return snap

class QuotaMatrixView(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass();cls.seed_tasks([]);OUT.mkdir(exist_ok=True)
    def setUp(self):
        with sqlite3.connect(self.db) as c:c.execute("DELETE FROM meta WHERE k LIKE 'usage-%' OR k LIKE 'runner:%'")
        context=self.poll()['usage_context']
        self.poll(envelope(context,snapshot=matrix_snapshot()))
    def poll(self,raw=None):
        body=dict(wait=0,busy=True,host='Учебный ПК',engine='orchestra',usage_enabled=True)
        if raw is not None:body['global_usage']=raw
        return self.api('POST','/api/runner/poll',body)
    def open(self,context,style='clear'):
        page=context.new_page();page.goto(self.url+'/login#k='+self.tok['artem']);page.wait_for_url(self.url+'/#all')
        page.goto(self.url+'/?design='+style+'#usage');page.locator('.quota-matrix').wait_for()
        return page
    def test_all_styles_widths_periods_and_native_windows(self):
        checks=[]
        with sync_playwright() as p:
            browser=p.chromium.launch(channel='chrome',headless=True)
            for style in ('clear','signal','claude'):
                context=browser.new_context(locale='ru-RU',color_scheme='light')
                page=self.open(context,style);errors=[];reads=[]
                page.on('pageerror',lambda error:errors.append(str(error)))
                page.on('console',lambda msg:errors.append(msg.text) if msg.type=='error' else None)
                page.on('request',lambda r:reads.append(r.url) if r.method=='POST' and '/api/usage/refresh' in r.url else None)
                for width in (320,390,760,1280):
                    page.set_viewport_size(dict(width=width,height=950))
                    for period in ('day','week','month'):
                        page.locator('[data-quota-period="'+period+'"]').click()
                        self.assertFalse(page.evaluate('document.documentElement.scrollWidth>innerWidth'))
                        self.assertEqual(page.locator('[data-quota-display]').input_value(),'table')
                        self.assertEqual(page.locator('tr[data-matrix-provider="google"]').count(),2)
                        self.assertEqual(page.locator('[data-window="monthTotal"]').count(),1)
                        self.assertEqual(page.locator('[data-window="monthCode"]').count(),1)
                        self.assertEqual(page.locator('[data-window="daily"]').count(),1)
                        self.assertIn('Сутки',page.locator('[data-window="daily"]').inner_text())
                        self.assertEqual(page.locator('[data-matrix-provider="claude"] meter').count(),0)
                        self.assertIn('Длительность окна неизвестна',page.locator('[data-window="monthTotal"] .qmx-time-scale').get_attribute('aria-label'))
                        self.assertTrue(page.locator('[data-window="monthTotal"] .quota-track').is_visible())
                        self.assertGreater(page.locator('.qmx-time-scale[data-scale-kind="exact"]').count(),0)
                        self.assertEqual(page.locator('.qmx-time-range').count(),1)
                        pairs=page.locator('.qmx-window').evaluate_all('''windows=>windows.map(w=>{
                          const quota=w.querySelector(':scope>.quota-track'),reset=w.querySelector('.qmx-reset'),time=w.querySelector(':scope>.qmx-time-scale');
                          return {quota:!!quota,time:!!time,quotaHeight:quota?.getBoundingClientRect().height,timeHeight:time?.getBoundingClientRect().height,
                            order:quota&&time&&quota.getBoundingClientRect().bottom<=reset.getBoundingClientRect().top&&reset.getBoundingClientRect().bottom<=time.getBoundingClientRect().top};
                        })''')
                        self.assertTrue(pairs and all(x['quota'] and x['time'] and x['order'] and x['quotaHeight']==5 and x['timeHeight']==5 for x in pairs))
                        self.assertIn('≈0%',page.locator('[data-matrix-provider="factory"]').inner_text())
                        self.assertIn('Ближайший известный сброс:',page.locator('.qmx-nearest').inner_text())
                        self.assertIn('Codex',page.locator('.qmx-nearest').inner_text())
                        page.evaluate('scrollTo(0,0)')
                        first_y=page.locator('.qmx-value').first.bounding_box()['y']
                        if width<=390:self.assertLess(first_y,480)
                        if width in (390,1280) and period=='week':
                            page.screenshot(path=str(OUT/f'{style}-table-{width}.png'))
                            page.screenshot(path=str(ROOT/f'server/static/design-previews/{style}-usage-{width}.png'))
                        checks.append(dict(style=style,width=width,period=period,first_value_y=first_y,overflow=False,dual_scales=len(pairs)))
                page.emulate_media(color_scheme='dark');page.set_viewport_size(dict(width=390,height=950))
                self.assertFalse(page.evaluate('document.documentElement.scrollWidth>innerWidth'))
                page.screenshot(path=str(OUT/f'{style}-dark-390.png'))
                self.assertEqual(errors,[]);self.assertEqual(reads,[]);context.close()
            browser.close()
        (OUT/'matrix-checks.json').write_text(json.dumps(dict(checks=checks,errors=[],account_reads=0),indent=2),encoding='utf-8')
    def test_display_period_focus_refresh_and_touch_persistence(self):
        with sync_playwright() as p:
            browser=p.chromium.launch(channel='chrome',headless=True)
            context=browser.new_context(locale='ru-RU',viewport=dict(width=390,height=950),is_mobile=True,has_touch=True)
            page=self.open(context)
            page.locator('[data-quota-period="month"]').tap()
            before=float(page.locator('.qmx-time-scale[data-scale-kind="exact"]').first.get_attribute('value'))
            page.wait_for_timeout(5300)
            after=float(page.locator('.qmx-time-scale[data-scale-kind="exact"]').first.get_attribute('value'))
            self.assertLess(after,before)
            self.assertEqual(page.evaluate('document.activeElement.dataset.quotaPeriod'),'month')
            page.reload();page.locator('.quota-matrix').wait_for()
            self.assertEqual(page.locator('[data-quota-period="month"]').get_attribute('aria-pressed'),'true')
            page.locator('[data-quota-display]').select_option('graph');page.locator('.quota-timeline').wait_for()
            page.reload();page.locator('.quota-timeline').wait_for()
            page.locator('[data-quota-display]').select_option('table');page.locator('.quota-matrix').wait_for()
            page.reload();page.locator('.quota-matrix').wait_for()
            page.locator('.mobile-menu-toggle').tap();page.locator('[data-design-picker]').select_option('claude')
            page.locator('.mobile-nav a[href="#usage"]').tap()
            self.assertEqual(page.locator('html').get_attribute('data-design'),'claude')
            self.assertFalse(page.locator('#main').evaluate('(el)=>el.inert'))
            page.locator('.qmx-name').first.tap()
            self.assertEqual(page.evaluate('document.activeElement.dataset.usageProvider'),'codex')
            browser.close()

if __name__=='__main__':unittest.main()
