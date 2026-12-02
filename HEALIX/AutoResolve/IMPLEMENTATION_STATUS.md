# HEALIX implementation status

Last updated: 2026-11-11. Test suite: `python -m unittest discover -s tests -t .` (original 46 + new HEALIX tests).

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

## NOT verified / NOT done (be aware)
| Item | State |
|---|---|
| Real cluster run (Kind) | **Not run.** The build sandbox had no Docker/Kind. Manifests parse as YAML only; RBAC verbs, probes, demo workloads and the Docker image are untested. |
| RAG (ingestion, embeddings, vector store, citations) | Not started. `Diagnoser` interface is the plug-in point. |
| LLM providers (Claude/OpenAI/Ollama), structured output | Not started. Diagnosis is rule-based today. |
| Prometheus / Loki / Grafana | Not started (env vars reserved). Metrics come from metrics-server when present; direct pod logs are used. |
| PostgreSQL + migrations, Redis | Not started. SQLite only, so deploy a single replica. |
| New dashboard (16 pages, dark UI) | Not started. HEALIX exposes the API + SSE stream; the old simulator dashboard is unchanged and not wired to HEALIX. |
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
