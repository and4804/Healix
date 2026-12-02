import unittest

from autoresolve.approval import ApprovalError

from healix.config import APPROVAL, AUTONOMOUS, OBSERVE, Settings
from healix.detector import Signal
from healix.engine import HealixEngine
from healix.store import HealixStore
from tests.healix_fakes import FakeBackend


class Clock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t


def make(mode=APPROVAL, fault="OOM", healed=("set_memory_limit",), ns="demo", **kw):
    be = FakeBackend()
    be.add(ns, "web", fault=fault, healed_by=healed, **kw)
    s = Settings(backend="kubernetes", mode=mode, remediation_namespaces=("demo",) if mode != OBSERVE else ())
    clk = Clock()
    eng = HealixEngine(be, HealixStore(), s, clock=clk, verify_stable_s=0)
    return eng, be, clk


def trigger(eng, ns="demo", typ="OOM_KILLED"):
    return eng.open_incident(ns, "web", [Signal(typ, "test signal")])


class ApprovalMode(unittest.TestCase):
    def test_full_workflow_resolves_only_after_verification(self):
        eng, be, _ = make()
        iid = trigger(eng)
        v = eng.view(iid)
        self.assertEqual(v["state"], "AWAITING_APPROVAL")
        self.assertEqual(be.applied, [])                      # nothing runs before approval
        self.assertEqual(v["diagnosis"]["category"], "OOM_KILLED")
        self.assertTrue(v["diagnosis"]["observed"] and v["diagnosis"]["hypotheses"])
        self.assertEqual(v["plan"]["actions"][0]["params"]["memory_mi"], 256)
        v = eng.approve(iid, "alice", "ok")
        self.assertEqual(v["state"], "RESOLVED")
        self.assertEqual(be.applied[0][2], "set_memory_limit")
        self.assertTrue(v["result"]["verification"]["passed"])
        rep = eng.audit()
        self.assertTrue(rep["chain"]["ok"])
        self.assertEqual((rep["executions"], rep["executions_without_approval"]), (1, []))

    def test_failed_verification_rolls_back_and_escalates(self):
        eng, be, _ = make()
        be.deps[("demo", "web")]["verify_ok"] = False
        iid = trigger(eng)
        v = eng.approve(iid, "alice")
        self.assertEqual(v["state"], "ROLLED_BACK")
        self.assertEqual(len(be.rollbacks), 1)
        self.assertFalse(v["result"]["verification"]["passed"])

    def test_apply_error_rolls_back(self):
        eng, be, _ = make()
        be.fail_calls.add("apply")
        v = eng.approve(trigger(eng), "alice")
        self.assertEqual(v["state"], "ROLLED_BACK")

    def test_drift_after_planning_refuses_execution(self):
        eng, be, _ = make()
        iid = trigger(eng)
        be.deps[("demo", "web")]["mem"] = 999               # someone else changed the deployment
        v = eng.approve(iid, "alice")
        self.assertEqual(v["state"], "ESCALATED")
        self.assertEqual(be.applied, [])
        self.assertIn("stale_plan", v["escalation_reason"])

    def test_system_actors_cannot_approve_and_double_decisions_fail(self):
        eng, be, _ = make()
        iid = trigger(eng)
        with self.assertRaises(ApprovalError):
            eng.approve(iid, "autoresolve")
        with self.assertRaises(ApprovalError):
            eng.reject(iid, "alice", "")
        eng.reject(iid, "alice", "not now")
        with self.assertRaises(ApprovalError):
            eng.approve(iid, "bob")
        self.assertEqual(be.applied, [])

    def test_approval_expires(self):
        eng, be, clk = make()
        iid = trigger(eng)
        clk.t += eng.s.approval_ttl_s + 1
        with self.assertRaises(ApprovalError) as cm:
            eng.approve(iid, "alice")
        self.assertEqual(cm.exception.code, "expired")
        self.assertEqual(be.applied, [])

    def test_tampered_plan_is_refused(self):
        eng, be, _ = make()
        iid = trigger(eng)
        plan = eng.store.get_incident(iid)["plan"]
        plan["actions"][0]["params"]["memory_mi"] = 2048
        eng.store.update_incident(iid, 1.0, plan=plan)
        with self.assertRaises(ApprovalError) as cm:
            eng.approve(iid, "alice")
        self.assertEqual(cm.exception.code, "tampered")
        self.assertEqual(be.applied, [])

    def test_dedup_one_open_incident_per_workload(self):
        eng, _, _ = make()
        self.assertIsNotNone(trigger(eng))
        self.assertIsNone(trigger(eng))
        self.assertEqual(len(eng.list()), 1)

    def test_protected_namespace_is_blocked_by_safety(self):
        eng, be, _ = make(ns="kube-system")
        iid = trigger(eng, "kube-system")
        v = eng.view(iid)
        self.assertEqual(v["state"], "ESCALATED")
        self.assertIn("protected", v["escalation_reason"])

    def test_crashloop_with_earlier_revision_proposes_medium_risk_rollback(self):
        eng, _, _ = make(fault="CRASH", healed=())
        v = eng.view(trigger(eng, typ="CRASH_LOOP"))
        self.assertEqual(v["state"], "AWAITING_APPROVAL")
        self.assertEqual(v["plan"]["actions"][0]["kind"], "rollback_deployment")
        self.assertEqual(v["plan"]["risk"], "medium")

    def test_backend_outage_during_evidence_fails_closed(self):
        eng, be, _ = make()
        be.fail_calls.add("api")
        iid = eng.store.create_incident(target="demo/web", namespace="demo", deployment="web", severity="high",
                                        type_="OOM_KILLED", title="t", now=1.0, mode=APPROVAL, source="x")
        eng.process(iid)
        self.assertEqual(eng.view(iid)["state"], "ESCALATED")
        self.assertEqual(be.applied, [])

    def test_evidence_gaps_are_recorded_not_invented(self):
        eng, be, _ = make()
        be.fail_calls.add("logs")
        v = eng.view(trigger(eng))
        self.assertTrue(any("logs" in g for g in v["evidence"]["gaps"]))
        self.assertTrue(any("log" in m for m in v["diagnosis"]["missing_information"]))


