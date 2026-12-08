"""Isolated coordinator/API tests. No real card, provider, model or Telegram is used."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_pult import Base, cli
import pult_orchestra as orch


class ReevesEnvironmentTests(unittest.TestCase):
    def test_explicit_registry_is_used_for_reeves_children_without_changing_parent(self):
        with mock.patch.dict(os.environ, {"REEVES_REGISTRY": "shared"}):
            transport = orch.Reeves({"reeves": ["node", "reeves"], "codex": "codex",
                                     "reeves_registry": "pult-only"})
            self.assertEqual(transport.environment()["REEVES_REGISTRY"], "pult-only")
            self.assertEqual(os.environ["REEVES_REGISTRY"], "shared")

    @unittest.skipUnless(os.name == "nt", "Windows Winmux")
    def test_guarded_winmux_advertises_the_terminal_it_provides(self):
        with mock.patch.dict(os.environ, {"TERM": "dumb"}):
            transport = orch.Reeves({"reeves": ["node", "reeves"], "codex": "codex",
                                     "guarded_winmux": "p6.mjs"})
            self.assertEqual(transport.environment()["TERM"], "xterm-256color")
            self.assertEqual(os.environ["TERM"], "dumb")


class FakeReeves:
    def __init__(self):
        self.items, self.screens, self.sent, self.keys, self.stopped = {}, {}, [], [], []
        self.group = str(uuid.uuid4())
        self.lifetime = 2400000
        self.max_agents = 3
        self.profiles = []

    def agents(self, run_id=None):
        return list(self.items.values()) if not run_id or run_id == self.group else []

    def spawn(self, profile, folder, name, run_id=None):
        self.profiles.append(profile)
        ident = str(uuid.uuid4())
        item = {"id": ident, "ended_at": None}
        self.items[ident] = item
        self.screens[ident] = "Codex\n› \n100% context left"
        return {"run": {"id": self.group}, "agents": [item]}

    def peek(self, ident):
        return self.screens[ident]

    def screen(self, item):
        view = self.peek(item["id"])
        sha = orch.digest(view) if orch.screen_state(view) in ("permission", "attention") else ""
        return view, sha

    def native_key(self, run_id, ident, key, sha):
        assert run_id == self.group
        if orch.digest(self.screens[ident]) != sha:
            raise RuntimeError("Экран изменился.")
        self.keys.append((ident, key))

    def send(self, ident, text, provider=None):
        self.sent.append((ident, text))

    def stop(self, ident):
        assert ident == self.group
        self.stopped.append(ident)
        for item in self.items.values():
            item["ended_at"] = "2026-11-13T12:00:00Z"

    def call(self, *args, **kwargs):
        if args[0] == 'config':
            if args[1] == '--json':
                return {'max_lifetime_ms': self.lifetime, 'max_agents': self.max_agents}
            if args[1] == 'max_agents':
                self.max_agents = int(args[2])
            else:
                self.lifetime = int(args[2])
            return ''
        self.keys.append(args)
        return ""


class OrchestraAPI(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.seed_tasks([])

    def setUp(self):
        self.workspace = tempfile.TemporaryDirectory(prefix="pult_orchestra_")
        self.addCleanup(self.workspace.cleanup)
        self.folder = Path(self.workspace.name)
        self.task = self.api("POST", "/api/task", {"project": "lab", "title": "Isolated orchestra"})["task"]
        self.run = self.api("POST", f"/api/task/{self.task['key']}/run", {
            "executor": "claude", "message": "An isolated control experiment", "minutes": 30, "budget": 5,
            "model": "gpt-6.1-sol", "effort": "high"}, who="artem")["run"]
        polled = self.api("POST", "/api/runner/poll", {"busy": False, "wait": 0})
        # Each test stops its own run. A failed test's queue does not leak to a real server.
        self.assertEqual(polled["run"]["id"], self.run["id"])
        self.run = polled["run"]
        self.fake = FakeReeves()
        self.cfg = {"cli": cli, "pult": {"url": self.url, "token": self.tok["claude"], "session": ""},
                    "base": str(self.folder), "folders": {"lab": str(self.folder)}, "work": str(self.folder / "runner"),
                    "leader": {"provider": "codex", "model": "gpt-6.1-sol", "effort": "high"},
                    "workers": {"qwen": {"provider": "qwen", "model": "qwen4.0-max-preview"}},
                    "max_agents": 3, "poll": 1, "watch": 0, 'enforce_weekly_budget': True}
        self.worker = orch.OrchestraRunner(self.cfg, self.fake,
            usage_factory=lambda: orch.usage.UsageCollector(adapters={}))
        self.quota_reset = time.time()+604800
        self.usage = {'codex': 20, 'qwen': 10}
        self.quota = mock.patch.object(orch.budget, 'read_week', side_effect=lambda cfg, provider: {
            'fixture-account': {'used': self.usage[provider], 'reset': self.quota_reset}})
        self.quota.start()
        self.addCleanup(self.quota.stop)
        self.worker.start(self.run)
        self.addCleanup(self.cleanup_run)

    def cleanup_run(self):
        if self.worker.active:
            self.worker.stop("isolated test cleanup")

    def endpoint(self, suffix="orchestra"):
        return f"/api/run/{self.run['id']}/{suffix}"

    def fresh_run(self, minutes=120, transport=None):
        self.worker.stop('switch isolated fixture')
        self.api('POST', f"/api/task/{self.task['key']}/run", {
            'executor':'claude', 'message':'Fresh time-policy fixture', 'budget':5, 'minutes':minutes}, who='artem')
        self.run = self.api('POST', '/api/runner/poll', {'busy':False, 'wait':0})['run']
        self.fake = transport or FakeReeves()
        self.worker.transport = self.fake
        self.worker.start(self.run)

    def view(self):
        return self.api("GET", self.endpoint())

    def test_codex_review_notice_points_to_complete_unicode_event(self):
        lead = self.worker.active["leader"]
        reviewer = str(uuid.uuid4())
        self.worker.active["agents"][reviewer] = {"provider": "kimi"}
        original = "6\u00d77=42"
        event = {"seq": 2, "kind": "review", "text": original, "decision_sha": "a" * 64, "verdict": "accept"}
        self.worker.accept_event(reviewer, event)
        self.assertEqual(self.worker.active["events"][-1]["text"], original)
        self.assertEqual(self.worker.active["reviews"][reviewer], {"sha": "a" * 64, "verdict": "accept"})
        notice = self.worker.active["pending"][-1]
        self.assertEqual(notice["agent"], lead)
        self.assertTrue(notice["text"].isascii())
        self.assertIn("event 2 in events/" + reviewer + ".jsonl", notice["text"])
        del self.worker.active["agents"][reviewer]

    def test_restart_recovers_an_unused_claim_from_a_lost_poll_response(self):
        self.worker.stop("set up a separate claim")
        queued = self.api("POST", f"/api/task/{self.task['key']}/run", {
            "executor": "claude", "message": "Claimed but never started", "minutes": 10, "budget": 3,
            "model": "gpt-6.1-sol", "effort": "low"}, who="artem")["run"]
        claimed = self.api("POST", "/api/runner/poll", {"busy": False, "wait": 0})["run"]
        self.assertEqual(claimed["id"], queued["id"])
        self.worker.tick(hello=True)
        self.assertEqual(self.worker.active["run"]["id"], claimed["id"])

    def event(self, ident, kind, text, **body):
        work = Path(self.worker.active["dir"])
        payload = work / (uuid.uuid4().hex + ".json")
        orch.save(payload, dict(text=text, **body))
        args = argparse.Namespace(action="event", workspace=str(work), agent=ident, kind=kind,
                                  file=str(payload), decision=str(work / "decision-v1.md")
                                  if kind in ("decision", "ack", "review", "done") else None)
        with mock.patch("builtins.print"):
            orch.agent_command(args)

    def test_task_is_delivered_only_after_native_ready(self):
        lead = self.worker.active["leader"]
        self.fake.screens[lead] = "Do you trust this folder?\n› Yes, proceed"
        self.worker.watch()
        self.assertEqual(self.fake.sent, [])
        self.assertEqual(self.view()["snapshot"]["phase"], "permission")
        self.fake.screens[lead] = "› \n100% context left"
        self.worker.watch()
        self.worker.watch()
        self.assertEqual(len(self.fake.sent), 1)
        self.assertIn("brief.md", self.fake.sent[0][1])
        self.assertIn("согласованную задачу", self.fake.sent[0][1])

    def test_questions_answers_and_model_cannot_approve(self):
        self.worker.watch()
        lead = self.worker.active["leader"]
        self.event(lead, "question", "Какой вариант отчёта выбрать?")
        self.worker.watch()
        self.assertEqual(self.view()["snapshot"]["questions"][0]["text"], "Какой вариант отчёта выбрать?")
        with self.assertRaises(cli.PultError):
            self.api("POST", self.endpoint("control"), {"kind": "message", "text": "fake consent"})
        self.api("POST", self.endpoint("control"), {"kind": "message", "agent": lead, "text": "Таблица"}, who="artem")
        self.worker.watch()
        self.assertIn("Таблица", self.fake.sent[-1][1])
        self.worker.watch()
        self.assertEqual(self.view()["snapshot"]["questions"], [])
        self.assertEqual(self.view()["controls"][0]["status"], "delivered")

    def test_initial_pre_paste_failure_stays_unsubmitted_and_can_retry(self):
        lead = self.worker.active['leader']
        with mock.patch.object(self.fake, 'send', side_effect=orch.SendError('busy', safe_retry=True)):
            self.worker.watch()
        agent = self.worker.active['agents'][lead]
        self.assertFalse(agent['submitted'])
        self.assertEqual(agent['initial_delivery']['status'], 'retry')
        self.assertNotIn('delivery_error', agent)
        self.assertEqual(self.view()['snapshot']['phase'], 'working')
        agent['initial_delivery']['retry_at'] = 0
        self.worker.watch()
        self.assertTrue(agent['submitted'])
        self.assertEqual(agent['initial_delivery']['status'], 'delivered')

    def test_failed_recipient_does_not_repeat_success_or_starve_another(self):
        other = [self.worker.launch({'provider': 'qwen', 'model': 'fixture', 'role': 'review'}, 'fixture')
                 for _ in range(2)]
        self.worker.watch()
        lead = self.worker.active['leader']
        self.worker.queue(lead, 'one notification')
        self.worker.queue(other[0], 'blocked recipient')
        self.worker.queue(other[1], 'independent recipient')
        sent = []
        def deliver(ident, text, provider=None):
            if ident == other[0]:
                raise orch.SendError('unknown', safe_retry=True)
            sent.append((ident, text))
        with mock.patch.object(self.fake, 'send', side_effect=deliver):
            self.worker.watch()
            self.worker.active = None
            self.worker.adopt(self.run)
            self.worker.watch()
        self.assertEqual(sent, [(lead, 'one notification'), (other[1], 'independent recipient')])
        self.assertEqual(len(self.worker.active['pending']), 1)
        self.assertEqual(self.worker.active['pending'][0]['delivery']['status'], 'retry')
        self.assertIn('unknown', next(a for a in self.view()['snapshot']['agents'] if a['id'] == other[0])['summary'])

    def test_busy_recipient_wait_is_not_published_as_permission(self):
        self.worker.watch()
        self.worker.queue(self.worker.active['leader'], 'wait for the current native turn')
        with mock.patch.object(self.fake, 'send', side_effect=orch.SendError('busy', safe_retry=True)):
            self.worker.watch()
        self.assertEqual(self.view()['snapshot']['phase'], 'working')
        self.assertEqual(self.worker.active['pending'][0]['delivery']['status'], 'retry')
        self.assertNotIn('delivery_error', self.worker.active['agents'][self.worker.active['leader']])

    def test_ambiguous_initial_send_is_not_replayed_after_restart(self):
        lead = self.worker.active['leader']
        with mock.patch.object(self.fake, 'send', side_effect=RuntimeError('transport timeout')) as send:
            self.worker.watch()
            self.worker.active = None
            self.worker.adopt(self.run)
            self.worker.watch()
            self.worker.watch()
        self.assertEqual(send.call_count, 1)
        agent = self.worker.active['agents'][lead]
        self.assertFalse(agent['submitted'])
        self.assertEqual(agent['initial_delivery']['status'], 'blocked')
        self.assertIn('автоматического повтора нет', agent['delivery_error'])

    def test_confirmed_pending_send_is_removed_after_restart_without_resend(self):
        self.worker.watch()
        self.worker.queue(self.worker.active['leader'], 'already received')
        self.worker.active['pending'][0]['delivery'] = {'status': 'delivered'}
        self.worker.persist()
        self.worker.active = None
        self.worker.adopt(self.run)
        with mock.patch.object(self.fake, 'send') as send:
            self.worker.watch()
        send.assert_not_called()
        self.assertEqual(self.worker.active['pending'], [])

    def test_interrupted_pending_send_is_blocked_without_replay(self):
        self.worker.watch()
        self.worker.queue(self.worker.active['leader'], 'uncertain receipt')
        self.worker.active['pending'][0]['delivery'] = {'status': 'sending'}
        with mock.patch.object(self.fake, 'send') as send:
            self.worker.watch()
        send.assert_not_called()
        self.assertEqual(self.worker.active['pending'][0]['delivery']['status'], 'blocked')

    def test_missing_delivery_adapter_is_rejected_before_spawn(self):
        with mock.patch.object(self.fake, 'supports', return_value=False, create=True), \
                mock.patch.object(self.fake, 'spawn') as spawn:
            with self.assertRaisesRegex(ValueError, 'адаптера доставки'):
                self.worker.launch({'provider': 'qwen', 'model': 'fixture', 'role': 'review'}, 'fixture')
        spawn.assert_not_called()

    def test_restart_respects_sequence_already_written_to_event_outbox(self):
        self.worker.watch()
        saved_seq = self.worker.active['seq']
        self.worker.event('error', 'written after last coordinator snapshot')
        self.worker.active = None
        self.worker.adopt(self.run)
        self.assertGreater(self.worker.active['seq'], saved_seq + 1)
        events = self.worker.active['events']
        self.assertEqual(len({event['seq'] for event in events}), len(events))

    def test_stale_native_approval_is_rejected(self):
        lead = self.worker.active["leader"]
        self.fake.screens[lead] = "Do you trust this folder?\nYes, proceed"
        self.worker.watch()
        old = self.view()["snapshot"]["agents"][0]["screen_sha"]
        self.api("POST", self.endpoint("control"), {"kind": "key", "agent": lead, "key": "enter", "screen_sha": old}, who="artem")
        self.fake.screens[lead] = "Would you like to run another command?\nYes, allow"
        self.worker.watch()
        self.assertEqual(self.fake.keys, [])
        self.assertEqual(self.view()["controls"][0]["status"], "failed")
        self.assertIn("Экран изменился", self.view()["controls"][0]["result"])

    def test_slash_palette_is_not_ready_for_task_paste(self):
        text='╭────────────────╮\n│ > /             │\n╰────────────────╯\n│ → permission Select permission mode │'
        self.assertEqual(orch.screen_state(text),'attention')

    def test_diagnostic_attention_does_not_authorize_a_key(self):
        lead = self.worker.active["leader"]
        self.worker.active["agents"][lead]["born"] = time.time() - 100
        self.fake.screens[lead] = "Diagnostic output"
        self.worker.watch()
        agent = self.view()["snapshot"]["agents"][0]
        self.assertEqual(agent["status"], "attention")
        self.assertEqual(agent["screen_sha"], "")

    def test_native_observation_can_close_the_gate_before_publication(self):
        transport = orch.Reeves({"codex": ["codex"]})
        with mock.patch.object(transport, "peek", return_value="Do you trust this folder?"), \
                mock.patch.object(transport, "native_control", return_value={"view": "Codex\n› ", "sha": "a" * 64}):
            self.assertEqual(transport.screen({"id": "agent"}), ("Codex\n› ", ""))

    def test_permission_key_precedes_scan_and_publishes_resulting_screen(self):
        lead = self.worker.active['leader']
        self.fake.screens[lead] = 'Do you trust this folder?\nYes, proceed'
        self.worker.watch()
        before = self.view()['snapshot']['agents'][0]['screen_sha']
        self.api('POST', self.endpoint('control'), {'kind':'key','agent':lead,'key':'down','screen_sha':before}, who='artem')
        order=[]
        original_peek=self.fake.peek
        def key(*args,**kwargs):
            order.append('key')
            self.fake.screens[lead]='Do you trust this folder?\n> Exit'
        def peek(ident):
            order.append('peek')
            return original_peek(ident)
        with mock.patch.object(self.fake,'native_key',side_effect=key), mock.patch.object(self.fake,'peek',side_effect=peek):
            self.worker.watch()
        self.assertEqual(order[:2],['key','peek'])  # The guarded native command precedes the regular scan.
        view=self.view()
        self.assertEqual(view['controls'][0]['status'],'delivered')
        self.assertIn('> Exit',view['snapshot']['agents'][0]['terminal'])
        self.assertNotEqual(view['snapshot']['agents'][0]['screen_sha'],before)

    def test_events_are_idempotent_and_foreign_model_cannot_write(self):
        self.worker.watch()
        body = {"events": [{"source": "probe", "seq": 1, "kind": "summary", "text": "control"}]}
        self.api("POST", self.endpoint(), body)
        self.api("POST", self.endpoint(), body)
        self.assertEqual(sum(e["source"] == "probe" for e in self.view()["events"]), 1)
        self.api("POST", "/api/actor", {"id": "other", "name": "Other", "kind": "model", "owner": "artem"}, who="artem")
        token = self.api("POST", "/api/actor/other/key", {}, who="artem")["token"]
        with self.assertRaises(cli.PultError):
            cli.request({"url": self.url, "token": token}, "GET", self.endpoint())
        self.api("POST", "/api/actor/other/grant", {"kind": "project", "target": "lab", "level": "edit"}, who="artem")
        with self.assertRaises(cli.PultError):
            cli.request({"url": self.url, "token": token}, "POST", self.endpoint(), body)

    def test_restart_does_not_replay_claimed_key(self):
        self.worker.watch()
        lead = self.worker.active["leader"]
        c = self.api("POST", self.endpoint("control"), {"kind": "interrupt", "agent": lead}, who="artem")
        self.api("POST", self.endpoint(), {"updates": [{"id": c["id"], "status": "claimed"}]})
        self.worker.persist()
        replacement = orch.OrchestraRunner(self.cfg, self.fake,
            usage_factory=lambda: orch.usage.UsageCollector(adapters={}))
        replacement.adopt(self.run)
        self.worker.active = None
        self.worker = replacement
        self.worker.watch()
        self.assertEqual(self.fake.keys, [])
        self.assertEqual(self.view()["controls"][0]["status"], "failed")

    def test_full_isolated_team_requires_exact_acks_and_independent_review(self):
        self.worker.watch()
        lead = self.worker.active["leader"]
        work = Path(self.worker.active["dir"])
        request = work / "worker.json"
        orch.save(request, {"provider": "qwen", "role": "review", "text": "Read and independently verify the result."})
        with mock.patch("builtins.print"):
            orch.agent_command(argparse.Namespace(action="worker", workspace=str(work), agent=lead, file=str(request)))
        self.worker.watch()
        peer = next(k for k in self.worker.active["agents"] if k != lead)
        self.worker.watch()
        (work / "decision-v1.md").write_text("Accepted result version 1", encoding="utf-8")
        self.event(lead, "decision", "v1")
        self.event(lead, "ack", "accept v1")
        self.event(lead, "done", "premature")
        self.worker.watch()
        self.assertIsNotNone(self.worker.active)
        self.assertNotEqual(self.view()["run"]["status"], "done")
        self.event(peer, "ack", "independent accept v1")
        self.event(peer, "review", "Control case verified", verdict="accept")
        self.worker.watch()
        self.event(lead, "done", "Verified isolated result")
        self.worker.watch()
        self.assertIsNone(self.worker.active)
        self.assertEqual(self.view()["run"]["status"], "done")
        self.assertEqual(self.fake.stopped, [self.fake.group])
        self.assertTrue((work / "coordinator.json").is_file())

    def test_unreported_stop_failure_retains_ownership(self):
        self.worker.watch()
        with mock.patch.object(self.fake, "stop", side_effect=RuntimeError("temporary transport failure")):
            self.worker.stop("human stop")
            self.worker.stop("human stop")
        self.assertIsNotNone(self.worker.active)
        failed = self.view()
        self.assertEqual(failed["run"]["status"], "working")
        self.assertEqual(failed['snapshot']['phase'], 'stopping')
        self.assertIn('temporary transport failure', failed['snapshot']['summary'])
        self.assertEqual(len([n for n in failed['notices'] if n['notice_key'].startswith('error:')]), 1)
        self.worker.watch()
        self.assertIsNone(self.worker.active)
        self.assertEqual(self.view()["run"]["status"], "stopped")

    def test_deadline_stops_owned_group_when_server_is_offline(self):
        self.worker.watch()
        self.worker.active["started"] -= 1900
        with mock.patch.object(self.worker, "api", side_effect=cli.PultError(0, "offline")):
            with self.assertRaises(cli.PultError):
                self.worker.tick()
        self.assertEqual(self.fake.stopped, [self.fake.group])
        self.assertTrue(self.worker.active["final"])
        self.worker.watch()
        self.assertIsNone(self.worker.active)

    def test_orchestra_preserves_selected_limits_and_reply_defaults(self):
        self.api("POST", "/api/runner/poll", {"busy": True, "engine": "orchestra", "wait": 0})
        task = self.api("POST", "/api/task", {"project": "lab", "title": "Unknown quota control"})["task"]
        run = self.api("POST", f"/api/task/{task['key']}/run", {
            "executor": "claude", "message": "Selected limits", "budget": 5, "minutes": 120}, who="artem")["run"]
        self.assertEqual((run['budget'], run['minutes']), (5, 120))
        self.assertIn("заданный бюджет 5% недели", str(self.api("GET", f"/api/task/{task['key']}")["journal"]))
        self.api("POST", f"/api/run/{run['id']}/stop", {}, who="artem")
        self.api('PATCH', '/api/settings', {'budget': 5, 'minutes': 120})
        reply = self.api('POST', f"/api/run/{run['id']}/reply", {'message':'continue'}, who='artem')['run']
        self.assertEqual((reply['budget'], reply['minutes']), (5, 120))
        self.api('POST', f"/api/run/{reply['id']}/stop", {}, who='artem')

    def test_selected_120_minutes_is_not_replaced_by_30(self):
        self.fresh_run()
        self.worker.active['started'] -= 119*60
        self.worker.tick()
        self.assertIsNotNone(self.worker.active)
        self.assertEqual(self.fake.stopped, [])
        self.worker.active['started'] -= 121
        self.worker.tick()
        self.assertIsNone(self.worker.active)
        self.assertEqual(self.view()['run']['status'], 'stopped')

    def test_native_reaper_does_not_override_selected_120_minutes(self):
        self.fresh_run()
        self.worker.allow_lifetime()
        self.assertGreater(self.fake.lifetime, 120*60000)
        self.worker.stop('human stop')
        self.assertEqual(self.fake.lifetime, 2400000)

    def test_draft_weekly_policy_is_not_active_without_approval(self):
        self.worker.cfg['enforce_weekly_budget'] = False
        with mock.patch.object(orch.budget, 'read_week', side_effect=AssertionError('draft must not poll')):
            self.worker.launch({'provider':'qwen','model':'fixture','role':'review'}, 'review')
            self.worker.watch()
        self.assertIn('пока не действует', self.view()['snapshot']['budget_note'])

    def test_separate_accounts_do_not_add_and_budget_stop_persists_terminal_states(self):
        self.worker.launch({'provider':'qwen', 'model':'fixture', 'role':'review'}, 'independent review')
        self.usage.update(codex=24, qwen=14)
        for account in self.worker.active['budgets'].values():
            account['checked_at'] -= 61
        self.worker.watch()
        self.assertIsNotNone(self.worker.active)  # 4% + 4% is not an 8% account spend.
        self.usage['codex'] = 25
        self.worker.active['budgets']['codex']['checked_at'] -= 61
        work = Path(self.worker.active['dir'])
        self.worker.watch()
        self.assertIsNone(self.worker.active)
        view = self.view()
        self.assertEqual(view['run']['status'], 'stopped')
        self.assertIn('5% из 5%', view['run']['reason'])
        self.assertTrue(all(a['ended'] and a['status'] == 'stopped' for a in view['snapshot']['agents']))
        saved = orch.read(work/'coordinator.json')
        self.assertEqual(saved['phase'], 'stopped')
        self.assertTrue(all(a['ended'] for a in saved['agents'].values()))

    def test_unknown_budget_source_prevents_worker_spend(self):
        with mock.patch.object(orch.budget, 'read_week', side_effect=orch.budget.BudgetError('no weekly window')):
            with self.assertRaises(orch.budget.BudgetError):
                self.worker.launch({'provider':'kimi','model':'fixture','role':'review'}, 'review')
        self.assertEqual(len(self.fake.items), 1)

    def test_dead_leader_does_not_leave_live_worker_and_silent_run(self):
        lead = self.worker.active['leader']
        self.worker.watch()
        self.worker.launch(dict(self.cfg['workers']['qwen'], role='research'), 'fixture')
        self.event(lead, 'question', 'Нужно решение пользователя')
        self.fake.items[lead]['ended_at'] = '2026-11-13T14:06:21Z'
        self.worker.watch()
        view = self.view()
        self.assertIsNone(self.worker.active)
        self.assertEqual(view['run']['status'], 'asked')
        self.assertIn('Процесс ведущего завершился', view['run']['reason'])
        self.assertIn('Подтверждённого итога задачи нет', view['run']['result'])
        self.assertIn('Нужно решение пользователя', view['run']['question'])
        self.assertTrue(all(x['ended_at'] for x in self.fake.items.values()))
        self.assertTrue(all(x['ended'] for x in view['snapshot']['agents']))
        self.assertTrue(any(x['notice_key'] == 'state:asked' for x in view['notices']))

    def test_dead_leader_without_question_reports_failure_with_materials(self):
        lead = self.worker.active['leader']
        self.worker.active['checkpoint'] = 'Сохранены исследования; UI не подключён.'
        self.fake.items[lead]['ended_at'] = '2026-11-13T14:06:21Z'
        self.worker.watch()
        view = self.view()
        self.assertEqual(view['run']['status'], 'failed')
        self.assertIn('UI не подключён', view['run']['result'])
        self.assertIn('Материалы:', view['run']['result'])

    def test_native_stop_archive_is_positive_evidence_only_for_ended_group(self):
        transport = orch.Reeves({})
        for state, ended, expected in [('ended','2026-11-13T14:00Z',True),('stale',None,False)]:
            with mock.patch.object(transport, 'call', side_effect=[RuntimeError('run not found: owned'),
                [{'id':'owned','status':state,'ended_at':ended}]]) as call:
                if expected:
                    self.assertEqual(transport.agents('owned'), [])
                else:
                    with self.assertRaises(RuntimeError): transport.agents('owned')
                self.assertEqual(call.call_args.args, ('history','--json'))

    def test_weekly_share_stops_at_total_across_providers(self):
        self.worker.stop('switch isolated fixture')
        run = self.api('POST',f"/api/task/{self.task['key']}/run",{'executor':'claude','message':'weekly pool',
            'budget':5,'minutes':120},who='artem')['run']
        run = self.api('POST','/api/runner/poll',{'busy':False,'wait':0})['run']
        self.run = run
        self.worker.cfg['budget_policy'] = 'weekly_share_v1'
        values = {'codex':20,'qwen':10}
        def source(cfg,provider):
            return {provider+'/fixture/week':{'provider':provider,'account':provider+'/fixture','label':'week',
                'used':values[provider],'reset':self.quota_reset,'window_minutes':10080,'duration_basis':'source_window'}}
        with mock.patch.object(orch.budget,'read_share',side_effect=source):
            self.worker.start(run)
            self.worker.launch(dict(self.cfg['workers']['qwen'],role='research'),'fixture')
            values.update(codex=22,qwen=13)
            self.worker.active['budget_share']['checked_at'] -= 61
            self.worker.watch()
        view=self.view()
        self.assertEqual(view['run']['status'],'stopped')
        self.assertIn('5% из 5%',view['run']['reason'])
        self.assertIn('Общий бюджет: 5 из 5%',view['snapshot']['budget_note'])
        self.assertIsNone(self.worker.active)

    def test_unavailable_quota_stops_group_before_more_work(self):
        self.worker.active['budgets']['codex']['checked_at'] -= 61
        with mock.patch.object(orch.budget, 'read_week', side_effect=orch.budget.BudgetError('source unavailable')):
            self.worker.watch()
        self.assertIsNone(self.worker.active)
        self.assertEqual(self.fake.sent, [])
        self.assertIn('source unavailable', self.view()['run']['reason'])

    def test_stop_success_without_process_exit_is_not_final(self):
        with mock.patch.object(self.fake, 'stop'):
            self.worker.stop('human stop')
        self.assertIsNotNone(self.worker.active)
        self.assertEqual(self.view()['run']['status'], 'working')
        self.worker.watch()
        self.assertTrue(all(a['ended'] for a in self.view()['snapshot']['agents']))

    def test_three_russian_terminal_screens_fit_real_utf8_budget(self):
        self.worker.watch()
        text = "Проверка данных " * 1000
        snapshot = {"phase":"working", "agents":[{"id":str(uuid.uuid4()), "terminal":text} for _ in range(3)]}
        self.api("POST", self.endpoint(), {"snapshot":snapshot})
        self.assertEqual(self.view()["snapshot"]["agents"][2]["terminal"],text)

    def authorize(self, **fields):
        grant = dict(authorization='Explicit isolated test authorization', source='test fixture',
                     requester='artem', run_ids=[self.run['id']], no_deadline=True, **fields)
        self.worker.cfg['task_authorizations'] = {self.run['task']: grant}
        self.worker.active['authorization'] = self.worker.authorization_for(self.run)
        self.worker.active['time_policy'] = self.worker.time_policy_for(self.run, grant)
        return grant

    def operator_time_policy(self):
        return dict(mode='no_deadline', requester='artem', authorization='Explicit operator time choice', source='test fixture')

    def test_future_operator_unlimited_run_keeps_permissions_and_budget_stop(self):
        self.worker.cfg['time_policy'] = dict(self.operator_time_policy(), max_agents=6,
            unattended_providers=['codex'], unmetered_providers=['droid'])
        transport = FakeReeves()
        spawn = transport.spawn
        frozen_before_spawn = []
        def probe(*args, **kwargs):
            disk = orch.read(Path(self.worker.active['dir'])/'coordinator.json')
            frozen_before_spawn.append(disk['time_policy'])
            return spawn(*args, **kwargs)
        transport.spawn = probe
        self.fresh_run(transport=transport)
        self.assertEqual(frozen_before_spawn, [self.worker.active['time_policy']])
        self.assertEqual(set(frozen_before_spawn[0]), {'mode','requester','authorization','source','origin'})
        self.assertEqual(self.worker.active['authorization'], {})
        self.assertEqual(self.worker.agent_limit(), 3)
        profile = dict(provider='codex', extra_args=['--sandbox','workspace-write','--ask-for-approval','on-request'])
        self.assertEqual(self.worker.authorized_profile(profile), profile)
        with mock.patch.object(orch.budget, 'read_week', side_effect=orch.budget.BudgetError('no source')):
            with self.assertRaises(orch.budget.BudgetError):
                self.worker.launch(dict(provider='droid', model='fixture', role='review'), 'fixture')
        baseline = json.loads(json.dumps(self.worker.active['budgets']))
        self.worker.active['started'] -= 121*60
        self.worker.watch()
        self.assertIsNotNone(self.worker.active)
        self.assertIsNone(self.worker.deadline_seconds())
        self.assertEqual(self.worker.active['budgets'], baseline)
        self.assertIn('без фиксированного срока', self.view()['snapshot']['budget_note'])
        self.usage['codex'] = 25
        self.worker.active['budgets']['codex']['checked_at'] -= 61
        self.worker.watch()
        self.assertIsNone(self.worker.active)
        self.assertEqual(self.view()['run']['status'], 'stopped')
        self.assertIn('5% из 5%', self.view()['run']['reason'])

    def test_operator_unlimited_native_gate_still_releases_queue(self):
        self.worker.cfg['time_policy'] = self.operator_time_policy()
        self.fresh_run()
        self.worker.active['started'] -= 121*60
        lead = self.worker.active['leader']
        self.fake.screens[lead] = 'Sign in to provider\nLogin required'
        self.worker.watch()
        self.assertEqual(self.worker.active['phase'], 'permission')
        self.worker.active['wait_started'] -= 601
        self.worker.watch()
        self.assertIsNone(self.worker.active)
        self.assertEqual(self.view()['run']['status'], 'asked')
        self.assertEqual(self.fake.keys, [])
        self.assertEqual(self.fake.sent, [])
        self.assertEqual(len(self.fake.profiles), 1)

    def test_adopt_freezes_existing_and_legacy_time_without_new_default(self):
        path = Path(self.worker.active['dir'])/'coordinator.json'
        base = orch.read(path)
        baseline = json.loads(json.dumps(base['budgets']))
        legacy = dict(no_deadline=True, authorization='Saved legacy choice', source='saved fixture')
        cases = [
            ({'mode':'selected_minutes','minutes':30}, {}, self.operator_time_policy(), 1800),
            (dict(self.operator_time_policy(), origin='operator'), {}, {}, None),
            (None, {}, self.operator_time_policy(), 1800),
            (None, legacy, {}, None),
        ]
        for frozen, grant, config, expected in cases:
            with self.subTest(frozen=frozen, legacy=bool(grant)):
                state = json.loads(json.dumps(base))
                if frozen is None:state.pop('time_policy', None)
                else:state['time_policy'] = frozen
                state['authorization'] = grant
                state['agents'][state['leader']]['born'] -= 4*3600
                orch.save(path, state)
                self.worker.active = None
                self.worker.cfg['time_policy'] = config
                self.worker.adopt(self.run)
                self.assertEqual(self.worker.deadline_seconds(), expected)
                self.assertEqual(self.worker.active['budgets'], baseline)
                self.assertEqual(orch.read(path)['time_policy'], self.worker.active['time_policy'])
                self.assertEqual(len(self.fake.profiles), 1)
                if expected is None:self.assertGreater(self.fake.lifetime, 4*3600000)

    def test_authorization_requires_exact_task_requester_and_run(self):
        self.authorize()
        for field, value in [('id', 999999), ('task', 'OTHER-1'), ('requested_by', 'other')]:
            self.assertEqual(self.worker.authorization_for(dict(self.run, **{field:value})), {})
        self.assertTrue(self.worker.authorization_for(self.run))

    def test_explicit_unlimited_run_survives_selected_deadline_without_resetting_budget(self):
        self.authorize()
        self.worker.active['run']['minutes'] = 120
        original = json.loads(json.dumps(self.worker.active['budgets']))
        self.worker.active['started'] -= 121 * 60
        self.worker.tick()
        self.assertIsNotNone(self.worker.active)
        self.assertEqual(self.fake.stopped, [])
        self.assertEqual(self.worker.active['run']['minutes'], 120)
        self.assertEqual(self.worker.active['budgets'], original)
        self.assertIn('без фиксированного срока', self.view()['snapshot']['budget_note'])

    def test_unlimited_reaper_lease_renews_from_original_birth_and_restores(self):
        self.authorize()
        self.worker.active['agents'][self.worker.active['leader']]['born'] -= 4 * 3600
        self.worker.allow_lifetime()
        self.assertGreater(self.fake.lifetime, 4 * 3600000)
        self.worker.stop('test complete')
        self.assertEqual(self.fake.lifetime, 2400000)

    def test_unattended_profile_keeps_codex_sandbox_and_default_profile(self):
        profile = dict(provider='codex', model='fixture', role='review',
                       extra_args=['--sandbox','workspace-write','--ask-for-approval','on-request'])
        self.assertEqual(self.worker.authorized_profile(profile), profile)
        self.authorize(unattended_providers=['codex','droid','kimi'])
        result = self.worker.authorized_profile(profile)
        self.assertEqual(result['extra_args'], ['--sandbox','workspace-write','--ask-for-approval','never'])
        self.assertEqual(profile['extra_args'][-1], 'on-request')
        self.assertEqual(self.worker.authorized_profile(dict(provider='droid'))['extra_args'], ['--auto','high'])
        self.assertEqual(self.worker.authorized_profile(dict(provider='kimi', extra_args=['--yolo','--add-dir','C:/fixture']))['extra_args'],
                         ['--add-dir','C:/fixture','--auto'])

    def test_scoped_six_agents_lease_preserves_default_three(self):
        self.authorize(max_agents=6)
        self.worker.allow_agent_limit()
        self.assertEqual(self.fake.max_agents, 6)
        self.assertEqual(self.worker.cfg['max_agents'], 3)
        self.worker.stop('test complete')
        self.assertEqual(self.fake.max_agents, 3)

    def test_permission_wait_releases_queue_without_pressing_a_key_or_retrying_model(self):
        self.authorize(wait_seconds=60)
        lead = self.worker.active['leader']
        self.fake.screens[lead] = 'Sign in to the provider\nLogin required'
        self.worker.watch()
        self.worker.active['wait_started'] -= 61
        # Changing terminal decorations is not progress through the native login gate.
        self.fake.screens[lead] += '\nClock 12:01'
        self.worker.watch()
        self.assertIsNone(self.worker.active)
        self.assertEqual(self.view()['run']['status'], 'asked')
        self.assertIn('Sign in', self.view()['run']['question'])
        self.assertEqual(self.fake.keys, [])
        self.assertEqual(len(self.fake.profiles), 1)

    def test_no_deadline_checkpoints_do_not_accumulate_while_native_gate_is_blocked(self):
        self.authorize(wait_seconds=3600)
        lead = self.worker.active['leader']
        self.fake.screens[lead] = 'Sign in to the provider'
        self.worker.active['started'] -= 1000
        self.worker.watch()
        self.worker.active['checkpoint_queued_at'] -= 1000
        self.worker.watch()
        self.assertEqual(sum(x['source']=='checkpoint' for x in self.worker.active['pending']),1)
        self.assertEqual(self.fake.sent,[])

    def test_paused_group_does_not_launch_pending_worker(self):
        self.worker.active['pause_requested'] = True
        work = Path(self.worker.active['dir'])
        orch.save(work/'requests'/'pending.json',{'agent':self.worker.active['leader'],'kind':'worker',
                  'body':{'provider':'qwen','role':'review','text':'pending independent review'}})
        self.worker.watch()
        self.assertEqual(len(self.fake.profiles),1)
        self.assertEqual(self.worker.active['consumed'],[])

    def test_empty_terminal_after_submit_is_a_bounded_external_dependency(self):
        self.authorize(wait_seconds=60)
        self.worker.watch()
        lead = self.worker.active['leader']
        self.worker.active['agents'][lead]['born'] -= 100
        self.fake.screens[lead] = ''
        self.worker.watch()
        self.assertEqual(self.worker.active['phase'],'permission')
        self.worker.active['wait_started'] -= 61
        self.worker.watch()
        self.assertIsNone(self.worker.active)
        self.assertEqual(self.view()['run']['status'],'asked')

    def test_resume_without_native_session_reads_previous_saved_materials(self):
        run = dict(self.run,resume_of=11,session='')
        work = Path(self.worker.active['dir'])
        prior = (self.folder/'.orchestra'/'pult-11').as_posix()
        brief = self.worker.brief(run,work,prior)
        self.assertIn(prior+'/progress.md',brief)
        self.assertIn('Заново явно подтверди',brief)

    def test_acl_failure_keeps_report_outbox_and_retries_with_backoff(self):
        original = self.worker.api
        def unavailable(method, path, *args, **kwargs):
            if path == self.endpoint() and method == 'GET':
                raise cli.PultError(404, 'access no longer granted')
            return original(method, path, *args, **kwargs)
        work = Path(self.worker.active['dir'])
        outbox = self.worker.root/'deferred-reports'/f"run-{self.run['id']}.json"
        with mock.patch.object(self.worker,'api',side_effect=unavailable):
            self.worker.stop('owned group finished')
            self.assertIsNone(self.worker.active)
            self.assertEqual(orch.read(self.worker.root/'active.json'), {})
            record = orch.read(outbox)
            self.assertEqual(record['attempts'], 1)
            self.assertEqual(record['status'], 'pending')
            self.assertTrue(orch.read(work/'coordinator.json')['group_stopped'])
            self.assertTrue(orch.read(work/'pending-events.json'))
            self.worker.retry_deferred()  # Not due: no extra calls or model work.
            self.assertEqual(orch.read(outbox)['attempts'], 1)
            record['retry_at'] = 0
            orch.save(outbox,record)
            self.worker.retry_deferred()
            record = orch.read(outbox)
            self.assertEqual(record['attempts'], 2)
            self.assertGreater(record['retry_at'], time.time()+110)
        record['retry_at'] = 0
        orch.save(outbox,record)
        self.worker.retry_deferred()
        self.assertEqual(orch.read(outbox)['status'],'delivered')
        self.assertEqual(self.view()['run']['status'],'stopped')
        self.assertIsNone(self.worker.active)
        self.assertEqual(self.fake.stopped,[self.fake.group])

    def test_live_group_cannot_be_detached_as_a_delivery_failure(self):
        with self.assertRaises(RuntimeError):
            self.worker.defer_final('not authorized')
        self.assertIsNotNone(self.worker.active)
        self.assertFalse((self.worker.root/'deferred-reports').exists())

    def test_operator_terminal_report_does_not_trap_local_ownership(self):
        self.api('POST',self.endpoint('report'),{'status':'done','result':'Operator final report'})
        self.worker.stop('later local shutdown')
        self.assertIsNone(self.worker.active)
        self.assertEqual(self.view()['run']['status'],'done')

    def test_explicit_unmetered_subscription_does_not_disable_other_budget_guards(self):
        self.authorize(unmetered_providers=['droid'])
        with mock.patch.object(orch.budget,'read_week',side_effect=orch.budget.BudgetError('quota unavailable')) as quota:
            self.worker.launch(dict(provider='droid',model='fixture',role='review'),'read only')
            self.assertEqual(quota.call_count,0)
            with self.assertRaises(orch.budget.BudgetError):
                self.worker.launch(dict(provider='kimi',model='fixture',role='research'),'read only')
        self.assertIn('расход неизвестен',self.worker.budget_note())


class Unit(unittest.TestCase):
    def test_claude_review_worker_receives_a_file_reference(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            worker = object.__new__(orch.OrchestraRunner)
            worker.cfg = {"workers": {"codex": {"provider": "codex"}},
                          "claude_acceptance": {"task": "INF-110", "requester": "artem"}}
            worker.active = {"run": {"task": "INF-110", "requested_by": "artem",
                                      "model": "claude-sonnet-5-5", "effort": "low"},
                             "dir": folder, "leader": "claude-agent",
                             "agents": {"claude-agent": {"provider": "cc"}}, "consumed": []}
            worker.launch = mock.Mock(return_value="codex-agent")
            worker.queue = mock.Mock()
            (root / "requests").mkdir()
            orch.save(root / "requests/1.json", {"kind": "worker", "agent": "claude-agent",
                      "body": {"provider": "codex", "role": "review", "text": "Проверь SHA."}})
            worker.requests()
            profile, pointer = worker.launch.call_args.args
            self.assertEqual(profile["role"], "review")
            self.assertEqual(pointer, f"Read the review assignment in {(root / 'worker-brief.md').as_posix()}.")
            self.assertIn("Проверь SHA.", (root / "worker-brief.md").read_text(encoding="utf-8"))
            worker.queue.assert_not_called()

    def test_claude_acceptance_uses_registered_participant_id(self):
        with tempfile.TemporaryDirectory() as folder:
            worker = object.__new__(orch.OrchestraRunner)
            worker.cfg = {"folders": {"lab": folder}, "max_agents": 2,
                          "claude_acceptance": {"task": "INF-110", "requester": "artem"}}
            worker.transport = FakeReeves()
            worker.authorization_for = mock.Mock(return_value={})
            worker.time_policy_for = mock.Mock(return_value={})
            worker.persist = mock.Mock()
            worker.brief = mock.Mock(return_value="A/B")
            worker.report = mock.Mock()
            worker.launch = mock.Mock()
            request = {"id": 40, "task": "INF-110", "project": "lab", "requested_by": "artem",
                       "model": "claude-sonnet-5-5", "effort": "low"}
            worker.start(request)
            profile, _ = worker.launch.call_args.args
            self.assertEqual((profile["participant_id"], profile["provider"], profile["effort"]),
                             ("claude", "cc", "low"))
            self.assertFalse(worker.claude_acceptance(dict(request, requested_by="other")))
            self.assertFalse(worker.claude_acceptance(dict(request, task="INF-111")))

    def test_operator_time_policy_requires_requester_and_source_and_copies_only_time(self):
        worker = orch.OrchestraRunner.__new__(orch.OrchestraRunner)
        run = dict(id=999999, task='FUTURE-1', requested_by='artem', minutes=120)
        policy = dict(mode='no_deadline', requester='artem', authorization='Explicit choice', source='fixture',
                      max_agents=6, unattended_providers=['codex'], unmetered_providers=['droid'])
        worker.cfg = {'time_policy':policy}
        effective = worker.time_policy_for(run, {})
        self.assertEqual(set(effective), {'mode','requester','authorization','source','origin'})
        self.assertEqual(effective['origin'], 'operator')
        for change in ({'requester':'other'}, {'authorization':''}, {'source':' '}, {'mode':'unknown'}):
            worker.cfg['time_policy'] = dict(policy, **change)
            self.assertEqual(worker.time_policy_for(run, {}), {'mode':'selected_minutes','minutes':120})
        worker.cfg['time_policy'] = policy
        self.assertEqual(worker.time_policy_for(dict(run, requested_by='other'), {}),
                         {'mode':'selected_minutes','minutes':120})

    def test_send_preserves_unicode_via_stdin_and_uses_guarded_native_api(self):
        transport = orch.Reeves({'reeves': ['node', 'fixture-cli.js']})
        text = 'Read the file. Кириллица "quoted"\n$(literal) `literal`'
        done = mock.Mock(returncode=0, stdout='{"sent":true}', stderr='')
        with mock.patch.object(orch.subprocess, 'run', return_value=done) as call:
            transport.send('a'*8+'-'+'a'*4+'-'+'a'*4+'-'+'a'*4+'-'+'a'*12, text)
        self.assertEqual(call.call_count, 1)
        args, options = call.call_args
        self.assertTrue(args[0][1].endswith('pult_reeves_send.cjs'))
        self.assertNotIn(text, args[0])
        self.assertEqual(json.loads(options['input'])['text'], text)
        self.assertEqual(options['timeout'], 35)

    def test_unconfirmed_native_send_is_not_replayed_or_reported_successful(self):
        transport = orch.Reeves({'reeves': ['node', 'fixture-cli.js']})
        done = mock.Mock(returncode=0, stdout='{"sent":false,"reason":"composer_dirty"}', stderr='')
        with mock.patch.object(orch.subprocess, 'run', return_value=done) as call:
            with self.assertRaisesRegex(RuntimeError, 'composer_dirty'):
                transport.send('a'*36, 'A concrete task')
        self.assertEqual(call.call_count, 1)

    def test_failed_quota_boundary_is_saved_without_resetting_baseline(self):
        sample = {'codex/fixture/week': {'provider': 'codex', 'account': 'codex/fixture',
                  'label': 'week', 'used': 20, 'reset': time.time()+604800, 'window_minutes': 10080}}
        previous = orch.budget.observe_share(None, sample, 5, 80)
        previous['checked_at'] -= 61
        corrected = json.loads(json.dumps(sample))
        corrected['codex/fixture/week']['used'] = 19
        worker = orch.OrchestraRunner.__new__(orch.OrchestraRunner)
        worker.cfg = {'enforce_weekly_budget': True, 'budget_policy': 'weekly_share_v1'}
        worker.active = {'run': {'budget': 5, 'ceiling': 80},
                         'agents': {'leader': {'provider': 'codex'}}, 'budget_share': previous}
        worker.persist = mock.Mock()
        with mock.patch.object(orch.budget, 'read_share', return_value=corrected):
            with self.assertRaisesRegex(orch.budget.BudgetError, 'пересчитано'):
                worker.check_budget()
        self.assertIs(worker.active['budget_share'], previous)
        self.assertEqual(previous['windows']['codex/fixture/week']['start'], 20)
        self.assertEqual(worker.active['budget_failed_observation']['samples'], corrected)
        self.assertIn('пересчитано', worker.active['budget_failed_observation']['error'])
        worker.persist.assert_called_once()

    def test_provider_does_not_inherit_parent_session_identity(self):
        result = mock.Mock(returncode=0, stdout='[]', stderr='')
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID":"parent-thread", "PULT_SESSION":"parent-session"}), \
                mock.patch.object(orch.subprocess, "run", return_value=result) as call:
            self.assertEqual(orch.Reeves({"reeves":["node","fixture"]}).call("agents","--json"),[])
            env = call.call_args.kwargs["env"]
            self.assertNotIn("CODEX_THREAD_ID",env)
            self.assertNotIn("PULT_SESSION",env)

    def test_native_gates_are_not_idle_prompts(self):
        self.assertEqual(orch.screen_state("Would you like to run this command?\n› Yes, allow once"), "permission")
        self.assertEqual(orch.screen_state("› \n• Working (3s • esc to interrupt)"), "working")
        self.assertEqual(orch.screen_state("› Find and fix a bug\n100% context left"), "ready")
        self.assertEqual(orch.screen_state("╭────────────────\n│ > Enter a message\n╰────────────────"), "ready")
        self.assertEqual(orch.screen_state("🌘 · Tip: ask Kimi to schedule tasks\n╭────────╮\n│ >      │\n╰────────╯"), "working")

    def test_common_token_shapes_are_redacted(self):
        self.assertNotIn("sk-", orch.clean("key sk-" + "a" * 30))
        with mock.patch.object(orch, "PRIVATE_VALUES", {"opaque-pult-secret"}):
            self.assertEqual(orch.clean("opaque-pult-secret"), "[REDACTED]")


if __name__ == "__main__":
    unittest.main()
