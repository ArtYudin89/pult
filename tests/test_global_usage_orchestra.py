"""Real idle coordinator tick through the local API, fake deferred sources."""
from copy import deepcopy
from pathlib import Path
import tempfile
import time
from unittest import mock
from test_pult import Base, cli
from test_usage_orchestra import ControlledCollector
from test_orchestra import FakeReeves
import pult_orchestra as orchestra
import pult_usage as usage


class IdlePage(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.seed_tasks([])

    def test_idle_collect_manual_retry_restart_and_run_budget_independence(self):
        instances=[]
        now=[time.time()]
        def factory():
            c=ControlledCollector(lambda:now[0]);instances.append(c);self.addCleanup(c.close);return c
        with tempfile.TemporaryDirectory() as folder:
            cfg={'cli':cli,'pult':{'url':self.url,'token':self.tok['claude'],'session':''},
                 'base':folder,'folders':{},'work':str(Path(folder)/'work'),
                 'leader':{'provider':'codex','model':'gpt-6.1-sol','effort':'high'},'workers':{},
                 'max_agents':2,'poll':0,'watch':0,'global_usage':True,'enforce_weekly_budget':True}
            worker=orchestra.OrchestraRunner(cfg,FakeReeves(),usage_factory=factory)
            worker.page_usage.clock=lambda:now[0]
            with mock.patch.object(orchestra.budget,'read_week',side_effect=AssertionError('Idle must not spend/read task budget')):
                worker.tick(hello=True)
                worker.tick()
                self.assertIsNone(worker.active)
                self.assertTrue(self.api('GET','/api/usage',who='artem')['sources'][0]['observation']['snapshot']['collecting'])
                request=self.api('POST','/api/usage/refresh',{'operation_id':'idle-1'},who='artem')
                worker.tick()
                worker.tick()
                self.assertEqual(len(instances[0].pool.submitted),2)
                instances[0].pending['codex'].set_result(usage.normalize_codex({'rateLimits':{'primary':{'usedPercent':19}}}))
                instances[0].pending['kimi'].set_exception(usage.SourceError('Fixture unavailable'))
                worker.tick()
                source=self.api('GET','/api/usage',who='artem')['sources'][0]
                self.assertEqual(source['request']['status'],'received')
                self.assertEqual(source['request']['id'],request['requests'][0]['id'])
                # A replacement coordinator uses server ACK/local outbox, no second read.
                replacement=orchestra.OrchestraRunner(cfg,FakeReeves(),usage_factory=factory)
                replacement.page_usage.clock=lambda:now[0]
                replacement.tick(hello=True)
                replacement.tick()
                self.assertEqual(instances[-1].pool.submitted,[])
                self.assertIsNone(replacement.active)
            # Existing run collector remains a separate object and 300/600 policy.
            replacement.active={'run':{'id':123},'agents':{},'usage':None}
            replacement.update_usage(auto=True)
            self.assertEqual(replacement.active['usage']['auto_seconds'],300)
            self.assertEqual(replacement.active['usage']['stale_seconds'],600)
            self.assertIsNot(replacement.usage_collector,replacement.page_usage.collector)
            payload={'rateLimits':{'primary':{'usedPercent':91,'windowDurationMins':10080,'resetsAt':int(time.time()+604800)}}}
            with mock.patch.object(orchestra.budget,'codex_rpc',return_value=('fixture-account',payload)) as native:
                measured=orchestra.budget.read_share({},'codex')
                native.assert_called_once()
            self.assertEqual(next(iter(measured.values()))['used'],91)
            self.assertEqual(source['observation']['snapshot']['providers'][0]['windows'][0]['used']['value'],19)
