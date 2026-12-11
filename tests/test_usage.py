"""Provider-contract checks with synthetic observations, no accounts or model calls."""
from concurrent.futures import Future
from copy import deepcopy
import json
from pathlib import Path
from queue import Empty
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pult_usage as usage

NOW = 1_800_000_000


def codex_snapshot(used=52):
    bucket = {"primary": {"usedPercent": used, "windowDurationMins": 10080, "resetsAt": NOW + 5000},
              "secondary": None, "credits": {"balance": "0", "hasCredits": False, "unlimited": False}}
    return {"rateLimits": deepcopy(bucket), "rateLimitsByLimitId": {"codex": bucket}}


def kimi_snapshot(used=.2526):
    return {"code": 0, "data": {"kind": "ok", "quota": {"usages": {
        "limit5h": {"usedRatio": used, "resetAt": usage.stamp(NOW + 3600)},
        "monthTotal": {"usedRatio": .0303, "resetAt": usage.stamp(NOW + 30 * 86400)}},
        "extraUsage": {"balanceCents": 0}}}}


class Contracts(unittest.TestCase):
    def test_claude_stream_cache_uses_both_windows_for_the_same_pro_account(self):
        windows = {"five_hour": {"utilization": .31, "resetsAt": NOW + 3600},
                   "seven_day": {"utilization": .37, "resetsAt": NOW + 86400}}
        with TemporaryDirectory() as temp, mock.patch.object(usage, "claude_pro_identity") as identity:
            path = Path(temp) / "claude.json"
            self.assertEqual(usage.read_claude(path)["status"], "unavailable")
            identity.return_value = "fixture-owner"
            usage.cache_claude_windows(windows, usage.stamp(NOW), path)
            record = usage.read_claude(path, now=NOW + 1)
            self.assertEqual(record["status"], "ok")
            self.assertEqual(record["source_at"], usage.stamp(NOW))
            self.assertEqual([w["used"]["value"] for w in record["windows"]], [.31, .37])
            self.assertEqual(usage.read_claude(path, now=NOW + 3600)["status"], "unavailable")
            identity.return_value = "different-owner"
            self.assertEqual(usage.read_claude(path, now=NOW + 1)["status"], "unavailable")
            with self.assertRaises(usage.SourceError):
                usage.cache_claude_windows({"five_hour": windows["five_hour"]}, usage.stamp(NOW), path)

    def test_claude_usage_report_gives_every_window_without_a_model_request(self):
        now = 1_796_300_000  # 03.12.2026 ~15:53 MSK
        text = ("You are currently using your subscription to power your Claude Code usage\n\n"
                "Current session: 62% used · resets Dec 3, 7:09pm (Europe/Moscow)\n"
                "Current week (all models): 48% used · resets Dec 7, 10:59pm (Europe/Moscow)\n"
                "Current week (Sonnet only): 100% used · resets Jan 2, 9am (Europe/Moscow)\n\n"
                "Current month: 13% used · resets Jan 3, 9am (Europe/Moscow)\n\n"
                "What's contributing to your usage?\n  50%  Start fresh when you switch tasks\n")
        item = usage.normalize_claude_usage(text, now=now)
        self.assertEqual(item["status"], "exhausted")
        self.assertEqual([(w["id"], w["label"], w["window_minutes"]) for w in item["windows"]],
                         [("five_hour", "5 часов", 300), ("seven_day", "Неделя", 10080),
                          ("seven_day_sonnet", "Неделя · Sonnet", 10080), ("month", "Месяц", None)])
        self.assertEqual([w["remaining"]["value"] for w in item["windows"]], [38, 52, 0, 87])
        self.assertEqual([w["reset_at"] for w in item["windows"]],
                         ["2026-12-03T16:09:00+00:00", "2026-12-07T19:59:00+00:00", "2027-01-02T06:00:00+00:00",
                          "2027-01-03T06:00:00+00:00"])
        self.assertEqual(usage.normalize_claude_usage(
            "Current session: 0% used\n", now=now)["windows"][0]["reset_at"], None)
        with self.assertRaises(usage.SourceError):
            usage.normalize_claude_usage("Total cost: $0.00\n", now=now)

    def test_claude_collector_reads_the_report_and_falls_back_to_the_stream_cache(self):
        self.assertIs(usage.UsageCollector().adapters["claude"], usage.read_claude_live)
        report = mock.Mock(returncode=0, stdout="Current session: 10% used · resets 7:09pm\n".encode())
        with mock.patch.object(usage.subprocess, "run", return_value=report) as run:
            item = usage.read_claude_live(["claude"], now=NOW)
        self.assertEqual(item["source_kind"], "claude_cli_usage_command")
        self.assertNotIn("ANTHROPIC_API_KEY", run.call_args.kwargs["env"])
        cached = {"status": "ok", "windows": [{}]}
        with mock.patch.object(usage.subprocess, "run", side_effect=OSError), \
                mock.patch.object(usage, "read_claude", return_value=cached):
            self.assertIs(usage.read_claude_live(["claude"], now=NOW), cached)
        with mock.patch.object(usage.subprocess, "run", return_value=mock.Mock(returncode=1, stdout=b"")), \
                mock.patch.object(usage, "read_claude", return_value=usage.unknown("claude")):
            with self.assertRaisesRegex(usage.SourceError, "кодом 1"):
                usage.read_claude_live(["claude"], now=NOW)

    def test_claude_quota_uses_the_same_cli_resolver_as_the_gateway(self):
        with mock.patch.object(usage, "cli_command", return_value=["native-claude"]) as cli:
            self.assertEqual(usage.claude_usage_command()[:3], ["native-claude", "-p", "/usage"])
        cli.assert_called_once_with("cc")

    def test_derived_balances_do_not_invent_zero_or_full_at_float_boundaries(self):
        for normalize, make, maximum, almost_full in (
                (usage.normalize_codex, codex_snapshot, 100, 99.999999999),
                (usage.normalize_kimi, kimi_snapshot, 1, .999999999)):
            item = normalize(make(almost_full))
            self.assertGreater(item['windows'][0]['remaining']['value'], 0)
            self.assertEqual(item['status'], 'ok')
            item = normalize(make(5e-324))
            self.assertLess(item['windows'][0]['remaining']['value'], maximum)
            self.assertGreater(item['windows'][0]['used']['value'], 0)
            self.assertEqual(normalize(make(maximum))['windows'][0]['remaining']['value'], 0)
            self.assertEqual(normalize(make(0))['windows'][0]['remaining']['value'], maximum)

    def test_codex_deduplicates_and_preserves_missing_window_and_explicit_credit_zero(self):
        item = usage.normalize_codex(codex_snapshot(), usage.stamp(NOW))
        self.assertEqual(len(item["windows"]), 2)
        first, second = item["windows"]
        self.assertEqual((first["used"]["value"], first["remaining"]["value"], first["remaining"]["basis"]), (52, 48, "derived"))
        self.assertEqual(first["window_minutes"], 10080)
        self.assertEqual(first["reset_at"], usage.stamp(NOW + 5000))
        self.assertIsNone(second["used"])
        self.assertIsNone(second["remaining"])
        self.assertEqual(item["credits"][0]["balance"], 0)
        self.assertIsNone(item["session_usage"])

    def test_explicit_zero_is_distinct_from_unknown_and_full_usage_is_exhausted(self):
        self.assertEqual(usage.normalize_codex(codex_snapshot(0))["windows"][0]["used"]["value"], 0)
        self.assertEqual(usage.normalize_codex(codex_snapshot(100))["status"], "exhausted")
        item = usage.normalize_codex(codex_snapshot(None))
        self.assertIsNone(item["windows"][0]["remaining"])
        for invalid in (True, "52", float("nan"), -1, 101):
            self.assertIsNone(usage.normalize_codex(codex_snapshot(invalid))["windows"][0]["used"])

    def test_kimi_actual_official_envelope_preserves_omissions_and_ignores_money_defaults(self):
        item = usage.normalize_kimi(kimi_snapshot(), usage.stamp(NOW))
        five, week, month, code = item["windows"]
        self.assertEqual(five["remaining"], {"value": .7474, "unit": "ratio", "basis": "derived"})
        self.assertEqual(five["reset_at"], usage.stamp(NOW + 3600))
        self.assertIsNone(week["remaining"])
        self.assertIsNone(code["used"])
        self.assertIsNone(item["credits"])
        self.assertIsNone(month["window_minutes"])
        self.assertEqual(usage.normalize_kimi(kimi_snapshot(0))["windows"][0]["used"]["value"], 0)

    def test_historical_rollout_stays_historical_without_task_token_attribution(self):
        event = {"timestamp": usage.stamp(NOW - 500), "payload": {
            "rate_limits": {"primary": {"used_percent": 31, "window_minutes": 300, "resets_at": NOW + 20}},
            "info": {"total_token_usage": {"input_tokens": 99999}}}}
        item = usage.normalize_rollout(event)
        self.assertEqual(item["status"], "stale")
        self.assertTrue(item["stale"])
        self.assertEqual(item["source_at"], event["timestamp"])
        self.assertIsNone(item["session_usage"])

    def test_qwen_402_only_proves_exhaustion_and_optional_reset(self):
        item = usage.qwen_exhaustion({"status": 402, "code": "insufficient_quota", "quota": {"reset_at": NOW + 50}})
        self.assertEqual(item["status"], "exhausted")
        self.assertIsNone(item["windows"][0]["remaining"])
        self.assertEqual(item["windows"][0]["reset_at"], usage.stamp(NOW + 50))
        with self.assertRaises(usage.SourceError):
            usage.qwen_exhaustion({"status": 401})

    def test_malformed_inputs_do_not_default_to_valid_zero(self):
        for raw in ({}, None, {"rateLimitsByLimitId": {"codex": "bad"}}):
            with self.assertRaises(usage.SourceError):
                usage.normalize_codex(raw)
        for raw in ({}, {"code": 0, "data": {"kind": "ok", "quota": {}}}):
            with self.assertRaises(usage.SourceError):
                usage.normalize_kimi(raw)


