# HEALIX

Kubernetes incident detection, evidence-based diagnosis and **safe** self-healing, evolved from the
AutoResolve simulator. The simulator is untouched and still available (`python -m autoresolve ...`);
HEALIX adds a real Kubernetes backend behind a common `ClusterBackend` interface.

> Status: Phases 1-3 and part of 6-8 are implemented and unit-tested with mocked Kubernetes API
> responses. **Nothing here has been run against a real cluster yet** - see `IMPLEMENTATION_STATUS.md`.

## How it works

```
watch streams (pods, deployments, events) + periodic reconcile
        -> detector (CrashLoopBackOff, ImagePullBackOff, OOMKilled, Unschedulable, NotReady, stuck rollout)
        -> grace period + dedup (one open incident per workload) + namespace correlation
        -> evidence (deployment, pods, events, logs, previous logs, metrics, revisions; gaps are recorded, never invented)
        -> diagnosis (observed facts / inferences / hypotheses / missing info)   [rules today; RAG/LLM plugs in via Diagnoser]
        -> plan (typed actions only) -> SafetyPolicy (deterministic, fail-closed)
        -> OBSERVE: stop | APPROVAL: human decision | AUTONOMOUS: only low-risk allow-listed plans
        -> executor: re-authorise, re-check fingerprint (drift), snapshot, apply, verify real health, rollback on failure
        -> hash-chained audit log
```

Resolution requires **verified** health (rollout complete, pods Ready, no unhealthy pods, restarts not
climbing, stable for N seconds, no collateral changes). An accepted API call is never treated as success.

### Modes (`HEALIX_MODE`, default `APPROVAL`)

| Mode | Behaviour |
|---|---|
| `OBSERVE` | Detect + diagnose + propose. Never modifies the cluster; approval endpoints refuse. |
| `APPROVAL` | Plan, then wait for an authenticated human with the `approver` role. |
| `AUTONOMOUS` | Auto-runs only `restart_deployment` / `set_memory_limit` (low risk), inside `HEALIX_REMEDIATION_NAMESPACES`, within bounds and rate limit. Rollback/scale/set-image still need a human. Refuses to start without an explicit namespace allow-list. |

Remediation actions are a closed set: `restart_deployment`, `scale_deployment`, `set_memory_limit`,
`set_cpu_request`, `set_image`, `rollback_deployment`. No shell, no kubectl, no generic patch.
Protected namespaces (`kube-system`, `kube-public`, `kube-node-lease`, `healix-system` + your additions) can never be remediated.

## Run it (Windows PowerShell)

```powershell
cd AutoResolve
python -m venv .venv ; .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt httpx
python -m unittest discover -s tests -t . -v          # 100+ tests, no cluster needed

# Simulation (the original lab, unchanged)
python -m autoresolve serve --port 8080 --allow-reset

# HEALIX against the built-in simulator (SIMULATION banner, no cluster)
$env:HEALIX_BACKEND = "mock"; $env:HEALIX_DEV_INSECURE = "1"
python -m healix serve            # http://127.0.0.1:8000/docs
```

## Run it against a real Kind cluster

Prereqs: a container engine (**Podman Desktop or Docker Desktop**), `kind`, `kubectl`. Easiest path, which auto-detects the engine
(see "Using Podman Desktop" below for the one-time Podman setup):

```powershell
.\scripts\kind-up.ps1 -Small          # add -Engine podman|docker to force one; omit -Small for the 3-node cluster
.\scripts\kind-down.ps1               # delete the cluster when done
```

The manual steps below do the same thing with Docker.

```powershell
kind create cluster --config deploy/kind/kind-config.yaml
kubectl apply -f deploy/demo/workloads.yaml            # real failing workloads in namespace healix-demo (creates the namespace)
$tok = -join ((48..57)+(97..122) | Get-Random -Count 24 | % {[char]$_})
$env:HEALIX_BACKEND = "kubernetes"
$env:HEALIX_REMEDIATION_NAMESPACES = "healix-demo"
$env:HEALIX_UNHEALTHY_GRACE_S = "30"
$env:HEALIX_API_TOKENS = "alice=${tok}:approver"
python -m healix check                                  # read-only connectivity check
python -m healix serve
```

In a second terminal:

```powershell
$h = @{ Authorization = "Bearer $tok" }
Invoke-RestMethod http://127.0.0.1:8000/api/incidents -Headers $h
Invoke-RestMethod http://127.0.0.1:8000/api/incidents/HX-00001 -Headers $h
Invoke-RestMethod -Method Post http://127.0.0.1:8000/api/incidents/HX-00001/approve -Headers $h -ContentType application/json -Body '{"reason":"ok"}'
```

Expected with `deploy/demo/workloads.yaml`: `oom-app` -> OOM_KILLED, plan "memory 64Mi -> 128Mi" (low risk);
`crashloop-app`, `unschedulable-app`, `notready-app` -> escalated with no automated plan (honest "needs a human");
`./deploy/demo/inject-bad-release.sh` on `healthy-web` -> IMAGE_PULL_BACKOFF with a medium-risk rollback plan.
*These expectations come from reading the code and unit tests, not from an observed cluster run.*

Run HEALIX in the cluster instead: build the image (`.\scripts\kind-up.ps1 -LoadImage`, or `kind load docker-image healix:0.1.0 --name healix` with Docker), create the
`healix-secrets` Secret (see comment in `deploy/k8s/10-app.yaml`), apply `deploy/demo/workloads.yaml` first, then `deploy/k8s`.

## Using Podman Desktop instead of Docker

Kind supports Podman natively. One-time setup:

