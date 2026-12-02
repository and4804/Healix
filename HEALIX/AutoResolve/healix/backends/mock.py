"""SIMULATION backend: adapts the original AutoResolve mock cluster to the ClusterBackend interface.

Everything served from here is simulated. The API reports data_source=SIMULATION for it.
"""
from __future__ import annotations

from autoresolve.cluster import Cluster

from ..util import canonical, sha256
from .base import (BackendError, ClusterBackend, ContainerInfo, DeploymentInfo, EventInfo, NotFound, PodInfo,
                   RevisionInfo)


class MockClusterBackend(ClusterBackend):
    name, live = "mock", False

    def __init__(self, cluster: Cluster | None = None, seed: int = 0):
        self.cluster = cluster or Cluster.baseline(seed)

    def _d(self, ns, name):
        try:
            return self.cluster.dep(ns, name)
        except Exception:  # noqa: BLE001
            raise NotFound(f"{ns}/{name} not found") from None

    def list_namespaces(self):
        return sorted({d["namespace"] for d in self.cluster.deployments.values()})

    def get_deployment(self, ns, name):
        d = self._d(ns, name)
        h = self.cluster.health(ns, name)
        return DeploymentInfo(name=name, namespace=ns, replicas=d["replicas"], ready_replicas=h["ready"],
                              updated_replicas=d["replicas"], available_replicas=h["ready"], generation=d["revision"],
                              observed_generation=d["revision"], revision=d["revision"], images=[d["image"]],
                              selector={"app": name})

    def list_deployments(self, namespace=None):
        return [self.get_deployment(d["namespace"], d["name"]) for d in self.cluster.deployments.values()
                if namespace in (None, d["namespace"])]

    def list_pods(self, namespace=None, selector=None):
        out = []
        for d in self.cluster.deployments.values():
            if namespace not in (None, d["namespace"]) or (selector and selector.get("app") != d["name"]):
                continue
            for p in d["pods"]:
                waiting = p["status"] in ("ImagePullBackOff", "CrashLoopBackOff")
                last = "OOMKilled" if p["reason"] == "OOMKilled" else ""
                c = ContainerInfo("app", d["image"], ready=p["ready"], restarts=p["restarts"],
                                  state="Waiting" if waiting else "Running", reason=p["status"] if waiting else "",
                                  last_reason=last, memory_limit_mi=d["memory_limit_mi"], cpu_request_m=d["cpu_request_m"])
                out.append(PodInfo(p["name"], d["namespace"], "Pending" if p["status"] == "Pending" else "Running", p["ready"],
                                   owner=d["name"], containers=[c],
                                   unschedulable_message="0/3 nodes are available: Insufficient cpu." if p["reason"] == "Unschedulable" else None))
        return out

    def get_pod_logs(self, ns, pod, container=None, tail=100):
        for d in self.cluster.deployments.values():
            if d["namespace"] == ns and any(p["name"] == pod for p in d["pods"]):
                return [l for l in d["logs"][-300:] if f" {pod} " in l][-tail:]
        return []

    def get_previous_container_logs(self, ns, pod, container=None, tail=100):
        return []

    def get_events(self, ns, name=None):
        return []

    def get_metrics(self, ns, name):
        return {"available": False, "source": "simulation"}

    def get_health(self, ns, name):
        h = self.cluster.health(ns, name)
        return {"healthy": h["healthy"], "desired": h["desired"], "ready": h["ready"]}

    def list_revisions(self, ns, name):
        return [RevisionInfo(h["revision"], f"{name}-r{h['revision']}", [h["image"]], None, 0) for h in self._d(ns, name)["history"]]

    def fingerprint(self, ns, name):
        return self.cluster.fingerprint(ns, name)

    def snapshot(self, ns, name):
        return self.cluster.snapshot(ns, name)

    def apply_remediation(self, ns, name, kind, params):
        try:
            return self.cluster.apply(ns, name, kind, params)
        except Exception as e:  # noqa: BLE001
            raise BackendError(str(e)) from e

    def rollback(self, snapshot):
        return self.cluster.restore(snapshot)

    def verify_health(self, ns, name, timeout_s=120.0, stable_s=15.0):
        for _ in range(10):
            self.cluster.tick()
        h = self.cluster.health(ns, name)
        return {"passed": h["healthy"], "checks": [{"name": "rollout_complete", "ok": h["healthy"], "detail": f"{h['ready']}/{h['desired']} ready"}],
                "final": h}