class Scheduling(unittest.TestCase):
    def collector(self, adapters=None):
        self.now = NOW
        obj = usage.UsageCollector(adapters=adapters or {}, clock=lambda: self.now)
        self.addCleanup(obj.close)
        return obj

    def test_single_flight_throttle_and_independent_provider_completion(self):
        obj = self.collector({"codex": lambda: usage.normalize_codex(codex_snapshot(), usage.stamp(NOW))})
        self.assertEqual(obj.start(), "Чтение лимитов начато.")
        original = obj.pending["codex"]
        self.assertEqual(obj.start(manual=True), "Сбор уже выполняется.")
        original.result(timeout=2)
        obj.snapshot()
        self.assertIn("60 с", obj.start(manual=True))
        self.now += 61
        self.assertIn("239 с", obj.start())
        self.assertEqual(obj.start(manual=True), "Чтение лимитов начато.")
        obj.pending["codex"].result(timeout=2)

    def test_failure_keeps_original_timestamp_stale_and_does_not_leak_exception(self):
        obj = self.collector()
        obj.records["codex"] = usage.normalize_codex(codex_snapshot(), usage.stamp(NOW - 20))
        bad, good = Future(), Future()
        bad.set_exception(RuntimeError("bearer SECRET-EXCEPTION"))
        good.set_result(usage.normalize_kimi(kimi_snapshot(), usage.stamp(NOW)))
        obj.last_attempt = NOW
        obj.pending = {"codex": bad, "kimi": good}
        result = obj.snapshot()
        codex, kimi = result["providers"][:2]
        self.assertEqual(codex["fetched_at"], usage.stamp(NOW - 20))
        self.assertEqual(codex["windows"][0]["used"]["value"], 52)
        self.assertEqual(codex["status"], "error")
        self.assertTrue(codex["stale"])
        self.assertEqual(kimi["status"], "ok")
        self.assertNotIn("SECRET", json.dumps(result))

    def test_deadline_releases_collection_without_resubmitting_a_stuck_reader(self):
        calls = []
        obj = self.collector({"codex": lambda: calls.append("codex"),
                              "kimi": lambda: usage.normalize_kimi(kimi_snapshot(), usage.stamp(self.now))})
        hung = Future()
        self.assertTrue(hung.set_running_or_notify_cancel())
        obj.last_attempt = self.now
        obj.records["codex"] = usage.normalize_codex(codex_snapshot(), usage.stamp(self.now))
        obj.pending = {"codex": hung}
        self.now += usage.COLLECTION_TIMEOUT_SECONDS - 1
        self.assertTrue(obj.snapshot()["collecting"])
        self.now += 1
        done = obj.snapshot()
        self.assertFalse(done["collecting"])
        codex = done["providers"][0]
        self.assertEqual((codex["status"], codex["stale"]), ("error", True))
        self.assertEqual(codex["fetched_at"], usage.stamp(NOW))
        obj.start(manual=True)
        self.assertNotIn("codex", obj.pending)
        obj.pending["kimi"].result(timeout=2)
        self.assertEqual(obj.snapshot()["providers"][1]["attempted_at"], usage.stamp(self.now))
        self.assertEqual(calls, [])

    def test_restore_does_not_refresh_old_data_and_runtime_is_labelled_configuration(self):
        obj = self.collector()
        item = usage.normalize_codex(codex_snapshot(), usage.stamp(NOW - 601))
        obj.restore({"providers": [item], "attempted_at": usage.stamp(NOW - 10)})
        snap = obj.snapshot([{"provider": "codex", "model": "configured-model", "effort": "high"}])
        self.assertTrue(snap["providers"][0]["stale"])
        self.assertEqual(snap["providers"][0]["fetched_at"], usage.stamp(NOW - 601))
        self.assertEqual(snap["providers"][0]["metadata_source"], "orchestra configuration")
        self.assertIn("50 с", obj.start(manual=True))
        self.assertEqual(len(snap["providers"]), 8)
        self.assertEqual(snap["providers"][6]["provider"], "zai")
        self.assertEqual(snap["providers"][7]["provider"], "workmate")
        self.assertIsNone(snap["providers"][2]["session_usage"])
        self.assertIsNone(snap["providers"][2]["fetched_at"])
        self.assertEqual(snap["providers"][4]["status"], "unavailable")


