# Implementation checklist

- [x] Mock cluster with revisions, pods, logs, events, deterministic seeds
- [x] 11 incident scenarios (6 fixable, 1 two-fault rollback, 4 must-escalate)
- [x] Log/symptom analyzer with confidence and conflict handling
- [x] Planner for 6 failure classes
- [x] Safety policy (allow-list, bounds, protected namespaces, secrets, image provenance)
- [x] Approval gate bound to plan hash, expiry, single decision, separation of duties
- [x] Executor re-authorisation, drift check, snapshot, rollback
- [x] Verifier with six checks including collateral-change detection
- [x] SQLite persistence, append-only hash-chained audit log, restart recovery
- [x] HTTP API, optional approver token, same-origin check
- [x] Dashboard: incidents, approval gate, cluster, audit log, evaluation
- [x] CLI incl. cross-process approve
- [x] Reproducible evaluation with 11 control experiments and a digest
- [x] 46 automated tests
