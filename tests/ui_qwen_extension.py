"""Visible-page parser in real Chrome; all page requests use synthetic fixtures."""
from pathlib import Path
import unittest
from playwright.sync_api import sync_playwright
ROOT=Path(__file__).resolve().parents[1]
PAGE='https://chat.qwen.ai/settings/usage-billing'


class VisibleQuota(unittest.TestCase):
    def test_russian_english_zero_video_and_missing_quota(self):
        with sync_playwright() as p:
            browser=p.chromium.launch(channel='chrome',headless=True,chromium_sandbox=True)
            try:
                page=browser.new_page()
                page.route('**/*',lambda r:r.fulfill(content_type='text/html',body='<body></body>'))
                page.goto(PAGE)
                for title,remain,reset,value in [
                    ('Недельный лимит','Осталось83%','Сброс через6дн.3ч.',83),
                    ('Weekly limit','83% remaining','Resets in6days3hours',83),
                    ('Недельный лимит','Осталось0%','Сброс через1ч.',0)]:
                    page.set_content('<main><h1>Использование и оплата</h1><section><div>'+title+
                        '</div><p>'+reset+'</p><span>'+remain+'</span></section><aside>2040 Кредиты на видео</aside></main>')
                    page.add_script_tag(path=str(ROOT/'browser/qwen-usage/content.js'))
                    data=page.evaluate('PultQwenVisible.read()')
                    self.assertEqual((data['status'],data['remaining_percent']),('ok',value))
                    self.assertIsNotNone(data['reset_range'])
                    self.assertNotIn('2040',str(data))
                # Public Qwen bundle renders a strong containing its speed icon,
                # followed by span reset and em remaining inside a progress card.
                page.set_content('<section><div class="agent-usage-progress-card">'
                    '<div class="agent-usage-progress-copy"><div><strong>'
                    '<svg width="16" height="16"><path d="M1 1h3v3z"/></svg>Недельный лимит'
                    '</strong><span>Сброс через 6 дн. 3 ч.</span></div>'
                    '<em>Осталось 83%</em></div><div role="progressbar" '
                    'aria-label="Недельный лимит" aria-valuenow="83"></div></div></section>')
                data=page.evaluate('PultQwenVisible.read()')
                self.assertEqual((data['status'],data['remaining_percent']),('ok',83))
                self.assertEqual(data['reset_text'],'Сброс через 6 дн. 3 ч.')
                page.set_content('<main>Кредиты на видео2040</main>')
                self.assertEqual(page.evaluate('PultQwenVisible.read().status'),'unavailable')
            finally:browser.close()

    def test_extension_reload_stops_old_content_script(self):
        with sync_playwright() as p:
            browser=p.chromium.launch(channel='chrome',headless=True,chromium_sandbox=True)
            try:
                page=browser.new_page()
                page.route('**/*',lambda r:r.fulfill(content_type='text/html',body='<body></body>'))
                page.goto(PAGE)
                errors=[]
                page.on('pageerror',lambda error:errors.append(str(error)))
                page.evaluate('''() => {
                    window.sendCalls=0;
                    Object.defineProperty(window,'chrome',{configurable:true,value:{runtime:{
                        id:'invalidated-test-extension',sendMessage(){
                            window.sendCalls++;throw new Error('Extension context invalidated.');
                        }}}});
                }''')
                page.add_script_tag(path=str(ROOT/'browser/qwen-usage/content.js'))
                page.evaluate("document.body.append(document.createElement('span'))")
                page.wait_for_timeout(350)
                self.assertEqual(errors,[])
                self.assertEqual(page.evaluate('window.sendCalls'),1)
            finally:browser.close()


if __name__=='__main__':unittest.main()
