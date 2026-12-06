# HEALIX implementation status

Last updated: 2026-12-06 (prototype-readiness pass). Test suite: `python -m unittest discover -s tests -t .` (original 46 + new HEALIX tests).

## Verified by automated tests (mocked Kubernetes API objects, in-memory fake backend)
- Config validation, fail-closed defaults (APPROVAL, no remediation namespaces, AUTONOMOUS needs allow-list).
- Detector: CrashLoopBackOff, ImagePullBackOff, OOMKilled, Unschedulable, NotReady, stuck rollout, benign old restarts.
- Kubernetes backend (`healix/backends/kubernetes.py`) against fake clients returning real `kubernetes.client` models:
  conversion, quantities, logs/previous logs, events, revisions via ReplicaSets, fingerprint, typed patches,
  rollback from ReplicaSet template, snapshot restore, health verification, watch -> deployment mapping, API failure -> `BackendError`.
- Monitor: grace period, dedup, API outage = degraded (never "healthy"), watch reconnect with backoff, clean thread shutdown.
- Engine: approval flow, verification-gated resolution, rollback on failed verification / apply error, drift refusal,
  tampered plan, approval expiry, actor rules, protected namespaces, OBSERVE never mutates, AUTONOMOUS low-risk only + rate limit,
  evidence gaps recorded, hash-chained audit.
- API: bearer auth, roles, identity from token, body limit, probes, metrics, filters, source labelling.
- The original simulator drives the HEALIX engine through `MockClusterBackend` (labelled SIMULATION).
- AI layer (`tests/test_ai_layer.py`, fake LLM client, no network): secret redaction, KB chunking, graceful RAG degradation,
  LLM output cannot change category / planning confidence / plan, untrusted-evidence fencing, bounded output, fallback to rules.
- Simulator demo routes (`/api/simulate/*`) exist only on the mock backend and need admin; absent on a live backend.
- Crash-loop rollback gate: a CRASH_LOOP is rolled back only if the logs matched a known failure pattern (`log_hints`, set by code, not the LLM); otherwise it escalates. Approval events are attributed to the approver in the audit trail. (Time-based rollout correlation is still not implemented.)
- ChromaDB ingest/query logic checked with a stand-in embedder (no duplicates on re-ingest).
- Console exercised headlessly (jsdom): banner, scenario inject, diagnosis summary, approve -> RESOLVED, no JS errors.

## NOT verified / NOT done (be aware)
| Item | State |
|---|---|
| Podman Desktop support (`scripts/kind-up.ps1`, `kind-down.ps1`, `_engine.ps1`, single-node config) | Written from the Kind/Podman docs. **Never run** (no Podman or PowerShell in the build sandbox) and the scripts were not even parse-checked. |
| Real cluster run (Kind) | **Not run.** The build sandbox had no Docker/Kind. Manifests parse as YAML only; RBAC verbs, probes, demo workloads and the Docker image are untested. |
| RAG (fastembed + ChromaDB over `data/kb`, auto-indexed, cited by section) | Implemented. **Real embedding model never run in CI/sandbox** (download blocked); retrieval quality unmeasured. First run on a dev machine downloads ~130 MB. |
| LLM (Groq only), JSON output, redaction, fenced evidence | Implemented behind trust boundaries; tested with a fake client only. **No real Groq call has been verified end to end.** Other providers (Claude/OpenAI/Ollama) not started. |
| Evaluation of diagnosis quality (rules vs RAG vs LLM) | Not done. This is the main missing evidence for the "AI" claim. |
| Prometheus / Loki / Grafana | Not started (env vars reserved). Metrics come from metrics-server when present; direct pod logs are used. |
| PostgreSQL + migrations, Redis | Not started. SQLite only, so deploy a single replica. |
| Dashboard | Single-page console (5 tabs: overview, incidents with approve/reject, cluster, audit, actions + simulator picker). The 16-page design is not built. The original simulator dashboard was replaced. |
| SSE `/api/stream` | Implemented, not covered by an automated test. |
| Helm chart, Compose, Dockerfile | Compose/Dockerfile written, **never built**. No Helm chart. |
| Config-change remediations (env, probe port) | Not implemented for the live backend (simulator-only). |
| Service-connectivity, latency, error-rate detection | Not implemented (needs Prometheus). |
| CI, dependency/image scanning | Not set up. |

## Continuation (in order)
1. On a machine with Docker: run the Kind steps in `HEALIX.md`; fix whatever the real API does differently from the mocks.
2. Add `tests_integration/` that runs the demo workloads on a disposable Kind cluster in CI.
3. Prometheus + Loki clients behind `ClusterBackend.get_metrics` / an evidence provider, with local test doubles.
4. RAG: `healix/rag/` (loader, chunker, sentence-transformers + ChromaDB), then an LLM `Diagnoser` that must cite retrieved chunks and still goes through `SafetyPolicy`.
5. Live dashboard consuming `/api/*` and `/api/stream`, SIMULATION/LIVE banner from `/api/config`.
6. PostgreSQL store + Alembic, Helm chart, CI with pip-audit/Trivy.
