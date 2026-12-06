"""FastAPI service: REST + SSE, token auth with roles, rate limiting, health/readiness/metrics.

Roles:
- viewer: read-only access
- approver: approve, reject, and close incidents
- admin: scan the cluster

The approver identity recorded in the audit log comes from the authenticated token,
never from the request body.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
from pathlib import Path
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from typing import Any
from fastapi.middleware.cors import CORSMiddleware
from autoresolve.approval import ApprovalError
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from . import __version__
from .backends.base import BackendError, ClusterBackend, to_dict
from .config import Settings
from .diagnosis import GroqDiagnoser, RAGDiagnoser, RuleDiagnoser
from .engine import EngineError, HealixEngine
from .monitor import Monitor
from .store import HealixStore, StoreError


ROLES = {"viewer": 1, "approver": 2, "admin": 3}
bearer_scheme = HTTPBearer(auto_error=False)
MAX_BODY = 64 * 1024


class AuthError(ValueError):
    """Raised when API token configuration is invalid."""


def parse_tokens(spec: str | None) -> dict[str, tuple[str, str]]:
    """Parse 'alice=token:approver,bob=token:viewer' into {token: (user, role)}."""
    out: dict[str, tuple[str, str]] = {}

    for item in (spec or "").split(","):
        item = item.strip()
        if not item:
            continue

        try:
            user, rest = item.split("=", 1)
            token, role = rest.rsplit(":", 1)
        except ValueError:
            raise AuthError(
                "bad HEALIX_API_TOKENS entry "
                f"(expected user=token:role): {item[:12]}..."
            ) from None

        if not user or role not in ROLES or len(token) < 16:
            raise AuthError(
                f"token for '{user}' must have a valid role and be at least 16 characters"
            )

        out[token] = (user, role)

    return out


class Decision(BaseModel):
    reason: str = Field(default="", max_length=1000)


class RateLimiter:
    """Simple in-memory sliding-window rate limiter."""

    def __init__(self, limit: int = 30, window: float = 60.0, clock=time.monotonic):
        self.limit = limit
        self.window = window
        self.clock = clock
        self.hits: defaultdict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = self.clock()
        queue = self.hits[key]

        while queue and now - queue[0] >= self.window:
            queue.popleft()

        if len(queue) >= self.limit:
            return False

        queue.append(now)
        return True


def create_app(
    backend: ClusterBackend,
    settings: Settings,
    tokens: dict[str, tuple[str, str]] | None = None,
    *,
    start_monitor: bool = True,
    store: HealixStore | None = None,
    insecure_dev: bool = False,
) -> FastAPI:
    tokens = tokens or {}

    if not tokens and not (insecure_dev and not backend.live):
        raise AuthError(
            "no API tokens configured (HEALIX_API_TOKENS); "
            "refusing to start without authentication"
        )

    store = store or HealixStore(settings.db_path)

    # Diagnoser selection (the category and remediation plan are always rule-based + SafetyPolicy):
    #   Groq + RAG : GROQ_API_KEY set, LLM_PROVIDER not disabled, and a live cluster
    #                (or HEALIX_LLM_IN_SIMULATION=1 to demo the LLM against the simulator)
    #   RAG only   : HEALIX_RAG=1 (local retrieval, no API key, no data leaves the machine)
    #   Rules only : default (also used by unit tests)
    source = str(settings.data_source).strip().upper()
    llm_provider = os.environ.get("LLM_PROVIDER", "groq").strip().lower()
    groq_api_key = os.environ.get("GROQ_API_KEY", "").strip()
    simulation_sources = {"SIMULATION", "MOCK", "DEMO", "NONE"}
    llm_enabled = llm_provider not in {"none", "rule", "rules", "disabled"} and bool(groq_api_key)
    llm_in_sim = os.environ.get("HEALIX_LLM_IN_SIMULATION") == "1"
    rag_enabled = os.environ.get("HEALIX_RAG", "").strip().lower() in ("1", "true", "yes")

    if llm_enabled and (source not in simulation_sources or llm_in_sim):
        diagnoser = GroqDiagnoser()
    elif rag_enabled:
        diagnoser = RAGDiagnoser()
    else:
        diagnoser = RuleDiagnoser()

    engine = HealixEngine(
        backend,
        store,
        settings,
        diagnoser=diagnoser,
    )
    monitor = Monitor(backend, engine, settings)
    limiter = RateLimiter()
    subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []
    started = time.time()

    def safely_enqueue(queue: asyncio.Queue, event: dict[str, Any]) -> None:
        """Avoid raising QueueFull on the event loop when an SSE client is slow."""
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass

        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            # A concurrent producer may have filled it after the check.
            pass

    def fanout(event: dict[str, Any]) -> None:
        for loop, queue in list(subscribers):
            if not loop.is_closed():
                loop.call_soon_threadsafe(safely_enqueue, queue, event)

    engine.listeners.append(fanout)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_monitor:
            monitor.start()
        try:
            yield
        finally:
            if start_monitor:
                monitor.stop()

    app = FastAPI(
        title="HEALIX",
        version=__version__,
        lifespan=lifespan,
        description="Kubernetes incident detection, diagnosis and safe self-healing",
    )

    app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://127.0.0.1:5500", "http://localhost:5500"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
    app.state.engine = engine
    app.state.monitor = monitor
    app.state.store = store

    @app.get("/dashboard", include_in_schema=False)
    async def dashboard():
        dashboard_path = Path(__file__).resolve().parent.parent / "dashboard" / "index.html"
        return FileResponse(dashboard_path)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        content_length = request.headers.get("content-length", "0")
        try:
            body_length = int(content_length)
        except ValueError:
            body_length = 0

        if body_length > MAX_BODY:
            return JSONResponse(
                {"error": "too_large", "message": "request body too large"},
                status_code=413,
            )

        response = await call_next(request)
        response.headers.update(
            {
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
                "X-Frame-Options": "DENY",
                "Referrer-Policy": "no-referrer",
            }
        )
        return response

    @app.exception_handler(ApprovalError)
    async def approval_error_handler(request: Request, exc: ApprovalError):
        return JSONResponse(
            {"error": exc.code, "message": str(exc)},
            status_code=exc.http,
        )

    @app.exception_handler(EngineError)
    async def engine_error_handler(request: Request, exc: EngineError):
        return JSONResponse(
            {"error": exc.code, "message": str(exc)},
            status_code=exc.http,
        )

    @app.exception_handler(StoreError)
    async def store_error_handler(request: Request, exc: StoreError):
        return JSONResponse(
            {"error": "conflict", "message": str(exc)},
            status_code=409,
        )

    @app.exception_handler(BackendError)
    async def backend_error_handler(request: Request, exc: BackendError):
        return JSONResponse(
            {"error": "cluster_unavailable", "message": str(exc)},
            status_code=502,
        )

    def auth(min_role: str):
        def dependency(
            request: Request,
            credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
        ):
            presented = credentials.credentials if credentials else ""

            authenticated_user = None
            if presented:
                for token, identity in tokens.items():
                    if hmac.compare_digest(token, presented):
                        authenticated_user = identity
                        break

            if authenticated_user is None:
                if insecure_dev and not backend.live and not tokens:
                    authenticated_user = ("dev", "admin")
                else:
                    raise HTTPException(
                        status_code=401,
                        detail="missing or invalid bearer token",
                        headers={"WWW-Authenticate": "Bearer"},
                    )

            user, role = authenticated_user

            if ROLES[role] < ROLES[min_role]:
                raise HTTPException(
                    status_code=403,
                    detail=f"role '{role}' cannot perform this action (needs {min_role})",
                )

            if min_role != "viewer" and not limiter.allow(user):
                raise HTTPException(status_code=429, detail="rate limit exceeded")

            return {"user": user, "role": role}

        return dependency

    viewer = auth("viewer")
    approver = auth("approver")
    admin = auth("admin")

    # Unauthenticated health/readiness probes.
    @app.get("/healthz", include_in_schema=False)
    def healthz():
        return {"status": "ok", "version": __version__}

    @app.get("/readyz", include_in_schema=False)
    def readyz():
        monitor_status = monitor.status()
        try:
            backend.list_namespaces()
            ready = True
        except Exception:  # noqa: BLE001
            ready = False

        body = {
            "ready": ready,
            "source": settings.data_source,
            "monitor_running": monitor_status["running"] or not start_monitor,
        }
        return JSONResponse(body, status_code=200 if ready else 503)

    @app.get("/metrics", response_class=PlainTextResponse, include_in_schema=False)
    def metrics():
        incidents = store.list_incidents(limit=100000)
        by_state: defaultdict[str, int] = defaultdict(int)

        for incident in incidents:
            by_state[incident["state"]] += 1

        monitor_status = monitor.status()
        lines = [
            "# TYPE healix_up gauge",
            "healix_up 1",
            "# TYPE healix_uptime_seconds gauge",
            f"healix_uptime_seconds {time.time() - started:.0f}",
            "# TYPE healix_incidents gauge",
        ]
        lines.extend(
            f'healix_incidents{{state="{state}"}} {count}'
            for state, count in sorted(by_state.items())
        )
        lines.extend(
            [
                "# TYPE healix_reconcile_runs_total counter",
                f"healix_reconcile_runs_total {monitor_status['reconcile']['runs']}",
            ]
        )
        lines.extend(
            f'healix_watch_reconnects_total{{kind="{kind}"}} {watch["reconnects"]}'
            for kind, watch in monitor_status["watches"].items()
        )
        lines.extend(
            [
                "# TYPE healix_audit_chain_ok gauge",
                f"healix_audit_chain_ok {int(store.verify_chain()['ok'])}",
            ]
        )
        return "\n".join(lines) + "\n"

    # Authenticated API.
    @app.get("/api/config")
    def config(_=Depends(viewer)):
        return {
            "version": __version__,
            "source": settings.data_source,
            "mode": settings.mode,
            "diagnoser": type(engine.diagnoser).__name__,
            "protected_namespaces": settings.protected_namespaces,
            "remediation_namespaces": settings.remediation_namespaces,
            "approval_ttl_s": settings.approval_ttl_s,
            "grafana_url": settings.grafana_url,
            "banner": (
                "LIVE CLUSTER"
                if settings.live
                else "SIMULATION - data is not from a real cluster"
            ),
        }

    @app.get("/api/monitor")
    def monitor_status(_=Depends(viewer)):
        return monitor.status()

    @app.get("/api/incidents")
    def incidents(
        state: str | None = None,
        namespace: str | None = None,
        type: str | None = None,
        q: str | None = None,
        limit: int = 100,
        _=Depends(viewer),
    ):
        return engine.list(
            state=state,
            namespace=namespace,
            type_=type,
            q=q,
            limit=min(max(limit, 1), 500),
        )

    @app.get("/api/incidents/{iid}")
    def incident(iid: str, _=Depends(viewer)):
        return engine.view(iid)

    @app.post("/api/incidents/{iid}/approve")
    def approve(iid: str, body: Decision, who=Depends(approver)):
        return engine.approve(iid, who["user"], body.reason)

    @app.post("/api/incidents/{iid}/reject")
    def reject(iid: str, body: Decision, who=Depends(approver)):
        return engine.reject(iid, who["user"], body.reason)

    @app.post("/api/incidents/{iid}/close")
    def close(iid: str, body: Decision, who=Depends(approver)):
        return engine.close(iid, who["user"], body.reason)

    @app.post("/api/scan")
    def scan(_=Depends(admin)):
        return {"created": monitor.reconcile()}

    # Simulator only: inject a scripted fault so the whole pipeline can be demonstrated without a
    # cluster. These routes are registered ONLY for the mock backend; they cannot exist against
    # a live cluster.
    from .backends.mock import MockClusterBackend
    if isinstance(backend, MockClusterBackend):
        from autoresolve.scenarios import SCENARIOS

        @app.get("/api/simulate/scenarios")
        def simulate_list(_=Depends(viewer)):
            return {"scenarios": [
                {"id": s.id, "title": s.title, "namespace": s.namespace, "deployment": s.deployment,
                 "description": s.description, "expected_outcome": s.expected_state}
                for s in SCENARIOS.values()]}

        @app.post("/api/simulate/{scenario_id}")
        def simulate_inject(scenario_id: str, _=Depends(admin)):
            scenario = SCENARIOS.get(scenario_id)
            if scenario is None:
                raise HTTPException(status_code=404, detail="unknown scenario")
            scenario.inject(backend.cluster)
            backend.cluster.tick(5)          # let the fault surface in pod status, events and logs
            return {"injected": scenario_id, "created": monitor.reconcile()}

    @app.get("/api/cluster/deployments")
    def deployments(namespace: str | None = None, _=Depends(viewer)):
        rows = []
        for deployment in backend.list_deployments(namespace):
            row = to_dict(deployment)
            row["healthy"] = deployment.rollout_complete and not deployment.progress_failed
            rows.append(row)
        return {"source": settings.data_source, "deployments": rows}

    @app.get("/api/cluster/pods")
    def pods(namespace: str, _=Depends(viewer)):
        return {
            "source": settings.data_source,
            "pods": [to_dict(pod) for pod in backend.list_pods(namespace)],
        }

    @app.get("/api/cluster/logs/{namespace}/{pod}")
    def logs(
        namespace: str,
        pod: str,
        previous: bool = False,
        tail: int = 100,
        _=Depends(viewer),
    ):
        tail = min(max(tail, 1), 500)
        log_function = (
            backend.get_previous_container_logs if previous else backend.get_pod_logs
        )
        return {
            "source": settings.data_source,
            "logs": log_function(namespace, pod, None, tail),
        }

    @app.get("/api/audit")
    def audit(_=Depends(viewer)):
        return {
            "report": engine.audit(),
            "events": store.events(limit=200, newest_first=True),
        }

    @app.get("/api/stream")
    async def stream(request: Request, _=Depends(viewer)):
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue(maxsize=1000)
        subscriber = (loop, queue)
        subscribers.append(subscriber)

        async def event_generator():
            try:
                yield "retry: 3000\n\n"
                while not await request.is_disconnected():
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=15)
                        yield (
                            f"event: {event['type']}\n"
                            f"data: {json.dumps(event, default=str)}\n\n"
                        )
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                if subscriber in subscribers:
                    subscribers.remove(subscriber)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
        )

    return app


def app_from_env() -> FastAPI:
    """Factory for 'uvicorn healix.api:app_from_env --factory'."""
    from .backends.factory import make_backend

    settings = Settings.from_env()
    tokens = parse_tokens(os.environ.get("HEALIX_API_TOKENS"))

    return create_app(
        make_backend(settings),
        settings,
        tokens,
        insecure_dev=os.environ.get("HEALIX_DEV_INSECURE") == "1",
    )


