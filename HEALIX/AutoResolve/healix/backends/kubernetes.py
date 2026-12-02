"""Real Kubernetes backend built on the official Python client.

Remediation is limited to a fixed set of typed operations implemented below. There is no
shell, no kubectl, and no generic "patch anything" entry point.
"""
from __future__ import annotations

import copy
import re
import time
from datetime import datetime, timezone

from ..util import canonical, sha256
from .base import (BackendError, ClusterBackend, ContainerInfo, DeploymentInfo, EventInfo, NotFound, PodInfo,
                   RevisionInfo)

REVISION_ANN = "deployment.kubernetes.io/revision"
RESTART_ANN = "kubectl.kubernetes.io/restartedAt"
HASH_LABEL = "pod-template-hash"
_QTY = re.compile(r"^(\d+(?:\.\d+)?)([a-zA-Z]*)$")
_MEM = {"": 1, "k": 10**3, "K": 10**3, "M": 10**6, "G": 10**9, "T": 10**12, "Ki": 1024, "Mi": 1024**2,
        "Gi": 1024**3, "Ti": 1024**4}


def parse_memory_mi(q) -> int | None:
    if not q:
        return None
    m = _QTY.match(str(q))
    if not m or m.group(2) not in _MEM:
        return None
    return int(float(m.group(1)) * _MEM[m.group(2)] / 1024**2)


def parse_cpu_m(q) -> int | None:
    if not q:
        return None
    s = str(q)
    try:
        return int(float(s[:-1])) if s.endswith("m") else int(float(s) * 1000)
    except ValueError:
        return None


def _iso(ts) -> str | None:
    if ts is None:
        return None
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if isinstance(ts, datetime) else str(ts)


def load_clients(kubeconfig=None, context=None, in_cluster=False):
    from kubernetes import client, config
    if in_cluster:
        config.load_incluster_config()
    else:
        config.load_kube_config(config_file=kubeconfig, context=context)
    return client.CoreV1Api(), client.AppsV1Api(), client.CustomObjectsApi()


