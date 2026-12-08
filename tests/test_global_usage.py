"""Page scheduling and durable collection boundaries, no account/model access."""
from copy import deepcopy
import time
import unittest
from unittest import mock
from test_pult import cli
from test_usage_orchestra import ControlledCollector
import pult_usage as usage
import pult_global_usage as page


class PageLifecycle(unittest.TestCase):
    def setUp(self):
        self.now = [time.time()]
        self.instances, self.saved = [], []
        self.context = {'binding': 'a'*32, 'source_id': 'b'*64}
        self.driver = self.make()

    def make(self, saved=None, persist=None, refs=None):
        def factory():
            collector = ControlledCollector(lambda: self.now[0])
            self.instances.append(collector)
            self.addCleanup(collector.close)
            return collector
        return page.PageCollector(factory, persist or (lambda value: self.saved.append(deepcopy(value))),
                                  saved, refs, clock=lambda: self.now[0])

    def complete(self, good=True):
        collector = self.instances[-1]
        collector.pending['codex'].set_result(usage.normalize_codex(
            {'rateLimits': {'primary': {'usedPercent': 21}}}, usage.stamp(self.now[0]))) if good else collector.pending['codex'].set_exception(usage.SourceError('Fixture offline'))
        collector.pending['kimi'].set_exception(usage.SourceError('Fixture unavailable'))
        return self.driver.tick()

    def ack(self, envelope):
        self.driver.context(self.context, {'binding': self.context['binding'], 'sequence': envelope['sequence']})

    def test_idle_boundaries_and_terminal_outbox_require_ack(self):
        self.assertIsNone(self.driver.tick())
        self.assertEqual(self.instances, [])
        self.driver.context(self.context)
        initial = self.driver.tick()
        self.assertTrue(initial['snapshot']['collecting'])
        terminal = self.complete()
        self.assertEqual(terminal['snapshot']['auto_seconds'], 3300)
        self.assertEqual(terminal['snapshot']['stale_seconds'], 3900)
        self.now[0] += 4000
        self.assertEqual(self.driver.tick(), terminal)
        self.assertEqual(len(self.instances[0].pool.submitted), 2)
        self.now[0] -= 4000
        self.ack(terminal)
        self.now[0] += 3299
        self.driver.tick()
        self.assertEqual(len(self.instances[0].pool.submitted), 2)
        self.now[0] += 1
        self.driver.tick()
        self.assertEqual(len(self.instances[0].pool.submitted), 4)

    def test_manual_during_auto_attaches_once_and_keeps_provider_errors(self):
        self.driver.context(self.context)
        initial = self.driver.tick()
        req = {'id': 'c'*32, 'status': 'requested'}
        value = self.driver.tick(req)
        self.assertEqual(value['collection_id'], initial['collection_id'])
        self.assertEqual(value['request_state'], 'collecting')
        self.driver.tick(req)
        self.assertEqual(len(self.instances[0].pool.submitted), 2)
        terminal = self.complete()
        self.assertEqual(terminal['request_state'], 'received')
        self.assertEqual(terminal['snapshot']['providers'][1]['status'], 'error')
        self.ack(terminal)
        self.driver.tick(req)
        self.assertEqual(len(self.instances[0].pool.submitted), 2)

    def test_manual_60_second_limit_and_last_success_retention(self):
        self.driver.context(self.context)
        self.driver.tick()
        terminal = self.complete()
        self.ack(terminal)
        req = {'id': 'c'*32, 'status': 'requested'}
        self.now[0] += 59
        self.driver.tick(req)
        self.assertEqual(len(self.instances[0].pool.submitted), 2)
        self.now[0] += 1
        self.driver.tick(req)
        self.assertEqual(len(self.instances[0].pool.submitted), 4)
        failed = self.complete(False)
        previous, current = terminal['snapshot']['providers'][0], failed['snapshot']['providers'][0]
        self.assertEqual(current['windows'], previous['windows'])
        self.assertEqual(current['fetched_at'], previous['fetched_at'])
        self.assertTrue(current['stale'])
        self.assertEqual(failed['request_state'], 'unavailable')

    def test_restart_during_collection_reports_interrupted_without_read(self):
        self.driver.context(self.context)
        self.driver.tick({'id': 'c'*32, 'status': 'requested'})
        self.driver = self.make(self.saved[-1])
        self.driver.context(self.context)
        value = self.driver.tick({'id': 'c'*32, 'status': 'requested'})
        self.assertEqual(value['request_state'], 'interrupted')
        self.assertEqual(self.instances[-1].pool.submitted, [])
        self.ack(value)
        self.driver.tick({'id': 'c'*32, 'status': 'requested'})
        self.assertEqual(self.instances[-1].pool.submitted, [])

    def test_crash_after_durable_marker_before_submit_and_terminal_before_poll(self):
        def crash(value):
            self.saved.append(deepcopy(value))
            if value.get('envelope', {}).get('snapshot', {}).get('collecting'):
                raise RuntimeError('Fixture power loss')
        self.driver = self.make(persist=crash)
        self.driver.context(self.context)
        with self.assertRaises(RuntimeError):
            self.driver.tick({'id': 'c'*32, 'status': 'requested'})
        self.assertEqual(self.instances[-1].pool.submitted, [])
        self.driver = self.make(self.saved[-1])
        self.driver.context(self.context)
        interrupted = self.driver.tick()
        self.assertEqual(interrupted['request_state'], 'interrupted')
        self.driver = self.make(self.saved[-1])
        self.driver.context(self.context)
        self.assertEqual(self.driver.tick(), interrupted)

    def test_generation_and_pool_change_clear_data_without_sequence_rollback(self):
        self.driver.context(self.context)
        self.driver.tick()
        terminal = self.complete()
        self.driver = self.make(self.saved[-1], refs={'codex': 'new-pool'})
        self.driver.context(self.context)
        fresh = self.driver.tick()
        self.assertGreater(fresh['sequence'], terminal['sequence'])
        self.assertIsNone(fresh['snapshot']['providers'][0]['fetched_at'])
        self.driver.context({'binding': 'd'*32})
        fresh = self.driver.tick()
        self.assertEqual(fresh['sequence'], 1)
        self.assertIsNone(fresh['snapshot']['providers'][0]['fetched_at'])

    def test_run_defaults_still_use_original_intervals(self):
        collector = usage.UsageCollector(adapters={}, clock=lambda: self.now[0])
        self.addCleanup(collector.close)
        self.assertEqual((collector.snapshot()['auto_seconds'], collector.snapshot()['stale_seconds']), (300,600))


if __name__ == '__main__':
    unittest.main()