class NoPlan(unittest.TestCase):
    def test_unschedulable_escalates_with_manual_recommendation(self):
        eng, be, _ = make(fault="UNSCHED", healed=())
        v = eng.view(eng.open_incident("demo", "web", [Signal("UNSCHEDULABLE", "0/3 nodes: Insufficient cpu")]))
        self.assertEqual(v["state"], "ESCALATED")
        self.assertIn("no automated", v["escalation_reason"])
        self.assertEqual(be.applied, [])


class ObserveMode(unittest.TestCase):
    def test_observe_diagnoses_but_never_modifies(self):
        eng, be, _ = make(mode=OBSERVE)
        iid = trigger(eng)
        v = eng.view(iid)
        self.assertEqual(v["state"], "ANALYZED")
        self.assertIsNotNone(v["diagnosis"])
        self.assertTrue(any(e["type"] == "observe_only" for e in v["events"]))
        with self.assertRaises(ApprovalError):
            eng.approve(iid, "alice")
        self.assertEqual((be.applied, be.rollbacks), ([], []))


class AutonomousMode(unittest.TestCase):
    def test_low_risk_plan_runs_without_human(self):
        eng, be, _ = make(mode=AUTONOMOUS)
        v = eng.view(trigger(eng))
        self.assertEqual(v["state"], "RESOLVED")
        self.assertEqual(v["approval"]["decision"], "policy_authorized")
        self.assertEqual(be.applied[0][2], "set_memory_limit")
        self.assertTrue(eng.audit()["chain"]["ok"])

    def test_medium_risk_still_requires_human(self):
        eng, be, _ = make(mode=AUTONOMOUS, fault="IMAGE_PULL", healed=("rollback_deployment",))
        v = eng.view(trigger(eng, typ="IMAGE_PULL_BACKOFF"))
        self.assertEqual(v["state"], "AWAITING_APPROVAL")
        self.assertEqual(be.applied, [])
        self.assertTrue(any(e["type"] == "autonomy_declined" for e in v["events"]))
        self.assertEqual(eng.approve(v["id"], "alice")["state"], "RESOLVED")

    def test_autonomous_respects_rate_limit(self):
        eng, be, _ = make(mode=AUTONOMOUS)
        eng.s = Settings(backend="kubernetes", mode=AUTONOMOUS, remediation_namespaces=("demo",), rate_limit_per_hour=1)
        eng.policy.s = eng.s
        self.assertEqual(eng.view(trigger(eng))["state"], "RESOLVED")
        be.deps[("demo", "web")].update(fault="OOM")
        v = eng.view(trigger(eng))
        self.assertEqual(v["state"], "ESCALATED")
        self.assertIn("rate_limit", v["escalation_reason"])
        self.assertEqual(len(be.applied), 1)


if __name__ == "__main__":
    unittest.main()
