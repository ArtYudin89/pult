"""Antigravity transport through an isolated ACP process and local Pult API."""
from pathlib import Path
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

import test_orchestra as fixture
import pult_orchestra as orch
from pult_orchestra_acp import AcpSession


FAKE_ACP = Path(__file__).with_name('fixtures') / 'antigravity_acp.py'


def read_trace(path):
    return [json.loads(line) for line in path.read_bytes().splitlines(keepends=True)
            if line.endswith(b'\n')] if path.exists() else []


def wait_for(predicate, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(.02)
    raise AssertionError('condition not observed before timeout')


class AcpProtocol(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.trace = self.folder / 'trace.jsonl'
        self.notices = []

    def session(self, review=False, timeout=15):
        session = AcpSession([sys.executable, str(FAKE_ACP), str(self.trace)], self.folder, os.environ.copy(),
                             model='gemini-4-neon', effort='low', review=review, timeout=timeout)
        self.addCleanup(session.close)
        self.wait_phase(session, 'ready')
        return session

    def wait_phase(self, session, target):
        def observe():
            phase, output, detail, notices = session.observe()
            self.notices.extend(notices)
            if phase == 'failed' and target != 'failed':
                self.fail(detail)
            return (output, detail) if phase == target else None
        return wait_for(observe)

    def test_two_turns_and_one_time_task_permission(self):
        session = self.session()
        for text in ('first turn', 'second turn'):
            session.submit(text)
            output, _ = self.wait_phase(session, 'ready')
            self.assertEqual(output, 'Ответ ACP')
        trace = read_trace(self.trace)
        self.assertEqual([r['permission'] for r in trace if 'permission' in r],
                         [{'outcome': 'selected', 'optionId': 'once'}] * 2)
        self.assertEqual([(r['params']['configId'], r['params']['value']) for r in trace
                          if r.get('method') == 'session/set_config_option'],
                         [('model', 'gemini-4-neon'), ('thought_level', 'low')])
        self.assertEqual(self.notices.count(('turn', 'end_turn')), 2)
        self.assertTrue(any(kind == 'tool' for kind, _ in self.notices))

    def test_task_rejects_when_only_persistent_approval_is_available(self):
        session = self.session()
        session.submit('NO_ONCE_TEST')
        self.wait_phase(session, 'ready')
        self.assertIn({'permission': {'outcome': 'selected', 'optionId': 'deny'}}, read_trace(self.trace))

    def test_review_sets_plan_and_denies_permission(self):
        session = self.session(review=True)
        session.submit('review')
        self.wait_phase(session, 'ready')
        trace = read_trace(self.trace)
        self.assertIn({'method': 'session/set_config_option', 'params': {
            'sessionId': 'fixture-session', 'configId': 'mode', 'value': 'plan'}}, trace)
        self.assertIn({'permission': {'outcome': 'selected', 'optionId': 'deny'}}, trace)

    def test_review_fails_if_cli_exits_plan(self):
        session = self.session(review=True)
        session.submit('ESCAPE_PLAN_TEST')
        _, detail = self.wait_phase(session, 'failed')
        self.assertIn('plan', detail)

    def test_interrupt_cancels_the_turn_and_reuses_session(self):
        session = self.session()
        session.submit('HOLD_TEST')
        wait_for(lambda: 'Waiting for cancel' in session.observe()[1])
        session.interrupt()
        self.wait_phase(session, 'ready')
        self.assertIn(('turn', 'cancelled'), self.notices)
        self.assertIn({'method': 'session/cancel', 'params': {'sessionId': 'fixture-session'}}, read_trace(self.trace))
        session.submit('continue')
        self.assertEqual(self.wait_phase(session, 'ready')[0], 'Ответ ACP')

    def test_deadline_cancels_and_kills_unresponsive_process(self):
        session = self.session(timeout=2)
        session.submit('HOLD_TEST IGNORE_CANCEL_TEST')
        _, detail = self.wait_phase(session, 'failed')
        self.assertIn('предел времени', detail)
        self.assertIsNotNone(session.proc.returncode)
        self.assertIn({'method': 'session/cancel', 'params': {'sessionId': 'fixture-session'}}, read_trace(self.trace))
        self.assertIn({'permission': {'outcome': 'cancelled'}}, read_trace(self.trace))

    def test_coordinator_stop_sends_cancel_and_reaps_process(self):
        session = self.session()
        session.submit('HOLD_TEST')
        wait_for(lambda: 'Waiting for cancel' in session.observe()[1])
        session.close()
        self.assertEqual(session.observe()[0], 'stopped')
        self.assertIsNotNone(session.proc.returncode)
        self.assertIn({'method': 'session/cancel', 'params': {'sessionId': 'fixture-session'}}, read_trace(self.trace))

    def test_premature_process_exit_has_explicit_failure(self):
        session = self.session()
        session.submit('KILL_TEST')
        output, detail = self.wait_phase(session, 'failed')
        self.assertIn('Before process exit', output)
        self.assertIn('agy', detail)
        self.assertEqual(session.proc.returncode, 73)

    def test_process_exit_is_detected_before_descendant_closes_stdout(self):
        session = self.session()
        started = time.monotonic()
        session.submit('HELD_PIPE_KILL_TEST')
        output, detail = self.wait_phase(session, 'failed')
        self.assertLess(time.monotonic() - started, 3)
        self.assertIn('Child holds stdout', output)
        self.assertIn('процесс agy завершился (код 74)', detail)


class AcpCoordinator(fixture.Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.seed_tasks([])

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.trace = self.folder / 'trace.jsonl'
        self.task = self.api('POST', '/api/task', {'project': 'lab', 'title': 'Isolated ACP'})['task']
        self.fake = fixture.FakeReeves()
        self.cfg = {'cli': fixture.cli, 'pult': {'url': self.url, 'token': self.tok['claude'], 'session': ''},
                    'base': str(self.folder), 'folders': {'lab': str(self.folder)}, 'work': str(self.folder / 'runner'),
                    'leader': {'provider': 'codex', 'model': 'gpt-6.1-sol', 'effort': 'high'},
                    'workers': {'antigravity': {'provider': 'antigravity'}}, 'max_agents': 2,
                    'watch': 0, 'poll': 1, 'enforce_weekly_budget': True, 'budget_policy': 'weekly_share_v1'}
        self.worker = orch.OrchestraRunner(self.cfg, self.fake,
                                          usage_factory=lambda: orch.usage.UsageCollector(adapters={}))
        original = orch.participants.cli_command
        self.cli_probe = mock.patch.object(orch.participants, 'cli_command', side_effect=lambda provider:
            [sys.executable, str(FAKE_ACP), str(self.trace)] if provider == 'antigravity' else original(provider))
        self.cli_probe.start()
        self.addCleanup(self.cli_probe.stop)
        self.addCleanup(self.cleanup_run)

    def cleanup_run(self):
        if self.worker.active:
            self.worker.stop('isolate test')

    def claim(self, model, *, grant=True, message='Verify ACP'):
        self.api('POST', f"/api/task/{self.task['key']}/run", {
            'executor': 'claude', 'message': message, 'minutes': 5, 'budget': 1,
            'model': model, 'effort': 'low'}, who='artem')
        self.run = self.api('POST', '/api/runner/poll', {'busy': False, 'wait': 0})['run']
        if grant:
            self.worker.cfg['task_authorizations'] = {self.task['key']: {
                'authorization': 'fixture', 'source': 'fixture', 'requester': self.run['requested_by'],
                'run_ids': [self.run['id']], 'unmetered_providers': ['antigravity', 'codex']}}
        self.worker.start(self.run)

    def view(self):
        return self.api('GET', f"/api/run/{self.run['id']}/orchestra")

    def drive(self, predicate):
        def step():
            if self.worker.active:
                self.worker.watch()
            return predicate()
        return wait_for(step)

    def own_event(self, kind, text, path):
        state = self.worker.active
        folder = Path(state['dir'])
        body = folder / (kind + '.json')
        orch.save(body, {'text': text})
        with mock.patch('builtins.print'):
            orch.agent_command(fixture.argparse.Namespace(
                action='event', kind=kind, workspace=folder, agent=state['leader'], file=body, decision=path))

    def test_mixed_group_writes_real_ack_review_and_completion_to_card(self):
        self.claim('gpt-6.1-sol')
        state = self.worker.active
        folder = Path(state['dir'])
        package = folder / 'decision.md'
        package.write_text('Verify two independent receipts', encoding='utf-8')
        self.own_event('decision', 'Proposed decision', package)
        self.own_event('ack', 'Lead read the package', package)
        body = folder / 'review-request.json'
        orch.save(body, {'provider': 'antigravity', 'role': 'review', 'text': 'Review the decision'})
        with mock.patch('builtins.print'):
            orch.agent_command(fixture.argparse.Namespace(
                action='worker', workspace=folder, agent=state['leader'], file=body))
        self.drive(lambda: state['reviews'])
        reviewer = next(iter(state['reviews']))
        self.assertEqual(state['acks'][reviewer], state['decision_sha'])
        self.assertEqual(state['reviews'][reviewer], {'sha': state['decision_sha'], 'verdict': 'accept'})
        row = self.view()['snapshot']['agents']
        self.assertTrue(any(x['id'] == reviewer and x['provider'] == 'antigravity' for x in row))
        self.assertEqual(len(self.fake.profiles), 1)
        self.own_event('done', 'ACP review and ACK verified', package)
        self.drive(lambda: self.worker.active is None)
        view = self.view()
        self.assertEqual(view['run']['status'], 'done')
        self.assertIn('ACP review and ACK verified', view['run']['result'])
        self.assertEqual([(e['kind'], e['agent']) for e in view['events']
                          if e['kind'] in ('ack', 'review')],
                         [('ack', state['leader']), ('ack', reviewer), ('review', reviewer)])
        self.assertFalse(self.worker.acp_sessions)

    def test_stale_review_cannot_supply_ack_or_review(self):
        self.claim('gpt-6.1-sol')
        state = self.worker.active
        package = Path(state['dir']) / 'decision.md'
        package.write_text('Current bytes', encoding='utf-8')
        self.own_event('decision', 'Current decision', package)
        reviewer = self.worker.launch({'provider': 'antigravity', 'model': 'gemini-4-neon',
                                      'effort': 'low', 'role': 'review'}, 'STALE_SHA_TEST')
        self.drive(lambda: 'end_turn' in state['agents'][reviewer]['terminal'])
        self.assertNotIn(reviewer, state['acks'])
        self.assertNotIn(reviewer, state['reviews'])

    def test_antigravity_leader_process_death_fails_card_without_using_reeves(self):
        self.worker.transport = mock.Mock(spec=[])
        inherited = {key: 'fixture-parent' for key in ('PULT_TOKEN', 'PULT_URL', 'PULT_SESSION',
                     'ANTIGRAVITY_CONVERSATION_ID', 'CODEX_THREAD_ID', 'CLAUDE_CODE_SESSION_ID')}
        with mock.patch.dict(os.environ, inherited):
            self.claim('antigravity/gemini-4-neon')
        state = self.worker.active
        leader = state['agents'][state['leader']]
        leader['task'] = 'KILL_TEST'
        self.drive(lambda: self.worker.active is None)
        view = self.view()
        self.assertEqual(view['run']['status'], 'failed')
        self.assertIn('agy', view['run']['reason'])
        self.assertIn('Before process exit', view['snapshot']['agents'][0]['terminal'])
        self.assertFalse(self.worker.transport.mock_calls)
        self.assertIn({'pult_config': 'config-antigravity.json', 'inherited': []}, read_trace(self.trace))

    def test_missing_meter_blocks_model_before_acp_initialization(self):
        self.claim('antigravity/gemini-4-neon', grant=False)
        self.assertIsNone(self.worker.active)
        self.assertFalse(self.trace.exists())
        self.assertIn('источник квоты', self.view()['run']['reason'])
