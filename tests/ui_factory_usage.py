"""Factory rounding is visible on desktop and phone; no account or model calls."""
from copy import deepcopy
import os
from pathlib import Path
import unittest
from playwright.sync_api import sync_playwright
import pult_usage
import test_usage_api
from test_factory_usage import PAYLOAD
from usage_fixture import usage_snapshot


class FactoryView(test_usage_api.UsageAPI):
    test_roundtrip_null_zero_units_error_and_control_permissions = None
    test_reject_unknown_auth_fields_types_duplicates_and_invalid_numbers = None
    test_actual_qwen_producer_roundtrip_and_strict_optional_reset_range = None

    def test_native_rounded_endpoints_and_relative_reset(self):
        data = usage_snapshot()
        native = deepcopy(PAYLOAD)
        native['fetched_at'] = pult_usage.stamp()
        native['windows'][1]['used_percent'] = 100
        data['providers'] = [pult_usage.normalize_factory(native) if row['provider'] == 'factory' else row for row in data['providers']]
        self.report(data)
        key = self.api('GET', self.endpoint)['run']['task']
        folder = Path(os.environ.get('PULT_USAGE_SCREENSHOTS', str(Path(self.tmp)/'factory-ui')))
        folder.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as p:
            browser = p.chromium.launch(channel='chrome', headless=True)
            try:
                for width in (1280, 400):
                    page = browser.new_page(viewport={'width': width, 'height': 900})
                    errors = []
                    page.on('pageerror', lambda error: errors.append(str(error)))
                    page.goto(self.url+'/login#k='+self.tok['artem'])
                    page.wait_for_url(self.url+'/#all')
                    page.goto(self.url+'/#t='+key)
                    factory = page.locator('[data-usage-provider="factory"]')
                    factory.wait_for()
                    self.assertIn('≈100%', factory.locator('.orch-remaining').nth(0).inner_text())
                    self.assertIn('≈0%', factory.locator('.orch-remaining').nth(1).inner_text())
                    self.assertIn('данные получены', factory.inner_text())
                    self.assertIn('При чтении: 5 days', factory.inner_text())
                    self.assertNotIn('лимит исчерпан', factory.inner_text())
                    self.assertEqual(errors, [])
                    self.assertLessEqual(page.evaluate('document.documentElement.scrollWidth'), width)
                    factory.scroll_into_view_if_needed()
                    page.screenshot(path=str(folder/('factory-rounding-'+str(width)+'.png')), full_page=True)
                    page.close()
            finally:
                browser.close()


if __name__ == '__main__':
    unittest.main()
