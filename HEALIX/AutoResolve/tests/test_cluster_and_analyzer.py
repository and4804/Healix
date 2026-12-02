import unittest

from autoresolve import analyzer
from autoresolve.cluster import Cluster
from autoresolve.scenarios import SCENARIO_LIST


class ClusterTests(unittest.TestCase):
    def test_baseline_is_healthy(self):
        c = Cluster.baseline(0)
        self.assertTrue(all(r["healthy"] for r in c.summary()))
        self.assertEqual(len(c.summary()), 11)

    def test_every_scenario_breaks_exactly_its_target(self):
        for sc in SCENARIO_LIST:
            c = Cluster.baseline(0)
            sc.inject(c)
            c.tick(5)
            bad = {(ns, n) for ns, n in c.unhealthy()}
            self.assertEqual(bad, {(sc.namespace, sc.deployment)}, sc.id)

    def test_deterministic_for_seed(self):
        a, b = Cluster.baseline(3), Cluster.baseline(3)
        self.assertEqual(a.to_dict(), b.to_dict())
        self.assertNotEqual(a.to_dict()["deployments"]["shop/cart"]["pods"][0]["name"],
                            Cluster.baseline(4).to_dict()["deployments"]["shop/cart"]["pods"][0]["name"])

    def test_roundtrip_preserves_rng(self):
        a = Cluster.baseline(1)
        b = Cluster.from_dict(a.to_dict())
        a.tick(3); b.tick(3)
        self.assertEqual(a.to_dict(), b.to_dict())

    def test_snapshot_restore(self):
        c = Cluster.baseline(0)
        snap = c.snapshot("shop", "cart")
        c.apply("shop", "cart", "set_memory_limit", {"memory_mi": 999})
        self.assertTrue(c.restore(snap)["spec_matches_snapshot"])

    def test_preview_does_not_mutate(self):
        c = Cluster.baseline(0)
        fp = c.fingerprints()
        diff = c.preview("shop", "cart", [("set_memory_limit", {"memory_mi": 512})])
        self.assertEqual(diff, [{"field": "memory_limit_mi", "from": 256, "to": 512}])
        self.assertEqual(fp, c.fingerprints())


class AnalyzerTests(unittest.TestCase):
    def test_each_scenario_is_diagnosed_from_observables(self):
        for sc in SCENARIO_LIST:
            c = Cluster.baseline(0)
            sc.inject(c); c.tick(5)
            d = analyzer.analyze(c.describe(sc.namespace, sc.deployment), c.logs(sc.namespace, sc.deployment, 80))
            self.assertEqual(d.category, sc.expected_category, sc.id)

    def test_unknown_crash_is_low_confidence_and_not_healable(self):
        sc = next(s for s in SCENARIO_LIST if s.id == "unknown_crash")
        c = Cluster.baseline(0); sc.inject(c); c.tick(5)
        d = analyzer.analyze(c.describe("shop", "notifier"), c.logs("shop", "notifier", 80))
        self.assertFalse(d.self_healable)
        self.assertLess(d.confidence, analyzer.MIN_CONFIDENCE)

    def test_bad_release_needs_a_recent_change(self):
        sc = next(s for s in SCENARIO_LIST if s.id == "bad_release")
        c = Cluster.baseline(0); sc.inject(c); c.tick(5)
        view = c.describe("search", "indexer")
        view["last_known_good"] = view["revision"]
        d = analyzer.analyze(view, c.logs("search", "indexer", 80))
        self.assertFalse(d.self_healable)

    def test_healthy_logs_yield_no_symptoms(self):
        c = Cluster.baseline(0)
        d = analyzer.analyze(c.describe("shop", "cart"), c.logs("shop", "cart", 80))
        self.assertEqual(d.category, "no_symptoms")
        self.assertFalse(d.self_healable)
