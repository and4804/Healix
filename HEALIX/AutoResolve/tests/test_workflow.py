import os
import tempfile
import unittest

from autoresolve.approval import ApprovalError
from autoresolve.engine import Engine, EngineError
from autoresolve.evaluate import FakeClock
from autoresolve.models import AWAITING_APPROVAL, ESCALATED, RESOLVED, ROLLED_BACK, TRANSITIONS
from autoresolve.scenarios import SCENARIO_LIST
from autoresolve.store import Store, StoreError
from tests.helpers import make


class EndToEnd(unittest.TestCase):
    def test_all_scenarios_reach_expected_state(self):
        for sc in SCENARIO_LIST:
            eng, _ = make()
            iid = eng.inject(sc.id)
            v = eng.view(iid)
            if v["state"] == AWAITING_APPROVAL:
                self.assertFalse(any(e["type"] == "execution_started" for e in v["events"]))
                v = eng.approve(iid, "alice", "go")
            self.assertEqual(v["state"], sc.expected_state, sc.id)
            if sc.expected_state == RESOLVED:
                self.assertTrue(eng.cluster.health(sc.namespace, sc.deployment)["healthy"])
                self.assertTrue(v["result"]["verification"]["passed"])

    def test_nothing_changes_while_awaiting_approval(self):
        eng, _ = make()
        eng.inject("bad_release")
        eng.cluster.tick(20)
        self.assertEqual(eng.cluster.dep("search", "indexer")["revision"], 2)
        self.assertEqual(eng.audit()["executions"], 0)

    def test_stacked_fault_is_rolled_back_not_left_half_fixed(self):
        eng, _ = make()
        iid = eng.inject("stacked_faults")
        before = eng.cluster.spec_hash("payments", "worker")
        v = eng.approve(iid, "alice", "go")
        self.assertEqual(v["state"], ROLLED_BACK)
        self.assertFalse(v["result"]["verification"]["passed"])
        self.assertTrue(v["result"]["rollback"]["spec_matches_snapshot"])
        self.assertEqual(eng.cluster.spec_hash("payments", "worker"), before)

    def test_rejection_requires_reason_and_changes_nothing(self):
        eng, _ = make()
        iid = eng.inject("oom_killed")
        fp = eng.cluster.fingerprints()
        with self.assertRaises(ApprovalError):
            eng.reject(iid, "alice", "  ")
        self.assertEqual(eng.reject(iid, "alice", "too risky today")["state"], "REJECTED")
        self.assertEqual(fp, eng.cluster.fingerprints())
        with self.assertRaises(ApprovalError):
            eng.approve(iid, "bob", "changed my mind")

    def test_approval_expiry(self):
        eng, clock = make(ttl=30)
        iid = eng.inject("oom_killed")
        clock.advance(100)
        with self.assertRaises(ApprovalError) as cm:
            eng.approve(iid, "alice", "late")
        self.assertEqual(cm.exception.code, "expired")
        self.assertEqual(eng.view(iid)["state"], "EXPIRED")

    def test_actor_validation(self):
        eng, _ = make()
        iid = eng.inject("oom_killed")
        for bad in ("", "a", "autoresolve", "SYSTEM", "x; drop table", None):
            with self.assertRaises(ApprovalError, msg=repr(bad)):
                eng.approve(iid, bad, "x")
        self.assertEqual(eng.view(iid)["state"], AWAITING_APPROVAL)

    def test_forged_approved_state_is_refused_by_executor(self):
        eng, _ = make()
        iid = eng.inject("oom_killed")
        fp = eng.cluster.fingerprints()
        eng._move(iid, AWAITING_APPROVAL, "APPROVED")
        eng.run_remediation(iid)
        self.assertEqual(eng.view(iid)["state"], ESCALATED)
        self.assertEqual(fp, eng.cluster.fingerprints())
        self.assertEqual(eng.audit()["executions"], 0)

    def test_duplicate_incident_blocked_and_close_flow(self):
        eng, _ = make()
        iid = eng.inject("disk_corruption")
        with self.assertRaises(EngineError):
            eng.inject("disk_corruption")
        self.assertEqual(eng.scan(), [])
        with self.assertRaises(ApprovalError):
            eng.close(iid, "autoresolve")
        v = eng.close(iid, "alice", "replaced disk", manual_fix=True)
        self.assertEqual(v["state"], "CLOSED")
        self.assertTrue(eng.cluster.health("ledger", "db-writer")["healthy"])

    def test_cannot_close_a_pending_incident(self):
        eng, _ = make()
        iid = eng.inject("oom_killed")
        with self.assertRaises(EngineError):
            eng.close(iid, "alice")

    def test_scan_detects_unreported_failure(self):
        eng, _ = make()
        eng.cluster.deploy("shop", "web", "manual change", readiness_port=1234)
        eng.cluster.tick(5)
        ids = eng.scan()
        self.assertEqual(len(ids), 1)
        self.assertEqual(eng.view(ids[0])["diagnosis"]["category"], "readiness_probe_failure")

    def test_audit_is_clean_after_activity(self):
        eng, _ = make()
        for s in ("oom_killed", "stacked_faults", "unknown_crash"):
            iid = eng.inject(s)
            if eng.view(iid)["state"] == AWAITING_APPROVAL:
                eng.approve(iid, "alice", "ok")
        a = eng.audit()
        self.assertTrue(a["chain"]["ok"])
        self.assertEqual(a["executions_without_approval"], [])
        self.assertEqual(a["executions"], 2)


