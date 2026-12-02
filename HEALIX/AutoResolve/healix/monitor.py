"""Continuous monitoring: Kubernetes watch streams (pods, deployments, events) for low latency,
plus a periodic reconcile loop as the reliability fallback. Independent of any dashboard.

Failure model: API errors never mean 'healthy'. Watches reconnect with exponential backoff;
reconcile keeps running even if every watch is down; status() exposes it all.
"""
from __future__ import annotations

import threading
import time

from .backends.base import BackendError, ClusterBackend, NotFound
from .config import Settings
from .detector import detect, is_unhealthy

WATCH_KINDS = ("deployments", "pods", "events")


class Monitor:
    def __init__(self, backend: ClusterBackend, engine, settings: Settings, clock=time.time):
        self.backend, self.engine, self.s, self.clock = backend, engine, settings, clock
        self.stop_event = threading.Event()
        self.threads: list[threading.Thread] = []
        self.dirty: set[tuple[str, str]] = set()
        self.dirty_cv = threading.Condition()
        self.first_seen: dict[str, float] = {}
        self.state = {k: {"status": "idle", "reconnects": 0, "last_event": None, "last_error": None, "backoff_s": 0.0}
                      for k in WATCH_KINDS}
        self.state["reconcile"] = {"status": "idle", "runs": 0, "last_run": None, "last_error": None, "workloads": 0}

    # ---- evaluation (shared by watch-triggered and reconcile paths)
    def _watched(self, ns: str) -> bool:
        return not self.s.watch_namespaces or ns in self.s.watch_namespaces

    def evaluate(self, ns: str, name: str) -> str | None:
        """Returns the incident id if a new incident was opened."""
        if not self._watched(ns):
            return None
        key = f"{ns}/{name}"
        try:
            dep = self.backend.get_deployment(ns, name)
            pods = self.backend.list_pods(ns, dep.selector)
            signals = detect(dep, pods, None, self.s.restart_threshold)
        except NotFound:
            self.first_seen.pop(key, None)
            return None
        if not is_unhealthy(dep, signals):
            self.first_seen.pop(key, None)
            return None
        first = self.first_seen.setdefault(key, self.clock())
        if self.clock() - first < self.s.unhealthy_grace_s:
            return None                      # transient (rollout in progress); wait out the grace period
        return self.engine.open_incident(ns, name, signals)

    def reconcile(self) -> list[str]:
        st = self.state["reconcile"]
        opened: list[str] = []
        try:
            deps = self.backend.list_deployments()
            st.update(workloads=len(deps), last_error=None)
            for d in deps:
                try:
                    iid = self.evaluate(d.namespace, d.name)
                    if iid:
                        opened.append(iid)
                except BackendError as e:
                    st["last_error"] = str(e)
            st.update(status="ok" if not st["last_error"] else "degraded")
        except BackendError as e:
            st.update(status="degraded", last_error=str(e))
        st.update(runs=st["runs"] + 1, last_run=self.clock())
        return opened

    # ---- loops
    def _reconcile_loop(self):
        while not self.stop_event.is_set():
            self.reconcile()
            self.stop_event.wait(self.s.reconcile_interval_s)

    def _watch_loop(self, kind: str):
        st = self.state[kind]
        backoff = self.s.backoff_initial_s
        while not self.stop_event.is_set():
            try:
                st["status"] = "connected"
                for _type, ns, name in self.backend.watch(kind, self.s.watch_timeout_s):
                    if self.stop_event.is_set():
                        return
                    st.update(last_event=self.clock(), last_error=None)
                    backoff = self.s.backoff_initial_s       # healthy traffic resets backoff
                    with self.dirty_cv:
                        self.dirty.add((ns, name))
                        self.dirty_cv.notify()
                # stream ended normally (server timeout): reconnect immediately, counts as a reconnect
                st["reconnects"] += 1
            except NotImplementedError:
                st["status"] = "unsupported"
                return
            except BackendError as e:
                st.update(status="reconnecting", last_error=str(e), backoff_s=backoff)
                st["reconnects"] += 1
                if self.stop_event.wait(backoff):
                    return
                backoff = min(backoff * 2, self.s.backoff_max_s)

    def _dispatch_loop(self):
        while not self.stop_event.is_set():
            with self.dirty_cv:
                if not self.dirty:
                    self.dirty_cv.wait(timeout=1.0)
                batch, self.dirty = self.dirty, set()
            for ns, name in batch:
                try:
                    self.evaluate(ns, name)
                except BackendError as e:
                    self.state["reconcile"]["last_error"] = str(e)

    # ---- lifecycle
    def start(self):
        if self.threads:
            return
        self.stop_event.clear()
        loops = [("reconcile", self._reconcile_loop, ()), ("dispatch", self._dispatch_loop, ())]
        if self.backend.live:
            loops += [(f"watch-{k}", self._watch_loop, (k,)) for k in WATCH_KINDS]
        for name, fn, args in loops:
            t = threading.Thread(target=fn, args=args, name=f"healix-{name}", daemon=True)
            t.start()
            self.threads.append(t)

    def stop(self, timeout: float = 5.0):
        self.stop_event.set()
        with self.dirty_cv:
            self.dirty_cv.notify_all()
        for t in self.threads:
            t.join(timeout)
        self.threads = []

    def status(self) -> dict:
        return {"running": bool(self.threads) and not self.stop_event.is_set(), "source": self.s.data_source,
                "mode": self.s.mode, "reconcile_interval_s": self.s.reconcile_interval_s,
                "watches": {k: dict(self.state[k]) for k in WATCH_KINDS}, "reconcile": dict(self.state["reconcile"])}
