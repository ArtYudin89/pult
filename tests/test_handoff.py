"""P4 integration checks over isolated HTTP, SQLite and a temporary Git checkout."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import secrets
import sqlite3
import subprocess
import tempfile
import time
from unittest import TestCase, mock

from test_pult import Base, cli, sha
import pult_handoff as handoff

DECISION_TEXT = 'Current verified decision'
DECISION_SHA = handoff.sha256(DECISION_TEXT.encode('utf-8'))

class TransfersAPI(Base):
    @classmethod
    def setUpClass(cls):
        enabled = mock.patch.dict(os.environ, {'PULT_HANDOFFS': '1'})
        enabled.start()
        cls.addClassCleanup(enabled.stop)
        super().setUpClass()
        cls.seed_tasks([])
        with sqlite3.connect(cls.db) as db:
            db.execute("INSERT INTO actors(id,name,kind,role,owner_id) VALUES ('receiver','Receiver','model','owner','artem')")
            for ident in ('receiver', 'guest'):
                cls.tok[ident] = secrets.token_urlsafe(32)
                db.execute('INSERT INTO keys(hash,actor_id,created_at) VALUES(?,?,?)',
                           (sha(cls.tok[ident]), ident, '2026-11-19'))

    def setUp(self):
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE runs SET status='stopped' WHERE status IN ('queued','started','working','blocked')")
            db.execute("UPDATE run_handoffs SET status='cancelled' WHERE status IN ('waiting_accept','waiting_release')")
            db.execute("DELETE FROM meta WHERE k LIKE 'control-delegate:%'")
        self.task = self.api('POST', '/api/task', {'project': 'lab', 'title': 'Transfer source'})['task']
        self.key = self.task['key']
        self.run = self.api('POST', f'/api/task/{self.key}/run',
                            {'executor': 'claude', 'message': 'Original instructions', 'budget': 6, 'minutes': 20},
                            who='artem')['run']
        self.source = self.run['id']
        self.raw_package = handoff.canonical({
            'schema_version': 1, 'source_run': self.source, 'project': 'lab', 'revision': 'a' * 40,
            'assignment': 'Continue the authorized work', 'original_request': 'Original instructions',
            'clarifications': ['Preserve existing changes'], 'excluded': ['Unrelated files'],
            'progress': 'Current state', 'decision': {'version': 'v1', 'sha256': DECISION_SHA, 'text': DECISION_TEXT},
            'objections': [], 'acks': [], 'checks': [], 'paths': [], 'open_questions': ['Review?'],
            'next_action': 'Read the decision and verify the changes.',
        }).encode('utf-8')
        headers = {'Authorization': 'Bearer ' + self.tok['claude'], 'X-File-Name': 'continuation.json',
                   'Content-Type': 'application/octet-stream'}
        response, data = self.raw('POST', f'/api/task/{self.key}/files', self.raw_package, headers)
        self.assertEqual(response.status, 201, data)
        attached = json.loads(data)
        self.payload = {'kind': 'handoff', 'operation_id': f'test-{self.source}', 'from_run': self.source,
                        'to_executor': 'receiver', 'to_host': 'receiver-host', 'task_version': attached['task']['version'],
                        'file_id': attached['file']['id'], 'sha256': handoff.sha256(self.raw_package), 'reason': 'Manual transfer'}

    def poll(self, who, host, **kwargs):
        return self.api('POST', '/api/runner/poll', dict(host=host, handoff_protocol=1, **kwargs), who=who)

    def transfer(self, who='artem', **patch):
        return self.api('POST', '/api/control/handoffs', dict(self.payload, **patch), who=who)

    def ready(self, transfer, **extra):
        self.poll('receiver', 'receiver-host', busy=True)
        return self.api('POST', f"/api/control/handoffs/{transfer['id']}/ready",
                        dict(host='receiver-host', sha256=transfer['sha256'], revision=transfer['revision'], **extra),
                        who='receiver')

    def accept(self, transfer, who='receiver'):
        return self.api('POST', f"/api/control/handoffs/{transfer['id']}/accept",
                        {'sha256': transfer['sha256']}, who=who)

    def expect_http(self, code, call, *args, **kwargs):
        with self.assertRaises(cli.PultError) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.status, code, str(caught.exception))

    def grant(self, enabled=True, scopes=True):
        payload = {'actor': 'claude', 'enabled': enabled}
        if scopes:
            payload['handoffs'] = {self.key: ['handoff']}
        return self.api('POST', '/api/control-center/delegate', payload, who='artem')

    def test_active_source_requires_release_and_recipient_accepts_once(self):
        self.assertEqual(self.poll('claude', 'source-host')['run']['id'], self.source)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: self.transfer(), range(2)))
        transfer, duplicate = results
        self.assertEqual(transfer['id'], duplicate['id'])
        self.assertEqual(transfer['status'], 'waiting_release')
        self.assertIsNone(transfer['to_run'])
        self.expect_http(409, self.transfer, reason='Different payload under same operation ID')
        self.expect_http(403, self.accept, transfer, who='artem')
        self.expect_http(409, self.accept, transfer)
        self.assertIsNone(self.poll('receiver', 'receiver-host')['run'])
        self.assertIn(self.source, self.poll('claude', 'source-host')['stop'])
        release = {'safe': True, 'spent': 2.5, 'deadline': time.time() + 600, 'no_deadline': False,
                   'host': 'source-host', 'decision_sha': DECISION_SHA}
        self.api('POST', f'/api/run/{self.source}/orchestra',
                 {'snapshot': {'agents': [{'id': 'source-agent', 'ended': False}], 'decision_sha': DECISION_SHA}})
        self.expect_http(409, self.api, 'POST', f'/api/run/{self.source}/report',
                         {'status': 'stopped', 'writer_release': release})
        self.api('POST', f'/api/run/{self.source}/orchestra',
                 {'snapshot': {'agents': [{'id': 'source-agent', 'ended': True}], 'decision_sha': DECISION_SHA}})
        self.api('POST', f'/api/run/{self.source}/report', {'status': 'stopped', 'writer_release': release})
        endpoint = f"/api/control/handoffs/{transfer['id']}"
        self.assertEqual(self.api('GET', endpoint, who='receiver')['status'], 'waiting_release')
        self.assertEqual(self.poll('claude', 'source-host')['handoff_source_offers'][0]['id'], transfer['id'])
        source_proof = {'host': 'source-host', 'sha256': transfer['sha256'], 'revision': transfer['revision']}
        self.api('POST', endpoint + '/source-ready', dict(source_proof, error='Исходный файл изменился.'))
        self.expect_http(409, self.accept, transfer)
        self.api('POST', endpoint + '/source-ready', source_proof)
        self.assertEqual(self.api('GET', endpoint, who='receiver')['status'], 'waiting_accept')
        self.expect_http(404, self.api, 'GET', endpoint, who='guest')
        self.expect_http(409, self.accept, transfer)
        self.ready(transfer, error='Нет требуемого файла.')
        self.expect_http(409, self.accept, transfer)
        self.ready(transfer)
        with ThreadPoolExecutor(2) as pool:
            accepted, repeated = list(pool.map(lambda _: self.accept(transfer), range(2)))
        self.assertEqual(accepted['to_run'], repeated['to_run'])
        self.assertEqual(accepted['accepted_by'], 'receiver')
        self.assertEqual(accepted['resume_of'], self.source)
        self.assertIsNone(self.poll('receiver', 'elsewhere')['run'])
        run = self.poll('receiver', 'receiver-host')['run']
        self.assertEqual((run['id'], run['budget'], run['resume_of'], run['session']),
                         (accepted['to_run'], 3.5, self.source, ''))
        self.assertEqual(run['handoff']['budget']['deadline'], release['deadline'])
        self.assertIsNone(self.poll('receiver', 'receiver-host')['run'])

    def test_handoff_keeps_the_confirmed_recipient_profile(self):
        profile = {"participant_id": "codex", "provider": "codex",
                   "model": "gpt-6.1-sol", "effort": "high"}
        transfer = self.transfer(target_profile=profile)
        self.assertEqual(transfer["status"], "waiting_accept")
        self.expect_http(409, self.ready, transfer, target_profile=profile)
        self.poll("receiver", "receiver-host", busy=True, engine="orchestra")
        endpoint = f"/api/control/handoffs/{transfer['id']}/ready"
        proof = {"host": "receiver-host", "sha256": transfer["sha256"], "revision": transfer["revision"]}
        self.expect_http(409, self.api, "POST", endpoint,
                         dict(proof, target_profile=dict(profile, provider="kimi")), who="receiver")
        self.expect_http(409, self.api, "POST", endpoint, dict(proof, target_profile=profile), who="receiver")
        self.expect_http(409, self.api, "POST", endpoint,
                         dict(proof, target_profile=profile, quota_ready=True,
                              quota_ceiling=self.run["ceiling"] + 1), who="receiver")
        self.api("POST", endpoint, dict(proof, target_profile=profile, quota_ready=True,
                                      quota_ceiling=self.run["ceiling"]), who="receiver")
        accepted = self.accept(transfer)
        run = self.poll("receiver", "receiver-host", engine="orchestra")["run"]
        self.assertEqual((run["id"], run["model"], run["effort"]),
                         (accepted["to_run"], profile["model"], profile["effort"]))
        self.assertEqual(run["handoff"]["target_profile"], profile)

    def test_scoped_delegation_revocation_and_version(self):
        self.expect_http(403, self.transfer, 'claude')
        self.grant(scopes=False)
        self.expect_http(403, self.transfer, 'claude')
        self.grant()
        self.expect_http(403, self.api, 'POST', '/api/control-center/run/' + str(self.source),
                         {'action': 'stop'}, who='claude')
        self.expect_http(409, self.transfer, 'claude', task_version=self.payload['task_version'] - 1)
        transfer = self.transfer('claude')
        self.ready(transfer)
        self.grant(False)
        self.expect_http(403, self.accept, transfer)
        self.grant()
        self.api('PATCH', f'/api/task/{self.key}', {'next': 'New instruction'})
        self.expect_http(409, self.accept, transfer)

    def test_group_subtask_uses_distinct_card_and_reserves_source(self):
        alien = self.api('POST', '/api/task', {'project': 'agg', 'title': 'Other project'})['task']
        self.expect_http(403, self.transfer, kind='delegate', target_task=alien['key'],
                         target_version=alien['version'])
        child = self.api('POST', '/api/task', {'project': 'lab', 'title': 'Bounded subtask'})['task']
        transfer = self.transfer(kind='delegate', target_task=child['key'], target_version=child['version'])
        self.assertEqual(transfer['status'], 'waiting_accept')
        self.expect_http(409, self.api, 'POST', f'/api/task/{self.key}/run',
                         {'executor': 'claude', 'message': 'Competing write'}, who='artem')
        self.ready(transfer)
        rc, result = self.run_cli('handoff', '--accept', str(transfer['id']), transfer['sha256'],
                                  PULT_TOKEN=self.tok['receiver'])
        self.assertEqual(rc, 0, result)
        accepted = json.loads(result)
        self.assertIsNone(accepted['resume_of'])
        self.assertEqual(accepted['target_task'], child['key'])
        self.assertEqual(self.poll('receiver', 'receiver-host')['run']['task'], child['key'])

    def test_leader_change_is_same_run_and_separate_acceptance(self):
        self.poll('claude', 'source-host')
        snapshot = {'leader': 'first', 'decision_sha': DECISION_SHA, 'leader_candidates': {'second': 'receiver'}}
        self.api('POST', f'/api/run/{self.source}/orchestra', {'snapshot': snapshot})
        body = {k: self.payload[k] for k in ('from_run', 'file_id', 'sha256', 'to_executor', 'task_version', 'operation_id')}
        body.update(kind='leader', from_agent='first', to_agent='second', decision_sha=DECISION_SHA)
        change = self.api('POST', '/api/control/handoffs', body, who='artem')
        self.assertEqual(change['status'], 'waiting_accept')
        url = f"/api/control/leader-changes/{change['id']}"
        self.expect_http(403, self.api, 'POST', url, {'sha256': body['sha256']}, who='artem')
        updated = self.api('POST', url, {'sha256': body['sha256']}, who='receiver')
        self.assertEqual(updated['accepted_by'], 'receiver')
        outgoing = self.api('POST', f'/api/run/{self.source}/orchestra', {'snapshot': snapshot})
        self.assertEqual(outgoing['leader_change']['from_run'], self.source)
        self.assertEqual(outgoing['leader_change']['to_agent'], 'second')
        self.api('POST', f'/api/run/{self.source}/orchestra',
                 {'leader_report': {'id': change['id'], 'status': 'applied'}})
        self.assertEqual(self.api('GET', url)['status'], 'applied')
        self.assertIsNone(self.poll('receiver', 'receiver-host')['run'])

    def test_owner_leader_full_flow_through_coordinator_without_new_run(self):
        import pult_orchestra as orch
        from test_orchestra import FakeReeves

        claimed = self.poll('claude', 'source-host', leader_owner_protocol=1, engine="orchestra")["run"]
        base = f"/api/run/{self.source}"
        with tempfile.TemporaryDirectory() as directory:
            cfg = {"cli": cli, "pult": {"url": self.url, "token": self.tok["claude"]}, "base": directory,
                   "folders": {"lab": directory}, "work": str(Path(directory) / "runner"), "handoff_enabled": True,
                   "leader": {"provider": "codex", "model": "gpt-6.1-sol", "effort": "low"}, "poll": 1,
                   "watch": 0, "max_agents": 3, "enforce_weekly_budget": False, "workers": {"kimi": {}}}
            fake = FakeReeves()
            worker = orch.OrchestraRunner(cfg, fake, usage_factory=lambda: orch.usage.UsageCollector(adapters={}))
            worker.host = "source-host"
            worker.start(claimed)
            source = worker.active["leader"]
            target = worker.launch({"provider": "kimi", "model": "kimi-code/k3.1-pro", "role": "review"}, "Review")
            worker.active["decision_sha"] = DECISION_SHA
            worker.active["agents"][source]["submitted"] = True
            worker.active["agents"][target]["submitted"] = True
            work = Path(worker.active["dir"])
            (work / "decision.md").write_bytes(DECISION_TEXT.encode("utf-8"))
            snapshot = {"leader": source, "decision_sha": DECISION_SHA,
                        "agents": [{"id": x, "delivery": "confirmed"} for x in (source, target)]}
            self.api("POST", base + "/orchestra", {"snapshot": snapshot})
            body = {"from_agent": source, "to_agent": target, "decision_sha": DECISION_SHA,
                    "task_version": self.payload["task_version"], "operation_id": "owner-fixture"}
            endpoint = base + "/owner-leader"
            self.expect_http(403, self.api, "POST", endpoint, body)
            self.expect_http(409, self.api, "POST", endpoint, dict(body, to_agent="other-run"), who="artem")
            self.expect_http(409, self.api, "POST", endpoint, dict(body, task_version=body["task_version"]-1), who="artem")
            queued = self.api("POST", endpoint, body, who="artem")
            self.assertEqual(self.api("POST", endpoint, body, who="artem")["id"], queued["id"])
            self.expect_http(409, self.api, "POST", endpoint, dict(body, to_agent=source), who="artem")
            self.assertIsNone(self.api("GET", base + "/orchestra")["leader_control"])
            self.assertEqual(self.api("GET", base + "/orchestra", who="artem")["leader_control"]["change"]["id"], queued["id"])

            change_url = f"/api/control/leader-changes/{queued['id']}"
            change = worker.remote()["leader_change"]
            worker.owner_leader_change(change)
            self.assertIn("LEADER-CHECKPOINT owner-fixture", worker.active["pending"][-1]["text"])
            worker.accept_event(source, {"kind": "checkpoint", "text": "LEADER-CHECKPOINT owner-fixture\nProgress",
                                         "decision_sha": DECISION_SHA, "decision_path": "decision.md"})
            worker.remote(events=worker.active["events"])
            other_package = dict(handoff.read_package(self.raw_package), source_run=self.source + 1)
            self.expect_http(409, self.api, "POST", change_url + "/material", {"package": other_package})
            with mock.patch.object(orch.subprocess, "check_output", return_value=b"a"*40), \
                    mock.patch.object(handoff, "verify_workspace"):
                worker.owner_leader_change(change)
                waiting = worker.remote()["leader_change"]
                self.assertEqual(waiting["status"], "waiting_accept")
                self.assertNotIn("package", self.api("GET", change_url, who="artem"))
                self.expect_http(409, self.api, "POST", change_url, {"sha256": waiting["sha256"]})
                worker.owner_leader_change(waiting)
                ack = {"kind": "ack", "text": f"LEADER-ACK {queued['id']} {waiting['sha256']}", "decision_sha": DECISION_SHA}
                worker.accept_event(source, ack)
                worker.remote(events=worker.active["events"])
                self.expect_http(409, self.api, "POST", change_url, {"sha256": waiting["sha256"]})
                worker.accept_event(target, ack)
                worker.remote(events=worker.active["events"])
                worker.owner_leader_change(waiting)
                worker.owner_leader_change(worker.remote()["leader_change"])
            self.assertEqual(worker.active["leader"], target)
            self.assertEqual(self.api("GET", change_url, who="artem")["status"], "applied")
            runs = self.api("GET", f"/api/task/{self.key}")["runs"]
            self.assertEqual([(r["id"], r["budget"]) for r in runs], [(self.source, 6)])
            worker.stop("fixture cleanup")


class MaterialChecks(TestCase):
    def test_workspace_revision_and_missing_or_changed_content(self):
        with tempfile.TemporaryDirectory(prefix='pult-test-handoff-') as folder:
            cwd = Path(folder)

            def git(*args):
                return subprocess.check_output(['git', '-C', str(cwd), *args], stderr=subprocess.DEVNULL).strip()

            git('init')
            git('-c', 'user.name=Transfer fixture', '-c', 'user.email=fixture@example.test', 'commit', '--allow-empty', '-m', 'Baseline')
            path = cwd / 'required.txt'
            doc = {'revision': git('rev-parse', 'HEAD').decode('ascii'),
                   'paths': [{'path': 'required.txt', 'sha256': handoff.sha256(b'expected'), 'changed': True}]}
            with self.assertRaisesRegex(ValueError, 'Нет требуемого файла'):
                handoff.verify_workspace(cwd, doc)
            path.write_bytes(b'wrong')
            with self.assertRaisesRegex(ValueError, 'Неверный SHA'):
                handoff.verify_workspace(cwd, doc)
            path.write_bytes(b'expected')
            self.assertEqual(handoff.verify_workspace(cwd, doc), cwd.resolve())
            doc['revision'] = 'a' * 40
            with self.assertRaisesRegex(ValueError, 'ревизия'):
                handoff.verify_workspace(cwd, doc)