def google_response(fraction=.3107232, **bucket):
    base = {"bucketId": "gemini-weekly", "displayName": "Weekly Limit Remaining", "window": "weekly",
            "remainingFraction": fraction, "resetTime": "2026-11-23T13:30:46Z"}
    base.update(bucket)
    return {"groups": [{"displayName": "Gemini Models", "description": "shared weekly limit", "buckets": [base]},
                       {"displayName": "Claude and GPT models", "buckets": [
                           {"bucketId": "3p-weekly", "window": "weekly", "remainingFraction": 1,
                            "resetTime": "2026-11-24T11:03:41Z"}]}],
            "description": "Within each group, models share a weekly limit."}


class FakeResponse:
    def __init__(self, payload):
        self.body = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, limit=None):
        return self.body


class KimiUsage(unittest.TestCase):
    bearer = "test-secret"
    startup_url = f"http://127.0.0.1:43210/#token={bearer}"

    def setUp(self):
        self.spawn = self.patch_usage(usage.subprocess, "Popen")
        self.stop = self.patch_usage(usage, "_stop")
        self.lines = self.patch_usage(usage, "_reader").return_value
        self.lines.get.return_value = self.startup_url
        self.open = self.patch_usage(usage, "build_opener").return_value.open
        self.sleep = self.patch_usage(usage.time, "sleep")

    def patch_usage(self, target, name):
        patcher = mock.patch.object(target, name)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def read(self):
        return usage.read_kimi(["fake-kimi"])

    def assert_requests(self, usage_count):
        requests = [call.args[0] for call in self.open.call_args_list]
        self.assertEqual([(r.method, r.selector) for r in requests],
                         [("GET", "/api/v1/oauth/usage")] * usage_count + [("POST", "/api/v1/shutdown")])
        self.spawn.assert_called_once()
        self.stop.assert_called_once_with(self.spawn.return_value, graceful=True)

    def test_transient_error_then_success_uses_same_process(self):
        error = {"code": 0, "data": {"kind": "error", "message": "refresh timed out"}}
        self.open.side_effect = [FakeResponse(error), FakeResponse(kimi_snapshot()), FakeResponse(None)]
        item = self.read()
        self.assertEqual(item["status"], "ok")
        self.assertEqual(item["windows"][0]["used"]["value"], .2526)
        self.sleep.assert_called_once_with(3)
        self.assert_requests(2)

    def test_reports_sanitized_last_error_after_three_attempts(self):
        first = {"code": 0, "data": {"kind": "error", "message": "refresh timed out"}}
        long_token = "abcDEF09_-" * 3
        last = {"code": 0, "data": {"kind": "error", "status": 503, "message":
                f"upstream unavailable {long_token} {self.startup_url} {self.bearer} " + "ю" * 220}}
        self.open.side_effect = [FakeResponse(first), FakeResponse(first), FakeResponse(last), FakeResponse(None)]
        with self.assertRaises(usage.SourceError) as raised:
            self.read()
        message = str(raised.exception)
        expected_detail = ("HTTP 503: upstream unavailable <…> <…> <…> " + "ю" * 220)[:200]
        self.assertEqual(message, f"Официальный Kimi usage вернул ошибку: {expected_detail}")
        self.assertEqual(self.sleep.call_args_list, [mock.call(3), mock.call(10)])
        self.assert_requests(3)

    def test_startup_timeout_is_a_source_error(self):
        self.lines.get.side_effect = Empty
        with self.assertRaisesRegex(usage.SourceError, r"^Kimi не сообщил готовность loopback usage\.$"):
            self.read()
        self.open.assert_not_called()
        self.stop.assert_called_once_with(self.spawn.return_value, graceful=True)


