"""Turns a diagnosis into a minimal remediation plan.

The planner is deliberately *not* trusted: it proposes, and safety.Policy independently
decides whether the proposal may even be shown to an approver.
"""
from __future__ import annotations

from .models import Action, Diagnosis, Plan
from .safety import ACTION_RISK

RISK_ORDER = ["low", "medium", "high"]


def _entry(view: dict, revision: int) -> dict | None:
    return next((h for h in view["history"] if h["revision"] == revision), None)


def plan(incident_id: str, diag: Diagnosis, view: dict, fingerprint: str) -> tuple[Plan | None, str]:
    """Return (plan, reason). plan is None when no automated fix is appropriate."""
    lkg = _entry(view, view["last_known_good"])
    cat = diag.category
    actions: list[Action] = []
    why = ""
    if cat == "image_pull_backoff":
        if lkg is None or lkg["image"] == view["image"]:
            return None, "no earlier known-good image to return to"
        actions = [Action("set_image", {"image": lkg["image"]})]
        why = f"Return to image {lkg['image']}, which ran healthy in revision {lkg['revision']}."
    elif cat == "oom_killed":
        actions = [Action("set_memory_limit", {"memory_mi": view["memory_limit_mi"] * 2})]
        why = f"Double the memory limit from {view['memory_limit_mi']}Mi to {view['memory_limit_mi'] * 2}Mi."
    elif cat == "missing_env":
        key = diag.params.get("key")
        if not key:
            return None, "could not determine which environment variable is missing"
        actions = [Action("restore_env_from_configmap", {"key": key})]
        why = f"Restore {key} from the namespace configmap, where its value is defined."
    elif cat == "bad_release":
        actions = [Action("rollback_deployment", {"to_revision": view["last_known_good"]})]
        why = f"Roll back to revision {view['last_known_good']}, the last revision that ran healthy."
    elif cat == "readiness_probe_failure":
        actions = [Action("set_readiness_port", {"port": view["container_port"]})]
        why = f"Point the readiness probe at the container port {view['container_port']}."
    elif cat == "unschedulable_resources":
        if lkg is None:
            return None, "no earlier CPU request to return to"
        actions = [Action("set_cpu_request", {"cpu_m": lkg["cpu_request_m"]})]
        why = f"Return the CPU request to {lkg['cpu_request_m']}m, the value from revision {lkg['revision']}."
    else:
        return None, f"no automated remediation exists for '{cat}'"
    risk = max((ACTION_RISK[a.kind] for a in actions), key=RISK_ORDER.index)
    return Plan(incident_id=incident_id, namespace=view["namespace"], deployment=view["name"], category=cat,
                actions=actions, risk=risk, rationale=why, target_revision=view["revision"],
                target_fingerprint=fingerprint), why
