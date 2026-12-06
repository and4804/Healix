> **HEALIX** (live Kubernetes backend, API, modes) builds on this project: see [HEALIX.md](HEALIX.md) and [IMPLEMENTATION_STATUS.md](IMPLEMENTATION_STATUS.md). Everything below is the original simulator, unchanged.

# AutoResolve

AutoResolve detects a failing deployment in a **mock Kubernetes cluster**, diagnoses it from logs,
proposes a minimal fix, **holds it for human approval**, applies it, verifies the result, and rolls back
if verification fails. Everything is persisted and audited. No real cluster is touched and there are no
third-party dependencies (Python 3.10+; tested on 3.12).

## Run it

```bash
python3 -m unittest discover -s tests -t . -v        # simulator + HEALIX tests
python3 -m autoresolve evaluate --seeds 5            # reproducible evaluation -> reports/
python3 -m autoresolve demo                          # all 11 scenarios in the terminal
python3 -m autoresolve serve --port 8080 --allow-reset   # dashboard at http://127.0.0.1:8080
```

Optional: `AUTORESOLVE_APPROVER_TOKEN=secret python3 -m autoresolve serve` makes approve/reject/close require
the header `X-Approver-Token` (the dashboard shows a token field).

## Dashboard walkthrough
> The original simulator dashboard was replaced by the HEALIX console. For the simulator UI run `python -m healix serve` with `HEALIX_BACKEND=mock` (see `DEMO.md`); the `autoresolve` server still provides the JSON API and CLI.

1. Open the dashboard, choose a scenario, press **Start mock incident**.
2. The incident stops at the **Approval gate** with the diagnosis, the exact settings that will change, and the safety review.
3. Enter your name and press **Approve and run fix** (or reject with a reason). The fix runs, is verified, and the timeline fills in.
4. Escalated and rolled-back incidents show a hand-off panel. Audit log and Evaluation have their own tabs.

## CLI across processes (shows persistence)
```bash
python3 -m autoresolve inject missing_env      # creates INC-0001, waits for approval
python3 -m autoresolve list
python3 -m autoresolve approve INC-0001 --by alice --reason "restore from configmap"
python3 -m autoresolve audit                   # hash chain + approval compliance
python3 -m autoresolve reset                   # delete autoresolve.db
```
Use `--db path.db` (before the subcommand) to choose the database file.

## Layout
`autoresolve/` package, `dashboard/index.html`, `tests/`, `docs/ARCHITECTURE.md`, `docs/CHECKLIST.md`, `reports/` (generated).
See `docs/ARCHITECTURE.md` for the guarantees and which test proves each one.

## Scope
The cluster is a simulator, and the analyzer is rule-based. The API binds to 127.0.0.1 and has no user accounts:
approver names are self-declared (or gated by one shared token), so do not expose it to a network as is.
