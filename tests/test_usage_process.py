"""Exercise real child handles and HTTP boundaries against a local protocol fixture."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pult_usage as usage

FIXTURE = Path(__file__).parent / "fixtures" / "usage_source.py"


class ProtocolProcesses(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="usage-protocol-")
        self.addCleanup(self.temp.cleanup)
        self.record = Path(self.temp.name) / "events.jsonl"

    def command(self, mode):
        return [sys.executable, str(FIXTURE), "--mode", mode, "--record", str(self.record)]

    def events(self):
        return [json.loads(x) for x in self.record.read_text(encoding="utf-8").splitlines()]

    def test_kimi_get_shutdown_sanitization_and_owned_pid_only(self):
        # A separate unrelated child must survive the adapter cleanup.
        sentinel = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                    creationflags=usage.NO_WINDOW)
        try:
            real_popen = subprocess.Popen
            owned = []
            def spawn_owned(*args, **kwargs):
                proc = real_popen(*args, **kwargs)
                owned.append(proc)
                return proc
            with mock.patch.object(usage.subprocess, "Popen", side_effect=spawn_owned) as spawn:
                item = usage.read_kimi(self.command("ok"))
            self.assertEqual(len(owned), 1)
            self.assertIsNotNone(owned[0].poll())
            self.assertIsNone(sentinel.poll())
            self.assertEqual(item["windows"][0]["remaining"]["value"], .75)
            self.assertNotIn("SYNTHETIC", json.dumps(item))
            rows = self.events()
            requests = [r for r in rows if "method" in r]
            self.assertEqual([(r["method"], r["path"]) for r in requests],
                             [("GET", "/api/v1/oauth/usage"), ("POST", "/api/v1/shutdown")])
            self.assertTrue(all(r["authorized"] for r in requests))
            self.assertIn({"shutdown": "complete"}, [{k:v for k,v in r.items() if k != "pid"} for r in rows])
            # No bearer in process arguments; server PID differs from the sentinel.
            self.assertNotIn("SYNTHETIC", str(spawn.call_args))
            self.assertNotEqual(rows[0]["pid"], sentinel.pid)
        finally:
            sentinel.terminate()
            sentinel.wait(timeout=3)

    def check_failure(self, mode, short_timeout=False):
        opener = usage.build_opener(usage.ProxyHandler({}))
        class ShortTimeout:
            def open(self, request, timeout):
                return opener.open(request, timeout=.15 if request.method == "GET" else timeout)
        context = mock.patch.object(usage, "build_opener", return_value=ShortTimeout()) if short_timeout else mock.patch.object(usage, "build_opener", return_value=opener)
        with context:
            collector = usage.UsageCollector(adapters={"kimi": lambda: usage.read_kimi(self.command(mode))})
            try:
                collector.start()
                future = collector.pending["kimi"]
                try:
                    future.result(timeout=8)
                except Exception:
                    pass
                self.assertTrue(future.done(), "bounded account read must finish")
                snap = collector.snapshot()
                item = snap["providers"][1]
                self.assertEqual(item["status"], "error")
                self.assertNotIn("SYNTHETIC", json.dumps(snap))
                if mode == "unauthorized":
                    self.assertIn("401", item["error"])
                if mode != "bad-startup":
                    rows = self.events()
                    self.assertTrue(any(r.get("path") == "/api/v1/shutdown" for r in rows))
            finally:
                collector.close()

    def test_kimi_401_isolated_without_raw_body(self):
        self.check_failure("unauthorized")

    def test_kimi_timeout_is_bounded_and_shutdown_still_runs(self):
        self.check_failure("timeout", short_timeout=True)

    def test_kimi_malformed_json_isolated_and_shutdown_still_runs(self):
        self.check_failure("malformed-json")

    def test_kimi_malformed_startup_is_bounded(self):
        self.check_failure("bad-startup")

    def test_codex_handshake_uses_account_only_and_cleans_up(self):
        item = usage.read_codex(self.command("codex-ok"))
        self.assertEqual(item["windows"][0]["remaining"]["value"], 75)
        self.assertEqual([r["method"] for r in self.events()],
                         ["initialize", "initialized", "account/rateLimits/read"])

    def test_codex_malformed_result_is_rejected_without_echo(self):
        with self.assertRaises(usage.SourceError) as raised:
            usage.read_codex(self.command("codex-malformed"))
        self.assertNotIn("SYNTHETIC", str(raised.exception))

    def test_stop_returns_even_if_a_descendant_inherits_stdout(self):
        release = self.record
        child = ("import pathlib, sys, time\n"
                 "release = pathlib.Path(sys.argv[1])\n"
                 "end = time.monotonic() + 8\n"
                 "print('ready', flush=True)\n"
                 "while not release.exists() and time.monotonic() < end:\n"
                 "    time.sleep(.05)\n")
        start = "import subprocess,sys; subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2]])"
        proc = subprocess.Popen([sys.executable, "-c", start, child, str(release)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8",
                                creationflags=usage.NO_WINDOW)
        lines = usage._reader(proc)
        worker = threading.Thread(target=usage._stop, args=(proc,))
        try:
            self.assertEqual(lines.get(timeout=3).strip(), "ready")
            proc.wait(timeout=3)
            worker.start()
            worker.join(timeout=1)
            self.assertFalse(worker.is_alive(), "adapter cleanup waited on a pipe it does not own")
        finally:
            release.touch()
            if worker.ident is not None:
                worker.join(timeout=3)
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)
            self.assertIsNone(lines.get(timeout=3))


if __name__ == "__main__":
    unittest.main()
