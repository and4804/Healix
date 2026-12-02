"""In-memory ClusterBackend used to test the engine and monitor without a cluster."""
from healix.backends.base import (BackendError, ClusterBackend, ContainerInfo, DeploymentInfo, EventInfo, NotFound,
                                  PodInfo, RevisionInfo)
from healix.util import canonical, sha256


class FakeBackend(ClusterBackend):
    name, live = "fake", True

    def __init__(self):
        self.deps = {}
        self.applied, self.rollbacks, self.fail_calls = [], [], set()
        self.watch_script = []          # list of items: exception instance or list of (type, ns, name)

    def add(self, ns, name, fault=None, replicas=2, revision=2, mem=128, images=("app:v2",), healed_by=()):
        self.deps[(ns, name)] = dict(ns=ns, name=name, fault=fault, replicas=replicas, revision=revision, mem=mem,
                                     images=list(images), healed_by=set(healed_by), verify_ok=True, paused=False,
                                     history={1: ["app:v1"], revision: list(images)})

    def _d(self, ns, name):
        if "api" in self.fail_calls:
            raise BackendError("connection refused")
        try:
            return self.deps[(ns, name)]
        except KeyError:
            raise NotFound("not found") from None

    def list_namespaces(self):
        return sorted({k[0] for k in self.deps})

    def get_deployment(self, ns, name):
        d = self._d(ns, name)
        ok = d["fault"] is None
        return DeploymentInfo(name=name, namespace=ns, replicas=d["replicas"], ready_replicas=d["replicas"] if ok else 0,
                              updated_replicas=d["replicas"], available_replicas=d["replicas"] if ok else 0,
                              generation=d["revision"], observed_generation=d["revision"], revision=d["revision"],
                              images=d["images"], paused=d["paused"], selector={"app": name})

    def list_deployments(self, namespace=None):
        if "api" in self.fail_calls:
            raise BackendError("connection refused")
        return [self.get_deployment(*k) for k in sorted(self.deps) if namespace in (None, k[0])]

    def list_pods(self, namespace=None, selector=None):
        out = []
        for (ns, name), d in self.deps.items():
            if selector and selector.get("app") != name or namespace not in (None, ns):
                continue
            for i in range(d["replicas"]):
                c = ContainerInfo(name="app", image=d["images"][0], ready=d["fault"] is None, memory_limit_mi=d["mem"])
                phase, ready = "Running", d["fault"] is None
                if d["fault"] == "OOM":
                    c.reason, c.last_reason, c.restarts, c.state = "CrashLoopBackOff", "OOMKilled", 5, "Waiting"
                elif d["fault"] == "IMAGE_PULL":
                    c.reason, c.state = "ImagePullBackOff", "Waiting"
                elif d["fault"] == "UNSCHED":
                    phase, c.state = "Pending", ""
                    out.append(PodInfo(name=f"{name}-abc-{i}", namespace=ns, phase="Pending", ready=False,
                                       unschedulable_message="0/3 nodes are available: 3 Insufficient cpu.", containers=[]))
                    continue
                elif d["fault"] == "CRASH":
                    c.reason, c.restarts, c.state = "CrashLoopBackOff", 6, "Waiting"
                out.append(PodInfo(name=f"{name}-abc-{i}", namespace=ns, phase=phase, ready=ready, owner=f"{name}-abc",
                                   containers=[c]))
        return out

    def get_pod_logs(self, ns, pod, container=None, tail=100):
        return ["2026-11-11T10:00:00Z Traceback (most recent call last):", "KeyError: 'DB_URL'"] if "logs" not in self.fail_calls else (_ for _ in ()).throw(BackendError("logs unavailable"))

    def get_previous_container_logs(self, ns, pod, container=None, tail=100):
        return ["2026-11-11T09:59:00Z fatal error: out of memory"]

    def get_events(self, ns, name=None):
        return [EventInfo(ns, "Pod", f"{n}-abc-0", "Warning", "BackOff", "Back-off restarting failed container", 4, "t")
                for (n_ns, n) in self.deps if n_ns == ns]

    def get_metrics(self, ns, name):
        return {"available": False}

    def get_health(self, ns, name):
        d = self._d(ns, name)
        return {"healthy": d["fault"] is None}

    def list_revisions(self, ns, name):
        d = self._d(ns, name)
        return [RevisionInfo(r, f"{name}-rs{r}", imgs, None, 0) for r, imgs in sorted(d["history"].items())]

    def fingerprint(self, ns, name):
        d = self._d(ns, name)
        return sha256(canonical({"rev": d["revision"], "images": d["images"], "mem": d["mem"], "replicas": d["replicas"]}))

    def snapshot(self, ns, name):
        d = self._d(ns, name)
        return {"namespace": ns, "name": name, "revision": d["revision"], "images": list(d["images"]), "mem": d["mem"],
                "fingerprint": self.fingerprint(ns, name), "fault": d["fault"]}

    def apply_remediation(self, ns, name, kind, params):
        d = self._d(ns, name)
        if "apply" in self.fail_calls:
            raise BackendError("patch rejected")
        self.applied.append((ns, name, kind, params))
        if kind == "set_memory_limit":
            d["mem"] = params["memory_mi"]
        elif kind == "rollback_deployment":
            d["images"] = list(d["history"][params["to_revision"]])
        d["revision"] += 1
        if kind in d["healed_by"]:
            d["fault"] = None
        return {"kind": kind, "params": params}

    def rollback(self, snap):
        d = self._d(snap["namespace"], snap["name"])
        d["images"], d["mem"], d["fault"] = snap["images"], snap["mem"], snap["fault"]
        d["revision"] += 1
        self.rollbacks.append(snap)
        return {"spec_matches_snapshot": True}

    def verify_health(self, ns, name, timeout_s=120.0, stable_s=15.0):
        d = self._d(ns, name)
        ok = d["fault"] is None and d["verify_ok"]
        return {"passed": ok, "checks": [{"name": "rollout_complete", "ok": ok, "detail": ""}], "final": {}}

    def watch(self, kind, timeout_s=300):
        if not self.watch_script:
            raise NotImplementedError
        item = self.watch_script.pop(0)
        if isinstance(item, Exception):
            raise item
        yield from item
