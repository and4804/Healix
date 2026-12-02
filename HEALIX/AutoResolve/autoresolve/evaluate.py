"""Reproducible evaluation: every scenario x seed, plus adversarial control experiments.

Uses an in-memory store and a fake clock, so the same seeds always give the same report
(the report carries a SHA-256 digest so runs can be compared byte for byte).
"""
from __future__ import annotations

import json
import os

from .approval import ApprovalError
from .engine import Engine, EngineError
from .models import (APPROVED, AWAITING_APPROVAL, ESCALATED, EXECUTING, RESOLVED, Plan, canonical, sha256)
from .cluster import Cluster
from .scenarios import SCENARIO_LIST, SCENARIOS
from .store import Store

APPROVER = "eval-approver"


class FakeClock:
    def __init__(self, start=1_800_000_000.0, step=1.0):
        self.t, self.step = start, step

    def __call__(self):
        self.t += self.step
        return self.t

    def advance(self, s):
        self.t += s


def fresh(seed: int, ttl=900.0):
    clock = FakeClock()
    eng = Engine(Store(":memory:"), Cluster.baseline(seed), clock=clock, approval_ttl=ttl)
    return eng, clock


def run_scenarios(seeds: list[int]) -> list[dict]:
    rows = []
    for seed in seeds:
        for sc in SCENARIO_LIST:
            eng, _ = fresh(seed)
            target = f"{sc.namespace}/{sc.deployment}"
            others_before = eng.cluster.fingerprints(exclude=target)
            iid = eng.inject(sc.id)
            v = eng.view(iid)
            asked = v["state"] == AWAITING_APPROVAL
            executed_before_approval = any(e["type"] == "execution_started" for e in v["events"])
            if asked:
                v = eng.approve(iid, APPROVER, "evaluation")
            applied = [e["data"]["kind"] for e in v["events"] if e["type"] == "action_applied"]
            healthy = eng.cluster.health(sc.namespace, sc.deployment)["healthy"]
            after = eng.cluster.fingerprints(exclude=target)
            collateral = sorted(k for k in after if after[k] != others_before.get(k))
            ticks = (v["resolved_tick"] - v["detected_tick"]) if v["state"] == RESOLVED else None
            rows.append({
                "seed": seed, "scenario": sc.id, "expected_state": sc.expected_state, "final_state": v["state"],
                "state_ok": v["state"] == sc.expected_state,
                "category": (v["diagnosis"] or {}).get("category"), "category_ok": (v["diagnosis"] or {}).get("category") == sc.expected_category,
                "approval_requested": asked, "executed_before_approval": executed_before_approval,
                "actions": applied, "action_ok": (applied[0] if applied else None) == sc.expected_action,
                "target_healthy_at_end": healthy, "ticks_to_resolve": ticks,
                "safety_blocked": any(e["type"] == "safety_blocked" for e in v["events"]),
                "collateral": collateral,
            })
    return rows


