"""Regression for a coordinator launched with Explorer's PATH, without providers."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pult_orchestra as orch
from pult_orchestra_web import ensure_panel, panel_ready


class ReevesEnvironment(unittest.TestCase):
    def test_provider_discovery_and_guarded_send_use_configured_executable_folder(self):
        with tempfile.TemporaryDirectory() as folder:
            executable = Path(folder) / "VS Code extension" / "codex.exe"
            executable.parent.mkdir()
            executable.touch()
            inherited = os.environ.get("PATH", "")
            transport = orch.Reeves({"reeves": ["node", "fixture"], "codex": str(executable)})
            response = mock.Mock(returncode=0, stderr="", stdout='[]')
            with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "parent-thread"}), \
                    mock.patch.object(orch.subprocess, "run", return_value=response) as call:
                transport.call("providers", "--json")
                discovery_env = call.call_args.kwargs["env"]
                response.stdout = json.dumps({"sent": True})
                transport.send("fixture", "fixture", provider="codex")
                send_env = call.call_args.kwargs["env"]
            for env in (discovery_env, send_env):
                self.assertEqual(env["PATH"].split(os.pathsep)[0], str(executable.parent))
                self.assertNotIn("CODEX_THREAD_ID", env)
            self.assertEqual(os.environ.get("PATH", ""), inherited)

    def test_missing_executable_does_not_add_an_unrelated_directory(self):
        with mock.patch.object(orch.runner, "child_env", return_value={"PATH": "fixture"}):
            for command in ("codex", ["codex", "--fixture"]):
                env = orch.Reeves({"codex": command}).environment()
                self.assertIn('fixture', env['PATH'].split(os.pathsep))
                self.assertNotIn(str(Path('codex').absolute().parent), env['PATH'].split(os.pathsep))


class PanelReadiness(unittest.TestCase):
    def setUp(self):
        self.paths = []
        self.title = "ReevesAgents web"
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                fixture.paths.append(self.path)
                if self.path == '/api/state':
                    self.send_error(503, 'provider discovery still running')
                    return
                body = b'ok' if self.path == '/healthz' else f'<html><title>{fixture.title}</title></html>'.encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_port

    def test_panel_is_reused_while_provider_discovery_is_unavailable(self):
        url = f'http://127.0.0.1:{self.port}'
        self.assertTrue(panel_ready(url))
        result = ensure_panel(mock.Mock(), 'unused', port=self.port)
        self.assertEqual(result, (url + '/', False))
        self.assertNotIn('/api/state', self.paths)

    def test_unrelated_health_endpoint_does_not_count_as_reeves(self):
        self.title = 'Unrelated service'
        with mock.patch.object(orch.subprocess, 'Popen') as launch:
            with self.assertRaises(RuntimeError):
                ensure_panel(mock.Mock(), 'unused', port=self.port)
            launch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
