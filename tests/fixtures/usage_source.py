"""Isolated protocol fixture. No provider accounts, network outside loopback or credentials."""
import argparse
import http.server
import json
import os
from pathlib import Path
import sys
import threading
import time

parser = argparse.ArgumentParser()
parser.add_argument("--mode", required=True)
parser.add_argument("--record", required=True)
args, _ = parser.parse_known_args()
marker = "SYNTHETIC-LOCAL-BEARER-TEST-ONLY"
record = Path(args.record)

def event(**values):
    with record.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"pid": os.getpid(), **values}) + "\n")

if args.mode.startswith("codex"):
    for line in sys.stdin:
        value = json.loads(line)
        method = value.get("method")
        event(method=method)
        if method == "initialized":
            continue
        result = {} if method == "initialize" else {"rateLimits": {
            "primary": {"usedPercent": 25, "windowDurationMins": 300, "resetsAt": 1800003600}, "secondary": None}}
        if args.mode == "codex-malformed" and method != "initialize":
            result = ["malformed", marker]
        print(json.dumps({"id": value["id"], "result": result}), flush=True)
    sys.exit(0)

if args.mode == "bad-startup":
    event(startup="malformed")
    print("Local: malformed local URL", flush=True)
    sys.exit(0)

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *parts):
        pass

    def do_GET(self):
        authorized = self.headers.get("Authorization") == "Bearer " + marker
        event(method="GET", path=self.path, authorized=authorized)
        if args.mode == "timeout":
            time.sleep(.5)
        code = 401 if args.mode == "unauthorized" or not authorized else 200
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        if args.mode == "malformed-json":
            payload = ("{malformed " + marker).encode()
        elif code == 401:
            payload = json.dumps({"error": marker}).encode()
        else:
            payload = json.dumps({"code": 0, "data": {"kind": "ok", "quota": {"usages": {
                "limit5h": {"usedRatio": .25, "resetAt": "2027-01-15T09:00:00Z"}}}}}).encode()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        event(method="POST", path=self.path, authorized=self.headers.get("Authorization") == "Bearer " + marker)
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")
        threading.Thread(target=self.server.shutdown, daemon=True).start()

server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
event(startup="ready")
print("Local: http://127.0.0.1:" + str(server.server_port) + "/#token=" + marker, flush=True)
server.serve_forever(poll_interval=.01)
server.server_close()
event(shutdown="complete")