1. Install Podman Desktop. It needs WSL2 on Windows (`wsl --install` in an admin PowerShell, then reboot).
2. Kind needs a **rootful** machine with enough memory. Check what exists with `podman machine list`.
   - No machine yet (error `podman-machine-default: VM does not exist`): create one, rootful from the start:
     ```powershell
     podman machine init --rootful --cpus 4 --memory 4096 --disk-size 30
     podman machine start
     ```
   - Machine already exists: `podman machine stop`, then `podman machine set --rootful --cpus 4 --memory 4096`, then `podman machine start`.

   - Machine created in Podman Desktop under another name (for example `podman-machine-default-2`): the CLI only knows the
     default name, so commands like `podman machine stop` say "VM does not exist". Point the CLI at it instead:
     `podman system connection list`, then `podman system connection default podman-machine-default-2-root`.

   (4096 MB is enough with `-Small`; use 6144 for the 3-node cluster.)
3. Install `kind` and `kubectl` (for example `winget install Kubernetes.kind Kubernetes.kubectl`).
4. `.\scripts\kind-up.ps1 -Engine podman -Small`. The script sets `KIND_EXPERIMENTAL_PROVIDER=podman` for its own session and checks the machine is rootful.

If you run `kind` by hand, set `$env:KIND_EXPERIMENTAL_PROVIDER = "podman"` in that PowerShell session first.

Differences from Docker that the scripts already handle:
- `kind load docker-image` does not work with Podman. Use `podman save` then `kind load image-archive` (`-LoadImage` does this).
- Tag the image `docker.io/library/healix:0.1.0`; a plain `healix:0.1.0` becomes `localhost/healix` under Podman and the cluster will not find it.
- Build with `podman build --format docker` so the Dockerfile `HEALTHCHECK` is kept.
- `deploy/demo/inject-bad-release.ps1` replaces the bash script on Windows.

Recommended: run HEALIX itself with plain Python on your machine (as in the steps above) and only the *cluster* in Podman.
`docker-compose.yml` is untested with `podman compose`, and a containerised HEALIX cannot reach Kind's `127.0.0.1` API address without host networking.

## API (all `/api/*` need `Authorization: Bearer <token>`)

Roles from `HEALIX_API_TOKENS="user=token:role,..."` (tokens >= 16 chars): `viewer` (read), `approver` (+approve/reject/close),
`admin` (+scan). The approver identity in the audit log is the token's user, never a request field.

`GET /healthz /readyz /metrics` (no auth) - `GET /api/config /api/monitor /api/incidents?state=&namespace=&type=&q=
/api/incidents/{id} /api/cluster/deployments /api/cluster/pods?namespace= /api/cluster/logs/{ns}/{pod}?previous= /api/audit /api/stream (SSE)`
- `POST /api/incidents/{id}/approve|reject|close`, `POST /api/scan`. Interactive docs at `/docs`.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `HEALIX_BACKEND` | `mock` | `mock` (SIMULATION) or `kubernetes` (LIVE CLUSTER) |
| `HEALIX_MODE` | `APPROVAL` | `OBSERVE` / `APPROVAL` / `AUTONOMOUS` |
| `HEALIX_KUBECONFIG`, `HEALIX_KUBE_CONTEXT`, `HEALIX_IN_CLUSTER` | - | How to reach the cluster |
| `HEALIX_WATCH_NAMESPACES` | all | Comma list to limit monitoring |
| `HEALIX_PROTECTED_NAMESPACES` | built-ins + yours | Never remediated |
| `HEALIX_REMEDIATION_NAMESPACES` | empty | Remediation allowed **only** here (empty = nowhere) |
| `HEALIX_RECONCILE_INTERVAL_S` / `HEALIX_UNHEALTHY_GRACE_S` | 30 / 60 | Fallback scan interval / how long a problem must persist |
| `HEALIX_RESTART_THRESHOLD` | 3 | Restarts before "high restarts" |
| `HEALIX_WATCH_TIMEOUT_S`, `HEALIX_BACKOFF_INITIAL_S`, `HEALIX_BACKOFF_MAX_S` | 300 / 1 / 60 | Watch reconnect behaviour |
| `HEALIX_MIN_REPLICAS`, `HEALIX_MAX_REPLICAS`, `HEALIX_MAX_MEMORY_MI` | 1 / 10 / 2048 | Remediation bounds |
| `HEALIX_ACTION_TIMEOUT_S`, `HEALIX_RATE_LIMIT_PER_HOUR`, `HEALIX_APPROVAL_TTL_S` | 180 / 6 / 900 | Verification timeout, rate limit, approval expiry |
| `HEALIX_DB` | `healix.db` | SQLite path |
| `HEALIX_API_TOKENS` | required | `user=token:role,...` |
| `HEALIX_DEV_INSECURE` | unset | `1` = anonymous admin, **mock backend only** |
| `HEALIX_PROMETHEUS_URL`, `HEALIX_LOKI_URL`, `HEALIX_GRAFANA_URL` | unset | Reserved; integrations not implemented yet |
| `GROQ_API_KEY`, `LLM_MODEL`, `LLM_PROVIDER` | unset / `openai/gpt-oss-20b` / `groq` | LLM explanation layer (optional). `LLM_PROVIDER=none` forces rules only |
| `HEALIX_RAG` | unset | `1` = local retrieval over `data/kb` without any API key (needs `chromadb`, `fastembed`) |
| `HEALIX_LLM_IN_SIMULATION` | unset | `1` = allow the LLM against the simulator (demo only) |
| `HEALIX_KB_DIR`, `HEALIX_VECTOR_DIR` | `data/kb`, `data/chroma` | Knowledge base and vector store locations (use a writable volume in containers) |

Invalid values stop startup with a clear error.