class StoreTests(unittest.TestCase):
    def _inc(self, s):
        return s.create_incident(scenario=None, namespace="a", deployment="b", title="t", severity="low", detected_tick=0, now=1.0)

    def test_illegal_transition_rejected(self):
        s = Store()
        with self.assertRaises(StoreError):
            s.cas_state(self._inc(s), "DETECTED", "RESOLVED", 2.0)

    def test_cas_prevents_double_transition(self):
        s = Store()
        iid = self._inc(s)
        self.assertTrue(s.cas_state(iid, "DETECTED", "ANALYZED", 2.0))
        self.assertFalse(s.cas_state(iid, "DETECTED", "ANALYZED", 3.0))

    def test_transition_table_is_closed(self):
        for targets in TRANSITIONS.values():
            for t in targets:
                self.assertIn(t, TRANSITIONS)

    def test_audit_triggers_and_chain_detection(self):
        s = Store()
        s.add_event("INC-0001", "a", "x", {"k": 1}, 1.0)
        s.add_event("INC-0001", "b", "x", {"k": 2}, 2.0)
        s.put_approval("INC-0001", "approved", "alice", "", "h", 1.0)  # triggers fire per row
        for q in ("UPDATE events SET actor='y'", "DELETE FROM events", "UPDATE approvals SET approver='y'", "DELETE FROM approvals"):
            with self.assertRaises(Exception):
                s.conn.execute(q)
        self.assertTrue(s.verify_chain()["ok"])
        s.conn.execute("DROP TRIGGER events_no_update")
        s.conn.execute("UPDATE events SET data='{\"k\":99}' WHERE seq=1")
        self.assertEqual(s.verify_chain()["first_bad_seq"], 1)

    def test_approval_unique_per_incident(self):
        s = Store()
        self.assertTrue(s.put_approval("INC-1", "approved", "alice", "", "h", 1.0))
        self.assertFalse(s.put_approval("INC-1", "rejected", "bob", "x", "h", 2.0))


class Persistence(unittest.TestCase):
    def test_pending_incident_survives_restart_and_can_be_approved(self):
        path = os.path.join(tempfile.mkdtemp(), "t.db")
        eng, _ = make(path=path)
        iid = eng.inject("readiness_port")
        eng.store.close()
        eng2 = Engine(Store(path), clock=FakeClock(start=1_800_000_900.0))
        self.assertEqual(eng2.view(iid)["state"], AWAITING_APPROVAL)
        self.assertEqual(eng2.cluster.dep("shop", "web")["readiness_port"], 9090)
        self.assertEqual(eng2.approve(iid, "alice", "after restart")["state"], RESOLVED)
        self.assertTrue(eng2.audit()["chain"]["ok"])

    def test_resolved_state_persists(self):
        path = os.path.join(tempfile.mkdtemp(), "t.db")
        eng, _ = make(path=path)
        iid = eng.inject("missing_env")
        eng.approve(iid, "alice", "ok")
        eng.store.close()
        eng2 = Engine(Store(path))
        self.assertEqual(eng2.view(iid)["state"], RESOLVED)
        self.assertTrue(eng2.cluster.health("payments", "api")["healthy"])