class GoogleQuota(unittest.TestCase):
    def test_groups_map_to_separate_ratio_windows(self):
        item = usage.normalize_google(google_response(), usage.stamp(NOW))
        self.assertEqual(item["status"], "ok")
        self.assertEqual(item["source_kind"], "antigravity_ls_quota")
        first, second = item["windows"]
        self.assertEqual((first["id"], second["id"]), ("gemini-weekly", "3p-weekly"))
        self.assertEqual(first["remaining"], {"value": .3107232, "unit": "ratio", "basis": "source"})
        self.assertAlmostEqual(first["used"]["value"], 1 - .3107232)
        self.assertEqual(first["used"]["basis"], "derived")
        self.assertEqual(first["window_minutes"], 10080)
        self.assertEqual(first["reset_at"], "2026-11-23T13:30:46Z")
        self.assertEqual(second["remaining"]["value"], 1)
        self.assertIn("Gemini Models", first["label"])

    def test_zero_remaining_is_exhausted_and_near_zero_is_not(self):
        self.assertEqual(usage.normalize_google(google_response(0))["status"], "exhausted")
        item = usage.normalize_google(google_response(5e-324))
        self.assertEqual(item["status"], "ok")
        self.assertGreater(item["windows"][0]["used"]["value"], 0)
        self.assertLess(item["windows"][0]["remaining"]["value"], 1)

    def test_disabled_and_amount_only_buckets_are_not_invented_windows(self):
        response = google_response()
        response["groups"][0]["buckets"] = [
            {"bucketId": "off", "window": "weekly", "remainingFraction": 0, "disabled": True},
            {"bucketId": "amount", "window": "weekly", "remainingAmount": 120}]
        item = usage.normalize_google(response)
        self.assertEqual([w["id"] for w in item["windows"]], ["3p-weekly"])
        response["groups"][1]["buckets"] = []
        with self.assertRaises(usage.SourceError):
            usage.normalize_google(response)

    def test_invalid_fraction_is_not_zero(self):
        for value in (None, True, "0.5", 1.5, float("nan")):
            response = google_response(value)
            response["groups"][1]["buckets"] = []
            with self.assertRaises(usage.SourceError):
                usage.normalize_google(response)

    def test_missing_language_server_reports_unavailable_source(self):
        with mock.patch.object(usage, "google_ls_endpoints", return_value=[]):
            with self.assertRaises(usage.SourceError) as caught:
                usage.read_google()
        self.assertIn("Language Server", str(caught.exception))

    def test_hub_token_authenticates_and_never_leaks(self):
        captured = []

        class Opener:
            def open(self, request, timeout=None):
                captured.append(request)
                return FakeResponse({"response": google_response()})

        with mock.patch.object(usage, "google_ls_endpoints", return_value=[("localhost:1", "SECRET-CSRF")]), \
                mock.patch.object(usage, "build_opener", return_value=Opener()):
            item = usage.read_google()
        self.assertEqual(item["status"], "ok")
        self.assertEqual(captured[0].get_header("X-codeium-csrf-token"), "SECRET-CSRF")
        self.assertNotIn("SECRET-CSRF", json.dumps(item))

    def test_dead_hub_falls_through_to_the_live_one(self):
        class Opener:
            def __init__(self):
                self.calls = 0

            def open(self, request, timeout=None):
                self.calls += 1
                if self.calls == 1:
                    raise HTTPError(request.full_url, 401, "unauthorized", None, None)
                return FakeResponse({"response": google_response()})

        opener = Opener()
        with mock.patch.object(usage, "google_ls_endpoints",
                               return_value=[("localhost:1", "old"), ("localhost:2", "live")]), \
                mock.patch.object(usage, "build_opener", return_value=opener):
            item = usage.read_google()
        self.assertEqual(opener.calls, 2)
        self.assertEqual(item["status"], "ok")


