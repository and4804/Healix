# Architecture

```
mock cluster ──► monitor/scan ──► analyzer ──► planner ──► safety policy ──► approval gate
 (cluster.py)    (engine.py)     (analyzer.py) (planner.py)  (safety.py)       (human, approval.py)
                                                                                    │
        SQLite: incidents, hash-chained audit log, approvals, cluster state         ▼
                                                              executor re-checks ──► apply ──► verifier ──► RESOLVED
                                                              approval, plan hash,                    └─► rollback ──► ROLLED_BACK
                                                              drift, safety, snapshot
```

## Guarantees and where they are enforced

| Guarantee | Enforced by | Tested by |
|---|---|---|
| No change without a human approval | `Engine.run_remediation` calls `authorize_execution` itself; forged `APPROVED` state is refused | `test_forged_approved_state_is_refused_by_executor`, eval controls 1-2 |
| Approval covers exactly what was shown | Approval row stores the SHA-256 of the plan; any edit changes the hash | eval controls 3-4 |
| The system cannot approve itself | `validate_actor` rejects automated names | `test_actor_validation`, eval control 8 |
| Approvals expire; one decision per incident | `expires_at`, `approvals.incident_id` primary key, state compare-and-set | `test_approval_expiry`, eval controls 5, 7 |
| Plans never act on a changed deployment | `target_fingerprint` compared at execution time | eval control 9 |
| Only allow-listed, bounded actions | `safety.Policy` runs when planning and again before executing | `tests/test_safety.py` |
| Protected namespaces are never touched | `Policy.protected_namespaces` | scenario `protected_namespace` |
| Every fix is verified, failures roll back | `verifier.verify`, snapshot restore | scenario `stacked_faults` |
| Audit log cannot be silently edited | SQL triggers block UPDATE/DELETE; hash chain detects bypass | eval control 10 |
| State survives restarts | SQLite incidents + cluster state in `kv` | `Persistence` tests, eval control 11 |

## Design notes

* The analyzer sees only observable symptoms (pod status, events, logs, spec); the fault model is hidden in the simulator.
* The planner is untrusted by design. `oom_beyond_cap` shows a plan the planner proposes and the policy blocks.
* Anything ambiguous or not safely fixable escalates to a human rather than guessing (`unknown_crash`, `disk_corruption`).
* Time is simulated (1 tick = 10 s) and wall clocks are injected, so evaluation is byte-for-byte reproducible.
