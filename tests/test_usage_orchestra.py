"""Coordinator -> validated API lifecycle with deferred, account-free adapters."""
from concurrent.futures import Future
from copy import deepcopy
import time
import unittest
from unittest import mock
import test_orchestra as orchestra_tests
from test_pult import Base
import pult_orchestra as orch
import pult_usage as usage
from usage_fixture import usage_snapshot, visible_qwen_snapshot


class DeferredPool:
    def __init__(self):
        self.submitted=[]
        self.closed=False

    def submit(self, fn):
        future=Future()
        self.submitted.append(future)
        return future

    def shutdown(self, **kwargs):
        self.closed=True
        for future in self.submitted:
            future.cancel()


class ControlledCollector(usage.UsageCollector):
    def __init__(self, clock):
        def forbidden():
            raise AssertionError('A deferred adapter must never execute')
        super().__init__(adapters={'codex':forbidden,'kimi':forbidden},clock=clock)
        self.pool.shutdown(wait=False)
        self.pool=DeferredPool()


class UsageLifecycle(Base):
    setUp=orchestra_tests.OrchestraAPI.setUp
    cleanup_run=orchestra_tests.OrchestraAPI.cleanup_run
    endpoint=orchestra_tests.OrchestraAPI.endpoint
    view=orchestra_tests.OrchestraAPI.view

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.seed_tasks([])

    def collectors(self):
        self.now=[time.time()]
        self.instances=[]
        def make():
            collector=ControlledCollector(lambda:self.now[0])
            self.instances.append(collector)
            return collector
        self.worker.usage_factory=make
        self.cfg['enforce_weekly_budget']=False
        return make

    def test_actual_visible_producer_survives_coordinator_and_api_roundtrip(self):
        make=self.collectors()
        def create():
            collector=make()
            collector.adapters={'qwen':lambda:None}
            return collector
        self.worker.usage_factory=create
        for with_range in (False,True):
            self.worker.watch()
            item=visible_qwen_snapshot(with_range)['providers'][2]
            self.instances[0].pending['qwen'].set_result(item)
            self.worker.watch()
            actual=next(x for x in self.view()['snapshot']['usage']['providers'] if x['provider']=='qwen')
            self.assertEqual(actual,item)
            self.now[0]+=301

    def test_existing_qwen_receiver_is_reused_without_start_or_bind(self):
        import pult_qwen_bridge as bridge
        cfg=dict(self.cfg,qwen_visible_bridge=True)
        with mock.patch.object(orch.socket,'create_connection') as connect, mock.patch.object(bridge,'start',side_effect=AssertionError('No second receiver')) as start:
            other=orch.OrchestraRunner(cfg,self.fake,usage_factory=lambda:usage.UsageCollector(adapters={}))
            self.assertIsNone(other.qwen_bridge)
            connect.assert_called_once_with(('127.0.0.1',47450),timeout=.2)
            start.assert_not_called()

    def test_background_completion_manual_throttle_error_retention_and_native_input(self):
        self.collectors()
        with mock.patch.object(orch.budget,'read_week',side_effect=AssertionError('guard disabled')):
            self.worker.watch()
            collector=self.instances[0]
            self.assertEqual(len(collector.pool.submitted),2)
            self.assertTrue(self.view()['snapshot']['usage']['collecting'])
            result=usage.normalize_codex({'rateLimits':{'primary':{'usedPercent':52}}},usage.stamp(self.now[0]))
            collector.pending['codex'].set_result(result)
            collector.pending['kimi'].set_exception(usage.SourceError('Fixture unavailable'))
            self.worker.watch()
            snapshot=self.view()['snapshot']['usage']
            codex=next(x for x in snapshot['providers'] if x['provider']=='codex')
            self.assertEqual(codex['windows'][0]['remaining']['value'],48)
            self.assertEqual(next(x for x in snapshot['providers'] if x['provider']=='kimi')['status'],'error')
            self.assertEqual(snapshot,self.worker.active['usage'])
            self.assertEqual(len(collector.pool.submitted),2)
            lead=self.worker.active['leader']
            self.fake.screens[lead]='Would you like to run this command?\nYes, allow once'
            sent=list(self.fake.sent)
            self.api('POST',self.endpoint('control'),{'kind':'usage_refresh','agent':'no-agent'},who='artem')
            self.worker.watch()
            self.assertIn('через',self.view()['controls'][0]['result'])
            self.assertEqual(len(collector.pool.submitted),2)
            self.now[0]+=61
            self.api('POST',self.endpoint('control'),{'kind':'usage_refresh','agent':'no-agent'},who='artem')
            self.worker.watch()
            self.assertEqual(len(collector.pool.submitted),4)
            self.assertEqual(self.fake.sent,sent)
            self.assertEqual(self.view()['controls'][0]['status'],'delivered')
            collector.pending['codex'].set_exception(usage.SourceError('Fixture expired'))
            collector.pending['kimi'].set_result(usage.normalize_kimi({'code':0,'data':{'kind':'ok','quota':{'usages':{'limit5h':{'usedRatio':.25}}}}},usage.stamp(self.now[0])))
            self.worker.watch()
            after=self.view()['snapshot']['usage']
            kept=next(x for x in after['providers'] if x['provider']=='codex')
            self.assertEqual(kept['fetched_at'],codex['fetched_at'])
            self.assertEqual(kept['windows'],codex['windows'])
            self.assertTrue(kept['stale'])
            self.assertEqual(kept['status'],'error')
            self.assertEqual(next(x for x in after['providers'] if x['provider']=='kimi')['status'],'ok')

    def test_adopt_keeps_old_age_terminal_snapshot_and_new_run_isolation(self):
        make=self.collectors()
        saved=usage_snapshot()
        old=usage.stamp(self.now[0]-1200)
        saved['attempted_at']=old
        saved['providers'][0]['fetched_at']=old
        self.worker.active['usage']=deepcopy(saved)
        self.worker.persist()
        replacement=orch.OrchestraRunner(self.cfg,self.fake,usage_factory=make)
        replacement.adopt(self.run)
        self.worker.active=None
        self.worker=replacement
        self.worker.watch()
        first=self.instances[0]
        data=self.view()['snapshot']['usage']
        self.assertEqual(data['providers'][0]['fetched_at'],old)
        self.assertTrue(data['providers'][0]['stale'])
        self.assertTrue(data['collecting'])
        self.worker.stop('Fixture terminal')
        terminal=self.view()['snapshot']['usage']
        self.assertEqual(terminal['providers'][0]['fetched_at'],old)
        self.assertFalse(terminal['collecting'])
        self.assertTrue(first.pool.closed)
        self.run=self.api('POST',f"/api/task/{self.task['key']}/run",{'executor':'claude','message':'New isolated run'},who='artem')['run']
        self.run=self.api('POST','/api/runner/poll',{'busy':False,'wait':0})['run']
        self.worker.start(self.run)
        self.worker.watch()
        self.assertEqual(len(self.instances),2)
        new=self.view()['snapshot']['usage']['providers'][0]
        self.assertIsNone(new['fetched_at'])
        self.assertEqual(new['windows'],[])

    def test_stopping_and_retry_preserve_snapshot_without_new_reads(self):
        self.collectors()
        self.worker.active['usage']=usage_snapshot()
        self.worker.active['usage']['attempted_at']=usage.stamp(self.now[0]-301)
        self.worker.watch()
        fetched=self.worker.active['usage']['providers'][0]['fetched_at']
        with mock.patch.object(self.fake,'stop'):
            self.worker.stop('Fixture stop needs confirmation')
        self.assertEqual(self.view()['snapshot']['phase'],'stopping')
        self.assertEqual(self.view()['snapshot']['usage']['providers'][0]['fetched_at'],fetched)
        self.assertFalse(self.view()['snapshot']['usage']['collecting'])
        self.worker.watch()
        self.assertIsNone(self.worker.active)
        self.assertEqual(self.view()['snapshot']['usage']['providers'][0]['fetched_at'],fetched)
        self.assertTrue(all(c.pool.closed for c in self.instances))
        self.assertEqual(sum(len(c.pool.submitted) for c in self.instances),2)


if __name__=='__main__':
    unittest.main()
