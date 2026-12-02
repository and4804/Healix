"""Mock incident scenarios. Each one injects a realistic fault into the baseline cluster."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from .cluster import Cluster, image_name
from .models import ESCALATED, RESOLVED, ROLLED_BACK


@dataclass
class Scenario:
    id: str
    title: str
    namespace: str
    deployment: str
    description: str
    expected_state: str
    expected_category: str
    expected_action: str | None
    inject: Callable[[Cluster], None]


def _img_pull(c):
    c.deploy("shop", "cart", "release 1.4.2-rc1", image=image_name("shop", "cart", "1.4.2-rc1"))


def _oom(c):
    img = image_name("shop", "checkout", "2.1.0")
    c.register_image(img, min_memory_mi=400)
    c.deploy("shop", "checkout", "release 2.1.0", image=img)


def _missing_env(c):
    env = dict(c.dep("payments", "api")["env"])
    env.pop("DATABASE_URL")
    c.deploy("payments", "api", "config cleanup", env=env)


def _bad_release(c):
    img = image_name("search", "indexer", "2.3.0")
    c.register_image(img, min_memory_mi=256, fault="exception")
    c.deploy("search", "indexer", "release 2.3.0", image=img)


def _readiness(c):
    c.deploy("shop", "web", "probe tweak", readiness_port=9090)


def _cpu(c):
    c.deploy("search", "api", "raise cpu request", cpu_request_m=6000)


def _disk(c):
    c.inject_volume_fault("ledger", "db-writer")


def _stacked(c):
    img = image_name("payments", "worker", "3.1.0")
    c.register_image(img, required_env=["WORKER_QUEUE_URL"], min_memory_mi=768)
    c.deploy("payments", "worker", "release 3.1.0 with config cleanup", image=img, env={})


def _coredns(c):
    img = image_name("kube-system", "coredns", "1.12.0")
    c.register_image(img, min_memory_mi=300)
    c.deploy("kube-system", "coredns", "upgrade 1.12.0", image=img)


def _beyond_cap(c):
    img = image_name("shop", "recommender", "1.0.0")
    c.register_image(img, min_memory_mi=1800)
    c.deploy("shop", "recommender", "release 1.0.0", image=img)


def _segv(c):
    img = image_name("shop", "notifier", "1.2.0")
    c.register_image(img, min_memory_mi=64, fault="segv")
    c.deploy("shop", "notifier", "release 1.2.0", image=img)


SCENARIO_LIST = [
    Scenario("image_pull_backoff", "Image tag does not exist", "shop", "cart",
             "A release points cart at a tag that was never pushed.", RESOLVED, "image_pull_backoff", "set_image", _img_pull),
    Scenario("oom_killed", "Checkout killed for memory", "shop", "checkout",
             "A new checkout release needs more memory than its limit.", RESOLVED, "oom_killed", "set_memory_limit", _oom),
    Scenario("missing_env", "Payments API lost its database URL", "payments", "api",
             "A config cleanup removed DATABASE_URL from the deployment.", RESOLVED, "missing_env", "restore_env_from_configmap", _missing_env),
    Scenario("bad_release", "Indexer release crashes", "search", "indexer",
             "Release 2.3.0 throws an unhandled exception on start.", RESOLVED, "bad_release", "rollback_deployment", _bad_release),
    Scenario("readiness_port", "Web never becomes ready", "shop", "web",
             "The readiness probe was moved to port 9090; the app listens on 8080.", RESOLVED, "readiness_probe_failure", "set_readiness_port", _readiness),
    Scenario("unschedulable_cpu", "Search API cannot be scheduled", "search", "api",
             "The CPU request was raised above the size of any node.", RESOLVED, "unschedulable_resources", "set_cpu_request", _cpu),
    Scenario("disk_corruption", "Ledger writer hits disk errors", "ledger", "db-writer",
             "The data volume is corrupted. No configuration change can fix it.", ESCALATED, "disk_failure", None, _disk),
    Scenario("stacked_faults", "Worker has two hidden faults", "payments", "worker",
             "A missing variable hides a second fault; the first fix cannot succeed alone.", ROLLED_BACK, "missing_env", "restore_env_from_configmap", _stacked),
    Scenario("protected_namespace", "CoreDNS runs out of memory", "kube-system", "coredns",
             "A protected system namespace. The proposed fix must be blocked.", ESCALATED, "oom_killed", None, _coredns),
    Scenario("oom_beyond_cap", "Recommender needs more than policy allows", "shop", "recommender",
             "Doubling the limit would exceed the memory cap, so the plan must be blocked.", ESCALATED, "oom_killed", None, _beyond_cap),
    Scenario("unknown_crash", "Notifier crashes with an unknown signal", "shop", "notifier",
             "The logs match no known pattern, so the agent must not guess.", ESCALATED, "unknown_crash", None, _segv),
]
SCENARIOS = {s.id: s for s in SCENARIO_LIST}
