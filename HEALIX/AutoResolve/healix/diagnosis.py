
"""Evidence collection, rule-based diagnosis and remediation planning for live clusters.

Evidence is gathered only from the backend. A failed collection step is recorded under
gaps; nothing is ever invented. Groq/RAG may enrich a diagnosis, but remediation plans
still pass through the deterministic planner and SafetyPolicy.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Protocol

from dotenv import load_dotenv
from groq import Groq

from .backends.base import ClusterBackend, to_dict
from .detector import Signal, detect, primary
from .safety import ACTION_RISK, RISK_ORDER
from .util import canonical, sha256

MAX_LOG_LINES = 60

load_dotenv()


# ============================================================
# EVIDENCE COLLECTION
# ============================================================

def collect_evidence(
    backend: ClusterBackend,
    ns: str,
    name: str,
    restart_threshold: int = 3
) -> dict:

    gaps: list[str] = []

    ev: dict = {
        "collected_at": datetime.now(timezone.utc).isoformat(),
        "target": f"{ns}/{name}",
        "source": "LIVE CLUSTER" if backend.live else "SIMULATION",
        "gaps": gaps
    }

    def step(label, fn, default):
        try:
            return fn()
        except Exception as e:
            gaps.append(f"{label}: {e}")
            return default

    dep = backend.get_deployment(ns, name)
    ev["deployment"] = to_dict(dep)

    pods = step("pods", lambda: backend.list_pods(ns, dep.selector), [])
    ev["pods"] = [to_dict(p) for p in pods]

    events = step("events", lambda: backend.get_events(ns), [])

    related = {p.name for p in pods} | {name}

    ev["events"] = [
        e.line()
        for e in events
        if e.name in related or e.name.startswith(name)
    ][-40:]

    ev["event_objects"] = [
        to_dict(e)
        for e in events
        if e.name in related or e.name.startswith(name)
    ][-40:]

    logs, prev = {}, {}

    for p in pods[:5]:

        logs[p.name] = step(
            f"logs {p.name}",
            lambda p=p: backend.get_pod_logs(
                ns, p.name, tail=MAX_LOG_LINES
            ),
            []
        )[-MAX_LOG_LINES:]

        if p.restarts:

            prev[p.name] = step(
                f"previous logs {p.name}",
                lambda p=p: backend.get_previous_container_logs(
                    ns, p.name, tail=MAX_LOG_LINES
                ),
                []
            )[-MAX_LOG_LINES:]

    ev["logs"] = logs
    ev["previous_logs"] = prev

    ev["metrics"] = step(
        "metrics",
        lambda: backend.get_metrics(ns, name),
        {"available": False}
    )

    ev["revisions"] = [
        to_dict(r)
        for r in step(
            "revisions",
            lambda: backend.list_revisions(ns, name),
            []
        )
    ]

    ev["signals"] = [
        {
            "type": s.type,
            "detail": s.detail,
            "pods": s.pods
        }
        for s in detect(dep, pods, events, restart_threshold)
    ]

    return ev


# ============================================================
# DIAGNOSER INTERFACE
# ============================================================

class Diagnoser(Protocol):

    def diagnose(self, evidence: dict) -> dict:
        ...


# ============================================================
# RULE-BASED DIAGNOSIS
# ============================================================

_LOG_HINTS = [
    (
        "application exception",
        ("Traceback", "Exception", "panic:", "fatal error")
    ),
    (
        "missing configuration",
        ("not set", "KeyError", "no such file", "missing required")
    ),
    (
        "connection failure",
        (
            "connection refused",
            "no route to host",
            "timed out",
            "could not resolve"
        )
    ),
]

_CAUSES = {
    "IMAGE_PULL_BACKOFF": (
        "image cannot be pulled (bad tag, missing image or registry credentials)",
        0.9,
        True
    ),
    "OOM_KILLED": (
        "container exceeds its memory limit",
        0.92,
        True
    ),
    "CRASH_LOOP": (
        "container repeatedly crashes on startup",
        0.6,
        True
    ),
    "CONFIG_ERROR": (
        "referenced ConfigMap/Secret/key is missing or invalid",
        0.85,
        False
    ),
    "UNSCHEDULABLE": (
        "no node satisfies the pod's resource or placement constraints",
        0.9,
        False
    ),
    "ROLLOUT_STUCK": (
        "rollout did not reach availability within its progress deadline",
        0.7,
        True
    ),
    "NOT_READY": (
        "readiness probe fails or the app is not listening where the probe checks",
        0.6,
        False
    ),
    "HIGH_RESTARTS": (
        "container keeps restarting",
        0.5,
        False
    ),
}


class RuleDiagnoser:
    """Deterministic diagnosis from observed evidence."""

    def diagnose(self, evidence: dict) -> dict:

        signals = evidence["signals"]

        if not signals:
            return {
                "category": "NO_SYMPTOMS",
                "confidence": 0.0,
                "summary": "No failure signature in current evidence.",
                "observed": [],
                "inferences": [],
                "hypotheses": [],
                "missing_information": evidence["gaps"],
                "recommended_actions": [],
                "citations": [],
                "source": "rules"
            }

        top = signals[0]

        cause, conf, _ = _CAUSES[top["type"]]

        observed = [
            f"{s['type']}: {s['detail']}"
            for s in signals
        ]

        d = evidence["deployment"]

        observed.append(
            f"deployment {d['ready_replicas']}/{d['replicas']} ready, "
            f"revision {d['revision']}"
        )

        log_lines = [
            line
            for logs in (
                list(evidence["logs"].values())
                + list(evidence["previous_logs"].values())
            )
            for line in logs
        ]

        hints = [
            label
            for label, needles in _LOG_HINTS
            if any(
                needle in line
                for line in log_lines
                for needle in needles
            )
        ]

        inferences, hyps = [], []

        if hints:
            inferences.append(
                "log lines suggest: " + ", ".join(hints)
            )
            conf = min(0.95, conf + 0.1)

        hyps.append({
            "cause": cause,
            "confidence": round(conf, 2),
            "evidence": observed[:3]
        })

        for s in signals[1:3]:

            hyps.append({
                "cause": _CAUSES[s["type"]][0],
                "confidence": round(
                    _CAUSES[s["type"]][1] * 0.6, 2
                ),
                "evidence": [
                    f"{s['type']}: {s['detail']}"
                ]
            })

        missing = list(evidence["gaps"])

        if not log_lines:
            missing.append("no container logs were available")

        if not evidence["metrics"].get("available"):
            missing.append(
                "resource metrics unavailable "
                "(metrics-server not reachable)"
            )

        return {
            "category": top["type"],
            "confidence": round(conf, 2),
            "summary": cause[0].upper() + cause[1:] + ".",
            "observed": observed,
            "inferences": inferences,
            "hypotheses": hyps,
            "missing_information": missing,
            "recommended_actions": [],
            "citations": [],
            "source": "rules"
        }


# ============================================================
# LOCAL RAG DIAGNOSIS (NO LLM/API KEY REQUIRED)
# ============================================================

class RAGDiagnoser:
    """Enrich deterministic diagnosis with locally retrieved KB chunks.

    Retrieval is informational only. It does not alter incident category,
    remediation plans, or SafetyPolicy decisions.
    """

    def __init__(self, top_k: int = 3):
        self.fallback = RuleDiagnoser()
        self.top_k = max(1, int(top_k))

    def diagnose(self, evidence: dict) -> dict:
        diagnosis = self.fallback.diagnose(evidence)

        if diagnosis.get("category") == "NO_SYMPTOMS":
            diagnosis["retrieved_knowledge"] = []
            diagnosis["knowledge_retrieved"] = 0
            return diagnosis

        query = (
            f"Kubernetes incident {diagnosis.get('category', '')}\n"
            f"Summary: {diagnosis.get('summary', '')}\n"
            f"Signals: {json.dumps(evidence.get('signals', []), default=str)}\n"
            f"Events: {json.dumps(evidence.get('events', [])[-15:], default=str)}\n"
            f"Logs: {json.dumps(evidence.get('logs', {}), default=str)}"
        )

        try:
            from .rag import retrieve
            knowledge = retrieve(query, top_k=self.top_k) or []
        except Exception as exc:
            diagnosis["source"] = "rules_rag_fallback"
            diagnosis["rag_error"] = str(exc)
            diagnosis["retrieved_knowledge"] = []
            diagnosis["citations"] = []
            diagnosis["knowledge_retrieved"] = 0
            return diagnosis

        diagnosis["retrieved_knowledge"] = [
            {
                "source": item.get("source", "unknown"),
                "text": item.get("text", ""),
                "distance": round(float(item.get("distance", 0.0)), 4),
            }
            for item in knowledge
        ]
        diagnosis["citations"] = list(dict.fromkeys(
            item.get("source", "unknown") for item in knowledge
        ))
        diagnosis["knowledge_retrieved"] = len(knowledge)
        diagnosis["source"] = "rules_rag" if knowledge else "rules"
        return diagnosis


# ============================================================
# GROQ + RAG DIAGNOSIS
# ============================================================

class GroqDiagnoser:
    """Enrich rule-based diagnosis using Groq and retrieved knowledge."""

    def __init__(self):

        api_key = os.getenv("GROQ_API_KEY")

        if not api_key:
            raise ValueError(
                "GROQ_API_KEY is missing from the environment/.env file"
            )

        self.client = Groq(api_key=api_key)

        self.model = os.getenv(
            "LLM_MODEL",
            "openai/gpt-oss-20b"
        )

        self.fallback = RuleDiagnoser()

    def diagnose(self, evidence: dict) -> dict:

        # 1. Obtain deterministic baseline diagnosis
        base_diag = self.fallback.diagnose(evidence)

        # No symptoms: do not call the LLM
        if base_diag["category"] == "NO_SYMPTOMS":
            return base_diag

        # 2. Construct a concise retrieval query
        query = (
            f"Kubernetes incident: {base_diag['category']}\n"
            f"Summary: {base_diag['summary']}\n"
            f"Signals: {json.dumps(evidence.get('signals', []))}\n"
            f"Logs: {json.dumps(evidence.get('logs', {}), default=str)}"
        )

        # 3. Retrieve troubleshooting knowledge
        knowledge = []

        try:
            from .rag import retrieve

            knowledge = retrieve(query, top_k=3)

        except Exception:
            knowledge = []

        context = "\n\n".join(
            f"Source: {item['source']}\n{item['text']}"
            for item in knowledge
        )

        # 4. Keep prompt evidence compact
        prompt_evidence = {
            "target": evidence.get("target"),
            "deployment": evidence.get("deployment"),
            "signals": evidence.get("signals"),
            "events": evidence.get("events", [])[-20:],
            "logs": evidence.get("logs", {}),
            "previous_logs": evidence.get("previous_logs", {}),
            "metrics": evidence.get("metrics"),
            "gaps": evidence.get("gaps", [])
        }

        # 5. Prepare diagnosis prompt
        prompt = f"""
