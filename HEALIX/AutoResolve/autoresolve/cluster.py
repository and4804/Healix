"""A small deterministic Kubernetes-like cluster used as the mock environment.

Health is *derived* from each deployment's spec plus the behaviour profile of the image
it runs, exactly like a real cluster: the analyzer only ever sees observable symptoms
(pod status, events, logs, spec) and never the hidden fault.
"""
from __future__ import annotations

import copy
import random
from datetime import datetime, timedelta, timezone

from .models import canonical, sha256

EPOCH = datetime(2026, 11, 7, 10, 0, 0, tzinfo=timezone.utc)
TICK_SECONDS = 10
STARTUP_TICKS = 2
NODE_CPU_M = 4000
SPEC_FIELDS = ("image", "env", "memory_limit_mi", "cpu_request_m",
               "readiness_port", "container_port", "replicas")
ALPHABET = "bcdfghjklmnpqrstvwxz2456789"


class ClusterError(Exception):
    pass


# ns, name, version, replicas, mem_limit, cpu_req, env, required_env, min_mem
BASELINE = [
    ("shop", "cart", "1.4.1", 2, 256, 250, {"DATABASE_URL": "postgres://cart-db:5432/cart"}, ["DATABASE_URL"], 128),
    ("shop", "checkout", "2.0.3", 2, 256, 300, {}, [], 128),
    ("shop", "web", "5.2.0", 3, 128, 100, {}, [], 64),
    ("shop", "recommender", "0.9.4", 1, 1536, 500, {}, [], 900),
    ("shop", "notifier", "1.1.0", 1, 128, 100, {}, [], 64),
    ("payments", "api", "3.4.2", 2, 512, 400,
     {"DATABASE_URL": "postgres://payments-db:5432/payments", "LOG_LEVEL": "info"}, ["DATABASE_URL"], 256),
    ("payments", "worker", "3.0.0", 1, 512, 300, {"WORKER_QUEUE_URL": "amqp://queue:5672/payments"},
     ["WORKER_QUEUE_URL"], 384),
    ("search", "indexer", "2.2.0", 1, 512, 500, {}, [], 256),
    ("search", "api", "1.8.1", 2, 256, 200, {}, [], 128),
    ("ledger", "db-writer", "1.0.7", 1, 512, 300, {}, [], 256),
    ("kube-system", "coredns", "1.11.1", 2, 170, 100, {}, [], 70),
]
CONFIGMAPS = {
    "shop": {"DATABASE_URL": "postgres://cart-db:5432/cart"},
    "payments": {"DATABASE_URL": "postgres://payments-db:5432/payments",
                 "WORKER_QUEUE_URL": "amqp://queue:5672/payments", "LOG_LEVEL": "info"},
}


def image_name(ns: str, name: str, version: str) -> str:
    return f"registry.local/{ns}/{name}:{version}"


