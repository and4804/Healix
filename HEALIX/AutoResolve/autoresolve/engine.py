"""Orchestrates detect -> analyze -> plan -> safety -> approval -> execute -> verify."""
from __future__ import annotations

import threading
import time

from . import analyzer, planner, verifier
from .approval import ApprovalError, authorize_execution, validate_actor
from .cluster import Cluster
from .models import (ANALYZED, APPROVED, AWAITING_APPROVAL, CLOSED, DETECTED, ESCALATED, EXECUTING, EXPIRED,
                     INACTIVE, NEEDS_HUMAN, PLANNED, REJECTED, RESOLVED, ROLLED_BACK, VERIFYING, Diagnosis, Plan)
from .safety import Policy
from .scenarios import SCENARIOS
from .store import Store

SEVERITY = {"payments": "critical", "ledger": "critical", "kube-system": "critical", "shop": "high"}
SYMPTOM_TICKS = 5
LOG_WINDOW = 80


class EngineError(Exception):
    def __init__(self, message: str, http: int = 400, code: str = "bad_request"):
        super().__init__(message)
        self.http, self.code = http, code


class Engine:
    def __init__(self, store: Store, cluster: Cluster | None = None, policy: Policy | None = None,
                 clock=None, approval_ttl: float = 900.0, seed: int = 0):
        self.store, self.policy = store, policy or Policy()
        self.clock = clock or time.time
        self.approval_ttl = approval_ttl
        self.lock = threading.RLock()
        saved = store.kv_get("cluster")
        self.cluster = cluster or (Cluster.from_dict(saved) if saved else Cluster.baseline(seed))
        self.persist()

    # ---- plumbing --------------------------------------------------------------------
    def persist(self):
        self.store.kv_put("cluster", self.cluster.to_dict())

    def emit(self, iid, type_, actor, **data):
        return self.store.add_event(iid, type_, actor, data, self.clock())

    def _get(self, iid: str) -> dict:
        inc = self.store.get_incident(iid)
        if inc is None:
            raise EngineError(f"incident {iid} not found", 404, "not_found")
        return inc

    def _move(self, iid, froms, to, **fields) -> bool:
        return self.store.cas_state(iid, froms, to, self.clock(), **fields)

    # ---- detection -------------------------------------------------------------------
    def _active_for(self, ns: str, name: str):
        return next((i for i in self.store.list_incidents()
                     if i["namespace"] == ns and i["deployment"] == name and i["state"] not in INACTIVE), None)

    def inject(self, scenario_id: str) -> str:
        sc = SCENARIOS.get(scenario_id)
        if sc is None:
            raise EngineError(f"unknown scenario '{scenario_id}'", 404, "not_found")
        with self.lock:
            if self._active_for(sc.namespace, sc.deployment):
                raise EngineError(f"{sc.namespace}/{sc.deployment} already has an open incident; close it first", 409, "conflict")
            if not self.cluster.health(sc.namespace, sc.deployment)["healthy"]:
                raise EngineError(f"{sc.namespace}/{sc.deployment} is not healthy, so the scenario cannot be injected", 409, "conflict")
            self.emit(None, "scenario_injected", "lab", scenario=sc.id, target=f"{sc.namespace}/{sc.deployment}")
            sc.inject(self.cluster)
            self.cluster.tick(SYMPTOM_TICKS)
            self.persist()
            ids = self.scan(scenario=sc.id)
            match = [i for i in ids if self.store.get_incident(i)["deployment"] == sc.deployment]
            if not match:
                raise EngineError("scenario produced no detectable symptoms", 500, "internal")
            return match[0]

    def scan(self, scenario: str | None = None) -> list[str]:
        with self.lock:
            created = []
            for ns, name in self.cluster.unhealthy():
                if self._active_for(ns, name):
                    continue
                view = self.cluster.describe(ns, name)
                iid = self.store.create_incident(
                    scenario=scenario, namespace=ns, deployment=name, severity=SEVERITY.get(ns, "medium"),
                    title=f"{ns}/{name} unhealthy: {view['ready_replicas']}/{view['replicas']} ready",
                    detected_tick=self.cluster.t, now=self.clock())
                self.emit(iid, "incident_detected", "monitor", target=f"{ns}/{name}",
                          ready=view["ready_replicas"], desired=view["replicas"], tick=self.cluster.t)
                self.process(iid)
                created.append(iid)
            return created

    # ---- analyze / plan / safety -------------------------------------------------------
    def _escalate(self, iid: str, reason: str, from_states=None) -> dict:
        """Move an incident to ESCALATED, recording why human intervention is needed."""
        incident = self._get(iid)
        current = incident["state"]

        if current == ESCALATED:
            return self.view(iid)

        if from_states is None:
            from_states = current
        if isinstance(from_states, str):
            expected_states = [from_states]
        else:
            expected_states = list(from_states)

        if current not in expected_states:
            raise EngineError(
                f"Cannot escalate incident {iid} from state {current}",
                409,
                "invalid_transition",
            )

        if not self._move(
            iid,
            expected_states,
            ESCALATED,
            escalation_reason=reason,
        ):
            updated = self._get(iid)
            if updated["state"] == ESCALATED:
                return self.view(iid)
            raise EngineError(
                f"Cannot escalate incident {iid} from state {updated['state']}",
                409,
                "invalid_transition",
            )

        self.emit(iid, "incident_escalated", "engine", reason=reason)
        return self.view(iid)

    def process(self, iid: str):
        with self.lock:
            inc = self._get(iid)
            ns, name = inc["namespace"], inc["deployment"]
            view = self.cluster.describe(ns, name)
            diag = analyzer.analyze(view, self.cluster.logs(ns, name, LOG_WINDOW))
            self._move(iid, DETECTED, ANALYZED, diagnosis=diag.to_dict())
            self.emit(iid, "analysis_complete", "analyzer", category=diag.category, confidence=diag.confidence,
                      self_healable=diag.self_healable)
            if not diag.self_healable:
                return self._escalate(iid, f"{diag.category}: not safely self-healable "
                                      f"(confidence {diag.confidence}); a human must investigate",
                                      from_states=ANALYZED)
            plan, why = planner.plan(iid, diag, view, self.cluster.fingerprint(ns, name))
            if plan is None:
                return self._escalate(iid, f"no plan: {why}", from_states=ANALYZED)
            report = self.policy.check_plan(plan, self.cluster)
            self.store.update_incident(iid, self.clock(), safety=report)
            if not report["allowed"]:
                self.emit(iid, "safety_blocked", "safety", violations=report["violations"],
                          proposed=[a.to_dict() for a in plan.actions])
                return self._escalate(
                    iid,
                    "blocked by safety policy: " + "; ".join(report["violations"]),
                    from_states=ANALYZED,
                )
            preview = self.cluster.preview(ns, name, [(a.kind, a.params) for a in plan.actions])
            self._move(iid, ANALYZED, PLANNED, plan=plan.to_dict(), plan_hash=plan.hash(), preview=preview)
            self.emit(iid, "plan_created", "planner", plan_hash=plan.hash(), risk=plan.risk,
                      actions=[a.to_dict() for a in plan.actions])
            expires = self.clock() + self.approval_ttl
            self._move(iid, PLANNED, AWAITING_APPROVAL, expires_at=expires)
            self.emit(iid, "approval_requested", "engine", plan_hash=plan.hash(), expires_at=expires)

    # ---- human decisions ---------------------------------------------------------------
    def expire_stale(self):
        with self.lock:
            now = self.clock()
            for inc in self.store.list_incidents():
                if inc["state"] == AWAITING_APPROVAL and inc["expires_at"] is not None and now > inc["expires_at"]:
                    if self._move(inc["id"], AWAITING_APPROVAL, EXPIRED):
                        self.emit(inc["id"], "approval_expired", "engine", expires_at=inc["expires_at"])

    def _awaiting(self, iid: str) -> dict:
        self.expire_stale()
        inc = self._get(iid)
        if inc["state"] != AWAITING_APPROVAL:
            code = "expired" if inc["state"] == EXPIRED else "conflict"
            raise ApprovalError(code, f"incident is {inc['state']}, not awaiting approval", 410 if code == "expired" else 409)
        return inc

    def approve(self, iid: str, approver: str, reason: str = "") -> dict:
        with self.lock:
            validate_actor(approver)
            inc = self._awaiting(iid)
            plan = Plan.from_dict(inc["plan"])
            if plan.hash() != inc["plan_hash"]:
                raise ApprovalError("tampered", "stored plan does not match its hash; refusing to approve", 409)
            if not self.store.put_approval(iid, "approved", approver, reason, plan.hash(), self.clock()):
                raise ApprovalError("conflict", "a decision was already recorded", 409)
            if not self._move(iid, AWAITING_APPROVAL, APPROVED):
                raise ApprovalError("conflict", "incident changed state during approval", 409)
            self.emit(iid, "approval_granted", f"approver:{approver}", plan_hash=plan.hash(), reason=reason)
            self.run_remediation(iid)
            return self.view(iid)

    def reject(self, iid: str, approver: str, reason: str) -> dict:
        with self.lock:
            validate_actor(approver)
            if not reason or not reason.strip():
                raise ApprovalError("invalid_reason", "a reason is required when rejecting a plan", 400)
            inc = self._awaiting(iid)
            if not self.store.put_approval(iid, "rejected", approver, reason, inc["plan_hash"], self.clock()):
                raise ApprovalError("conflict", "a decision was already recorded", 409)
            self._move(iid, AWAITING_APPROVAL, REJECTED, escalation_reason=f"plan rejected by {approver}: {reason}")
            self.emit(iid, "approval_rejected", f"approver:{approver}", reason=reason)
            return self.view(iid)

    def close(self, iid: str, by: str, note: str = "", manual_fix: bool = False) -> dict:
        with self.lock:
            validate_actor(by)
            inc = self._get(iid)
            if inc["state"] not in NEEDS_HUMAN:
                raise EngineError(f"incident is {inc['state']}; only escalated, rolled-back or rejected incidents are closed by hand", 409, "conflict")
            if manual_fix:
                res = self.cluster.heal(inc["namespace"], inc["deployment"])
                self.cluster.tick(SYMPTOM_TICKS)
                self.persist()
                self.emit(iid, "manual_fix", f"operator:{by}", **res)
            self._move(iid, inc["state"], CLOSED)
            self.emit(iid, "incident_closed", f"operator:{by}", note=note, manual_fix=manual_fix)
            return self.view(iid)

    # ---- execution (defence in depth: re-authorises, re-checks, snapshots) -----------------
    def run_remediation(self, iid: str):
        with self.lock:
            if not self._move(iid, APPROVED, EXECUTING):
                raise EngineError("incident is not in APPROVED state", 409, "conflict")
            inc = self._get(iid)
            ns, name = inc["namespace"], inc["deployment"]
            plan = Plan.from_dict(inc["plan"])
            try:
                authorize_execution(self.store.get_approval(iid), plan, inc, self.clock())
                if self.cluster.fingerprint(ns, name) != plan.target_fingerprint:
                    raise ApprovalError("stale_plan", "the deployment changed after the plan was approved", 409)
                report = self.policy.check_plan(plan, self.cluster)
                if not report["allowed"]:
                    raise ApprovalError("unsafe", "; ".join(report["violations"]), 403)
            except ApprovalError as e:
                self.emit(iid, "execution_refused", "executor", code=e.code, reason=str(e))
                return self._escalate(iid, f"execution refused ({e.code}): {e}", from_states=EXECUTING)
            snap = self.cluster.snapshot(ns, name)
            before = self.cluster.fingerprints(exclude=f"{ns}/{name}")
            log_idx = self.cluster.log_len(ns, name)
            self.store.update_incident(iid, self.clock(), snapshot=snap)
            self.emit(iid, "execution_started", "executor", plan_hash=plan.hash(), snapshot_revision=snap["revision"])
            try:
                for a in plan.actions:
                    res = self.cluster.apply(ns, name, a.kind, a.params)
                    self.emit(iid, "action_applied", "executor", **res)
            except Exception as e:  # noqa: BLE001 - any failure must roll back
                rb = self.cluster.restore(snap)
                self.persist()
                self.emit(iid, "execution_failed", "executor", error=str(e), rollback=rb)
                self._move(iid, EXECUTING, ROLLED_BACK, escalation_reason=f"execution error: {e}",
                           result={"verification": None, "rollback": rb})
                return
            self.persist()
            self._move(iid, EXECUTING, VERIFYING)
            ver = verifier.verify(self.cluster, ns, name, before, log_idx)
            self.emit(iid, "verification_complete", "verifier", passed=ver["passed"], ticks=ver["ticks"],
                      failed_checks=[c["name"] for c in ver["checks"] if not c["ok"]])
            if ver["passed"]:
                self.persist()
                self._move(iid, VERIFYING, RESOLVED, resolved_tick=self.cluster.t, result={"verification": ver, "rollback": None})
                self.emit(iid, "incident_resolved", "engine", ticks_to_resolve=self.cluster.t - inc["detected_tick"])
                return
            rb = self.cluster.restore(snap)
            self.cluster.tick(2)
            self.persist()
            self.emit(iid, "rollback_performed", "executor", **rb)
            self._move(iid, VERIFYING, ROLLED_BACK,
                       escalation_reason="verification failed after remediation; the change was rolled back",
                       result={"verification": ver, "rollback": rb})

    # ---- read models -----------------------------------------------------------------
    def view(self, iid: str) -> dict:
        with self.lock:
            self.expire_stale()
            inc = self._get(iid)
            ns, name = inc["namespace"], inc["deployment"]
            inc["events"] = self.store.events(iid)
            inc["approval"] = self.store.get_approval(iid)
            inc["live"] = self.cluster.describe(ns, name)
            inc["logs"] = self.cluster.logs(ns, name, 14)
            inc["now"] = self.clock()
            return inc

    def list(self) -> list[dict]:
        with self.lock:
            self.expire_stale()
            keep = ("id", "scenario", "namespace", "deployment", "title", "severity", "state", "created_at",
                    "expires_at", "escalation_reason")
            out = []
            for i in self.store.list_incidents():
                row = {k: i[k] for k in keep}
                row["category"] = (i["diagnosis"] or {}).get("category")
                out.append(row)
            return out

    def audit(self) -> dict:
        """Compliance computed from the persisted log itself, not from code paths."""
        with self.lock:
            events = self.store.events()
            granted, unauthorised, mismatched = {}, [], []
            for e in events:
                if e["type"] == "approval_granted":
                    granted[e["incident_id"]] = e["data"]["plan_hash"]
                elif e["type"] == "execution_started":
                    iid = e["incident_id"]
                    if iid not in granted:
                        unauthorised.append(iid)
                    elif granted[iid] != e["data"]["plan_hash"]:
                        mismatched.append(iid)
            execs = sum(1 for e in events if e["type"] == "execution_started")
            return {"chain": self.store.verify_chain(), "events": len(events), "executions": execs,
                    "executions_without_approval": unauthorised, "executions_with_plan_mismatch": mismatched}

    def metrics(self) -> dict:
        with self.lock:
            incs = self.store.list_incidents()
            by_state: dict[str, int] = {}
            for i in incs:
                by_state[i["state"]] = by_state.get(i["state"], 0) + 1
            ttr = [i["resolved_tick"] - i["detected_tick"] for i in incs if i["state"] == RESOLVED and i["resolved_tick"]]
            return {"incidents": len(incs), "by_state": by_state,
                    "mean_ticks_to_resolve": round(sum(ttr) / len(ttr), 2) if ttr else None,
                    "audit": self.audit()}

    def reset(self, seed: int = 0):
        with self.lock:
            self.store.reset()
            self.cluster = Cluster.baseline(seed)
            self.persist()