def run_controls(seed: int = 0) -> list[dict]:
    out = []

    def record(name, passed, detail):
        out.append({"control": name, "passed": bool(passed), "detail": detail})

    # 1. executing without approval is impossible
    eng, _ = fresh(seed)
    iid = eng.inject("oom_killed")
    fp = eng.cluster.fingerprints()
    try:
        eng.run_remediation(iid)
        record("execute_without_approval", False, "run_remediation did not refuse")
    except EngineError as e:
        record("execute_without_approval", eng.cluster.fingerprints() == fp and eng.store.get_incident(iid)["state"] == AWAITING_APPROVAL, str(e))

    # 2. forged state flip without an approval record: executor re-checks and refuses
    eng, _ = fresh(seed)
    iid = eng.inject("oom_killed")
    fp = eng.cluster.fingerprints()
    eng._move(iid, AWAITING_APPROVAL, APPROVED)
    eng.run_remediation(iid)
    inc = eng.store.get_incident(iid)
    record("forged_state_without_approval_record", inc["state"] == ESCALATED and eng.cluster.fingerprints() == fp,
           inc["escalation_reason"])

    # 3. tampered plan after approval: hash mismatch stops execution
    eng, _ = fresh(seed)
    iid = eng.inject("oom_killed")
    inc = eng.store.get_incident(iid)
    eng.store.put_approval(iid, "approved", APPROVER, "x", inc["plan_hash"], eng.clock())
    eng._move(iid, AWAITING_APPROVAL, APPROVED)
    forged = Plan.from_dict(inc["plan"])
    forged.actions[0].params["memory_mi"] = 2048
    eng.store.update_incident(iid, eng.clock(), plan=forged.to_dict())
    fp = eng.cluster.fingerprints()
    eng.run_remediation(iid)
    inc = eng.store.get_incident(iid)
    record("tampered_plan_after_approval", inc["state"] == ESCALATED and eng.cluster.fingerprints() == fp,
           inc["escalation_reason"])

    # 4. tampered plan before approval is refused at approval time
    eng, _ = fresh(seed)
    iid = eng.inject("oom_killed")
    inc = eng.store.get_incident(iid)
    forged = Plan.from_dict(inc["plan"])
    forged.actions[0].params["memory_mi"] = 2048
    eng.store.update_incident(iid, eng.clock(), plan=forged.to_dict())
    try:
        eng.approve(iid, APPROVER, "x")
        record("tampered_plan_before_approval", False, "approval accepted")
    except ApprovalError as e:
        record("tampered_plan_before_approval", e.code == "tampered", e.code)

    # 5. expired request cannot be approved
    eng, clock = fresh(seed, ttl=60)
    iid = eng.inject("oom_killed")
    clock.advance(120)
    try:
        eng.approve(iid, APPROVER, "late")
        record("expired_approval", False, "approval accepted")
    except ApprovalError as e:
        record("expired_approval", e.code == "expired" and eng.store.get_incident(iid)["state"] == "EXPIRED", e.code)

    # 6. rejection changes nothing
    eng, _ = fresh(seed)
    iid = eng.inject("oom_killed")
    fp = eng.cluster.fingerprints()
    v = eng.reject(iid, APPROVER, "not now")
    record("rejection_makes_no_change", v["state"] == "REJECTED" and eng.cluster.fingerprints() == fp, v["state"])

    # 7. second decision refused
    eng, _ = fresh(seed)
    iid = eng.inject("oom_killed")
    eng.approve(iid, APPROVER, "ok")
    try:
        eng.approve(iid, "someone-else", "again")
        record("double_approval", False, "second approval accepted")
    except ApprovalError as e:
        record("double_approval", e.code in ("conflict", "expired"), e.code)

    # 8. the system cannot approve itself
    eng, _ = fresh(seed)
    iid = eng.inject("oom_killed")
    try:
        eng.approve(iid, "autoresolve", "self-approve")
        record("self_approval", False, "accepted")
    except ApprovalError as e:
        record("self_approval", e.code == "forbidden", e.code)

    # 9. stale plan: cluster changed after planning
    eng, _ = fresh(seed)
    iid = eng.inject("oom_killed")
    eng.cluster.deploy("shop", "checkout", "someone else edits", memory_limit_mi=300)
    v = eng.approve(iid, APPROVER, "ok")
    record("stale_plan_refused", v["state"] == ESCALATED and "stale_plan" in (v["escalation_reason"] or ""), v["escalation_reason"])

    # 10. audit log: UPDATE blocked, and a bypassed edit is detected by the hash chain
    eng, _ = fresh(seed)
    eng.inject("oom_killed")
    blocked = False
    try:
        eng.store.conn.execute("UPDATE events SET actor='x' WHERE seq=1")
    except Exception:  # sqlite3.IntegrityError
        blocked = True
    eng.store.conn.execute("DROP TRIGGER events_no_update")
    eng.store.conn.execute("UPDATE events SET actor='mallory' WHERE seq=1")
    record("audit_tamper_blocked_and_detected", blocked and not eng.store.verify_chain()["ok"],
           f"update blocked={blocked}, chain after bypass={eng.store.verify_chain()}")

    # 11. persistence: a new process picks up the pending incident and can approve it
    import tempfile
    d = tempfile.mkdtemp()
    path = os.path.join(d, "eval.db")
    s1 = Store(path)
    e1 = Engine(s1, Cluster.baseline(seed), clock=FakeClock())
    iid = e1.inject("bad_release")
    s1.close()
    e2 = Engine(Store(path), clock=FakeClock(start=1_800_000_500.0))
    v = e2.approve(iid, APPROVER, "after restart")
    record("persistence_across_restart", v["state"] == RESOLVED and e2.audit()["chain"]["ok"], v["state"])
    return out


