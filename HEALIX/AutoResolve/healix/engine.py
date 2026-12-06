"""
HEALIX Incident Processing Engine.

Pipeline (enforced by store.TRANSITIONS):
  DETECTED → ANALYZED → PLANNED → AWAITING_APPROVAL → APPROVED →
  EXECUTING → VERIFYING → RESOLVED | ROLLED_BACK | ESCALATED | REJECTED | EXPIRED

Fail-closed by default.
"""
from __future__ import annotations

import threading
import time
from typing import Callable, Optional

from autoresolve.approval import ApprovalError, validate_actor
from autoresolve.models import (
    AWAITING_APPROVAL, ANALYZED, APPROVED, DETECTED, ESCALATED, EXECUTING,
    EXPIRED, REJECTED, RESOLVED, ROLLED_BACK, VERIFYING, TRANSITIONS,
)

from .config import APPROVAL, AUTONOMOUS, OBSERVE, Settings
from .diagnosis import RuleDiagnoser, collect_evidence, plan_hash, plan_remediation
from .safety import SafetyPolicy
from .backends.base import BackendError


class EngineError(RuntimeError):
    def __init__(self, message: str, code: str = "engine_error", http: int = 500):
        super().__init__(message)
        self.code = code
        self.http = http


class HealixEngine:
    def __init__(
        self,
        backend,
        store,
        settings: Settings,
        diagnoser=None,
        clock: Callable[[], float] = time.time,
        verify_stable_s: float = 15.0,
    ):
        self.backend = backend
        self.store = store
        self.s = settings
        self.clock = clock
        self.verify_stable_s = verify_stable_s
        self.lock = threading.RLock()
        self.diagnoser = diagnoser or RuleDiagnoser()
        self.policy = SafetyPolicy(settings, clock=clock)
        self.listeners = []

    # ------------------------------------------------------------------
    def _now(self) -> float:
        return float(self.clock())

    def _get(self, iid: str) -> dict:
        inc = self.store.get_incident(iid)
        if not inc:
            raise EngineError(f"Incident not found: {iid}", code="incident_not_found", http=404)
        return inc

    def _emit(self, iid: str, type_: str, actor: str = "engine", **data) -> None:
        # Persist first. If the audit write fails, do not silently continue.
        self.store.add_event(iid, type_, actor, data, self._now())
        payload = {"incident_id": iid, "event": type_, "actor": actor, "timestamp": self._now(), **data}
        for listener in list(self.listeners):
            try:
                listener(payload)
            except Exception:
                pass

    def _recent_actions(self) -> int:
        try:
            return len(self.store.events(type_="remediation_applied", since=self._now() - 3600))
        except Exception:
            return 0

    def _cas(self, iid: str, froms, to: str, **fields) -> bool:
        return self.store.cas_state(iid, froms, to, self._now(), **fields)

    def _escalate(self, iid: str, reason: str, from_states=None) -> dict:
        # Default: every state that may legally move to ESCALATED (excludes ESCALATED itself and terminal states).
        from_states = from_states or [s for s, nxt in TRANSITIONS.items() if ESCALATED in nxt]
        if not self._cas(iid, from_states, ESCALATED, escalation_reason=reason):
            current = self._get(iid)["state"]
            if current != ESCALATED:
                raise EngineError(
                    f"Cannot escalate incident {iid} from state {current}",
                    code="invalid_transition", http=409,
                )
        self._emit(iid, "incident_escalated", reason=reason)
        return self.view(iid)

    def _safety_reason(self, report: dict) -> str:
        violations = report.get("violations", [])
        if any("rate_limit" in v.lower() for v in violations):
            return "rate_limit exceeded"
        if any("protected" in v.lower() for v in violations):
            return "protected namespace; automated changes are never allowed"
        return "Safety policy rejected plan."

    # ------------------------------------------------------------------
    def open_incident(self, namespace: str, deployment: str, signals: list) -> Optional[str]:
        with self.lock:
            target = f"{namespace}/{deployment}"
            if self.store.active_for(target):
                return None

            primary = signals[0] if signals else None
            type_ = primary.type if primary else "UNKNOWN"
            title = primary.detail if primary else f"Incident on {target}"

            iid = self.store.create_incident(
                target=target,
                namespace=namespace,
                deployment=deployment,
                severity="high",
                type_=type_,
                title=title,
                now=self._now(),
                mode=self.s.mode,
                source=self.s.data_source,
                signals=[{"type": s.type, "detail": s.detail, "pods": s.pods} for s in signals],
            )
            self._emit(iid, "incident_opened", namespace=namespace, deployment=deployment, type=type_)
            self.process(iid)
            return iid

    def process(self, iid: str) -> dict:
        with self.lock:
            inc = self._get(iid)
            if inc["state"] != DETECTED:
                return self.view(iid)

            ns, name = inc["namespace"], inc["deployment"]

            # Evidence
            try:
                evidence = collect_evidence(self.backend, ns, name, self.s.restart_threshold)
            except BackendError as exc:
                self._emit(iid, "evidence_failed", error=str(exc))
                return self._escalate(iid, f"Evidence collection failed: {exc}", [DETECTED])

            self.store.update_incident(iid, self._now(), evidence=evidence)
            self._emit(iid, "evidence_collected", gaps=evidence.get("gaps", []))

            # Diagnosis
            try:
                diagnosis = self.diagnoser.diagnose(evidence)
            except Exception as exc:
                self._emit(iid, "diagnosis_failed", error=str(exc))
                return self._escalate(iid, f"Diagnosis failed: {exc}", [DETECTED])

            self.store.update_incident(iid, self._now(), diagnosis=diagnosis)
            self._emit(iid, "diagnosis_complete",
                       category=diagnosis.get("category"),
                       confidence=diagnosis.get("confidence"),
                       source=diagnosis.get("source"))

            if not self._cas(iid, DETECTED, ANALYZED, diagnosis=diagnosis, evidence=evidence):
                return self.view(iid)

            if diagnosis.get("category") == "NO_SYMPTOMS":
                return self._escalate(iid, "Symptoms cleared; manual verification required.", [ANALYZED])

            # Snapshot + fingerprint
            try:
                snapshot = self.backend.snapshot(ns, name)
                fp = snapshot.get("fingerprint") or self.backend.fingerprint(ns, name)
            except BackendError as exc:
                return self._escalate(iid, f"Snapshot/fingerprint failed: {exc}", [ANALYZED])

            self.store.update_incident(iid, self._now(), snapshot=snapshot)

            # Planning
            try:
                plan, why = plan_remediation(iid, diagnosis, evidence, fp, self.s.max_memory_mi)
            except Exception as exc:
                return self._escalate(iid, f"Planning failed: {exc}", [ANALYZED])

            if plan is None:
                diagnosis = dict(diagnosis)
                diagnosis["recommended_actions"] = [f"Manual investigation: {why}"]
                self.store.update_incident(iid, self._now(), diagnosis=diagnosis)
                return self._escalate(iid, f"no automated remediation: {why}", [ANALYZED])

            # Safety
            report = self.policy.check_plan(plan, self.backend, self._recent_actions())
            self.store.update_incident(iid, self._now(),
                                       plan=plan, plan_hash=plan.get("plan_hash"), safety=report)

            if not self._cas(iid, ANALYZED, "PLANNED",
                             plan=plan, plan_hash=plan["plan_hash"], safety=report):
                return self.view(iid)

            # OBSERVE → stay / force ANALYZED
            if self.s.mode == OBSERVE:
                self.store.update_incident(iid, self._now(), state=ANALYZED)
                self._emit(iid, "observe_only",
                           proposed=plan.get("actions", []),
                           safety_allowed=report.get("allowed", False),
                           note="OBSERVE mode: no cluster modifications.")
                return self.view(iid)

            # Safety rejection
            if not report.get("allowed", False):
                self._emit(iid, "safety_blocked", violations=report.get("violations", []))
                return self._escalate(iid, self._safety_reason(report), ["PLANNED"])

            # PLANNED → AWAITING_APPROVAL
            expires = self._now() + self.s.approval_ttl_s
            if not self._cas(iid, "PLANNED", AWAITING_APPROVAL,
                             plan=plan, plan_hash=plan["plan_hash"],
                             safety=report, expires_at=expires):
                return self.view(iid)

            self._emit(iid, "approval_requested", plan_hash=plan["plan_hash"])

            # Autonomous eligibility
            eligible, reason = self.policy.autonomous_eligible(plan, report)
            if self.s.mode == AUTONOMOUS and eligible:
                if not self.store.put_approval(iid, "policy_authorized", "policy", reason,
                                               plan["plan_hash"], self._now()):
                    return self._escalate(iid, "autonomous authorization record already exists",
                                          [AWAITING_APPROVAL])
                self._emit(iid, "policy_authorized", reason=reason)
                return self._execute(iid, plan, approver="policy")

            if self.s.mode == AUTONOMOUS:
                self._emit(iid, "autonomy_declined", reason=reason)

            return self.view(iid)

    def approve(self, iid: str, approver: str, reason: str = "") -> dict:
        with self.lock:
            validate_actor(approver)

            inc = self._get(iid)
            if inc["state"] != AWAITING_APPROVAL:
                raise ApprovalError("invalid_state", "Incident is not awaiting approval", 409)

            # Expiry
            expires = inc.get("expires_at")
            if expires is not None and self._now() >= float(expires):
                try:
                    self._cas(iid, AWAITING_APPROVAL, EXPIRED, escalation_reason="approval expired")
                except Exception:
                    self.store.update_incident(iid, self._now(), state=EXPIRED,
                                               escalation_reason="approval expired")
                raise ApprovalError("expired", "Approval has expired", 410)

            plan = inc.get("plan")
            if not plan:
                raise ApprovalError("no_plan", "No plan exists for this incident", 409)

            stored_hash = inc.get("plan_hash")
            current_hash = plan_hash(plan)
            if stored_hash and current_hash != stored_hash:
                raise ApprovalError("tampered",
                                    "Plan has been modified after it was presented for approval", 409)

            if not self.store.put_approval(iid, "approved", approver, reason,
                                           stored_hash or current_hash, self._now()):
                raise ApprovalError("already_decided",
                                    "A decision has already been recorded for this incident", 409)

            self._emit(iid, "approval_granted", actor=approver, approver=approver, reason=reason)

            # Required intermediate state
            if not self._cas(iid, AWAITING_APPROVAL, APPROVED):
                raise ApprovalError("invalid_state", "Incident could not transition to APPROVED", 409)

            return self._execute(iid, plan, approver=approver)

    def reject(self, iid: str, approver: str, reason: str = "") -> dict:
        with self.lock:
            validate_actor(approver)
            if not reason or not str(reason).strip():
                raise ApprovalError("invalid_reason", "A non-empty rejection reason is required", 400)

            inc = self._get(iid)
            if inc["state"] != AWAITING_APPROVAL:
                raise ApprovalError("invalid_state", "Incident is not awaiting approval", 409)

            plan = inc.get("plan") or {}
            ph = inc.get("plan_hash") or (plan_hash(plan) if plan else "")
            if not self.store.put_approval(iid, "rejected", approver, reason, ph, self._now()):
                raise ApprovalError("already_decided",
                                    "A decision has already been recorded for this incident", 409)

            self._cas(iid, AWAITING_APPROVAL, REJECTED, escalation_reason=reason)
            self._emit(iid, "approval_rejected", actor=approver, approver=approver, reason=reason)
            return self.view(iid)

    def _execute(self, iid: str, plan: dict, approver: str = "operator") -> dict:
        inc = self._get(iid)
        ns, name = inc["namespace"], inc["deployment"]
        snapshot = inc.get("snapshot")

        # Execution must be bound to a persisted, plan-specific decision.
        approval = self.store.get_approval(iid)
        expected_hash = plan_hash(plan)
        if not approval:
            raise ApprovalError("no_approval", "No persisted approval/authorization exists", 403)
        if approval.get("plan_hash") != expected_hash or inc.get("plan_hash") != expected_hash:
            raise ApprovalError("tampered", "Execution plan does not match its approval record", 409)
        decision = approval.get("decision")
        if approver == "policy":
            if decision != "policy_authorized":
                raise ApprovalError("not_approved", "Autonomous policy authorization is missing", 403)
        elif decision != "approved":
            raise ApprovalError("not_approved", "Human approval is missing", 403)
        if decision == "approved":
            decided_at = approval.get("decided_at")
            if decided_at is None or self._now() - float(decided_at) > 300.0:
                return self._escalate(iid, "approval expired before execution")
        elif decision == "policy_authorized":
            if self._now() >= float(inc.get("expires_at", self._now() + 1)):
                return self._escalate(iid, "autonomous authorization expired")

        # Drift protection
        try:
            live_fp = self.backend.fingerprint(ns, name)
        except BackendError as exc:
            return self._escalate(iid, f"Fingerprint check failed: {exc}")

        expected_fp = plan.get("target_fingerprint")
        if expected_fp and live_fp != expected_fp:
            return self._escalate(
                iid,
                f"stale_plan: deployment changed after planning "
                f"(expected {expected_fp[:12]}…, live {live_fp[:12]}…)",
            )

        # Final safety check
        report = self.policy.check_plan(plan, self.backend, self._recent_actions())
        if not report.get("allowed", False):
            return self._escalate(iid, self._safety_reason(report))

        # Move to EXECUTING (go through APPROVED if still in AWAITING_APPROVAL)
        current = inc["state"]
        if current == AWAITING_APPROVAL:
            self._cas(iid, AWAITING_APPROVAL, APPROVED)
            current = APPROVED

        if not self._cas(iid, [APPROVED], EXECUTING):
            inc = self._get(iid)
            if inc["state"] != EXECUTING:
                raise ApprovalError("invalid_state", f"Cannot execute from state {inc['state']}", 409)

        self._emit(iid, "remediation_started", actions=plan.get("actions", []), approver=approver)

        # Apply
        try:
            for action in plan.get("actions", []):
                kind = action["kind"]
                params = action.get("params", {})
                self._emit(iid, "action_started", action=kind)
                self.backend.apply_remediation(ns, name, kind, params)
                self._emit(iid, "action_completed", action=kind)
                self._emit(iid, "remediation_applied", action=kind, params=params)
        except BackendError as exc:
            self._emit(iid, "remediation_failed", error=str(exc))
            return self._rollback(iid, snapshot, f"Remediation failed: {exc}")

        # Verify
        if not self._cas(iid, EXECUTING, VERIFYING):
            return self._escalate(iid, "Could not transition to VERIFYING", [EXECUTING])
        self._emit(iid, "verification_started")

        try:
            result = self.backend.verify_health(
                ns, name,
                timeout_s=self.s.action_timeout_s,
                stable_s=self.verify_stable_s,
            )
            passed = bool(result.get("passed"))
        except BackendError as exc:
            passed = False
            result = {"passed": False, "error": str(exc)}

        self.store.update_incident(iid, self._now(), result={"verification": result})

        if passed:
            self._cas(iid, VERIFYING, RESOLVED, resolved_at=self._now())
            self._emit(iid, "incident_resolved")
            return self.view(iid)

        return self._rollback(iid, snapshot, "Post-remediation health check failed")

    def _rollback(self, iid: str, snapshot: dict | None, reason: str) -> dict:
        if snapshot:
            try:
                self.backend.rollback(snapshot)
                self._emit(iid, "rollback_completed")
            except Exception as exc:
                self._emit(iid, "rollback_failed", error=str(exc))
                return self._escalate(iid, f"{reason}; rollback also failed: {exc}")
        else:
            self._emit(iid, "rollback_skipped", reason="no snapshot available")

        try:
            self._cas(iid, [EXECUTING, VERIFYING], ROLLED_BACK, escalation_reason=reason)
        except Exception:
            self.store.update_incident(iid, self._now(), state=ROLLED_BACK, escalation_reason=reason)

        self._emit(iid, "incident_rolled_back", reason=reason)
        return self.view(iid)

    def view(self, iid: str) -> dict:
        inc = self._get(iid)
        events = self.store.events(incident_id=iid)
        approval = self.store.get_approval(iid)

        return {
            "id": inc["id"],
            "state": inc["state"],
            "namespace": inc.get("namespace"),
            "deployment": inc.get("deployment"),
            "target": inc.get("target"),
            "type": inc.get("type"),
            "severity": inc.get("severity"),
            "title": inc.get("title"),
            "mode": inc.get("mode"),
            "created_at": inc.get("created_at"),
            "updated_at": inc.get("updated_at"),
            "resolved_at": inc.get("resolved_at"),
            "expires_at": inc.get("expires_at"),
            "escalation_reason": inc.get("escalation_reason"),
            "signals": inc.get("signals") or [],
            "evidence": inc.get("evidence") or {},
            "diagnosis": inc.get("diagnosis"),
            "plan": inc.get("plan"),
            "plan_hash": inc.get("plan_hash"),
            "safety": inc.get("safety"),
            "snapshot": inc.get("snapshot"),
            "result": inc.get("result"),
            "source": inc.get("source", "UNKNOWN"),
            "approval": approval,
            "events": [
                {"type": e["type"], "actor": e["actor"], "ts": e["ts"], "data": e.get("data") or {}}
                for e in events
            ],
        }

    def list(self, state=None, namespace=None, type_=None, q=None, limit=200) -> list[dict]:
        rows = self.store.list_incidents(state=state, namespace=namespace, type_=type_, q=q, limit=limit)
        return [self.view(r["id"]) for r in rows]

    def get_incident(self, iid: str) -> dict:
        return self.view(iid)

    def audit(self) -> dict:
        chain = self.store.verify_chain()
        executions = self.store.events(type_="remediation_applied")
        without = [ev["incident_id"] for ev in executions if self.store.get_approval(ev["incident_id"]) is None]
        return {
            "chain": chain,
            "executions": len(executions),
            "executions_without_approval": without,
        }