You are HEALIX, a Kubernetes incident diagnosis assistant.

Analyze the evidence and retrieved troubleshooting knowledge.

Requirements:
- Explain the likely root cause.
- Separate observed facts from inferences.
- Do not invent observations.
- Mention uncertainty and missing information.
- Suggest safe investigation actions.
- Do not propose shell commands that modify the cluster.
- Do not execute remediation.
- The category must remain exactly: {base_diag["category"]}
- Return valid JSON only.

RULE-BASED DIAGNOSIS:
{json.dumps(base_diag, default=str)}

LIVE INCIDENT EVIDENCE:
{json.dumps(prompt_evidence, default=str)}

RETRIEVED KNOWLEDGE:
{context}

Return this JSON structure:
{{
    "summary": "Root cause explanation",
    "confidence": 0.0,
    "observed": [],
    "inferences": [],
    "hypotheses": [],
    "missing_information": [],
    "recommended_actions": []
}}
"""

        # 6. Call Groq
        try:

            response = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "You are a precise Kubernetes SRE assistant. "
                            "Return only valid JSON."
                        )
                    },
                    {
                        "role": "user",
                        "content": prompt
                    }
                ],
                temperature=0.2,
                max_completion_tokens=1500,
                response_format={"type": "json_object"},
                include_reasoning=False
            )

            content = response.choices[0].message.content

            if not content:
                raise ValueError("Groq returned an empty response")

            # 7. Parse JSON
            result = json.loads(content)

            if not isinstance(result, dict):
                raise ValueError("Groq response is not a JSON object")

            # 8. Validate and merge with deterministic diagnosis
            merged = dict(base_diag)

            merged["summary"] = str(
                result.get("summary", base_diag["summary"])
            )

            try:
                confidence = float(
                    result.get("confidence", base_diag["confidence"])
                )
                merged["confidence"] = max(
                    0.0, min(1.0, confidence)
                )
            except (TypeError, ValueError):
                merged["confidence"] = base_diag["confidence"]

            for field in (
                "observed",
                "inferences",
                "hypotheses",
                "missing_information",
                "recommended_actions"
            ):
                value = result.get(field, base_diag.get(field, []))

                if isinstance(value, list):
                    merged[field] = value

            # Preserve deterministic category
            merged["category"] = base_diag["category"]

            # Attach retrieved knowledge citations
            merged["citations"] = [
                item["source"]
                for item in knowledge
            ]

            merged["source"] = "groq_rag"

            return merged

        except Exception as e:

            # 9. Safe fallback if Groq or JSON parsing fails
            base_diag["source"] = "rules_fallback"
            base_diag["llm_error"] = str(e)

            return base_diag


# ============================================================
# REMEDIATION PLANNING (UNCHANGED)
# ============================================================

def _previous_revision(evidence: dict) -> dict | None:

    cur = evidence["deployment"]["revision"]

    older = [
        r
        for r in evidence["revisions"]
        if cur is not None and r["revision"] < cur
    ]

    return max(
        older,
        key=lambda r: r["revision"]
    ) if older else None


def plan_remediation(
    incident_id: str,
    diag: dict,
    evidence: dict,
    fingerprint: str,
    max_memory_mi: int = 2048
):
    """Returns (plan | None, reason). The plan is a proposal only."""

    d, cat = evidence["deployment"], diag["category"]

    actions, why = [], ""

    if cat in (
        "IMAGE_PULL_BACKOFF",
        "ROLLOUT_STUCK",
        "CRASH_LOOP"
    ):

        prev = _previous_revision(evidence)

        if prev is None:
            return None, "no earlier revision to roll back to"

        if cat == "CRASH_LOOP" and diag["confidence"] < 0.6:
            return None, "crash cause not established; rollback not justified"

        actions = [{
            "kind": "rollback_deployment",
            "params": {
                "to_revision": prev["revision"]
            }
        }]

        why = (
            f"Roll back from revision {d['revision']} "
            f"to revision {prev['revision']} "
            f"(images {', '.join(prev['images'])})."
        )

    elif cat == "OOM_KILLED":

        pods = [
            p
            for p in evidence["pods"]
            for c in p["containers"]
            if "OOMKilled" in (c["reason"], c["last_reason"])
        ]

        cont = next(
            (
                c
                for p in pods
                for c in p["containers"]
                if "OOMKilled" in (c["reason"], c["last_reason"])
            ),
            None
        )

        if cont is None or not cont.get("memory_limit_mi"):
            return None, (
                "OOMKilled container has no memory limit recorded; "
                "cannot size a safe increase"
            )

        new = cont["memory_limit_mi"] * 2

        if new > max_memory_mi:
            return None, (
                f"doubling memory to {new}Mi exceeds "
                f"the {max_memory_mi}Mi ceiling"
            )

        actions = [{
            "kind": "set_memory_limit",
            "params": {
                "container": cont["name"],
                "memory_mi": new
            }
        }]

        why = (
            f"Raise memory limit of {cont['name']} "
            f"from {cont['memory_limit_mi']}Mi to {new}Mi."
        )

    else:
        return None, (
            f"no automated remediation exists for {cat}; "
            "investigate manually"
        )

    risk = max(
        (ACTION_RISK[a["kind"]] for a in actions),
        key=RISK_ORDER.index
    )

    plan = {
        "incident_id": incident_id,
        "namespace": d["namespace"],
        "deployment": d["name"],
        "category": cat,
        "actions": actions,
        "risk": risk,
        "rationale": why,
        "target_revision": d["revision"],
        "target_fingerprint": fingerprint
    }

    plan["plan_hash"] = sha256(
        canonical({
            k: v
            for k, v in plan.items()
            if k != "plan_hash"
        })
    )

    return plan, why


def plan_hash(plan: dict) -> str:

    return sha256(
        canonical({
            k: v
            for k, v in plan.items()
            if k != "plan_hash"
        })
    )
