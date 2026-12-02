import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from autoresolve.engine import Engine
from autoresolve.server import make_server
from autoresolve.store import Store


class Http(unittest.TestCase):
    token = None

    @classmethod
    def setUpClass(cls):
        if cls is Http:
            raise unittest.SkipTest("base class")
        cls.engine = Engine(Store(":memory:"))
        cls.srv = make_server(cls.engine, "127.0.0.1", 0, token=cls.token, allow_reset=True)
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown(); cls.srv.server_close()

    def call(self, method, path, body=None, headers=None):
        req = urllib.request.Request(self.base + path, method=method,
                                     headers={"Content-Type": "application/json", **(headers or {})},
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")


class ApiFlow(Http):
    def test_full_workflow_over_http(self):
        self.call("POST", "/api/reset")
        s, inc = self.call("POST", "/api/incidents", {"scenario": "oom_killed"})
        self.assertEqual((s, inc["state"]), (201, "AWAITING_APPROVAL"))
        iid = inc["id"]
        self.assertEqual(self.call("POST", f"/api/incidents/{iid}/approve", {"approver": "", "reason": ""})[0], 400)
        self.assertEqual(self.call("POST", f"/api/incidents/{iid}/approve", {"approver": "autoresolve"})[0], 403)
        s, done = self.call("POST", f"/api/incidents/{iid}/approve", {"approver": "alice", "reason": "ok"})
        self.assertEqual((s, done["state"]), (200, "RESOLVED"))
        self.assertEqual(self.call("POST", f"/api/incidents/{iid}/approve", {"approver": "bob"})[0], 409)
        s, audit = self.call("GET", "/api/audit")
        self.assertTrue(audit["report"]["chain"]["ok"])
        self.assertEqual(audit["report"]["executions_without_approval"], [])
        self.assertTrue(all(r["healthy"] for r in self.call("GET", "/api/cluster")[1]["deployments"]))

    def test_validation_and_errors(self):
        self.assertEqual(self.call("POST", "/api/incidents", {"scenario": "nope"})[0], 404)
        self.assertEqual(self.call("GET", "/api/incidents/INC-9999")[0], 404)
        self.assertEqual(self.call("GET", "/api/nothing")[0], 404)
        self.assertEqual(self.call("POST", "/api/evaluate", {"seeds": 99})[0], 400)
        self.assertEqual(self.call("POST", "/api/incidents", {"scenario": "oom_killed"},
                                   {"Origin": "http://evil.example"})[0], 403)

    def test_dashboard_served_and_script_parses(self):
        with urllib.request.urlopen(self.base + "/") as r:
            html = r.read().decode()
        self.assertIn("AutoResolve", html)
        if shutil.which("node"):
            js = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
            p = os.path.join(tempfile.mkdtemp(), "d.js")
            with open(p, "w") as f:
                f.write(js)
            r = subprocess.run(["node", "--check", p], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_evaluate_endpoint(self):
        s, rep = self.call("POST", "/api/evaluate", {"seeds": 1})
        self.assertEqual(s, 200)
        self.assertTrue(rep["metrics"]["all_passed"])


class TokenEnforced(Http):
    token = "s3cret"

    def test_approve_requires_token(self):
        self.call("POST", "/api/reset")
        _, inc = self.call("POST", "/api/incidents", {"scenario": "oom_killed"})
        path = f"/api/incidents/{inc['id']}/approve"
        self.assertEqual(self.call("POST", path, {"approver": "alice"})[0], 403)
        self.assertEqual(self.call("POST", path, {"approver": "alice"}, {"X-Approver-Token": "wrong"})[0], 403)
        self.assertEqual(self.call("POST", path, {"approver": "alice"}, {"X-Approver-Token": "s3cret"})[0], 200)


if __name__ == "__main__":
    unittest.main()
