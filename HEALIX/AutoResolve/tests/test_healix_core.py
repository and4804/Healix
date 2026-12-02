import unittest

from healix.backends.base import ContainerInfo, DeploymentInfo, PodInfo
from healix.config import APPROVAL, AUTONOMOUS, ConfigError, Settings
from healix.detector import detect, is_unhealthy
from healix.safety import SafetyPolicy
from tests.healix_fakes import FakeBackend


def dep(**kw):
    base = dict(name="web", namespace="shop", replicas=2, ready_replicas=2, updated_replicas=2, available_replicas=2,
                generation=1, observed_generation=1, revision=1, images=["a:1"])
    return DeploymentInfo(**{**base, **kw})


def pod(reason="", last="", restarts=0, ready=False, phase="Running", unsched=None):
    return PodInfo(name="p", namespace="shop", phase=phase, ready=ready, unschedulable_message=unsched,
                   containers=[ContainerInfo("app", "a:1", ready=ready, restarts=restarts, reason=reason, last_reason=last)])


class ConfigTests(unittest.TestCase):
    def test_defaults_are_safe(self):
        s = Settings.from_env({})
        self.assertEqual((s.mode, s.backend, s.remediation_namespaces), (APPROVAL, "mock", ()))
        self.assertEqual(s.data_source, "SIMULATION")

    def test_invalid_values_refuse_to_start(self):
        for env in ({"HEALIX_MODE": "YOLO"}, {"HEALIX_BACKEND": "x"}, {"HEALIX_MAX_REPLICAS": "abc"},
                    {"HEALIX_RECONCILE_INTERVAL_S": "0"}):
            with self.assertRaises(ConfigError, msg=env):
                Settings.from_env(env)

    def test_autonomous_needs_explicit_allowlist(self):
        with self.assertRaises(ConfigError):
            Settings.from_env({"HEALIX_MODE": "AUTONOMOUS"})
        s = Settings.from_env({"HEALIX_MODE": "AUTONOMOUS", "HEALIX_REMEDIATION_NAMESPACES": "demo"})
        self.assertEqual(s.mode, AUTONOMOUS)

    def test_protected_namespaces_cannot_be_allowlisted(self):
        with self.assertRaises(ConfigError):
            Settings.from_env({"HEALIX_REMEDIATION_NAMESPACES": "kube-system"})


class DetectorTests(unittest.TestCase):
    def types(self, d, pods):
        return [s.type for s in detect(d, pods)]

    def test_healthy_has_no_signals(self):
        self.assertEqual(self.types(dep(), [pod(ready=True)]), [])

    def test_crashloop_oom_imagepull_unschedulable(self):
        self.assertEqual(self.types(dep(ready_replicas=0), [pod("CrashLoopBackOff", restarts=5)]), ["CRASH_LOOP"])
        self.assertEqual(self.types(dep(), [pod("CrashLoopBackOff", "OOMKilled", 5)])[:2], ["OOM_KILLED", "CRASH_LOOP"])
        self.assertEqual(self.types(dep(), [pod("ImagePullBackOff")]), ["IMAGE_PULL_BACKOFF"])
        self.assertEqual(self.types(dep(), [pod(phase="Pending", unsched="0/3 nodes: Insufficient cpu")]), ["UNSCHEDULABLE"])

    def test_not_ready_and_stuck_rollout(self):
        self.assertEqual(self.types(dep(), [pod()]), ["NOT_READY"])
        stuck = dep(conditions=[{"type": "Progressing", "status": "False", "reason": "ProgressDeadlineExceeded"}])
        self.assertEqual(self.types(stuck, []), ["ROLLOUT_STUCK"])

    def test_old_restarts_on_healthy_workload_are_not_an_incident(self):
        sigs = detect(dep(), [pod(restarts=9, ready=True)])
        self.assertFalse(is_unhealthy(dep(), sigs))


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.s = Settings(mode=AUTONOMOUS, remediation_namespaces=("demo",))
        self.be = FakeBackend()
        self.be.add("demo", "web", fault="OOM")
        self.be.add("kube-system", "dns", fault="OOM")
        self.pol = SafetyPolicy(self.s)

    def plan(self, ns="demo", kind="set_memory_limit", params=None, risk="low"):
        return {"namespace": ns, "deployment": "web" if ns == "demo" else "dns", "risk": risk,
                "actions": [{"kind": kind, "params": params or {"memory_mi": 256}}]}

    def test_allows_bounded_low_risk(self):
        r = self.pol.check_plan(self.plan(), self.be)
        self.assertTrue(r["allowed"], r["violations"])
        self.assertTrue(self.pol.autonomous_eligible(self.plan(), r)[0])

    def test_blocks_protected_and_unlisted_namespaces(self):
        self.assertFalse(self.pol.check_plan(self.plan("kube-system"), self.be)["allowed"])
        self.be.add("other", "web")
        p = self.plan(); p["namespace"] = "other"
        self.assertFalse(self.pol.check_plan(p, self.be)["allowed"])

    def test_blocks_unlisted_actions_and_out_of_bounds(self):
        self.assertFalse(self.pol.check_plan(self.plan(kind="delete_namespace", params={}), self.be)["allowed"])
        self.assertFalse(self.pol.check_plan(self.plan(params={"memory_mi": 10**6}), self.be)["allowed"])
        self.assertFalse(self.pol.check_plan(self.plan(kind="scale_deployment", params={"replicas": 0}, risk="medium"), self.be)["allowed"])

    def test_autonomous_never_runs_medium_risk(self):
        p = self.plan(kind="rollback_deployment", params={"to_revision": 1}, risk="medium")
        r = self.pol.check_plan(p, self.be)
        self.assertTrue(r["allowed"], r["violations"])
        self.assertFalse(self.pol.autonomous_eligible(p, r)[0])

    def test_rate_limit_and_fail_closed(self):
        self.assertFalse(self.pol.check_plan(self.plan(), self.be, recent_actions=99)["allowed"])
        self.assertFalse(self.pol.check_plan({"namespace": "demo"}, self.be)["allowed"])   # malformed -> refused


if __name__ == "__main__":
    unittest.main()
