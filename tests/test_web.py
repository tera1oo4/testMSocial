"""HTTP integration tests for the web channel (uses temp SQLite, no LLM/SSH)."""
import base64
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request

from agent import db
from agent.config import Config
from agent.web import WebChannel


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class WebChannelTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._old_state, self._old_path, self._old_log = db.STATE_DIR, db.DB_PATH, db.log_event
        db.STATE_DIR = self.tmp
        db.DB_PATH = os.path.join(self.tmp, "state.db")
        db.log_event = lambda *a, **k: None
        db.init_db()
        self.cfg = Config.from_env()
        self.cfg.web_enabled = True
        self.cfg.web_host = "127.0.0.1"
        self.cfg.web_port = 0
        self.cfg.web_password = ""
        self.web = WebChannel(self.cfg)
        self.web.start()
        self.port = self.web.address[1]
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.web.stop()
        self.web.join(timeout=5)
        db.STATE_DIR, db.DB_PATH, db.log_event = self._old_state, self._old_path, self._old_log
        try:
            os.remove(os.path.join(self.tmp, "state.db"))
            if os.path.exists(os.path.join(self.tmp, "state.db-wal")):
                os.remove(os.path.join(self.tmp, "state.db-wal"))
            if os.path.exists(os.path.join(self.tmp, "state.db-shm")):
                os.remove(os.path.join(self.tmp, "state.db-shm"))
            os.rmdir(self.tmp)
        except OSError:
            pass

    def _post(self, path, data, headers=None):
        body = urllib.parse.urlencode(data).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=body, method="POST",
                                     headers={"Content-Type": "application/x-www-form-urlencoded", **(headers or {})})
        opener = urllib.request.build_opener(NoRedirect)
        try:
            return opener.open(req, timeout=5)
        except urllib.error.HTTPError as e:
            return e

    def test_dashboard_and_create_task(self):
        with urllib.request.urlopen(self.base + "/", timeout=5) as r:
            page = r.read().decode("utf-8")
            self.assertEqual(r.status, 200)
            self.assertIn("Новая задача", page)
        resp = self._post("/ask", {"text": "Проверь nginx"})
        self.assertEqual(resp.status, 303)
        tasks = db.list_tasks()
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["state"], "investigating")
        with urllib.request.urlopen(self.base + "/api/tasks", timeout=5) as r:
            data = json.loads(r.read().decode("utf-8"))
            self.assertEqual(data[0]["id"], tasks[0]["id"])
            self.assertEqual(set(data[0]), {"id", "state", "message"})

    def test_approve_reject_reply_use_same_state_machine(self):
        plan = {"summary": "s", "diagnosis": "d", "risks": "r", "verification": "v",
                "preconditions": [], "steps": []}
        # approve
        t1 = db.create_task("task 1")
        db.set_plan(t1, plan, "plan message")
        resp = self._post("/approve", {"id": t1})
        self.assertEqual(resp.status, 303)
        self.assertEqual(db.get_task(t1)["state"], "executing")
        # reject
        t2 = db.create_task("task 2")
        db.set_plan(t2, plan, "plan message 2")
        resp = self._post("/reject", {"id": t2, "reason": "нужно уточнить"})
        self.assertEqual(resp.status, 303)
        self.assertEqual(db.get_task(t2)["state"], "investigating")
        self.assertIn("нужно уточнить", db.get_task(t2)["message"])
        # reply
        t3 = db.create_task("task 3")
        db.set_state(t3, "awaiting_reply", "какие id?")
        resp = self._post("/reply", {"id": t3, "text": "id 6,7,8"})
        self.assertEqual(resp.status, 303)
        self.assertEqual(db.get_task(t3)["state"], "investigating")

    def test_basic_auth_when_password_configured(self):
        self.web.stop()
        self.web.join(timeout=5)
        self.cfg.web_password = "secret"
        self.cfg.web_user = "dept"
        self.cfg.web_port = 0
        self.web = WebChannel(self.cfg)
        self.web.start()
        self.port = self.web.address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        try:
            urllib.request.urlopen(self.base + "/", timeout=5)
            self.fail("expected 401")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 401)
            e.close()
        token = base64.b64encode(b"dept:secret").decode()
        req = urllib.request.Request(self.base + "/", headers={"Authorization": "Basic " + token})
        with urllib.request.urlopen(req, timeout=5) as r:
            self.assertEqual(r.status, 200)


if __name__ == "__main__":
    unittest.main()
