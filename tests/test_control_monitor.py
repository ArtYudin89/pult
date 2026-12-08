"""Control monitor access and native-screen admission on an isolated Pult server."""
import json
import sqlite3

from test_pult import Base, cli


class ControlMonitor(Base):
    def setUp(self):
        self.seed_tasks([])
        self.task = self.api("POST", "/api/task", {"project": "lab", "title": "Control monitor"})["task"]
        self.run = self.api("POST", f"/api/task/{self.task['key']}/run",
                            {"executor": "claude", "message": "Controlled fixture"}, who="artem")["run"]
        self.path = f"/api/run/{self.run['id']}"
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE runs SET status='working' WHERE id=?", (self.run["id"],))
        self.snapshot = {
            "leader": "agent-1", "phase": "working",
            "agents": [{"id": "agent-1", "provider": "codex", "model": "example",
                        "role": "leader", "status": "permission", "terminal": "PRIVATE_SCREEN_FIXTURE",
                        "screen_sha": "a" * 64, "delivery": "confirmed"}],
            "questions": [{"agent": "agent-1", "text": "Can I continue?"}],
        }
        self.api("POST", self.path + "/orchestra", {"snapshot": self.snapshot})

    def current(self):
        state = self.api("GET", "/api/control-center", who="artem")
        return next(row for row in state["runs"] if row["id"] == self.run["id"])

    def key(self, screen):
        return self.api("POST", self.path + "/control",
                        {"kind": "key", "agent": "agent-1", "key": "enter", "screen_sha": screen},
                        who="artem")

    def test_monitor_shows_live_group_fields_without_copying_native_screen(self):
        row = self.current()
        self.assertTrue(row["monitor"]["fresh"])
        self.assertEqual(row["monitor"]["leader"], "agent-1")
        self.assertEqual(row["monitor"]["agents"][0]["delivery"], "confirmed")
        self.assertEqual(row["monitor"]["questions"][0]["text"], "Can I continue?")
        self.assertNotIn("PRIVATE_SCREEN_FIXTURE", json.dumps(row))
        self.assertNotIn("screen_sha", row["monitor"]["agents"][0])
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE runs SET status='stopped' WHERE id=?", (self.run["id"],))
        self.assertNotIn("monitor", self.current())

    def test_screen_change_and_expiration_do_not_queue_native_commands(self):
        self.snapshot["agents"][0]["screen_sha"] = "b" * 64
        self.api("POST", self.path + "/orchestra", {"snapshot": self.snapshot})
        with self.assertRaises(cli.PultError) as caught:
            self.key("a" * 64)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.key("b" * 64)["status"], "pending")
        with sqlite3.connect(self.db) as db:
            db.execute("UPDATE run_orchestra SET updated_at='2026-01-01T00:00:00Z' WHERE run_id=?",
                       (self.run["id"],))
        self.assertFalse(self.current()["monitor"]["fresh"])
        with self.assertRaises(cli.PultError) as caught:
            self.key("b" * 64)
        self.assertEqual(caught.exception.status, 409)
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM run_controls WHERE run_id=?",
                                        (self.run["id"],)).fetchone()[0], 1)

    def test_claim_is_single_use_and_revalidates_the_snapshot(self):
        first = self.key("a" * 64)["id"]
        with self.assertRaises(cli.PultError) as caught:
            self.key("a" * 64)
        self.assertEqual(caught.exception.status, 409)
        claim = {"updates": [{"id": first, "status": "claimed"}]}
        self.assertEqual(self.api("POST", self.path + "/orchestra", claim)["key_claims"], [first])
        self.assertEqual(self.api("POST", self.path + "/orchestra", claim)["key_claims"], [])
        self.api("POST", self.path + "/orchestra", {"updates": [{"id": first, "status": "delivered"}]})
        with self.assertRaises(cli.PultError) as caught:
            self.key("a" * 64)
        self.assertEqual(caught.exception.status, 409)
        self.snapshot["agents"][0]["screen_sha"] = "b" * 64
        self.api("POST", self.path + "/orchestra", {"snapshot": self.snapshot})
        second = self.key("b" * 64)["id"]
        self.snapshot["agents"][0]["screen_sha"] = "c" * 64
        self.api("POST", self.path + "/orchestra", {"snapshot": self.snapshot})
        claim = {"updates": [{"id": second, "status": "claimed"}]}
        self.assertEqual(self.api("POST", self.path + "/orchestra", claim)["key_claims"], [])
        with sqlite3.connect(self.db) as db:
            self.assertEqual(db.execute("SELECT status FROM run_controls WHERE id=?", (second,)).fetchone()[0],
                             "failed")
