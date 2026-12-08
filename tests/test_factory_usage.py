"""Factory native observations: preserve displayed precision and reject other modes."""
from copy import deepcopy
from concurrent.futures import Future
import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pult_usage as usage

PAYLOAD = {"version": 1, "fetched_at": "2026-11-14T12:46:39.346Z", "source_mode": "standard", "model_turns": 0,
           "windows": [{"label": "5-hour", "used_percent": 0, "reset_text": "Use Droid to start"},
                       {"label": "Weekly", "used_percent": 34, "reset_text": "5 days"},
                       {"label": "Monthly", "used_percent": 17, "reset_text": "28 days"}]}


class FactoryObservations(unittest.TestCase):
    def test_native_windows_are_separate_and_relative_reset_is_not_an_exact_date(self):
        item = usage.normalize_factory(deepcopy(PAYLOAD))
        self.assertEqual(item['source_kind'], 'factory_native_limits')
        five, week, month = item['windows']
        self.assertEqual((five['used']['value'], five['remaining']['value']), (0, 100))
        self.assertEqual((week['used']['value'], week['remaining']['value']), (34, 66))
        self.assertEqual((month['used']['value'], month['remaining']['value']), (17, 83))
        self.assertEqual(week['reset_text'], '5 days')
        self.assertIsNone(week['reset_at'])
        self.assertIsNone(month['window_minutes'])
        self.assertIsNone(item['credits'])
        self.assertIsNone(item['session_usage'])

    def test_reject_model_turns_wrong_tier_duplicates_and_untrusted_numbers(self):
        values = []
        for key, value in (('model_turns', 1), ('source_mode', 'extra'), ('fetched_at', 'unknown')):
            bad = deepcopy(PAYLOAD)
            bad[key] = value
            values.append(bad)
        for used in (None, True, '34', -1, 101, float('nan')):
            bad = deepcopy(PAYLOAD)
            bad['windows'][1]['used_percent'] = used
            values.append(bad)
        bad = deepcopy(PAYLOAD)
        bad['windows'][2] = deepcopy(bad['windows'][1])
        values.append(bad)
        for value in values:
            with self.subTest(value=value):
                with self.assertRaises(usage.SourceError):
                    usage.normalize_factory(value)

    def test_rounded_hundred_is_not_proof_of_exhaustion_and_droid_provider_alias(self):
        value = deepcopy(PAYLOAD)
        value['windows'][1]['used_percent'] = 100
        item = usage.normalize_factory(value)
        self.assertEqual(item['status'], 'ok')
        self.assertEqual(item['windows'][1]['remaining']['value'], 0)
        collector = usage.UsageCollector(adapters={})
        self.addCleanup(collector.close)
        collector.records['factory'] = item
        snapshot = collector.snapshot([{'provider': 'droid', 'model': 'claude-opus-5-5', 'effort': 'high'}])
        factory = next(row for row in snapshot['providers'] if row['provider'] == 'factory')
        self.assertEqual(factory['model'], 'claude-opus-5-5')
        self.assertEqual(factory['metadata_source'], 'orchestra configuration')

    def test_child_errors_never_disclose_arbitrary_terminal_or_credentials(self):
        result = subprocess.CompletedProcess([], 2, '{"error":"bearer SECRET"}')
        with mock.patch.object(usage.shutil, 'which', return_value='node'), mock.patch.object(usage.subprocess, 'run', return_value=result):
            with self.assertRaises(usage.SourceError) as caught:
                usage.read_factory()
        self.assertNotIn('SECRET', str(caught.exception))


if __name__ == '__main__':
    unittest.main()
