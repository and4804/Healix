"""Deterministic safety layer. The LLM/diagnoser proposes; this module decides.

It runs when a plan is created and again immediately before execution, against live state.
Any error in evaluation fails closed.
"""
from __future__ import annotations

import re
import time

from .config import AUTONOMOUS, Settings

ACTION_RISK = {"restart_deployment": "low", "set_memory_limit": "low", "set_cpu_request": "low",
               "scale_deployment": "medium", "rollback_deployment": "medium", "set_image": "medium"}
AUTONOMOUS_ALLOWED = {"restart_deployment", "set_memory_limit"}
RISK_ORDER = ["low", "medium", "high"]
IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9./_-]*(:[\w][\w.-]{0,127})?(@sha256:[a-f0-9]{64})?$")


def _int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


class SafetyPolicy:
    def __init__(self, settings: Settings, clock=time.time):
        self.s, self.clock = settings, clock

    def namespace_allowed(self, ns: str) -> tuple[bool, str]:
        if ns in self.s.protected_namespaces:
            return False, f"namespace '{ns}' is protected; automated changes are never allowed"
        if not self.s.remediation_namespaces:
            return False, "no namespaces are enabled for remediation (HEALIX_REMEDIATION_NAMESPACES is empty)"
        if ns not in self.s.remediation_namespaces:
            return False, f"namespace '{ns}' is not in the remediation allow-list"
        return True, f"namespace '{ns}' is allow-listed"

    def check_plan(self, plan: dict, backend, recent_actions: int = 0) -> dict:
        """plan: {namespace, deployment, actions:[{kind, params}], risk}. Returns a report; never raises."""
        checks: list[dict] = []

        def chk(name, ok, detail):
            checks.append({"name": name, "ok": bool(ok), "detail": detail})
            return bool(ok)

        try:
            ns, name, actions = plan["namespace"], plan["deployment"], plan["actions"]
            ok, why = self.namespace_allowed(ns)
            chk("namespace_allowed", ok, why)
            chk("action_count", 0 < len(actions) <= 2, f"{len(actions)} action(s), limit 2")
            chk("rate_limit", recent_actions < self.s.rate_limit_per_hour,
                f"{recent_actions} remediation(s) in the last hour, limit {self.s.rate_limit_per_hour}")
            try:
                dep = backend.get_deployment(ns, name)
                chk("target_exists", True, f"{ns}/{name} exists")
            except Exception as e:  # noqa: BLE001
                chk("target_exists", False, f"cannot read target: {e}")
                dep = None
            if dep is not None:
                chk("not_paused", not dep.paused, "deployment is paused" if dep.paused else "deployment is not paused")
                for a in actions:
                    self._check_action(a, dep, backend, chk)
            risk = max((ACTION_RISK.get(a["kind"], "high") for a in actions), default="high", key=RISK_ORDER.index)
            chk("risk_known", plan.get("risk") == risk, f"declared risk {plan.get('risk')}, computed {risk}")
        except Exception as e:  # noqa: BLE001 - fail closed
            chk("policy_evaluation", False, f"policy error, refusing: {type(e).__name__}: {e}")
            risk = "high"
        return {"allowed": all(c["ok"] for c in checks), "risk": risk, "checks": checks,
                "violations": [f"{c['name']}: {c['detail']}" for c in checks if not c["ok"]]}

    def _check_action(self, a, dep, backend, chk):
        k, p = a.get("kind"), a.get("params", {})
        if not chk(f"{k}:allowlisted", k in ACTION_RISK, f"'{k}' is {'on' if k in ACTION_RISK else 'not on'} the allow-list"):
            return
        if k == "scale_deployment":
            v = p.get("replicas")
            chk(f"{k}:bounds", _int(v) and self.s.min_replicas <= v <= self.s.max_replicas,
                f"replicas={v}, allowed {self.s.min_replicas}-{self.s.max_replicas}")
        elif k == "set_memory_limit":
            v = p.get("memory_mi")
            chk(f"{k}:bounds", _int(v) and 64 <= v <= self.s.max_memory_mi, f"memory_mi={v}, allowed 64-{self.s.max_memory_mi}")
        elif k == "set_cpu_request":
            v = p.get("cpu_m")
            chk(f"{k}:bounds", _int(v) and 10 <= v <= 4000, f"cpu_m={v}, allowed 10-4000")
        elif k == "set_image":
            img = p.get("image", "")
            chk(f"{k}:format", isinstance(img, str) and bool(IMAGE_RE.match(img)), f"image {img!r}")
            known = {i for r in backend.list_revisions(dep.namespace, dep.name) for i in r.images}
            chk(f"{k}:previously_deployed", img in known, f"{img} was {'' if img in known else 'never '}deployed here before")
        elif k == "rollback_deployment":
            rev = p.get("to_revision")
            revs = {r.revision for r in backend.list_revisions(dep.namespace, dep.name)}
            chk(f"{k}:revision_exists", _int(rev) and rev in revs and (dep.revision is None or rev < dep.revision),
                f"revision {rev}; available {sorted(revs)}, current {dep.revision}")

    def autonomous_eligible(self, plan: dict, report: dict) -> tuple[bool, str]:
        """AUTONOMOUS mode may only auto-run allow-listed, low-risk, policy-clean plans."""
        if self.s.mode != AUTONOMOUS:
            return False, f"mode is {self.s.mode}"
        if not report["allowed"]:
            return False, "safety checks failed"
        if report["risk"] != "low":
            return False, f"risk is {report['risk']}; human approval required"
        bad = [a["kind"] for a in plan["actions"] if a["kind"] not in AUTONOMOUS_ALLOWED]
        if bad:
            return False, f"actions not autonomous-eligible: {bad}"
        return True, "low-risk allow-listed plan in an allow-listed namespace"
