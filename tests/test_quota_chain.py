import unittest

import pult_budget as budget
from pult_quota_handoff import proposal, target_from_control, REQUIRED


def window(provider, used, reset=2000):
    return {provider: {"provider": provider, "account": provider, "used": used, "reset": reset,
                       "window_minutes": budget.WEEK_MINUTES, "label": "Week"}}


class QuotaChain(unittest.TestCase):
    def exhausted(self, limit=12):
        initial = budget.observe_share(None, window("a", 94), limit, 100, now=1000)
        with self.assertRaises(budget.BudgetError) as caught:
            budget.observe_share(initial, window("a", 100), limit, 100, now=1010)
        return caught.exception

    def test_exhaustion_carries_a_spend_through_new_provider_and_restart(self):
        failure = self.exhausted()
        self.assertEqual((failure.code, failure.provider), ("provider_exhausted", "a"))
        self.assertEqual(failure.observation["spent"], 6)
        successor = budget.carry_exhausted_source(failure.observation, "a", window("b", 30),
                                                  12, 100, now=1020)
        self.assertEqual(successor["spent"], 6)
        self.assertEqual(successor["archived_accounts"], {"a": {"provider": "a", "spent": 6}})
        halfway = budget.observe_share(successor, window("b", 34), 12, 100, now=1030)
        self.assertEqual(halfway["spent"], 10)
        with self.assertRaises(budget.BudgetError) as caught:
            budget.observe_share(halfway, window("b", 36), 12, 100, now=1040)
        self.assertEqual(caught.exception.code, "task_budget_exhausted")
        self.assertEqual(caught.exception.observation["spent"], 12)

    def test_an_arbitrary_ceiling_or_empty_common_budget_does_not_authorize_a_transition(self):
        initial = budget.observe_share(None, window("a", 94), 12, 99, now=1000)
        with self.assertRaises(budget.BudgetError) as caught:
            budget.observe_share(initial, window("a", 99), 12, 99, now=1010)
        self.assertEqual(caught.exception.code, "source_ceiling")
        self.assertEqual(self.exhausted(limit=6).code, "task_budget_exhausted")

    def test_replacement_cannot_reopen_archived_provider_or_reset_expired_window(self):
        failure = self.exhausted()
        successor = budget.carry_exhausted_source(failure.observation, "a", window("b", 30),
                                                  12, 100, now=1020)
        with self.assertRaises(budget.BudgetError) as caught:
            budget.observe_share(successor, {**window("a", 0), **window("b", 31)}, 12, 100, now=1030)
        self.assertEqual(caught.exception.code, "source_changed")

    def test_prepared_handoff_is_scoped_and_retries_choose_the_same_operation(self):
        failure = self.exhausted()
        run = {"id": 15, "resume_of": None, "budget": 12, "ceiling": 100}
        grant = {"enabled": True, "from_run": 15, "source_provider": "a", "target_provider": "b",
                 "to_executor": "recipient", "to_host": "pc", "participant_id": "participant",
                 "model": "model-b", "effort": "high",
                 "task_version": 4, "file_id": 12, "decision_sha": "a" * 64, "sha256": "b" * 64}
        stop = {"code": failure.code, "provider": failure.provider, "observation": failure.observation}
        release = {"safe": True, "spent": 6, "decision_sha": "a" * 64, "deadline": 1250}
        rows = [{"executor": "recipient", "host": "pc", "online": True, "observed_at": 1020,
                 "participants": [{"provider": "b", "participant_id": "participant",
                                   "availability": "enabled", "projects": ["demo"],
                                   "components": {name: {"status": "reported_verified", "valid_until": 1250}
                                                  for name in REQUIRED}}]}]
        target = target_from_control(rows, grant, "demo", 1025)
        self.assertEqual(target, "b")
        args = (run, grant, stop, release, target)
        proposal_a = proposal(*args, now=1030)
        self.assertEqual(proposal_a, proposal(*args, now=1031))
        self.assertEqual(proposal_a["from_run"], 15)
        self.assertEqual(proposal_a["to_executor"], "recipient")
        self.assertEqual(proposal_a["target_profile"]["model"], "model-b")
        self.assertNotIn("budget", proposal_a)
        self.assertIsNone(target_from_control(rows, grant, "different", 1025))
        self.assertIsNone(proposal(run, grant, dict(stop, code="human_stop"), release, target, now=1031))
        self.assertIsNone(proposal(dict(run, resume_of=14), grant, stop, release, target, now=1031))
        self.assertIsNone(proposal(run, grant, stop, dict(release, safe=False), target, now=1031))
        with self.assertRaises(budget.BudgetError) as caught:
            budget.carry_exhausted_source(failure.observation, "a", window("b", 30, reset=4000),
                                         12, 100, now=3000)
        self.assertEqual(caught.exception.code, "source_changed")
