"""Rule-based log/symptom analysis.

Input is strictly observable data (cluster.describe + logs). Output is a Diagnosis with
a confidence score; anything ambiguous or not safely automatable is marked
self_healable=False so the engine escalates to a human instead of guessing.
"""
from __future__ import annotations

import re

from .models import Diagnosis

MIN_CONFIDENCE = 0.70

# (category, regex, base confidence, self_healable, summary template)
RULES = [
    ("image_pull_backoff", r"ErrImagePull|ImagePullBackOff|manifest unknown|Failed to pull image", 0.95, True,
     "The container image cannot be pulled; the tag does not exist in the registry."),
    ("disk_failure", r"i/o error|remounted filesystem read-only|read-only file ?system", 0.93, False,
     "The pod hit filesystem I/O errors. This is a storage fault that configuration changes cannot repair."),
    ("unschedulable_resources", r"FailedScheduling|Insufficient cpu", 0.94, True,
     "Pods cannot be scheduled because the CPU request exceeds what any node can provide."),
    ("oom_killed", r"OOMKilled|out of memory|Exit Code: 137", 0.95, True,
     "Containers are killed for exceeding their memory limit."),
    ("missing_env", r"required environment variable (\w+) is not set|KeyError: '(\w+)'", 0.93, True,
     "The application cannot start because a required environment variable is missing."),
    ("readiness_probe_failure", r"Readiness probe failed", 0.90, True,
     "The container runs, but the readiness probe checks a port the application is not listening on."),
    ("bad_release", r"Traceback \(most recent call last\)|AttributeError|NullPointerException", 0.88, True,
     "The latest release crashes with an unhandled exception."),
    ("unknown_crash", r"exited unexpectedly|CrashLoopBackOff|BackOff", 0.30, False,
     "The pods crash, but the logs match no known failure pattern."),
]
PRIORITY = [r[0] for r in RULES]


def analyze(view: dict, logs: list[str]) -> Diagnosis:
    matches: dict[str, list[str]] = {}
    params: dict = {}
    for cat, rx, _, _, _ in RULES:
        pat = re.compile(rx)
        for line in logs:
            m = pat.search(line)
            if m:
                matches.setdefault(cat, []).append(line)
                if cat == "missing_env" and "key" not in params:
                    params["key"] = next(g for g in m.groups() if g)
    statuses = {p["status"] for p in view["pods"]}
    reasons = {p["reason"] for p in view["pods"]}
    if "ImagePullBackOff" in statuses:
        matches.setdefault("image_pull_backoff", [])
    if "OOMKilled" in reasons:
        matches.setdefault("oom_killed", [])
    if "Pending" in statuses and "Unschedulable" in reasons:
        matches.setdefault("unschedulable_resources", [])

    if not matches:
        return Diagnosis("no_symptoms", 0.0, "No failure signature found in pod state or logs.", False)

    # Specific categories outrank the generic "unknown crash" catch-all.
    specific = [c for c in PRIORITY if c in matches and c != "unknown_crash"]
    chosen = specific[0] if specific else "unknown_crash"
    _, _, base, healable, summary = next(r for r in RULES if r[0] == chosen)
    conf = base
    alternatives = [c for c in specific[1:]]
    if alternatives:
        conf *= 0.8  # conflicting signatures lower our certainty

    pod_states = sorted({f"{p['status']}" for p in view["pods"]})
    if matches[chosen]:
        conf = min(0.99, conf + 0.02)
    evidence = list(dict.fromkeys(matches[chosen]))[:3]
    evidence.append(f"pods: {view['ready_replicas']}/{view['replicas']} ready, status {', '.join(pod_states)}, "
                    f"revision {view['revision']} (last known good {view['last_known_good']})")

    if chosen == "bad_release":
        # A crash only counts as a bad release if the spec changed since it last worked.
        if view["revision"] > view["last_known_good"]:
            evidence.append(f"revision {view['revision']} is newer than last known good revision "
                            f"{view['last_known_good']}")
        else:
            conf = 0.55
            summary += " No recent change explains it, so rollback is not justified."
            healable = False
    return Diagnosis(category=chosen, confidence=round(conf, 2), summary=summary,
                     self_healable=healable and conf >= MIN_CONFIDENCE, evidence=evidence,
                     params=params, alternatives=alternatives)