class KubernetesClusterBackend(ClusterBackend):
    name, live = "kubernetes", True

    def __init__(self, core=None, apps=None, custom=None, *, kubeconfig=None, context=None, in_cluster=False,
                 sleep=time.sleep, clock=time.monotonic, poll_s: float = 2.0):
        if core is None or apps is None:
            try:
                core, apps, custom = load_clients(kubeconfig, context, in_cluster)
            except Exception as e:  # noqa: BLE001
                raise BackendError(f"cannot load Kubernetes configuration: {e}") from e
        self.core, self.apps, self.custom = core, apps, custom
        self.sleep, self.clock, self.poll_s = sleep, clock, poll_s

    # ---- error handling -------------------------------------------------------------
    def _call(self, fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except Exception as e:  # noqa: BLE001
            status = getattr(e, "status", None)
            if status == 404:
                raise NotFound(f"{getattr(e, 'reason', 'not found')}") from e
            raise BackendError(f"Kubernetes API error ({status or type(e).__name__}): {getattr(e, 'reason', e)}") from e

    @staticmethod
    def _sel(selector: dict | None) -> str | None:
        return ",".join(f"{k}={v}" for k, v in sorted(selector.items())) if selector else None

    def _plain(self, obj) -> dict:
        return self.core.api_client.sanitize_for_serialization(obj)

    # ---- conversion ------------------------------------------------------------------
    @staticmethod
    def _deployment(d) -> DeploymentInfo:
        s, st, m = d.spec, d.status, d.metadata
        return DeploymentInfo(
            name=m.name, namespace=m.namespace, replicas=s.replicas if s.replicas is not None else 1,
            ready_replicas=st.ready_replicas or 0, updated_replicas=st.updated_replicas or 0,
            available_replicas=st.available_replicas or 0, generation=m.generation or 0,
            observed_generation=st.observed_generation or 0,
            revision=int((m.annotations or {}).get(REVISION_ANN, 0)) or None,
            images=[c.image for c in s.template.spec.containers],
            conditions=[{"type": c.type, "status": c.status, "reason": c.reason, "message": c.message}
                        for c in (st.conditions or [])],
            paused=bool(s.paused), progress_deadline_s=s.progress_deadline_seconds,
            labels=dict(m.labels or {}), selector=dict((s.selector.match_labels or {}) if s.selector else {}))

    @staticmethod
    def _pod(p) -> PodInfo:
        specs = {c.name: c for c in p.spec.containers}
        containers = []
        for cs in (p.status.container_statuses or []):
            sp = specs.get(cs.name)
            res = (sp.resources.limits or {}, sp.resources.requests or {}) if sp and sp.resources else ({}, {})
            state, reason, last_reason, exit_code = "", "", "", None
            if cs.state:
                if cs.state.waiting:
                    state, reason = "Waiting", cs.state.waiting.reason or ""
                elif cs.state.terminated:
                    state, reason = "Terminated", cs.state.terminated.reason or ""
                    exit_code = cs.state.terminated.exit_code
                elif cs.state.running:
                    state = "Running"
            if cs.last_state and cs.last_state.terminated:
                last_reason = cs.last_state.terminated.reason or ""
                exit_code = cs.last_state.terminated.exit_code if exit_code is None else exit_code
            containers.append(ContainerInfo(
                name=cs.name, image=cs.image, ready=bool(cs.ready), restarts=cs.restart_count or 0, state=state,
                reason=reason, last_reason=last_reason, last_exit_code=exit_code,
                memory_limit_mi=parse_memory_mi(res[0].get("memory")), memory_request_mi=parse_memory_mi(res[1].get("memory")),
                cpu_limit_m=parse_cpu_m(res[0].get("cpu")), cpu_request_m=parse_cpu_m(res[1].get("cpu"))))
        unsched = next((c.message for c in (p.status.conditions or [])
                        if c.type == "PodScheduled" and c.status == "False" and c.reason == "Unschedulable"), None)
        owner = next((o.name for o in (p.metadata.owner_references or []) if o.kind == "ReplicaSet"), None)
        ready = any(c.type == "Ready" and c.status == "True" for c in (p.status.conditions or []))
        return PodInfo(name=p.metadata.name, namespace=p.metadata.namespace, phase=p.status.phase or "Unknown",
                       ready=ready, node=p.spec.node_name, owner=owner, created=_iso(p.metadata.creation_timestamp),
                       unschedulable_message=unsched, containers=containers)

    # ---- observation -----------------------------------------------------------------
    def list_namespaces(self) -> list[str]:
        return sorted(n.metadata.name for n in self._call(self.core.list_namespace).items)

    def list_deployments(self, namespace=None) -> list[DeploymentInfo]:
        r = (self._call(self.apps.list_namespaced_deployment, namespace) if namespace
             else self._call(self.apps.list_deployment_for_all_namespaces))
        return [self._deployment(d) for d in r.items]

    def get_deployment(self, namespace, name) -> DeploymentInfo:
        return self._deployment(self._call(self.apps.read_namespaced_deployment, name, namespace))

    def list_pods(self, namespace=None, selector=None) -> list[PodInfo]:
        sel = self._sel(selector)
        r = (self._call(self.core.list_namespaced_pod, namespace, label_selector=sel) if namespace
             else self._call(self.core.list_pod_for_all_namespaces, label_selector=sel))
        return [self._pod(p) for p in r.items]

    def deployment_pods(self, namespace, name) -> list[PodInfo]:
        return self.list_pods(namespace, self.get_deployment(namespace, name).selector)

    def _logs(self, namespace, pod, container, tail, previous) -> list[str]:
        kw = dict(tail_lines=tail, previous=previous, timestamps=True)
        if container:
            kw["container"] = container
        try:
            txt = self._call(self.core.read_namespaced_pod_log, pod, namespace, **kw)
        except NotFound:
            return []
        except BackendError as e:
            if previous and "400" in str(e):   # no previous container exists
                return []
            raise
        return [l for l in (txt or "").splitlines() if l.strip()]

    def get_pod_logs(self, namespace, pod, container=None, tail=100):
        return self._logs(namespace, pod, container, tail, False)

    def get_previous_container_logs(self, namespace, pod, container=None, tail=100):
        return self._logs(namespace, pod, container, tail, True)

    def get_events(self, namespace, name=None) -> list[EventInfo]:
        kw = {"field_selector": f"involvedObject.name={name}"} if name else {}
        items = self._call(self.core.list_namespaced_event, namespace, **kw).items
        out = [EventInfo(namespace=e.metadata.namespace, kind=e.involved_object.kind, name=e.involved_object.name,
                         type=e.type or "Normal", reason=e.reason or "", message=(e.message or "").strip(),
                         count=e.count or 1, last_seen=_iso(e.last_timestamp or e.event_time or e.metadata.creation_timestamp))
               for e in items]
        return sorted(out, key=lambda e: e.last_seen or "")

    def get_metrics(self, namespace, name) -> dict:
        """Pod CPU/memory from metrics-server. Reports unavailable instead of guessing."""
        if self.custom is None:
            return {"available": False, "source": "metrics.k8s.io", "reason": "no custom objects client"}
        sel = self._sel(self.get_deployment(namespace, name).selector)
        try:
            r = self._call(self.custom.list_namespaced_custom_object, "metrics.k8s.io", "v1beta1", namespace,
                           "pods", label_selector=sel)
        except BackendError as e:
            return {"available": False, "source": "metrics.k8s.io", "reason": str(e)}
        pods = []
        for item in r.get("items", []):
            cpu = sum(parse_cpu_m(c["usage"].get("cpu")) or 0 for c in item.get("containers", []))
            mem = sum(parse_memory_mi(c["usage"].get("memory")) or 0 for c in item.get("containers", []))
            pods.append({"pod": item["metadata"]["name"], "cpu_m": cpu, "memory_mi": mem})
        return {"available": True, "source": "metrics.k8s.io", "pods": pods}

    def get_health(self, namespace, name) -> dict:
        d = self.get_deployment(namespace, name)
        pods = self.deployment_pods(namespace, name)
        bad = [p.name for p in pods if not p.ready or p.phase != "Running"
               or any(c.reason in ("CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "CreateContainerConfigError")
                      for c in p.containers)]
        healthy = d.rollout_complete and not bad and not d.progress_failed and len(pods) >= d.replicas
        return {"healthy": healthy, "desired": d.replicas, "ready": d.ready_replicas, "updated": d.updated_replicas,
                "available": d.available_replicas, "rollout_complete": d.rollout_complete,
                "progress_failed": d.progress_failed, "unhealthy_pods": bad,
                "restarts": sum(p.restarts for p in pods)}

    def list_revisions(self, namespace, name) -> list[RevisionInfo]:
        d = self.get_deployment(namespace, name)
        rs = self._call(self.apps.list_namespaced_replica_set, namespace, label_selector=self._sel(d.selector)).items
        out = []
        for r in rs:
            owned = any(o.kind == "Deployment" and o.name == name for o in (r.metadata.owner_references or []))
            rev = (r.metadata.annotations or {}).get(REVISION_ANN)
            if owned and rev:
                out.append(RevisionInfo(int(rev), r.metadata.name, [c.image for c in r.spec.template.spec.containers],
                                        _iso(r.metadata.creation_timestamp), r.spec.replicas or 0))
        return sorted(out, key=lambda x: x.revision)

    def _template(self, namespace, name) -> dict:
        raw = self._plain(self._call(self.apps.read_namespaced_deployment, name, namespace))
        return raw["spec"]["template"]

    def fingerprint(self, namespace, name) -> str:
        d = self.get_deployment(namespace, name)
        tpl = copy.deepcopy(self._template(namespace, name))
        tpl.get("metadata", {}).get("annotations", {}).pop(RESTART_ANN, None)
        return sha256(canonical({"replicas": d.replicas, "template": tpl}))

    def snapshot(self, namespace, name) -> dict:
        d = self.get_deployment(namespace, name)
        return {"namespace": namespace, "name": name, "replicas": d.replicas, "revision": d.revision,
                "template": copy.deepcopy(self._template(namespace, name)), "fingerprint": self.fingerprint(namespace, name),
                "taken_at": datetime.now(timezone.utc).isoformat()}

    # ---- watch streams
    @staticmethod
    def _deployment_of(kind: str, obj) -> tuple[str, str] | None:
        ns = obj.metadata.namespace
        if kind == "deployments":
            return ns, obj.metadata.name
        if kind == "pods":
            rs = next((o.name for o in (obj.metadata.owner_references or []) if o.kind == "ReplicaSet"), None)
            return (ns, rs.rsplit("-", 1)[0]) if rs else None
        if kind == "events":
            io = obj.involved_object
            if io.kind == "Deployment":
                return ns, io.name
            if io.kind == "ReplicaSet":
                return ns, io.name.rsplit("-", 1)[0]
            if io.kind == "Pod":
                return ns, io.name.rsplit("-", 2)[0]
        return None

    def watch(self, kind: str, timeout_s: int = 300):
        """Stream change notifications for pods | deployments | events. Ends after timeout_s; the
        monitor reconnects. Raises BackendError on API failure so the caller can back off."""
        sources = {"pods": (self.core, "list_pod_for_all_namespaces"), "events": (self.core, "list_event_for_all_namespaces"),
                   "deployments": (self.apps, "list_deployment_for_all_namespaces")}
        if kind not in sources:
            raise BackendError(f"cannot watch '{kind}'")
        owner, attr = sources[kind]
        factory = getattr(self, "watch_factory", None)
        if factory is None:
            from kubernetes import watch as kwatch
            factory = kwatch.Watch
        w = factory()
        try:
            for ev in w.stream(getattr(owner, attr), timeout_seconds=timeout_s):
                if ev.get("type") == "ERROR":
                    raise BackendError(f"watch error event: {ev.get('object')}")
                target = self._deployment_of(kind, ev["object"])
                if target:
                    yield ev["type"], target[0], target[1]
        except BackendError:
            raise
        except Exception as e:  # noqa: BLE001
            raise BackendError(f"watch {kind} failed: {type(e).__name__}: {e}") from e
        finally:
            try:
                w.stop()
            except Exception:  # noqa: BLE001
                pass

    # ---- mutation (typed, bounded) ---------------------------------------------------
    def _patch(self, namespace, name, body):
        return self._call(self.apps.patch_namespaced_deployment, name, namespace, body)

    def _container(self, namespace, name, params) -> str:
        names = [c["name"] for c in self._template(namespace, name)["spec"]["containers"]]
        c = params.get("container") or (names[0] if len(names) == 1 else None)
        if c not in names:
            raise BackendError(f"container {c!r} not in deployment (containers: {names}); specify exactly one")
        return c

    def apply_remediation(self, namespace, name, kind, params) -> dict:
        before = self.get_deployment(namespace, name)
        if kind == "restart_deployment":
            now = datetime.now(timezone.utc).isoformat()
            self._patch(namespace, name, {"spec": {"template": {"metadata": {"annotations": {RESTART_ANN: now}}}}})
        elif kind == "scale_deployment":
            self._patch(namespace, name, {"spec": {"replicas": int(params["replicas"])}})
        elif kind == "set_image":
            c = self._container(namespace, name, params)
            self._patch(namespace, name, {"spec": {"template": {"spec": {"containers": [{"name": c, "image": params["image"]}]}}}})
        elif kind == "set_memory_limit":
            c = self._container(namespace, name, params)
            mi = f"{int(params['memory_mi'])}Mi"
            self._patch(namespace, name, {"spec": {"template": {"spec": {"containers": [
                {"name": c, "resources": {"limits": {"memory": mi}}}]}}}})
        elif kind == "set_cpu_request":
            c = self._container(namespace, name, params)
            self._patch(namespace, name, {"spec": {"template": {"spec": {"containers": [
                {"name": c, "resources": {"requests": {"cpu": f"{int(params['cpu_m'])}m"}}}]}}}})
        elif kind == "rollback_deployment":
            rev = int(params["to_revision"])
            target = next((r for r in self.list_revisions(namespace, name) if r.revision == rev), None)
            if target is None:
                raise BackendError(f"revision {rev} not found")
            rs = self._plain(self._call(self.apps.read_namespaced_replica_set, target.replicaset, namespace))
            tpl = copy.deepcopy(rs["spec"]["template"])
            tpl.get("metadata", {}).get("labels", {}).pop(HASH_LABEL, None)
            self._patch(namespace, name, [{"op": "replace", "path": "/spec/template", "value": tpl}])
        else:
            raise BackendError(f"unsupported remediation '{kind}'")
        after = self.get_deployment(namespace, name)
        return {"kind": kind, "params": params, "generation_before": before.generation,
                "generation_after": after.generation, "revision_before": before.revision}

    def rollback(self, snapshot) -> dict:
        ns, name = snapshot["namespace"], snapshot["name"]
        self._patch(ns, name, [{"op": "replace", "path": "/spec/template", "value": snapshot["template"]},
                               {"op": "replace", "path": "/spec/replicas", "value": snapshot["replicas"]}])
        return {"restored_from_revision": snapshot.get("revision"),
                "spec_matches_snapshot": self.fingerprint(ns, name) == snapshot["fingerprint"]}

    def verify_health(self, namespace, name, timeout_s=120.0, stable_s=15.0) -> dict:
        """Poll real state until the rollout is complete and stays healthy for stable_s seconds."""
        start = self.clock()
        first_restarts = None
        stable_since, last, restarts_flat = None, {}, True
        while True:
            h = self.get_health(namespace, name)
            last = h
            if first_restarts is None:
                first_restarts = h["restarts"]
            if h["restarts"] > first_restarts:
                restarts_flat, first_restarts = False, h["restarts"]
                stable_since = None
            if h["healthy"]:
                stable_since = stable_since if stable_since is not None else self.clock()
                if self.clock() - stable_since >= stable_s:
                    break
            else:
                stable_since = None
            if self.clock() - start >= timeout_s:
                break
            self.sleep(self.poll_s)
        stable = stable_since is not None and self.clock() - stable_since >= stable_s
        checks = [
            {"name": "rollout_complete", "ok": last.get("rollout_complete", False), "detail": f"{last.get('ready')}/{last.get('desired')} ready"},
            {"name": "no_unhealthy_pods", "ok": not last.get("unhealthy_pods"), "detail": ", ".join(last.get("unhealthy_pods") or []) or "none"},
            {"name": "restarts_not_increasing", "ok": restarts_flat, "detail": f"{last.get('restarts')} total restarts"},
            {"name": f"stable_for_{int(stable_s)}s", "ok": stable, "detail": "stable" if stable else "not stable before timeout"},
        ]
        return {"passed": all(c["ok"] for c in checks), "checks": checks, "final": last,
                "elapsed_s": round(self.clock() - start, 1)}
