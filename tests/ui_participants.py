"""P1 public registry in real Chrome at desktop/mobile widths, isolated database."""
import json
from pathlib import Path
from playwright.sync_api import sync_playwright
from test_pult import Base
from test_participants_api import projection


class ParticipantUI(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.seed_tasks([])

    def test_registry_states_and_mobile_layout(self):
        out=Path(__file__).resolve().parents[2]/'claude-setup/orchestra/evidence/p0-p1-20261117/ui'
        out.mkdir(parents=True,exist_ok=True)
        value=projection()
        value['participants'][0]['components']['cli']['status']='detected'
        value['participants'][0]['components']['delivery']['status']='unavailable'
        self.api('POST','/api/runner/poll',{'busy':True,'wait':0,'host':'test-pc','participants':value})
        evidence=[]
        with sync_playwright() as playwright:
            browser=playwright.chromium.launch(channel='chrome',headless=True)
            for width in (1280,400):
                page=browser.new_page(viewport={'width':width,'height':950})
                errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
                page.goto(self.url+'/login#k='+self.tok['artem'])
                page.wait_for_url(self.url+'/#all')
                page.goto(self.url+'/#control')
                page.get_by_role('heading',name='test-kimi',exact=True).wait_for()
                card=page.get_by_role('heading',name='test-kimi',exact=True).locator('..')
                text=card.inner_text()
                self.assertIn('обнаружен',text)
                self.assertIn('не проверено',text)
                self.assertIn('недоступно',text)
                self.assertNotIn('подтверждено координатором',text)
                overflow=page.evaluate('document.documentElement.scrollWidth > window.innerWidth')
                self.assertFalse(overflow)
                self.assertEqual(errors,[])
                page.screenshot(path=str(out/('participants-'+str(width)+'.png')),full_page=True)
                evidence.append({'width':width,'registry_visible':True,'unverified_delivery_visible':True,'overflow':overflow,'page_errors':errors})
                page.close()
            browser.close()
        (out/'checks.json').write_text(json.dumps(evidence,ensure_ascii=False,indent=2),encoding='utf-8')


if __name__=='__main__':
    import unittest
    unittest.main()
