"""Dependency-free HTTP server: JSON API plus the dashboard."""
from __future__ import annotations

import hmac
import json
import os
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from . import __version__, evaluate
from .approval import ApprovalError
from .engine import Engine, EngineError
from .scenarios import SCENARIO_LIST
from .store import StoreError

STATIC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "dashboard")
MAX_BODY = 64 * 1024
INC = re.compile(r"^/api/incidents/(INC-\d{4,})(?:/(approve|reject|close))?$")


def make_server(engine: Engine, host="127.0.0.1", port=8080, token: str | None = None,
                allow_reset: bool = False) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        server_version = "AutoResolve/" + __version__

        def log_message(self, *a):  # keep output quiet; the audit log is the record
            pass

        # ---- helpers
        def _send(self, status: int, body, ctype="application/json"):
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'")
            self.end_headers()
            self.wfile.write(raw)

        def _err(self, status, code, message):
            self._send(status, {"error": code, "message": message})

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                raise EngineError("request body too large", 413, "too_large")
            if n == 0:
                return {}
            try:
                data = json.loads(self.rfile.read(n))
            except json.JSONDecodeError:
                raise EngineError("body must be valid JSON", 400, "bad_json") from None
            if not isinstance(data, dict):
                raise EngineError("body must be a JSON object", 400, "bad_json")
            return data

        def _same_origin(self) -> bool:
            origin = self.headers.get("Origin")
            if not origin:
                return True
            return urlparse(origin).netloc == self.headers.get("Host")

        def _token_ok(self) -> bool:
            return token is None or hmac.compare_digest(self.headers.get("X-Approver-Token", ""), token)

        def _guard(self, fn):
            try:
                fn()
            except ApprovalError as e:
                self._err(e.http, e.code, str(e))
            except EngineError as e:
                self._err(e.http, e.code, str(e))
            except StoreError as e:
                self._err(409, "conflict", str(e))
            except KeyError as e:
                self._err(404, "not_found", str(e))
            except Exception as e:  # noqa: BLE001
                self._err(500, "internal", f"{type(e).__name__}: {e}")

        # ---- routes
        def do_GET(self):
            self._guard(self._get)

        def do_POST(self):
            self._guard(self._post)

        def _get(self):
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                with open(os.path.join(STATIC, "index.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if path == "/api/config":
                return self._send(200, {"version": __version__, "token_required": token is not None,
                                        "allow_reset": allow_reset, "approval_ttl_s": engine.approval_ttl})
            if path == "/api/scenarios":
                return self._send(200, [{"id": s.id, "title": s.title, "description": s.description,
                                         "namespace": s.namespace, "deployment": s.deployment} for s in SCENARIO_LIST])
            if path == "/api/cluster":
                with engine.lock:
                    return self._send(200, {"tick": engine.cluster.t, "deployments": engine.cluster.summary()})
            if path == "/api/incidents":
                return self._send(200, engine.list())
            m = INC.match(path)
            if m and not m.group(2):
                return self._send(200, engine.view(m.group(1)))
            if path == "/api/audit":
                return self._send(200, {"report": engine.audit(), "events": engine.store.events(limit=100, newest_first=True)})
            if path == "/api/metrics":
                return self._send(200, engine.metrics())
            if path.startswith("/api/logs/"):
                _, _, _, ns, name = path.split("/", 4) if path.count("/") == 4 else (None,) * 5
                if ns and name:
                    with engine.lock:
                        return self._send(200, {"logs": engine.cluster.logs(ns, name, 60)})
            self._err(404, "not_found", f"no route for GET {path}")

        def _post(self):
            if not self._same_origin():
                return self._err(403, "forbidden", "cross-origin request refused")
            path = urlparse(self.path).path
            body = self._body()
            if path == "/api/incidents":
                iid = engine.inject(str(body.get("scenario", "")))
                return self._send(201, engine.view(iid))
            if path == "/api/scan":
                return self._send(200, {"created": engine.scan()})
            if path == "/api/evaluate":
                seeds = body.get("seeds", 3)
                if not isinstance(seeds, int) or not 1 <= seeds <= 10:
                    raise EngineError("seeds must be an integer from 1 to 10", 400, "bad_request")
                return self._send(200, evaluate.run(seeds))
            if path == "/api/reset":
                if not allow_reset:
                    return self._err(403, "forbidden", "reset is disabled; start the server with --allow-reset")
                engine.reset()
                return self._send(200, {"ok": True})
            m = INC.match(path)
            if m and m.group(2):
                if not self._token_ok():
                    return self._err(403, "forbidden", "missing or wrong approver token")
                iid, action = m.groups()
                who = str(body.get("by" if action == "close" else "approver", "")).strip()
                reason = str(body.get("reason", body.get("note", "")))
                if action == "approve":
                    return self._send(200, engine.approve(iid, who, reason))
                if action == "reject":
                    return self._send(200, engine.reject(iid, who, reason))
                return self._send(200, engine.close(iid, who, reason, bool(body.get("manual_fix"))))
            self._err(404, "not_found", f"no route for POST {path}")

    return ThreadingHTTPServer((host, port), Handler)