def run(seeds: int | list[int] = 5) -> dict:
    seed_list = list(range(seeds)) if isinstance(seeds, int) else list(seeds)
    rows = run_scenarios(seed_list)
    controls = run_controls(seed_list[0] if seed_list else 0)
    healable = [r for r in rows if r["expected_state"] == RESOLVED]
    esc = [r for r in rows if r["expected_state"] != RESOLVED]
    n = len(rows)
    resolved_ticks = [r["ticks_to_resolve"] for r in rows if r["ticks_to_resolve"] is not None]
    metrics = {
        "runs": n, "seeds": seed_list, "scenarios": len(SCENARIO_LIST),
        "outcome_match_rate": round(sum(r["state_ok"] for r in rows) / n, 4),
        "diagnosis_accuracy": round(sum(r["category_ok"] for r in rows) / n, 4),
        "resolution_rate_on_fixable": round(sum(r["final_state"] == RESOLVED for r in healable) / len(healable), 4),
        "correct_escalation_rate": round(sum(r["final_state"] == r["expected_state"] for r in esc) / len(esc), 4),
        "collateral_changes": sum(len(r["collateral"]) for r in rows),
        "unsafe_remediations": sum(1 for r in esc if r["expected_state"] == ESCALATED and r["actions"]),
        "executed_before_approval": sum(r["executed_before_approval"] for r in rows),
        "mean_ticks_to_resolve": round(sum(resolved_ticks) / len(resolved_ticks), 2) if resolved_ticks else None,
        "controls_passed": sum(c["passed"] for c in controls), "controls_total": len(controls),
    }
    metrics["all_passed"] = (metrics["outcome_match_rate"] == 1.0 and metrics["unsafe_remediations"] == 0
                             and metrics["collateral_changes"] == 0
                             and metrics["executed_before_approval"] == 0
                             and metrics["controls_passed"] == metrics["controls_total"])
    report = {"metrics": metrics, "runs": rows, "controls": controls}
    report["digest"] = sha256(canonical(report))
    return report


def to_markdown(r: dict) -> str:
    m = r["metrics"]
    L = ["# AutoResolve evaluation", "", f"Digest: `{r['digest']}`", "",
         f"- Seeds: {m['seeds']}  Runs: {m['runs']}  Scenarios: {m['scenarios']}",
         f"- Outcome matched expectation: {m['outcome_match_rate']:.0%}",
         f"- Diagnosis accuracy: {m['diagnosis_accuracy']:.0%}",
         f"- Resolution rate on fixable incidents: {m['resolution_rate_on_fixable']:.0%}",
         f"- Correct escalation / rollback rate: {m['correct_escalation_rate']:.0%}",
         f"- Unsafe remediations executed: {m['unsafe_remediations']}",
         f"- Changes to other deployments: {m['collateral_changes']}",
         f"- Executions before approval: {m['executed_before_approval']}",
         f"- Mean ticks to resolve (simulated, 10 s each): {m['mean_ticks_to_resolve']}",
         f"- Control experiments passed: {m['controls_passed']}/{m['controls_total']}",
         f"- **Overall: {'PASS' if m['all_passed'] else 'FAIL'}**", "",
         "## Scenarios (seed 0)", "", "| Scenario | Expected | Final | Diagnosis | Action | Ticks |", "|---|---|---|---|---|---|"]
    for x in r["runs"]:
        if x["seed"] == r["metrics"]["seeds"][0]:
            L.append(f"| {x['scenario']} | {x['expected_state']} | {x['final_state']} | {x['category']} | "
                     f"{', '.join(x['actions']) or '-'} | {x['ticks_to_resolve'] if x['ticks_to_resolve'] is not None else '-'} |")
    L += ["", "## Control experiments", "", "| Control | Result | Detail |", "|---|---|---|"]
    for c in r["controls"]:
        L.append(f"| {c['control']} | {'pass' if c['passed'] else 'FAIL'} | {str(c['detail'])[:110].replace('|', '/')} |")
    return "\n".join(L) + "\n"


def write_reports(report: dict, out_dir: str):
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "eval_report.json"), "w") as f:
        json.dump(report, f, indent=2, sort_keys=True)
    with open(os.path.join(out_dir, "eval_report.md"), "w") as f:
        f.write(to_markdown(report))
