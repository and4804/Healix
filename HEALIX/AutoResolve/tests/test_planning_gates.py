"""Rollback gate for crash-loops and approver identity in the audit trail."""
import unittest

from autoresolve.scenarios import SCENARIOS
from healix.backends.mock import MockClusterBackend
from healix.config import APPROVAL, Settings
from healix.diagnosis import GroqDiagnoser, RuleDiagnoser
from healix.engine import HealixEngine
from healix.monitor import Monitor
from healix.store import HealixStore
from tests.test_ai_layer import FakeLLM


def run(scenario, diagnoser=None):
    be = MockClusterBackend(seed=1)
    s = Settings(backend="mock", mode=APPROVAL, remediation_namespaces=("shop", "search", "payments"), unhealthy_grace_s=0)
    eng = HealixEngine(be, HealixStore(), s, diagnoser=diagnoser, verify_stable_s=0)
    SCENARIOS[scenario].inject(be.cluster)
    be.cluster.tick(5)
    opened = Monitor(be, eng, s).reconcile()
    return eng, opened


class CrashLoopRollbackGate(unittest.TestCase):
    def test_unknown_crash_escalates_instead_of_guessing(self):
        eng, opened = run("unknown_crash")
        v = eng.view(opened[0])
        self.assertEqual(v["state"], "ESCALATED")
        self.assertIsNone(v.get("plan"))
        self.assertIn("not established", v["escalation_reason"])

    def test_crash_with_known_log_pattern_still_gets_a_rollback_plan(self):
        eng, opened = run("bad_release")                      # logs contain an exception
        v = eng.view(opened[0])
        self.assertEqual(v["state"], "AWAITING_APPROVAL")
        self.assertEqual(v["plan"]["actions"][0]["kind"], "rollback_deployment")
        self.assertTrue(v["diagnosis"]["log_hints"])

    def test_llm_claims_cannot_open_the_gate(self):
        llm = FakeLLM({"summary": "definitely a bad release, roll back", "confidence": 1.0,
                       "inferences": ["bad release"], "hypotheses": [{"cause": "bad release"}],
                       "missing_information": [], "recommended_actions": ["roll back"]})
        eng, opened = run("unknown_crash", GroqDiagnoser(client=llm))
        v = eng.view(opened[0])
        self.assertIn(v["diagnosis"]["source"], ("groq", "groq_rag"))
        self.assertEqual(v["state"], "ESCALATED")
        self.assertIsNone(v.get("plan"))


class AuditIdentity(unittest.TestCase):
    def test_approval_events_are_attributed_to_the_human(self):
        eng, opened = run("oom_killed")
        eng.approve(opened[0], "alice", "ok")
        events = eng.store.events(incident_id=opened[0])
        granted = [e for e in events if e["type"] == "approval_granted"]
        self.assertEqual(len(granted), 1)
        self.assertEqual(granted[0]["actor"], "alice")

    def test_chain_still_verifies(self):
        eng, opened = run("oom_killed")
        eng.approve(opened[0], "alice", "ok")
        self.assertTrue(eng.store.verify_chain()["ok"])


if __name__ == "__main__":
    unittest.main()
