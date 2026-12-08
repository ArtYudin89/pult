"""Confirm quota intent retries use the same P4 id after a coordinator restart."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

import pult
import pult_participants
from pult_quota_handoff import REQUIRED
from pult_orchestra import OrchestraRunner, read, save


class QuotaHandoffOutbox(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        setup = self.root / "quota-handoffs"
        setup.mkdir()
        self.record = setup / "run-10.json"
        self.request = {"kind": "handoff", "operation_id": "quota-test", "from_run": 10}
        self.grant = {"enabled": True, "from_run": 10}
        save(self.record, {"status": "pending", "body": self.request, "grant": self.grant,
                           "scope": {"task": "INF-1", "id": 10, "requested_by": "owner"},
                           "expires_at": time.time() + 90})

    def worker(self, grant=None):
        worker = object.__new__(OrchestraRunner)
        worker.root = self.root
        worker.cli = pult
        worker.api = Mock()
        worker.cfg = {"auto_quota_handoff": True, "handoff_enabled": True,
                      "task_authorizations": {"INF-1": {"requester": "owner", "run_ids": [10],
                          "authorization": "owner release grant", "source": "example scope",
                          "quota_handoff": self.grant if grant is None else grant}}}
        return worker

    def test_network_loss_and_restart_use_exact_same_operation(self):
        first = self.worker()
        first.api.side_effect = pult.PultError(0, "temporary failure")
        first.send_quota_handoff()
        first.api.assert_called_once_with("POST", "/api/control/handoffs", self.request, timeout=8)
        self.assertEqual(read(self.record)["status"], "pending")
        recovered = self.worker()
        recovered.api.return_value = {"id": 83, "operation_id": "quota-test", "status": "waiting_release"}
        recovered.send_quota_handoff()
        recovered.send_quota_handoff()
        recovered.api.assert_called_once_with("POST", "/api/control/handoffs", self.request, timeout=8)
        self.assertEqual(read(self.record)["handoff_id"], 83)

    def test_revoked_scope_or_disabled_switch_never_posts(self):
        disabled = self.worker()
        disabled.cfg["auto_quota_handoff"] = False
        disabled.send_quota_handoff()
        disabled.api.assert_not_called()
        revoked = self.worker(grant={})
        revoked.send_quota_handoff()
        revoked.api.assert_not_called()
        self.assertEqual(read(self.record)["status"], "revoked")

    def test_pinned_recipient_needs_current_scope_and_enforced_budget(self):
        worker = self.worker()
        worker.cfg.update(leader={"provider": "kimi", "model": "kimi-code/k3.1-pro"},
                          enforce_weekly_budget=True, budget_policy="weekly_share_v1")
        worker.transport = Mock()
        worker.transport.supports.return_value = True
        row = {"participant_id": "codex", "availability": "enabled", "projects": ["lab"],
               "components": {name: {"status": "verified"} for name in REQUIRED}}
        worker.participant_report = Mock(return_value={"participants": [row]})
        contract = {"project": "lab", "target_profile": {"participant_id": "codex",
                    "provider": "codex", "model": "gpt-6.1-sol", "effort": "high"}}
        registry = pult_participants.Registry()
        self.assertEqual(worker.handoff_target_profile(registry, contract)["provider"], "codex")
        with self.assertRaises(ValueError):
            worker.handoff_target_profile(registry, dict(contract, project="other"))
        worker.cfg["enforce_weekly_budget"] = False
        with self.assertRaises(ValueError):
            worker.handoff_target_profile(registry, contract)