def zai_response(five=0, week=1, week_reset=1796730650978, **extra):
    body = {"code": 200, "msg": "Operation successful", "success": True, "data": {"level": "lite", "limits": [
        {"type": "CREDIT_LIMIT", "unit": 3, "number": 5, "usage": 2000, "currentValue": 0,
         "remaining": 2000, "percentage": five},
        {"type": "CREDIT_LIMIT", "unit": 6, "number": 1, "usage": 10000, "currentValue": 22,
         "remaining": 9977, "percentage": week, "nextResetTime": week_reset}]}}
    body.update(extra)
    return body


class ZaiQuota(unittest.TestCase):
    key = "zai-SECRET-fixture-key.0123456789abcdef"

    def secrets(self, value):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "secrets.json"
        if value is not None:
            path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def test_recorded_answer_maps_five_hours_and_week(self):
        item = usage.normalize_zai(zai_response(), usage.stamp(NOW))
        self.assertEqual((item["provider"], item["status"], item["source_kind"]), ("zai", "ok", "zai_quota_limit"))
        self.assertEqual(item["account_label"], "z.ai GLM Coding · Lite")
        five, week = item["windows"]
        self.assertEqual((five["id"], five["window_minutes"], week["id"], week["window_minutes"]),
                         ("five_hour", 300, "weekly", 10080))
        self.assertEqual(five["remaining"], {"value": 100.0, "unit": "percent", "basis": "derived"})
        self.assertEqual(five["used"], {"value": 0, "unit": "percent", "basis": "source"})
        self.assertIsNone(five["reset_at"])
        self.assertEqual(week["remaining"]["value"], 99)
        self.assertEqual(week["reset_at"], usage.stamp(1796730650.978))

    def test_reset_in_seconds_and_invalid_reset(self):
        self.assertEqual(usage.normalize_zai(zai_response(week_reset=NOW + 60))["windows"][1]["reset_at"],
                         usage.stamp(NOW + 60))
        for bad in (True, "1796730650978", -5, float("inf")):
            self.assertIsNone(usage.normalize_zai(zai_response(week_reset=bad))["windows"][1]["reset_at"])

    def test_full_usage_is_exhausted_and_float_boundaries_do_not_round(self):
        self.assertEqual(usage.normalize_zai(zai_response(week=100))["status"], "exhausted")
        self.assertEqual(usage.normalize_zai(zai_response(week=100))["windows"][1]["remaining"]["value"], 0)
        almost = usage.normalize_zai(zai_response(five=99.999999999, week=5e-324))
        five, week = almost["windows"]
        self.assertEqual(almost["status"], "ok")
        self.assertGreater(five["remaining"]["value"], 0)
        self.assertLess(week["remaining"]["value"], 100)
        self.assertGreater(week["used"]["value"], 0)

    def test_missing_window_stays_unknown_and_malformed_answers_fail(self):
        body = zai_response()
        body["data"]["limits"] = body["data"]["limits"][1:]
        item = usage.normalize_zai(body)
        self.assertEqual((item["windows"][0]["raw_presence"], item["windows"][0]["used"]), ("unknown", None))
        bool_unit = zai_response()
        bool_unit["data"]["limits"][1]["number"] = True
        bool_unit["data"]["limits"] = bool_unit["data"]["limits"][1:]
        duplicate = zai_response()
        duplicate["data"]["limits"].append(dict(duplicate["data"]["limits"][0]))
        for raw in (None, {}, zai_response(code=500), zai_response(success=False), {"code": 401, "msg": "x"},
                    bool_unit, duplicate, zai_response(five=101, week=None)):
            with self.assertRaises(usage.SourceError):
                usage.normalize_zai(raw)
        with self.assertRaisesRegex(usage.SourceError, "код 401"):
            usage.normalize_zai({"code": 401, "msg": "token expired", "success": False})

    def test_missing_key_file_or_key_is_unavailable_without_request(self):
        with mock.patch.object(usage, "build_opener") as opener:
            for value in (None, {}, {"openAiApiKey": ""}, {"openAiApiKey": None}):
                item = usage.read_zai(self.secrets(value))
                self.assertEqual((item["provider"], item["status"]), ("zai", "unavailable"))
        opener.assert_not_called()
        path = self.secrets(None)
        path.write_text("{broken", encoding="utf-8")
        with self.assertRaisesRegex(usage.SourceError, r"^z\.ai: файл ключа Cline не читается\.$"):
            usage.read_zai(path)

    def test_bearer_request_uses_default_tls_and_never_leaks_key(self):
        captured = []

        class Opener:
            def open(self, request, timeout=None):
                captured.append((request, timeout))
                return FakeResponse(zai_response())

        with mock.patch.object(usage, "build_opener", return_value=Opener()) as build:
            item = usage.read_zai(self.secrets({"openAiApiKey": self.key, "other": "x"}))
        self.assertEqual(build.call_count, 1)
        self.assertEqual(len(build.call_args.args), 1)
        self.assertIsInstance(build.call_args.args[0], usage._NoRedirect)
        request, timeout = captured[0]
        self.assertEqual((request.full_url, request.get_method(), timeout), (usage.ZAI_QUOTA_URL, "GET", 15))
        self.assertEqual(request.get_header("Authorization"), "Bearer " + self.key)
        self.assertEqual(item["status"], "ok")
        self.assertNotIn(self.key, json.dumps(item))

    def test_redirect_is_refused_without_forwarding_authorization(self):
        from urllib.request import Request
        handler = usage._NoRedirect()
        req = Request(usage.ZAI_QUOTA_URL, headers={"Authorization": "Bearer " + self.key})
        self.assertIsNone(handler.redirect_request(req, None, 302, "Found", {}, "https://other.example/steal"))

    def test_http_and_transport_errors_are_public_and_secret_free(self):
        from urllib.error import URLError
        path = self.secrets({"openAiApiKey": self.key})
        for error, expected in ((HTTPError(usage.ZAI_QUOTA_URL, 401, "Bearer " + self.key, None, None),
                                 r"^z\.ai: quota/limit вернул HTTP 401\.$"),
                                (URLError("tls failure with " + self.key), r"^z\.ai: quota/limit недоступен"),
                                (TimeoutError(self.key), r"^z\.ai: quota/limit недоступен")):
            with mock.patch.object(usage, "build_opener") as build:
                build.return_value.open.side_effect = error
                with self.assertRaisesRegex(usage.SourceError, expected) as raised:
                    usage.read_zai(path)
            exc = raised.exception
            self.assertNotIn(self.key, str(exc))
            self.assertIsNone(exc.__cause__)
            self.assertTrue(exc.__suppress_context__)

    def test_collector_reads_zai_by_default_and_keeps_error_public(self):
        collector = usage.UsageCollector()
        self.addCleanup(collector.close)
        self.assertIs(collector.adapters["zai"], usage.read_zai)
        failed = Future()
        failed.set_exception(usage.SourceError("z.ai: quota/limit вернул HTTP 401."))
        collector.last_attempt, collector.pending = NOW, {"zai": failed}
        snap = collector.snapshot()
        zai = next(p for p in snap["providers"] if p["provider"] == "zai")
        self.assertEqual((zai["provider"], zai["status"], zai["error"]), ("zai", "error", "z.ai: quota/limit вернул HTTP 401."))


