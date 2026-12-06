# HEALIX prototype: demo guide

HEALIX watches a Kubernetes cluster, diagnoses failing deployments from real evidence, proposes a
**typed, bounded fix**, waits for a **human approval**, applies it, **verifies** recovery and rolls back on failure.
Every step is written to a hash-chained audit log.

## Setup (once, PowerShell)
```powershell
cd AutoResolve
python -m venv .venv ; .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt httpx
python -m unittest discover -s tests -t .          # should end with OK
```

## Demo A: no cluster, about 3 minutes (the safe one to show first)
```powershell
.\scripts\demo-sim.ps1                             # then open http://127.0.0.1:8000/dashboard
```
1. Top bar says **SIMULATION** and shows the active diagnoser (RAGDiagnoser, or GroqDiagnoser with a key).
2. **Actions & scan** -> choose *Checkout killed for memory* -> **Inject fault**.
3. **Incidents** -> open the incident: diagnosis summary (category, confidence, source, **cited knowledge-base sections**),
   the exact plan (`set_memory_limit 256 -> 512`), risk level. **Nothing has changed yet.**
4. Click **Approve & run fix**: state goes to **RESOLVED** only after verification. Check the **Audit trail** tab.
5. Inject *Ledger writer hits disk errors* or *CoreDNS runs out of memory* (protected namespace): HEALIX **refuses to
   guess** and escalates to a human. This is the safety story.

## Demo B: real cluster (Kind), NOT yet verified
Works with Podman Desktop or Docker Desktop. One-time Podman setup (rootful machine) is in "Using Podman Desktop" in `HEALIX.md`.
```powershell
.\scripts\kind-up.ps1 -Engine podman -Small      # or -Engine docker; omit -Engine to auto-detect
# wait ~1 min for the demo workloads to fail, then run the HEALIX commands the script prints
.\deploy\demo\inject-bad-release.ps1             # makes a real ImagePullBackOff with a rollback target
.\scripts\kind-down.ps1                           # cleanup
```
Expect surprises on the first run; do it before the demo day, not during it.

## Turning on the LLM (optional)
Create `.env` from `.env.example`, set `GROQ_API_KEY`, and for the simulator add `$env:HEALIX_LLM_IN_SIMULATION="1"`.
The LLM only writes the explanation. It cannot change the category, the confidence used for planning, or the plan,
and logs are redacted and fenced as untrusted before they are sent.

## What to say about the design
- The LLM proposes, code disposes: a closed action set, a deterministic safety policy that runs twice, no shell.
- Approval is bound to the plan hash; a changed deployment (drift) invalidates it; failed verification rolls back.
- Honest uncertainty: unknown failures escalate instead of being "fixed".

## Known limits (say them before they are asked)
- Live Kubernetes backend is unit-tested against mocked API responses only; Kind run pending.
- No Prometheus/Loki yet, single replica, SQLite (not Postgres), approver identity is a shared bearer token.
- RAG knowledge base is one small curated file; retrieval quality has not been measured yet.
- Config-change fixes (env, probe port) exist only in the simulator, not on the live backend.
