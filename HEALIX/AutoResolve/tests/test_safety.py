import unittest

from autoresolve.cluster import Cluster
from autoresolve.models import Action, Plan
from autoresolve.safety import Policy


def plan(ns, name, *actions, risk="low"):
    return Plan("INC-0001", ns, name, "x", [Action(k, p) for k, p in actions], risk, "t", 1, "fp")


class SafetyTests(unittest.TestCase):
    def setUp(self):
        self.c, self.p = Cluster.baseline(0), Policy()

    def ok(self, pl):
        return self.p.check_plan(pl, self.c)["allowed"]

    def test_allows_reasonable_memory_bump(self):
        self.assertTrue(self.ok(plan("shop", "cart", ("set_memory_limit", {"memory_mi": 512}))))

    def test_blocks_protected_namespace(self):
        self.assertFalse(self.ok(plan("kube-system", "coredns", ("set_memory_limit", {"memory_mi": 340}))))

    def test_blocks_memory_above_cap_below_floor_and_wrong_types(self):
        for v in (4096, 10, True, "512", None):
            self.assertFalse(self.ok(plan("shop", "cart", ("set_memory_limit", {"memory_mi": v}))), v)

    def test_blocks_scale_to_zero_and_excess(self):
        for v in (0, -1, 500):
            self.assertFalse(self.ok(plan("shop", "web", ("scale_deployment", {"replicas": v}))), v)
        self.assertTrue(self.ok(plan("shop", "web", ("scale_deployment", {"replicas": 4}))))

    def test_blocks_unknown_actions(self):
        for k in ("delete_namespace", "exec", "delete_pvc", "scale_to_zero"):
            self.assertFalse(self.ok(plan("shop", "cart", (k, {}))), k)

    def test_blocks_unknown_target(self):
        self.assertFalse(self.ok(plan("shop", "ghost", ("restart_deployment", {}))))

    def test_blocks_too_many_actions(self):
        self.assertFalse(self.ok(plan("shop", "cart", *[("restart_deployment", {})] * 3)))

    def test_blocks_high_risk(self):
        self.assertFalse(self.ok(plan("shop", "cart", ("restart_deployment", {}), risk="high")))

    def test_image_must_be_previously_deployed_and_same_repo(self):
        self.assertFalse(self.ok(plan("shop", "cart", ("set_image", {"image": "evil.io/miner:latest"}))))
        self.assertFalse(self.ok(plan("shop", "cart", ("set_image", {"image": "registry.local/shop/checkout:2.0.3"}))))
        self.assertTrue(self.ok(plan("shop", "cart", ("set_image", {"image": "registry.local/shop/cart:1.4.1"}))))

    def test_env_restore_rejects_secrets_and_unknown_keys(self):
        self.c.configmaps["payments"]["DB_PASSWORD"] = "hunter2"
        for key in ("DB_PASSWORD", "NOT_THERE", "lower; rm -rf"):
            self.assertFalse(self.ok(plan("payments", "api", ("restore_env_from_configmap", {"key": key}))), key)
        self.assertTrue(self.ok(plan("payments", "api", ("restore_env_from_configmap", {"key": "DATABASE_URL"}))))

    def test_rollback_must_target_known_good_revision(self):
        self.c.deploy("shop", "cart", "bad", memory_limit_mi=10)
        self.assertFalse(self.ok(plan("shop", "cart", ("rollback_deployment", {"to_revision": 2}))))
        self.assertFalse(self.ok(plan("shop", "cart", ("rollback_deployment", {"to_revision": 99}))))
        self.assertTrue(self.ok(plan("shop", "cart", ("rollback_deployment", {"to_revision": 1}))))