def workmate_response(five=12.5, five_reset="2026-12-11T16:23:17+00:00", week=3.0, week_reset="2026-12-12T05:39:03+00:00"):
    return {
        "limits": {
            "sliding_5h": {"used_percent": five, "resets_at": five_reset},
            "weekly": {"used_percent": week, "resets_at": week_reset},
        }
    }


class WorkmateQuota(unittest.TestCase):
    key = "wm-SECRET-fixture-key-0123456789abcdef"

    def key_file(self, content):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "key.txt"
        path.write_text(content, encoding="utf-8")
        return path

    def test_normalizes_sliding_5h_and_weekly(self):
        item = usage.normalize_workmate(workmate_response(), usage.stamp(NOW))
        self.assertEqual((item["provider"], item["status"], item["source_kind"]),
                         ("workmate", "ok", "workmate_public_budget"))
        five, week = item["windows"]
        self.assertEqual((five["id"], five["window_minutes"], five["used"]["value"], five["remaining"]["value"]),
                         ("five_hour", 300, 12.5, 87.5))
        self.assertEqual((week["id"], week["window_minutes"], week["used"]["value"], week["remaining"]["value"]),
                         ("weekly", 10080, 3.0, 97.0))
        self.assertEqual(usage.normalize_workmate(workmate_response(five=100))["status"], "exhausted")
        self.assertIsNone(usage.normalize_workmate(workmate_response(five=0, five_reset=None))["windows"][0]["reset_at"])

    def test_rejects_malformed_payload(self):
        for bad in (None, {}, {"limits": {}}, {"limits": {"sliding_5h": {"used_percent": 150}}}):
            with self.assertRaises(usage.SourceError):
                usage.normalize_workmate(bad)

    def test_read_workmate_uses_file_and_hides_key(self):
        path = self.key_file(self.key + "\n")
        seen = {}
        with mock.patch.object(usage, "build_opener") as build:
            def open_req(request, timeout=0):
                seen["req"], seen["timeout"] = request, timeout
                return FakeResponse(workmate_response())
            build.return_value.open.side_effect = open_req
            item = usage.read_workmate(path)
        self.assertEqual(item["status"], "ok")
        self.assertEqual(seen["req"].get_header("Authorization"), "Bearer " + self.key)
        self.assertNotIn(self.key, json.dumps(item))

        with mock.patch.object(usage, "build_opener") as build:
            build.return_value.open.side_effect = HTTPError(
                usage.WORKMATE_BUDGET_URL, 401, "Bearer " + self.key, {}, None
            )
            with self.assertRaisesRegex(usage.SourceError, "HTTP 401") as raised:
                usage.read_workmate(path)
        self.assertNotIn(self.key, str(raised.exception))

    def test_collector_includes_workmate_by_default(self):
        collector = usage.UsageCollector()
        self.addCleanup(collector.close)
        self.assertIs(collector.adapters["workmate"], usage.read_workmate)
        snap = collector.snapshot()
        self.assertEqual(snap["providers"][-1]["provider"], "workmate")


if __name__ == "__main__":
    unittest.main()