class Cluster:
    def __init__(self, state: dict | None = None):
        s = state or {"t": 0, "rng": None, "node": {"cpu_m": NODE_CPU_M}, "registry": {},
                      "configmaps": {}, "deployments": {}, "applied": []}
        self.t = s["t"]
        self.node = s["node"]
        self.registry = s["registry"]
        self.configmaps = s["configmaps"]
        self.deployments = s["deployments"]
        self.applied = s["applied"]
        self.rng = random.Random(0)
        if s.get("rng"):
            v, internal, g = s["rng"]
            self.rng.setstate((v, tuple(internal), g))

    # ---- construction / persistence ----------------------------------------------
    @classmethod
    def baseline(cls, seed: int = 0) -> "Cluster":
        c = cls()
        c.rng = random.Random(seed)
        c.configmaps = copy.deepcopy(CONFIGMAPS)
        for ns, name, ver, reps, mem, cpu, env, req, minmem in BASELINE:
            img = image_name(ns, name, ver)
            c.register_image(img, required_env=req, min_memory_mi=minmem)
            c.deployments[f"{ns}/{name}"] = {
                "name": name, "namespace": ns, "image": img, "replicas": reps, "env": dict(env),
                "memory_limit_mi": mem, "cpu_request_m": cpu, "readiness_port": 8080,
                "container_port": 8080, "revision": 1, "history": [], "pods": [], "logs": [],
                "lkg": 1, "healthy_ticks": 0, "unhealthy_ticks": 0, "volume_corrupt": False,
            }
            c._record_revision(c.deployments[f"{ns}/{name}"], "initial deploy")
        c.tick(6)
        return c

    def to_dict(self) -> dict:
        v, internal, g = self.rng.getstate()
        return copy.deepcopy({"t": self.t, "rng": [v, list(internal), g], "node": self.node,
                              "registry": self.registry, "configmaps": self.configmaps,
                              "deployments": self.deployments, "applied": self.applied})

    @classmethod
    def from_dict(cls, d: dict) -> "Cluster":
        return cls(copy.deepcopy(d))

    def clone(self) -> "Cluster":
        return Cluster.from_dict(self.to_dict())

    # ---- basics --------------------------------------------------------------------
    def register_image(self, image: str, required_env=None, min_memory_mi: int = 64, fault=None):
        self.registry[image] = {"required_env": list(required_env or []),
                                "min_memory_mi": min_memory_mi, "fault": fault}

    def dep(self, ns: str, name: str) -> dict:
        try:
            return self.deployments[f"{ns}/{name}"]
        except KeyError:
            raise ClusterError(f"deployment {ns}/{name} not found") from None

    def now_iso(self) -> str:
        return (EPOCH + timedelta(seconds=self.t * TICK_SECONDS)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _record_revision(self, d: dict, note: str):
        entry = {f: copy.deepcopy(d[f]) for f in SPEC_FIELDS}
        entry.update(revision=d["revision"], note=note)
        d["history"].append(entry)

    def _new_revision(self, d: dict, note: str):
        d["revision"] += 1
        d["pods"] = []
        d["healthy_ticks"] = 0
        self._record_revision(d, note)

    # ---- mutations -----------------------------------------------------------------
    def deploy(self, ns: str, name: str, note: str = "deploy", **changes):
        d = self.dep(ns, name)
        for k, v in changes.items():
            if k not in SPEC_FIELDS:
                raise ClusterError(f"unknown spec field {k}")
            d[k] = copy.deepcopy(v)
        self._new_revision(d, note)

    def inject_volume_fault(self, ns: str, name: str):
        d = self.dep(ns, name)
        d["volume_corrupt"] = True
        d["pods"] = []

    def apply(self, ns: str, name: str, kind: str, params: dict) -> dict:
        d = self.dep(ns, name)
        before = d["revision"]
        if kind == "set_image":
            self.deploy(ns, name, f"set image {params['image']}", image=params["image"])
        elif kind == "set_memory_limit":
            self.deploy(ns, name, f"memory limit {params['memory_mi']}Mi", memory_limit_mi=int(params["memory_mi"]))
        elif kind == "set_cpu_request":
            self.deploy(ns, name, f"cpu request {params['cpu_m']}m", cpu_request_m=int(params["cpu_m"]))
        elif kind == "set_readiness_port":
            self.deploy(ns, name, f"readiness port {params['port']}", readiness_port=int(params["port"]))
        elif kind == "restore_env_from_configmap":
            key = params["key"]
            cm = self.configmaps.get(ns, {})
            if key not in cm:
                raise ClusterError(f"configmap in {ns} has no key {key}")
            env = dict(d["env"])
            env[key] = cm[key]
            self.deploy(ns, name, f"restore env {key} from configmap", env=env)
        elif kind == "rollback_deployment":
            rev = int(params["to_revision"])
            entry = next((h for h in d["history"] if h["revision"] == rev), None)
            if entry is None:
                raise ClusterError(f"revision {rev} not in history")
            spec = {f: entry[f] for f in SPEC_FIELDS if f != "replicas"}
            self.deploy(ns, name, f"rollback to revision {rev}", **spec)
        elif kind == "scale_deployment":
            d["replicas"] = int(params["replicas"])
        elif kind == "restart_deployment":
            d["pods"] = []
            d["healthy_ticks"] = 0
        else:
            raise ClusterError(f"unsupported action {kind}")
        result = {"kind": kind, "params": params, "revision_before": before, "revision_after": d["revision"]}
        self.applied.append({"t": self.t, "target": f"{ns}/{name}", **result})
        return result

    def snapshot(self, ns: str, name: str) -> dict:
        d = self.dep(ns, name)
        snap = {f: copy.deepcopy(d[f]) for f in SPEC_FIELDS}
        snap.update(namespace=ns, name=name, revision=d["revision"], spec_hash=self.spec_hash(ns, name))
        return snap

    def restore(self, snap: dict) -> dict:
        ns, name = snap["namespace"], snap["name"]
        spec = {f: snap[f] for f in SPEC_FIELDS}
        self.deploy(ns, name, f"restore snapshot of revision {snap['revision']}", **spec)
        self.applied.append({"t": self.t, "target": f"{ns}/{name}", "kind": "restore_snapshot",
                             "params": {"revision": snap["revision"]}})
        return {"restored_revision": snap["revision"], "new_revision": self.dep(ns, name)["revision"],
                "spec_matches_snapshot": self.spec_hash(ns, name) == snap["spec_hash"]}

    def heal(self, ns: str, name: str) -> dict:
        """Mock of a human fixing the deployment by hand: back to last known good spec, volume repaired."""
        d = self.dep(ns, name)
        entry = next(h for h in d["history"] if h["revision"] == d["lkg"])
        self.deploy(ns, name, "manual repair by operator",
                    **{f: entry[f] for f in SPEC_FIELDS if f != "replicas"})
        d["volume_corrupt"] = False
        return {"restored_to": d["lkg"]}

    # ---- fingerprints ---------------------------------------------------------------
    def spec_hash(self, ns: str, name: str) -> str:
        d = self.dep(ns, name)
        return sha256(canonical({f: d[f] for f in SPEC_FIELDS}))

    def fingerprint(self, ns: str, name: str) -> str:
        return sha256(f"{self.dep(ns, name)['revision']}:{self.spec_hash(ns, name)}")

    def fingerprints(self, exclude: str | None = None) -> dict:
        return {k: self.fingerprint(d["namespace"], d["name"])
                for k, d in self.deployments.items() if k != exclude}

    # ---- hidden fault model ---------------------------------------------------------
    def _fault(self, d: dict):
        prof = self.registry.get(d["image"])
        if prof is None:
            return ("image_pull", None)
        if d["volume_corrupt"]:
            return ("disk", None)
        if d["cpu_request_m"] > self.node["cpu_m"]:
            return ("unschedulable", None)
        if prof["fault"] == "exception":
            return ("exception", None)
        if prof["fault"] == "segv":
            return ("segv", None)
        for k in prof["required_env"]:
            if k not in d["env"]:
                return ("missing_env", k)
        if d["memory_limit_mi"] < prof["min_memory_mi"]:
            return ("oom", None)
        if d["readiness_port"] != d["container_port"]:
            return ("not_ready", None)
        return (None, None)

    # ---- time -----------------------------------------------------------------------
    def _sync_pods(self, d: dict):
        rs = sha256(f"{d['name']}{d['revision']}{d['image']}")[:9]
        while len(d["pods"]) < d["replicas"]:
            suffix = "".join(self.rng.choice(ALPHABET) for _ in range(5))
            d["pods"].append({"name": f"{d['name']}-{rs}-{suffix}", "age": 0, "status": "ContainerCreating",
                              "ready": False, "restarts": 0, "reason": ""})
        del d["pods"][d["replicas"]:]

    def tick(self, n: int = 1):
        for _ in range(n):
            self.t += 1
            for d in self.deployments.values():
                self._sync_pods(d)
                kind, arg = self._fault(d)
                for pod in d["pods"]:
                    if pod["age"] < STARTUP_TICKS:
                        pod.update(age=pod["age"] + 1, status="ContainerCreating", ready=False, reason="")
                        continue
                    self._pod_step(d, pod, kind, arg)
                ok = kind is None and d["pods"] and all(p["ready"] for p in d["pods"])
                d["healthy_ticks"] = d["healthy_ticks"] + 1 if ok else 0
                d["unhealthy_ticks"] = 0 if ok else d["unhealthy_ticks"] + 1
                if d["healthy_ticks"] >= 3:
                    d["lkg"] = d["revision"]
                del d["logs"][:-300]

    def _log(self, d: dict, line: str):
        d["logs"].append(f"{self.now_iso()} {line}")

    def _pod_step(self, d: dict, pod: dict, kind, arg):
        p, img = pod["name"], d["image"]
        if kind is None:
            pod.update(status="Running", ready=True, reason="")
            self._log(d, f"{p} app: INFO request handled status=200 id={self.rng.getrandbits(24):06x}")
        elif kind == "image_pull":
            pod.update(status="ImagePullBackOff", ready=False, reason="ImagePullBackOff")
            self._log(d, f'{p} kubelet: Warning Failed: Failed to pull image "{img}": rpc error: code = NotFound desc = manifest unknown')
            self._log(d, f"{p} kubelet: Warning Failed: Error: ErrImagePull")
            self._log(d, f'{p} kubelet: Normal BackOff: Back-off pulling image "{img}"')
        elif kind == "unschedulable":
            pod.update(status="Pending", ready=False, reason="Unschedulable")
            self._log(d, f"{p} default-scheduler: Warning FailedScheduling: 0/3 nodes are available: 3 Insufficient cpu.")
        elif kind == "not_ready":
            pod.update(status="Running", ready=False, reason="ReadinessProbeFailed")
            self._log(d, f"{p} app: listening on :{d['container_port']}")
            rp = d["readiness_port"]
            self._log(d, f'{p} kubelet: Warning Unhealthy: Readiness probe failed: Get "http://10.1.4.7:{rp}/healthz": dial tcp 10.1.4.7:{rp}: connect: connection refused')
        else:
            pod.update(status="CrashLoopBackOff", ready=False, reason="Error", restarts=pod["restarts"] + 1)
            if kind == "disk":
                self._log(d, f"{p} app: fatal: EIO: i/o error while reading '/var/lib/ledger/segment-0007.wal'")
                self._log(d, f"{p} kernel: EXT4-fs error: remounted filesystem read-only")
                self._log(d, f"{p} app: exit code 2")
            elif kind == "exception":
                self._log(d, f"{p} app: Traceback (most recent call last):")
                self._log(d, f'{p} app:   File "service/handlers.py", line 88, in handle')
                self._log(d, f"{p} app: AttributeError: 'NoneType' object has no attribute 'get'")
                self._log(d, f"{p} kubelet: Warning BackOff: Back-off restarting failed container")
            elif kind == "segv":
                self._log(d, f"{p} app: worker[3] exited unexpectedly (signal 11)")
                self._log(d, f"{p} kubelet: Warning BackOff: Back-off restarting failed container")
            elif kind == "missing_env":
                self._log(d, f"{p} app: config error: required environment variable {arg} is not set")
                self._log(d, f"{p} app: KeyError: '{arg}'")
            elif kind == "oom":
                pod["reason"] = "OOMKilled"
                self._log(d, f"{p} kernel: Memory cgroup out of memory: Killed process 1 (app)")
                self._log(d, f"{p} kubelet: Last State: Terminated Reason: OOMKilled Exit Code: 137")

    # ---- observation API (what monitoring / the analyzer may see) -----------------------
    def health(self, ns: str, name: str) -> dict:
        d = self.dep(ns, name)
        ready = sum(1 for p in d["pods"] if p["ready"])
        return {"healthy": bool(d["pods"]) and ready == d["replicas"] and
                all(p["status"] == "Running" for p in d["pods"]),
                "ready": ready, "desired": d["replicas"], "unhealthy_ticks": d["unhealthy_ticks"]}

    def describe(self, ns: str, name: str) -> dict:
        d = self.dep(ns, name)
        h = self.health(ns, name)
        return {
            "namespace": ns, "name": name, "image": d["image"], "replicas": d["replicas"],
            "ready_replicas": h["ready"], "revision": d["revision"], "last_known_good": d["lkg"],
            "env_keys": sorted(d["env"]), "memory_limit_mi": d["memory_limit_mi"],
            "cpu_request_m": d["cpu_request_m"], "readiness_port": d["readiness_port"],
            "container_port": d["container_port"], "healthy": h["healthy"],
            "restarts": sum(p["restarts"] for p in d["pods"]),
            "pods": [{k: p[k] for k in ("name", "status", "ready", "restarts", "reason")} for p in d["pods"]],
            "history": [{"revision": e["revision"], "note": e["note"], "image": e["image"],
                         "memory_limit_mi": e["memory_limit_mi"], "cpu_request_m": e["cpu_request_m"],
                         "readiness_port": e["readiness_port"], "env_keys": sorted(e["env"])}
                        for e in d["history"]],
        }

    def summary(self) -> list[dict]:
        rows = []
        for d in self.deployments.values():
            h = self.health(d["namespace"], d["name"])
            statuses = sorted({p["status"] for p in d["pods"]}) or ["-"]
            rows.append({"namespace": d["namespace"], "name": d["name"], "image": d["image"],
                         "revision": d["revision"], "ready": h["ready"], "desired": d["replicas"],
                         "healthy": h["healthy"], "status": ", ".join(statuses),
                         "restarts": sum(p["restarts"] for p in d["pods"])})
        return sorted(rows, key=lambda r: (r["namespace"], r["name"]))

    def logs(self, ns: str, name: str, tail: int = 40) -> list[str]:
        return list(self.dep(ns, name)["logs"][-tail:])

    def log_len(self, ns: str, name: str) -> int:
        return len(self.dep(ns, name)["logs"])

    def logs_since(self, ns: str, name: str, idx: int) -> list[str]:
        return list(self.dep(ns, name)["logs"][idx:])

    def unhealthy(self) -> list[tuple[str, str]]:
        return [(d["namespace"], d["name"]) for d in self.deployments.values()
                if d["unhealthy_ticks"] >= 3]

    def preview(self, ns: str, name: str, actions: list[tuple[str, dict]]) -> list[dict]:
        """Dry run on a clone: the spec changes the approver is about to authorise."""
        c = self.clone()
        before = c.describe(ns, name)
        for kind, params in actions:
            c.apply(ns, name, kind, params)
        after = c.describe(ns, name)
        diff = []
        for f in ("image", "memory_limit_mi", "cpu_request_m", "readiness_port", "replicas", "env_keys"):
            if before[f] != after[f]:
                diff.append({"field": f, "from": before[f], "to": after[f]})
        return diff

