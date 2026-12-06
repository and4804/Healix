import unittest

from fastapi.testclient import TestClient

from autoresolve.scenarios import SCENARIOS
from healix.api import AuthError, RateLimiter, create_app, parse_tokens
from healix.backends.mock import MockClusterBackend
from healix.config import APPROVAL, Settings
from healix.detector import Signal
from healix.store import HealixStore
from tests.healix_fakes import FakeBackend

TOK = {"alice=" + "a" * 20 + ":approver", "vic=" + "v" * 20 + ":viewer", "root=" + "r" * 20 + ":admin"}
TOKENS = parse_tokens(",".join(TOK))
H = lambda c: {"Authorization": f"Bearer {c * 20}"}


def client():
    be = FakeBackend()
    be.add("demo", "web", fault="OOM", healed_by=("set_memory_limit",))
    s = Settings(backend="kubernetes", mode=APPROVAL, remediation_namespaces=("demo",))
    app = create_app(be, s, TOKENS, start_monitor=False, store=HealixStore())
    app.state.engine.verify_stable_s = 0
    return TestClient(app), app, be


class Auth(unittest.TestCase):
    def test_token_parsing_rejects_weak_tokens(self):
        for bad in ("a=short:admin", "a=" + "x" * 20 + ":superuser", "garbage"):
            with self.assertRaises(AuthError):
                parse_tokens(bad)

    def test_refuses_to_start_without_tokens_on_live_backend(self):
        with self.assertRaises(AuthError):
            create_app(FakeBackend(), Settings(backend="kubernetes"), {}, start_monitor=False)

    def test_api_requires_token_probes_do_not(self):
        c, *_ = client()
        self.assertEqual(c.get("/healthz").status_code, 200)
        self.assertEqual(c.get("/readyz").status_code, 200)
        self.assertEqual(c.get("/api/incidents").status_code, 401)
        self.assertEqual(c.get("/api/incidents", headers={"Authorization": "Bearer nope"}).status_code, 401)
        self.assertEqual(c.get("/api/incidents", headers=H("v")).status_code, 200)

    def test_rate_limiter(self):
        t = [0.0]
        rl = RateLimiter(2, 10, clock=lambda: t[0])
        self.assertEqual([rl.allow("k") for _ in range(3)], [True, True, False])
        t[0] = 11
        self.assertTrue(rl.allow("k"))


class Workflow(unittest.TestCase):
    def test_viewer_cannot_decide_and_identity_comes_from_token(self):
        c, app, be = client()
        iid = app.state.engine.open_incident("demo", "web", [Signal("OOM_KILLED", "x")])
        r = c.post(f"/api/incidents/{iid}/approve", json={"reason": "go"}, headers=H("v"))
        self.assertEqual(r.status_code, 403)
        self.assertEqual(be.applied, [])
        r = c.post(f"/api/incidents/{iid}/approve", json={"reason": "go", "approver": "mallory"}, headers=H("a"))
        self.assertEqual(r.status_code, 200, r.text)
        body = r.json()
        self.assertEqual(body["state"], "RESOLVED")
        self.assertEqual(body["approval"]["approver"], "alice")           # body 'approver' ignored
        self.assertTrue(c.get("/api/audit", headers=H("v")).json()["report"]["chain"]["ok"])

    def test_filters_config_and_cluster_views_label_the_source(self):
        c, app, be = client()
        app.state.engine.open_incident("demo", "web", [Signal("OOM_KILLED", "x")])
        self.assertEqual(len(c.get("/api/incidents?state=AWAITING_APPROVAL&namespace=demo", headers=H("v")).json()), 1)
        self.assertEqual(c.get("/api/incidents?state=RESOLVED", headers=H("v")).json(), [])
        self.assertEqual(c.get("/api/config", headers=H("v")).json()["source"], "LIVE CLUSTER")
        self.assertEqual(c.get("/api/cluster/deployments", headers=H("v")).json()["source"], "LIVE CLUSTER")

    def test_missing_incident_and_oversize_body(self):
        c, *_ = client()
        self.assertEqual(c.get("/api/incidents/HX-99999", headers=H("v")).status_code, 404)
        r = c.post("/api/incidents/HX-00001/reject", content=b"x" * 70000, headers={**H("a"), "content-type": "application/json"})
        self.assertEqual(r.status_code, 413)

    def test_scan_is_admin_only_and_metrics_render(self):
        c, *_ = client()
        self.assertEqual(c.post("/api/scan", headers=H("a")).status_code, 403)
        self.assertEqual(c.post("/api/scan", headers=H("r")).status_code, 200)
        m = c.get("/metrics").text
        self.assertIn("healix_up 1", m)
        self.assertIn("healix_audit_chain_ok 1", m)


class SimulationBackend(unittest.TestCase):
    """The original simulator, reached through the new interface, still drives the full workflow."""

    def test_simulated_oom_goes_through_healix_engine(self):
        from healix.engine import HealixEngine
        from healix.monitor import Monitor
        be = MockClusterBackend(seed=1)
        s = Settings(backend="mock", mode=APPROVAL, remediation_namespaces=("shop",), unhealthy_grace_s=0)
        eng = HealixEngine(be, HealixStore(), s, verify_stable_s=0)
        SCENARIOS["oom_killed"].inject(be.cluster)
        be.cluster.tick(5)
        opened = Monitor(be, eng, s).reconcile()
        self.assertEqual(len(opened), 1)
        v = eng.view(opened[0])
        self.assertEqual((v["source"], v["state"], v["diagnosis"]["category"]), ("SIMULATION", "AWAITING_APPROVAL", "OOM_KILLED"))
        self.assertEqual(eng.approve(opened[0], "alice")["state"], "RESOLVED")


class SimulatorRoutes(unittest.TestCase):
    def mock_client(self):
        s = Settings(backend="mock", mode=APPROVAL, remediation_namespaces=("shop",), unhealthy_grace_s=0)
        app = create_app(MockClusterBackend(seed=1), s, TOKENS, start_monitor=False, store=HealixStore())
        app.state.engine.verify_stable_s = 0
        return TestClient(app)

    def test_inject_scenario_opens_incident_and_requires_admin(self):
        c = self.mock_client()
        self.assertEqual(len(c.get("/api/simulate/scenarios", headers=H("v")).json()["scenarios"]), len(SCENARIOS))
        self.assertEqual(c.post("/api/simulate/oom_killed", headers=H("a")).status_code, 403)   # approver is not admin
        self.assertEqual(c.post("/api/simulate/nope", headers=H("r")).status_code, 404)
        r = c.post("/api/simulate/oom_killed", headers=H("r"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(r.json()["created"]), 1)
        inc = c.get("/api/incidents", headers=H("v")).json()
        self.assertEqual(inc[0]["state"] if isinstance(inc, list) else inc["incidents"][0]["state"], "AWAITING_APPROVAL")

    def test_simulate_routes_do_not_exist_on_a_live_backend(self):
        c, *_ = client()                                  # FakeBackend.live is True
        self.assertEqual(c.post("/api/simulate/oom_killed", headers=H("r")).status_code, 404)
        self.assertEqual(c.get("/api/simulate/scenarios", headers=H("v")).status_code, 404)


if __name__ == "__main__":
    unittest.main()
