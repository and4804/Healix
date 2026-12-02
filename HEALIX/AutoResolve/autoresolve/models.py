"""Shared constants and data classes for AutoResolve."""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, asdict
from typing import Any

# ---- incident lifecycle -------------------------------------------------------------
DETECTED, ANALYZED, PLANNED = "DETECTED", "ANALYZED", "PLANNED"
AWAITING_APPROVAL, APPROVED = "AWAITING_APPROVAL", "APPROVED"
EXECUTING, VERIFYING = "EXECUTING", "VERIFYING"
RESOLVED, ROLLED_BACK, REJECTED = "RESOLVED", "ROLLED_BACK", "REJECTED"
EXPIRED, ESCALATED, CLOSED = "EXPIRED", "ESCALATED", "CLOSED"

# Every state change must be one of these edges; the store enforces it atomically.
TRANSITIONS: dict[str, set[str]] = {
    DETECTED: {ANALYZED, ESCALATED},
    ANALYZED: {PLANNED, ESCALATED},
    PLANNED: {AWAITING_APPROVAL, ESCALATED},
    AWAITING_APPROVAL: {APPROVED, REJECTED, EXPIRED, ESCALATED},
    APPROVED: {EXECUTING, ESCALATED},
    EXECUTING: {VERIFYING, ROLLED_BACK, ESCALATED},
    VERIFYING: {RESOLVED, ROLLED_BACK, ESCALATED},
    ESCALATED: {CLOSED},
    ROLLED_BACK: {CLOSED},
    REJECTED: {CLOSED},
    RESOLVED: set(),
    EXPIRED: set(),
    CLOSED: set(),
}
# These states hand the problem to a human; no new incident is opened for the same
# deployment until a person closes the incident.
NEEDS_HUMAN = {ESCALATED, ROLLED_BACK, REJECTED}
INACTIVE = {RESOLVED, EXPIRED, CLOSED}
ALL_STATES = list(TRANSITIONS)


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---- analysis / planning objects ------------------------------------------------------
@dataclass
class Diagnosis:
    category: str
    confidence: float
    summary: str
    self_healable: bool
    evidence: list[str] = field(default_factory=list)
    params: dict[str, Any] = field(default_factory=dict)
    alternatives: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Diagnosis":
        return cls(**d)


@dataclass
class Action:
    kind: str
    params: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"kind": self.kind, "params": dict(self.params)}

    @classmethod
    def from_dict(cls, d: dict) -> "Action":
        return cls(kind=d["kind"], params=dict(d.get("params", {})))


@dataclass
class Plan:
    incident_id: str
    namespace: str
    deployment: str
    category: str
    actions: list[Action]
    risk: str
    rationale: str
    target_revision: int
    target_fingerprint: str

    def to_dict(self) -> dict:
        d = asdict(self)
        d["actions"] = [a.to_dict() for a in self.actions]
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Plan":
        d = dict(d)
        d["actions"] = [Action.from_dict(a) for a in d["actions"]]
        return cls(**d)

    def hash(self) -> str:
        """Digest of everything an approver sees. Approval is bound to this value."""
        return sha256(canonical(self.to_dict()))
