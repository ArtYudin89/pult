"""Qwen web-source contract; no real account, browser or model request."""
import sys
from pathlib import Path
import unittest
from unittest import mock
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from pult_qwen_usage import normalize_qwen, QwenReadError


class QwenUsage(unittest.TestCase):
    def test_screenshot_remaining_is_not_used_percentage(self):
        item=normalize_qwen({'success':True,'data':{'remainingPercent':83,'resetAt':1893456000000}},'fixture-time')
        week=item['windows'][0]
        self.assertEqual(week['remaining'],{'value':83,'unit':'percent','basis':'source'})
        self.assertEqual(week['used'],{'value':17,'unit':'percent','basis':'derived'})
        self.assertEqual(week['window_minutes'],10080)
        self.assertEqual(week['reset_at'],'2030-01-01T00:00:00+00:00')
        self.assertIsNone(item['credits'])
        self.assertEqual(item['fetched_at'],'fixture-time')

    def test_explicit_zero_and_full_remaining_are_valid(self):
        for value in (0,100):
            item=normalize_qwen({'success':True,'data':{'remainingPercent':value}})
            self.assertEqual(item['windows'][0]['remaining']['value'],value)
            self.assertEqual(item['status'],'exhausted' if value == 0 else 'ok')

    def test_near_endpoints_do_not_become_exact_zero_or_full_used(self):
        import math
        for remaining in (1e-12,5e-324,99.999999999,math.nextafter(100.0,0.0)):
            item=normalize_qwen({'success':True,'data':{'remainingPercent':remaining}})
            self.assertEqual(item['status'],'ok')
            self.assertGreater(item['windows'][0]['used']['value'],0)
            self.assertLess(item['windows'][0]['used']['value'],100)

    def test_missing_or_invalid_remaining_is_not_zero(self):
        for value in (None,False,-1,101,'83',float('nan')):
            with self.assertRaises(QwenReadError):
                normalize_qwen({'success':True,'data':{'remainingPercent':value}})

    def test_login_error_even_in_http_200_is_not_success(self):
        with self.assertRaises(QwenReadError):
            normalize_qwen({'success':False,'httpCode':401,'errorCode':'NOT_LOGIN'})

    def test_unknown_reset_is_not_invented(self):
        for value in (None,False,'tomorrow',float('nan')):
            self.assertIsNone(normalize_qwen({'success':True,'data':{'remainingPercent':83,'resetAt':value}})['windows'][0]['reset_at'])

    def test_collector_uses_web_adapter_and_retains_stale_value_on_login_expiry(self):
        import time
        import pult_usage
        item=normalize_qwen({'success':True,'data':{'remainingPercent':83}})
        now=[time.time()]
        with mock.patch('pult_qwen_usage.read_qwen', side_effect=[item, QwenReadError('Qwen: вход истёк.')]):
            collector=pult_usage.UsageCollector(adapters={'qwen':pult_usage.read_qwen},clock=lambda:now[0])
            try:
                collector.start()
                collector.pending['qwen'].result()
                first=next(x for x in collector.snapshot()['providers'] if x['provider']=='qwen')
                self.assertEqual(first['windows'][0]['remaining']['value'],83)
                now[0]+=301
                collector.start()
                with self.assertRaises(pult_usage.SourceError): collector.pending['qwen'].result()
                second=next(x for x in collector.snapshot()['providers'] if x['provider']=='qwen')
                self.assertTrue(second['stale'])
                self.assertEqual(second['windows'][0]['remaining']['value'],83)
                self.assertEqual(second['error'],'Qwen: вход истёк.')
            finally:
                collector.close()


class QwenSourceSelection(unittest.TestCase):
    def test_saved_web_login_selects_the_exact_profile_source(self):
        import tempfile
        import pult_usage, pult_qwen_usage
        item=normalize_qwen({'success':True,'data':{'remainingPercent':83}})
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'qwen-web-state.json').write_text('{}',encoding='utf-8')
            with mock.patch.object(pult_qwen_usage,'LOCAL',root), \
                 mock.patch('pult_qwen_usage.read_qwen',return_value=item) as read:
                self.assertIs(pult_usage.read_qwen(),item)
                read.assert_called_once_with(profile=root/'qwen-web-profile')

    def test_without_web_login_the_visible_bridge_stays_the_source(self):
        import tempfile
        import pult_usage, pult_qwen_usage
        item=normalize_qwen({'success':True,'data':{'remainingPercent':83}})
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with mock.patch.object(pult_qwen_usage,'LOCAL',root), \
                 mock.patch('pult_qwen_usage.read_qwen',return_value=item) as read:
                self.assertIs(pult_usage.read_qwen(),item)
                read.assert_called_once_with()

    def test_expired_web_login_reports_the_login_error_not_a_zero(self):
        import tempfile
        import pult_usage, pult_qwen_usage
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            (root/'qwen-web-state.json').write_text('{}',encoding='utf-8')
            with mock.patch.object(pult_qwen_usage,'LOCAL',root), \
                 mock.patch('pult_qwen_usage.read_qwen',side_effect=QwenReadError('Qwen: вход не подтверждён.')):
                with self.assertRaises(pult_usage.SourceError) as caught:
                    pult_usage.read_qwen()
                self.assertEqual(str(caught.exception),'Qwen: вход не подтверждён.')


if __name__ == '__main__':
    unittest.main()
