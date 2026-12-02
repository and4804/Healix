"""Post-remediation verification against observable health, not against the plan."""
from __future__ import annotations

import re

ERROR_RE = re.compile(r"Traceback|OOMKilled|ErrImagePull|ImagePullBackOff|FailedScheduling|"
                      r"Readiness probe failed|KeyError|i/o error|exited unexpectedly|BackOff|out of memory")


def verify(cluster, ns: str, name: str, fingerprints_before: dict, log_idx: int,
           max_ticks: int = 10, stable_needed: int = 3) -> dict:
    key = f"{ns}/{name}"
    stable, ticks, last_restarts, restarts_flat = 0, 0, None, True
    for ticks in range(1, max_ticks + 1):
        cluster.tick()
        h = cluster.health(ns, name)
        r = sum(p["restarts"] for p in cluster.dep(ns, name)["pods"])
        if last_restarts is not None and r > last_restarts:
            restarts_flat = False
        last_restarts = r
        stable = stable + 1 if h["healthy"] else 0
        if stable >= stable_needed:
            break
    view = cluster.describe(ns, name)
    new_logs = cluster.logs_since(ns, name, log_idx)
    errs = [l for l in new_logs if ERROR_RE.search(l)]
    bad_pods = [p["name"] for p in view["pods"] if p["status"] != "Running" or not p["ready"]]
    others_changed = [k for k, v in cluster.fingerprints(exclude=key).items() if fingerprints_before.get(k) != v]
    checks = [
        {"name": "all_replicas_ready", "ok": view["ready_replicas"] == view["replicas"],
         "detail": f"{view['ready_replicas']}/{view['replicas']} ready"},
        {"name": "stable_for_3_ticks", "ok": stable >= stable_needed, "detail": f"{stable} consecutive healthy ticks"},
        {"name": "no_unhealthy_pods", "ok": not bad_pods, "detail": "none" if not bad_pods else ", ".join(bad_pods)},
        {"name": "no_error_logs_after_fix", "ok": not errs, "detail": "none" if not errs else errs[-1]},
        {"name": "restarts_not_increasing", "ok": restarts_flat, "detail": f"{view['restarts']} total restarts"},
        {"name": "no_collateral_changes", "ok": not others_changed,
         "detail": "other deployments untouched" if not others_changed else ", ".join(others_changed)},
    ]
    return {"passed": all(c["ok"] for c in checks), "ticks": ticks, "checks": checks,
            "final": {"ready": view["ready_replicas"], "desired": view["replicas"], "revision": view["revision"]}}
