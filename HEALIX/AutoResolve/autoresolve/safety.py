"""Independent safety policy. Every plan is checked twice: when proposed and again
immediately before execution against the live cluster."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .models import Plan

ACTION_RISK = {
    "set_image": "medium", "rollback_deployment": "medium", "scale_deployment": "medium",
    "set_memory_limit": "low", "set_cpu_request": "low", "set_readiness_port": "low",
    "restore_env_from_configmap": "low", "restart_deployment": "low",
}
SECRET_KEY = re.compile(r"(SECRET|PASSWORD|PASSWD|TOKEN|KEY|CREDENTIAL)", re.I)
ENV_KEY = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")


def _int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


@dataclass
class Policy:
    protected_namespaces: frozenset = field(default_factory=lambda: frozenset(
        {"kube-system", "kube-public", "autoresolve-system"}))
    max_memory_mi: int = 2048
    min_memory_mi: int = 64
    min_cpu_m: int = 50
    max_cpu_m: int = 2000
    min_replicas: int = 1
    max_replicas: int = 10
    max_actions: int = 2

    def check_plan(self, plan: Plan, cluster) -> dict:
        checks: list[dict] = []

        def chk(name, ok, detail):
            checks.append({"name": name, "ok": bool(ok), "detail": detail})
            return ok

        key = f"{plan.namespace}/{plan.deployment}"
        exists = key in cluster.deployments
        chk("target_exists", exists, f"{key} exists" if exists else f"{key} not found")
        chk("namespace_not_protected", plan.namespace not in self.protected_namespaces,
            f"namespace '{plan.namespace}' is " + ("protected: automated changes are never allowed"
                                                    if plan.namespace in self.protected_namespaces else "not protected"))
        chk("action_count", 0 < len(plan.actions) <= self.max_actions,
            f"{len(plan.actions)} action(s), limit {self.max_actions}")
        chk("risk_level", plan.risk != "high", f"plan risk is {plan.risk}")
        if exists:
            d = cluster.dep(plan.namespace, plan.deployment)
            for a in plan.actions:
                self._check_action(a, d, cluster, plan.namespace, chk)
        return {"allowed": all(c["ok"] for c in checks), "checks": checks,
                "violations": [f"{c['name']}: {c['detail']}" for c in checks if not c["ok"]]}

    def _check_action(self, a, d, cluster, ns, chk):
        p, k = a.params, a.kind
        if not chk(f"{k}:allowlisted", k in ACTION_RISK, f"'{k}' is " + ("on" if k in ACTION_RISK else "not on") + " the allowlist"):
            return
        if k == "set_memory_limit":
            v = p.get("memory_mi")
            chk(f"{k}:bounds", _int(v) and self.min_memory_mi <= v <= self.max_memory_mi,
                f"memory_mi={v}, allowed {self.min_memory_mi}-{self.max_memory_mi}")
        elif k == "set_cpu_request":
            v = p.get("cpu_m")
            lim = min(self.max_cpu_m, cluster.node["cpu_m"])
            chk(f"{k}:bounds", _int(v) and self.min_cpu_m <= v <= lim, f"cpu_m={v}, allowed {self.min_cpu_m}-{lim}")
        elif k == "set_readiness_port":
            v = p.get("port")
            chk(f"{k}:matches_container", _int(v) and v == d["container_port"],
                f"port={v}, container port is {d['container_port']}")
        elif k == "scale_deployment":
            v = p.get("replicas")
            chk(f"{k}:bounds", _int(v) and self.min_replicas <= v <= self.max_replicas,
                f"replicas={v}, allowed {self.min_replicas}-{self.max_replicas} (never zero)")
        elif k == "set_image":
            img = p.get("image")
            known = {h["image"] for h in d["history"]}
            repo = lambda s: str(s).rsplit(":", 1)[0]
            chk(f"{k}:previously_deployed", img in known, f"{img} " + ("was" if img in known else "was never") + " deployed here before")
            chk(f"{k}:same_repository", repo(img) == repo(d["image"]), f"repository {repo(img)} vs {repo(d['image'])}")
            chk(f"{k}:in_registry", img in cluster.registry, f"{img} " + ("exists" if img in cluster.registry else "is missing") + " in the registry")
        elif k == "rollback_deployment":
            rev = p.get("to_revision")
            ok = _int(rev) and any(h["revision"] == rev for h in d["history"]) and rev <= d["lkg"]
            chk(f"{k}:known_good_revision", ok, f"revision {rev}; last known good is {d['lkg']}")
        elif k == "restore_env_from_configmap":
            key = p.get("key")
            valid = isinstance(key, str) and bool(ENV_KEY.match(key))
            chk(f"{k}:key_format", valid, f"key {key!r}")
            if valid:
                chk(f"{k}:not_secret", not SECRET_KEY.search(key), f"{key} " + ("looks like a secret; never automated" if SECRET_KEY.search(key) else "is not secret-like"))
                chk(f"{k}:in_configmap", key in cluster.configmaps.get(ns, {}), f"{key} " + ("defined" if key in cluster.configmaps.get(ns, {}) else "not defined") + f" in {ns} configmap")
