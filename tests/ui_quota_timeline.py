"""Shared percent/reset chart: real Chrome, synthetic observations only."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import unittest
from playwright.sync_api import sync_playwright
from test_pult import Base
from test_global_usage_api import envelope
import pult_usage as usage

ROOT=Path(__file__).resolve().parents[1]
OUT=ROOT/'.local/quota-timeline-20261117'

def timeline_snapshot():
    now=datetime.now(timezone.utc)
    def window(ident,label,remaining,hours,minutes):
        return dict(id=ident,label=label,window_minutes=minutes,raw_presence='present',reset_at=(now+timedelta(hours=hours)).isoformat(),remaining=dict(value=remaining,unit='percent',basis='source'),used=dict(value=100-remaining,unit='percent',basis='derived'))
    records={p:usage.unknown(p) for p in usage.PROVIDERS}
    records['codex']['windows']=[window('five','5 часов',62,2,300),window('week','Неделя',18,72,10080)]
    records['kimi']['windows']=[window('five','5 часов',91,3,300),window('week','Неделя',79,100,10080)]
    records['google']['windows']=[window('gemini','Gemini · Неделя',88,140,10080),window('claude','Claude · Месяц',7,480,None)]
    records['qwen']['windows']=[window('week','Неделя',42,120,10080)]
    records['qwen']['windows'][0].update(reset_at=None,reset_range={'earliest':(now+timedelta(hours=118)).isoformat(),'latest':(now+timedelta(hours=126)).isoformat()},reset_text='Учебный пример: от 4 до 6 дней')
    for item in records.values():
        if item['windows']:
            item.update(status='ok',fetched_at=now.isoformat(),attempted_at=now.isoformat(),source_kind='fixture',source_detail='Учебные данные для диаграммы',account_label='Учебный пример')
    records['factory']=usage.normalize_factory(dict(version=1,source_mode='standard',model_turns=0,fetched_at=now.isoformat(),windows=[dict(label=label,used_percent=value,reset_text=text) for label,value,text in [('5-hour',100,'2 hours'),('Weekly',36,'4 days'),('Monthly',59,'12 days')]]))
    return dict(version=1,providers=list(records.values()),collecting=False,attempted_at=now.isoformat(),auto_seconds=3300,manual_seconds=60,stale_seconds=3900)

class QuotaTimelineView(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.seed_tasks([])
        OUT.mkdir(exist_ok=True)

    def setUp(self):
        with sqlite3.connect(self.db) as c:
            c.execute("DELETE FROM meta WHERE k LIKE 'usage-%' OR k LIKE 'runner:%'")
        context=self.poll()['usage_context']
        self.poll(envelope(context,snapshot=timeline_snapshot()))

    def poll(self,raw=None):
        body=dict(wait=0,busy=True,host='Учебный ПК',engine='orchestra',usage_enabled=True)
        if raw is not None:body['global_usage']=raw
        return self.api('POST','/api/runner/poll',body)

    def open(self,context,variant='clear'):
        page=context.new_page()
        page.goto(self.url+'/login#k='+self.tok['artem'])
        page.wait_for_url(self.url+'/#all')
        page.goto(self.url+'/?design='+variant+'#usage')
        page.locator('[data-quota-display]').select_option('graph')
        page.locator('.quota-timeline').wait_for()
        return page

    def test_modes_widths_styles_and_unknowns(self):
        evidence=[]
        with sync_playwright() as p:
            browser=p.chromium.launch(channel='chrome',headless=True)
            for variant in ('clear','signal','claude'):
                context=browser.new_context(locale='ru-RU',color_scheme='light')
                page=self.open(context,variant)
                errors=[]
                page.on('pageerror',lambda error:errors.append(str(error)))
                page.on('console',lambda message:errors.append(message.text) if message.type=='error' else None)
                account_reads=[]
                page.on('request',lambda request:account_reads.append(request.url) if request.method=='POST' and '/api/usage/refresh' in request.url else None)
                for width in (320,390,760,1280):
                    page.set_viewport_size(dict(width=width,height=950))
                    for mode in ('day','week','month'):
                        page.locator('[data-quota-period="'+mode+'"]').click()
                        self.assertEqual(page.locator('.quota-timeline').get_attribute('data-period'),mode)
                        self.assertEqual(page.locator('.qtl-row').count(),11)
                        self.assertFalse(page.evaluate('document.documentElement.scrollWidth>innerWidth'))
                        if width<=600:
                            self.assertLess(page.locator('.qtl-row').first.bounding_box()['height'],120)
                            page.locator('.qtl-row').nth(6).evaluate('(el)=>el.scrollIntoView({block:"start"})')
                            self.assertAlmostEqual(page.locator('.qtl-columns').bounding_box()['y'],0,delta=1)
                            if width==390 and mode=='week':
                                page.screenshot(path=str(OUT/f'{variant}-week-390-scrolled.png'))
                            page.evaluate('scrollTo(0,0)')
                        self.assertIn('≈0%',page.locator('.qtl-row[data-provider="factory"]').first.inner_text())
                        self.assertIn('Время сброса не сообщено',page.locator('.qtl-row[data-provider="claude"]').inner_text())
                        if mode=='day':
                            self.assertGreater(page.locator('.qtl-lane[data-reset-kind="after"]').count(),0)
                        if mode=='week':
                            self.assertGreater(page.locator('.qtl-lane[data-reset-kind="range"]').count(),0)
                        page.evaluate('document.fonts.ready')
                        if width in (390,1280):
                            page.screenshot(path=str(OUT/f'{variant}-{mode}-{width}.png'),full_page=True)
                        evidence.append(dict(style=variant,width=width,period=mode,overflow=False))
                page.emulate_media(color_scheme='dark')
                page.set_viewport_size(dict(width=390,height=950))
                self.assertFalse(page.evaluate('document.documentElement.scrollWidth>innerWidth'))
                page.screenshot(path=str(OUT/f'{variant}-dark-390.png'))
                self.assertEqual(account_reads,[])
                self.assertEqual(errors,[])
                context.close()
            browser.close()
        (OUT/'ui-modes.json').write_text(json.dumps(dict(checks=evidence,account_reads_on_switch=0,page_errors=[]),indent=2),encoding='utf-8')

    def test_period_persistence_focus_and_touch_style_selection(self):
        with sync_playwright() as p:
            browser=p.chromium.launch(channel='chrome',headless=True)
            context=browser.new_context(locale='ru-RU',viewport=dict(width=390,height=950),has_touch=True,is_mobile=True)
            page=self.open(context)
            page.locator('[data-quota-period="month"]').tap()
            page.wait_for_timeout(5300)
            self.assertEqual(page.locator('.quota-timeline').get_attribute('data-period'),'month')
            self.assertEqual(page.locator('[data-quota-period="month"]').get_attribute('aria-pressed'),'true')
            self.assertEqual(page.evaluate('document.activeElement.dataset.quotaPeriod'),'month')
            page.reload()
            page.locator('.quota-timeline[data-period="month"]').wait_for()
            page.locator('.mobile-menu-toggle').tap()
            self.assertTrue(page.locator('[data-design-picker]').is_visible())
            page.locator('[data-design-picker]').select_option('claude')
            self.assertEqual(page.locator('html').get_attribute('data-design'),'claude')
            page.locator('.mobile-nav a[href="#usage"]').tap()
            self.assertFalse(page.locator('#main').evaluate('(el)=>el.inert'))
            self.assertEqual(page.locator('.quota-timeline').get_attribute('data-period'),'month')
            browser.close()

if __name__=='__main__':unittest.main()
