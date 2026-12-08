"""Quota semantics: no live provider or model calls."""
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pult_budget as b
import pult_claude_meter as claude
import pult_usage as usage


class Budget(unittest.TestCase):
    def test_codex_selects_week_by_duration_not_primary_position(self):
        value = b.codex_week('account', {'rateLimits': {
            'primary':{'usedPercent':99,'windowDurationMins':300,'resetsAt':9000},
            'secondary':{'usedPercent':20,'windowDurationMins':10080,'resetsAt':9000}}})
        self.assertEqual(value, {'account/codex/secondary':{'used':20,'reset':9000}})
        with self.assertRaises(b.BudgetError):
            b.codex_week('account', {'rateLimits':{'primary':{'usedPercent':10,'windowDurationMins':43200}}})

    def test_kimi_uses_weekly_window_and_converts_ratio_and_reset(self):
        monthly = {'window_minutes': None, 'used': {'value': .9, 'unit': 'ratio'}}
        weekly = {'window_minutes': 10080, 'reset_at': '2030-01-01T00:00:00Z'}
        for ratio, percent in ((0, 0), (.25, 25)):
            with self.subTest(ratio=ratio):
                sample = dict(weekly, used={'value': ratio, 'unit': 'ratio'})
                with mock.patch.object(usage, 'read_kimi', return_value={'windows': [monthly, sample]}) as read:
                    self.assertEqual(b.read_week({}, 'kimi'), {
                        'configured-cli-login': {'used': percent, 'reset': 1893456000}})
                read.assert_called_once_with()

    def test_kimi_rejects_missing_or_null_weekly_usage(self):
        monthly = {'window_minutes': None, 'used': {'value': .9, 'unit': 'ratio'}}
        for windows in ([monthly], [monthly, {'window_minutes': 10080, 'used': None}]):
            with self.subTest(windows=windows):
                with mock.patch.object(usage, 'read_kimi', return_value={'windows': windows}):
                    with self.assertRaises(b.BudgetError) as caught:
                        b.read_week({}, 'kimi')
                self.assertEqual(str(caught.exception),
                                 'Kimi: подписка не предоставляет недельный показатель; месячный не заменяет недельный')

    def test_kimi_reports_sanitized_source_error(self):
        token = 'synthetic_kimi_token_1234567890'
        reason = 'Официальный Kimi usage вернул ошибку: HTTP 401: сохранённый вход <…> отклонён'

        def fail():
            raise usage.SourceError(reason) from RuntimeError(token)

        with mock.patch.object(usage, 'read_kimi', side_effect=fail):
            with self.assertRaises(b.BudgetError) as caught:
                b.read_week({}, 'kimi')
        self.assertEqual(str(caught.exception), 'Kimi: ' + reason)
        self.assertNotIn(token, str(caught.exception))
        self.assertTrue(caught.exception.__suppress_context__)

    def test_same_account_uses_delta_and_reaches_selected_limit(self):
        start = b.observe(None, {'account':{'used':52,'reset':9000}}, 5, 95, now=100)
        current = b.observe(start, {'account':{'used':56.9,'reset':9000}}, 5, 95, now=160)
        self.assertAlmostEqual(current['windows']['account']['spent'],4.9)
        with self.assertRaisesRegex(b.BudgetError, '5% из 5%'):
            b.observe(current, {'account':{'used':57,'reset':9000}}, 5, 95, now=220)

    def test_reset_or_account_change_requires_fresh_authorized_run(self):
        start = b.observe(None, {'account':{'used':52,'reset':9000}}, 5, 95, now=100)
        for value in ({'account':{'used':0,'reset':18000}}, {'other-account':{'used':52,'reset':9000}}):
            with self.assertRaises(b.BudgetError):
                b.observe(start, value, 5, 95, now=160)

    def test_invalid_and_expired_quota_cannot_continue(self):
        for used, reset in ((None,9000),(float('nan'),9000),(False,9000),(101,9000),(10,50)):
            with self.assertRaises(b.BudgetError):
                b.observe(None, {'a':{'used':used,'reset':reset}}, 5, 95, now=100)

    def test_claude_native_meter_rejects_missing_and_stale_records(self):
        with TemporaryDirectory() as folder:
            status = Path(folder) / 'native.json'
            with self.assertRaises(usage.SourceError):
                claude.observation(status, require_native=True, now=100)
            payload = {'rate_limits': {
                'five_hour': {'used_percentage': 42, 'resets_at': 9000},
                'seven_day': {'used_percentage': 26, 'resets_at': 18000}}}
            self.assertTrue(claude.save_status(status, payload, now=100))
            item = claude.observation(status, require_native=True, now=150)
            self.assertEqual([w['used']['value'] for w in item['windows']], [.42, .26])
            with self.assertRaises(usage.SourceError):
                claude.observation(status, require_native=True, now=251)
            self.assertFalse(claude.save_status(status, {'rate_limits': {}}, now=151))
            self.assertEqual(claude.observation(status, require_native=True, now=152), item)

    def test_claude_short_window_counts_but_never_refunds_the_group(self):
        def windows(short, long, reset=9000):
            return {
                'claude/5h': {'provider': 'cc', 'label': '5h', 'account':'cc', 'window_minutes':300,
                              'used':short, 'reset':reset},
                'claude/week': {'provider':'cc', 'label':'week', 'account':'cc', 'window_minutes':10080,
                                'used':long, 'reset':10000}}
        initial = b.observe_share(None, windows(25, 26), 5, 86, now=100)
        current = b.observe_share(initial, windows(49, 27), 5, 86, now=120)
        self.assertEqual(current['spent'], 1)
        self.assertEqual(current['windows']['claude/5h']['native_spent'], 24)
        with self.assertRaises(b.BudgetError) as capped:
            b.observe_share(current, windows(50, 27), 5, 86, now=130)
        self.assertEqual(capped.exception.code, 'source_ceiling')
        with self.assertRaises(b.BudgetError) as reset:
            b.observe_share(current, windows(1, 27, reset=18000), 5, 86, now=130)
        self.assertEqual(reset.exception.code, 'source_changed')


if __name__ == '__main__':
    unittest.main()
