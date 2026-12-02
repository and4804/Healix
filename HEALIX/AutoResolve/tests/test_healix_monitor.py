import threading
import time
import unittest

from healix.backends.base import BackendError
from healix.config import APPROVAL, Settings
from healix.engine import HealixEngine
from healix.monitor import Monitor
from healix.store import HealixStore
from tests.healix_fakes import FakeBackend


class Clock:
    def __init__(self): self.t = 1000.0
    def __call__(self): return self.t


def make(grace=60.0, **kw):
    be = FakeBackend()
    be.add("demo", "web", fault="OOM", healed_by=("set_memory_limit",))
    be.add("demo", "ok")
    s = Settings(backend="kubernetes", mode=APPROVAL, remediation_namespaces=("demo",), unhealthy_grace_s=grace,
                 backoff_initial_s=0.01, backoff_max_s=0.05, reconcile_interval_s=1, **kw)
    clk = Clock()
    eng = HealixEngine(be, HealixStore(), s, clock=clk, verify_stable_s=0)
    return Monitor(be, eng, s, clock=clk), be, eng, clk


class Detection(unittest.TestCase):
    def test_grace_period_then_incident_and_healthy_workloads_ignored(self):
        mon, be, eng, clk = make(grace=60)
        self.assertEqual(mon.reconcile(), [])                 # first sighting: inside grace period
        clk.t += 61
        opened = mon.reconcile()
        self.assertEqual(len(opened), 1)
        self.assertEqual(eng.view(opened[0])["deployment"], "web")
        clk.t += 61
        self.assertEqual(mon.reconcile(), [])                 # deduplicated

    def test_recovery_inside_grace_period_clears_timer(self):
        mon, be, eng, clk = make(grace=60)
        mon.reconcile()
        be.deps[("demo", "web")]["fault"] = None
        mon.reconcile()
        be.deps[("demo", "web")]["fault"] = "OOM"
        clk.t += 61
        self.assertEqual(mon.reconcile(), [])                 # timer restarted, not carried over

    def test_api_outage_is_degraded_not_healthy(self):
        mon, be, eng, clk = make(grace=0)
        be.fail_calls.add("api")
        self.assertEqual(mon.reconcile(), [])
        st = mon.status()["reconcile"]
        self.assertEqual(st["status"], "degraded")
        self.assertIn("connection refused", st["last_error"])
        be.fail_calls.clear()
        self.assertEqual(len(mon.reconcile()), 1)             # recovers by itself
        self.assertEqual(mon.status()["reconcile"]["status"], "ok")

    def test_namespace_scoping(self):
        mon, *_ = make(grace=0, watch_namespaces=("other",))
        self.assertEqual(mon.reconcile(), [])


class WatchReconnect(unittest.TestCase):
    def test_watch_reconnects_with_backoff_and_triggers_evaluation(self):
        mon, be, eng, clk = make(grace=0)
        be.watch_script = [BackendError("stream reset"), BackendError("stream reset"),
                           [("MODIFIED", "demo", "web")]]
        t = threading.Thread(target=mon._watch_loop, args=("pods",), daemon=True)
        t.start()
        deadline = time.time() + 3
        while time.time() < deadline and not mon.dirty:
            time.sleep(0.01)
        mon.stop_event.set()
        t.join(2)
        st = mon.state["pods"]
        self.assertGreaterEqual(st["reconnects"], 2)
        self.assertIn(("demo", "web"), mon.dirty)

    def test_backend_without_watch_support_falls_back_to_reconcile(self):
        mon, be, *_ = make()
        mon._watch_loop("pods")                               # FakeBackend.watch raises NotImplementedError
        self.assertEqual(mon.state["pods"]["status"], "unsupported")

    def test_threads_start_and_stop_cleanly(self):
        mon, be, eng, clk = make(grace=0)
        mon.start()
        deadline = time.time() + 3
        while time.time() < deadline and not eng.list():
            time.sleep(0.02)
        self.assertEqual(len(eng.list()), 1)                  # background reconcile found it, no dashboard involved
        self.assertTrue(mon.status()["running"])
        mon.stop()
        self.assertFalse(mon.status()["running"])
        self.assertFalse(any(t.is_alive() for t in mon.threads))


if __name__ == "__main__":
    unittest.main()
