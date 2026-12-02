"""Human approval rules. Nothing mutating runs without a valid approval record."""
from __future__ import annotations

import re

SYSTEM_ACTORS = {"autoresolve", "system", "agent", "bot", "monitor", "analyzer", "planner",
                 "executor", "verifier", "safety", "engine"}
APPROVER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@-]{1,63}$")
EXECUTION_WINDOW_S = 300.0


class ApprovalError(Exception):
    def __init__(self, code: str, message: str, http: int = 400):
        super().__init__(message)
        self.code, self.http = code, http


def validate_actor(approver) -> str:
    if not isinstance(approver, str) or not APPROVER_RE.match(approver):
        raise ApprovalError("invalid_actor", "approver must be a 2-64 character name (letters, digits, . _ @ -)", 400)
    if approver.lower() in SYSTEM_ACTORS:
        raise ApprovalError("forbidden", "automated components cannot approve their own plans", 403)
    return approver


def authorize_execution(approval: dict | None, plan, incident: dict, now: float) -> None:
    """Final gate, called by the executor itself. Raises ApprovalError on any doubt."""
    if approval is None:
        raise ApprovalError("no_approval", "no approval record exists for this incident", 403)
    if approval["decision"] != "approved":
        raise ApprovalError("not_approved", f"decision was '{approval['decision']}'", 403)
    h = plan.hash()
    if h != incident.get("plan_hash"):
        raise ApprovalError("tampered", "stored plan no longer matches the plan hash shown to the approver", 409)
    if approval["plan_hash"] != h:
        raise ApprovalError("tampered", "approval was granted for a different plan", 409)
    if incident.get("expires_at") is not None and approval["decided_at"] > incident["expires_at"]:
        raise ApprovalError("expired", "approval was recorded after the request expired", 410)
    if now - approval["decided_at"] > EXECUTION_WINDOW_S:
        raise ApprovalError("expired", "approval is too old to execute", 410)
