"""Pure detection: turns observed deployment/pod/event state into typed signals.

No I/O here, so it is trivially testable and cannot mutate anything.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .backends.base import DeploymentInfo, EventInfo, PodInfo

# Highest priority first: the primary incident type is the first match.
PRIORITY = ["IMAGE_PULL_BACKOFF", "OOM_KILLED", "CONFIG_ERROR", "UNSCHEDULABLE", "CRASH_LOOP",
            "ROLLOUT_STUCK", "NOT_READY", "HIGH_RESTARTS"]
SEVERITY = {"IMAGE_PULL_BACKOFF": "high", "OOM_KILLED": "high", "CRASH_LOOP": "high", "CONFIG_ERROR": "high",
            "UNSCHEDULABLE": "high", "ROLLOUT_STUCK": "medium", "NOT_READY": "medium", "HIGH_RESTARTS": "low"}
PULL_REASONS = {"ImagePullBackOff", "ErrImagePull", "InvalidImageName", "ErrImageNeverPull"}


@dataclass
class Signal:
    type: str
    detail: str
    pods: list[str] = field(default_factory=list)


def detect(dep: DeploymentInfo, pods: list[PodInfo], events: list[EventInfo] | None = None,
           restart_threshold: int = 3) -> list[Signal]:
    found: dict[str, Signal] = {}

    def add(t, detail, pod=None):
        s = found.setdefault(t, Signal(t, detail))
        if pod and pod not in s.pods:
            s.pods.append(pod)

    for p in pods:
        for c in p.containers:
            if c.reason in PULL_REASONS:
                add("IMAGE_PULL_BACKOFF", f"container {c.name} cannot pull {c.image} ({c.reason})", p.name)
            if c.last_reason == "OOMKilled" or c.reason == "OOMKilled":
                add("OOM_KILLED", f"container {c.name} was OOMKilled (limit {c.memory_limit_mi}Mi)", p.name)
            if c.reason == "CreateContainerConfigError":
                add("CONFIG_ERROR", f"container {c.name}: CreateContainerConfigError", p.name)
            if c.reason == "CrashLoopBackOff":
                add("CRASH_LOOP", f"container {c.name} in CrashLoopBackOff ({c.restarts} restarts)", p.name)
            elif c.restarts >= restart_threshold and not c.ready:
                add("HIGH_RESTARTS", f"container {c.name} restarted {c.restarts} times and is not ready", p.name)
        if p.phase == "Pending" and p.unschedulable_message:
            add("UNSCHEDULABLE", p.unschedulable_message, p.name)
        elif p.phase == "Running" and not p.ready and not any(
                c.reason in ("CrashLoopBackOff", *PULL_REASONS) for c in p.containers):
            add("NOT_READY", "pod is Running but not Ready (readiness probe failing?)", p.name)
    if dep.progress_failed and not found:
        add("ROLLOUT_STUCK", "Deployment exceeded its progress deadline")
    elif dep.progress_failed:
        found.setdefault("ROLLOUT_STUCK", Signal("ROLLOUT_STUCK", "Deployment exceeded its progress deadline"))
    return sorted(found.values(), key=lambda s: PRIORITY.index(s.type))


def is_unhealthy(dep: DeploymentInfo, signals: list[Signal]) -> bool:
    return bool(signals) and not (dep.rollout_complete and all(s.type == "HIGH_RESTARTS" for s in signals))


def primary(signals: list[Signal]) -> Signal | None:
    return signals[0] if signals else None
