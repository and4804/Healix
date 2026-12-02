"""Kubernetes backend tests against fake API clients that return real kubernetes.client model objects."""
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace as NS

from kubernetes import client as k

from healix.backends.base import BackendError, NotFound
from healix.backends.kubernetes import KubernetesClusterBackend, parse_cpu_m, parse_memory_mi


class ApiError(Exception):
    def __init__(self, status, reason="x"):
        self.status, self.reason = status, reason


def make_deployment(name="web", ns="demo", replicas=2, ready=0, rev="2", image="app:v2", mem="128Mi", conds=None):
    c = k.V1Container(name="app", image=image, resources=k.V1ResourceRequirements(limits={"memory": mem}, requests={"cpu": "100m"}))
    tpl = k.V1PodTemplateSpec(metadata=k.V1ObjectMeta(labels={"app": name}, annotations={}), spec=k.V1PodSpec(containers=[c]))
    return k.V1Deployment(
        metadata=k.V1ObjectMeta(name=name, namespace=ns, generation=3, annotations={"deployment.kubernetes.io/revision": rev}),
        spec=k.V1DeploymentSpec(replicas=replicas, selector=k.V1LabelSelector(match_labels={"app": name}), template=tpl),
        status=k.V1DeploymentStatus(ready_replicas=ready, updated_replicas=replicas, available_replicas=ready,
                                    observed_generation=3, conditions=conds or []))


def make_pod(name="web-abc-1", ns="demo", waiting=None, last_oom=False, restarts=0, ready=False, phase="Running", unsched=None):
    state = k.V1ContainerState(waiting=k.V1ContainerStateWaiting(reason=waiting)) if waiting else k.V1ContainerState(running=k.V1ContainerStateRunning())
    last = k.V1ContainerState(terminated=k.V1ContainerStateTerminated(exit_code=137, reason="OOMKilled")) if last_oom else None
    conds = [k.V1PodCondition(type="Ready", status="True" if ready else "False")]
    if unsched:
        conds.append(k.V1PodCondition(type="PodScheduled", status="False", reason="Unschedulable", message=unsched))
    return k.V1Pod(
        metadata=k.V1ObjectMeta(name=name, namespace=ns, owner_references=[k.V1OwnerReference(api_version="apps/v1", kind="ReplicaSet", name="web-abc", uid="u")],
                                creation_timestamp=datetime(2026, 11, 11, tzinfo=timezone.utc)),
        spec=k.V1PodSpec(node_name="n1", containers=[k.V1Container(name="app", image="app:v2",
                         resources=k.V1ResourceRequirements(limits={"memory": "128Mi"}, requests={"cpu": "100m"}))]),
        status=k.V1PodStatus(phase=phase, conditions=conds, container_statuses=[k.V1ContainerStatus(
            name="app", image="app:v2", image_id="", ready=ready, restart_count=restarts, state=state, last_state=last)]))


class FakeCore:
    api_client = k.ApiClient()

    def __init__(self):
        self.pods, self.events, self.logs, self.fail = [], [], {}, None

    def _maybe_fail(self):
        if self.fail:
            raise ApiError(self.fail, "boom")

    def list_namespace(self):
        self._maybe_fail()
        return NS(items=[k.V1Namespace(metadata=k.V1ObjectMeta(name=n)) for n in ("demo", "kube-system")])

    def list_namespaced_pod(self, ns, label_selector=None):
        self._maybe_fail()
        return NS(items=[p for p in self.pods if p.metadata.namespace == ns])

    def list_pod_for_all_namespaces(self, label_selector=None, **kw):
        self._maybe_fail()
        return NS(items=self.pods)

    def list_namespaced_event(self, ns, field_selector=None):
        return NS(items=self.events)

    def read_namespaced_pod_log(self, pod, ns, **kw):
        if kw.get("previous") and pod not in self.logs.get("prev", {}):
            raise ApiError(400, "previous terminated container not found")
        return "\n".join(self.logs.get("prev" if kw.get("previous") else "cur", {}).get(pod, []))


class FakeApps:
    def __init__(self, dep):
        self.dep, self.patches, self.rs = dep, [], []

    def read_namespaced_deployment(self, name, ns):
        if name != self.dep.metadata.name:
            raise ApiError(404, "not found")
        return self.dep

    def list_namespaced_deployment(self, ns):
        return NS(items=[self.dep])

    def list_deployment_for_all_namespaces(self):
        return NS(items=[self.dep])

    def list_namespaced_replica_set(self, ns, label_selector=None):
        return NS(items=self.rs)

    def read_namespaced_replica_set(self, name, ns):
        return next(r for r in self.rs if r.metadata.name == name)

    def patch_namespaced_deployment(self, name, ns, body):
        self.patches.append(body)
        return self.dep


def make_rs(name, rev, image):
    c = k.V1Container(name="app", image=image)
    return k.V1ReplicaSet(
        metadata=k.V1ObjectMeta(name=name, annotations={"deployment.kubernetes.io/revision": str(rev)},
                                owner_references=[k.V1OwnerReference(api_version="apps/v1", kind="Deployment", name="web", uid="d")]),
        spec=k.V1ReplicaSetSpec(replicas=0, selector=k.V1LabelSelector(match_labels={"app": "web"}),
                                template=k.V1PodTemplateSpec(metadata=k.V1ObjectMeta(labels={"app": "web", "pod-template-hash": "h"}),
                                                             spec=k.V1PodSpec(containers=[c]))))


def backend():
    core, apps = FakeCore(), FakeApps(make_deployment())
    return KubernetesClusterBackend(core, apps, None, sleep=lambda s: None), core, apps


class Parsing(unittest.TestCase):
    def test_quantities(self):
        self.assertEqual((parse_memory_mi("256Mi"), parse_memory_mi("1Gi"), parse_memory_mi("512M"), parse_memory_mi(None)),
                         (256, 1024, 488, None))
        self.assertEqual((parse_cpu_m("250m"), parse_cpu_m("2"), parse_cpu_m("0.5"), parse_cpu_m("junk")), (250, 2000, 500, None))


class Observation(unittest.TestCase):
    def test_deployment_and_pod_conversion(self):
        be, core, apps = backend()
        d = be.get_deployment("demo", "web")
        self.assertEqual((d.replicas, d.revision, d.images, d.selector), (2, 2, ["app:v2"], {"app": "web"}))
        self.assertFalse(d.rollout_complete)
        core.pods = [make_pod(waiting="CrashLoopBackOff", last_oom=True, restarts=7)]
        p = be.list_pods("demo")[0]
        c = p.containers[0]
        self.assertEqual((c.reason, c.last_reason, c.last_exit_code, c.restarts, c.memory_limit_mi, c.cpu_request_m),
                         ("CrashLoopBackOff", "OOMKilled", 137, 7, 128, 100))
        self.assertEqual(p.owner, "web-abc")

    def test_unschedulable_pod_and_health(self):
        be, core, _ = backend()
        core.pods = [make_pod(phase="Pending", unsched="0/3 nodes are available: Insufficient cpu")]
        self.assertIn("Insufficient cpu", be.list_pods("demo")[0].unschedulable_message)
        h = be.get_health("demo", "web")
        self.assertFalse(h["healthy"])

    def test_previous_logs_missing_returns_empty_and_current_logs_work(self):
        be, core, _ = backend()
        core.logs = {"cur": {"web-abc-1": ["2026 line one", "2026 line two"]}}
        self.assertEqual(len(be.get_pod_logs("demo", "web-abc-1")), 2)
        self.assertEqual(be.get_previous_container_logs("demo", "web-abc-1"), [])
        core.logs["prev"] = {"web-abc-1": ["fatal: out of memory"]}
        self.assertEqual(be.get_previous_container_logs("demo", "web-abc-1"), ["fatal: out of memory"])

    def test_events_sorted_and_normalised(self):
        be, core, _ = backend()
        mk = lambda ts, r: k.CoreV1Event(metadata=k.V1ObjectMeta(name=r, namespace="demo"), type="Warning", reason=r, message=" m ",
                                         count=3, last_timestamp=ts, involved_object=k.V1ObjectReference(kind="Pod", name="web-abc-1"))
        core.events = [mk(datetime(2026, 11, 11, 10, 5, tzinfo=timezone.utc), "BackOff"), mk(datetime(2026, 11, 11, 10, 1, tzinfo=timezone.utc), "Failed")]
        ev = be.get_events("demo", "web-abc-1")
        self.assertEqual([e.reason for e in ev], ["Failed", "BackOff"])
        self.assertEqual(ev[0].last_seen, "2026-11-11T10:01:00Z")

    def test_metrics_unavailable_is_reported_not_faked(self):
        be, *_ = backend()
        self.assertEqual(be.get_metrics("demo", "web")["available"], False)

    def test_revisions_list_only_owned_replicasets(self):
        be, core, apps = backend()
        stranger = make_rs("other-rs", 9, "x:1")
        stranger.metadata.owner_references = []
        apps.rs = [make_rs("web-old", 1, "app:v1"), make_rs("web-abc", 2, "app:v2"), stranger]
        self.assertEqual([(r.revision, r.images) for r in be.list_revisions("demo", "web")], [(1, ["app:v1"]), (2, ["app:v2"])])

    def test_api_failures_become_backend_errors_never_healthy(self):
        be, core, _ = backend()
        core.fail = 503
        with self.assertRaises(BackendError):
            be.list_pods("demo")
        with self.assertRaises(NotFound):
            be.get_deployment("demo", "missing")

    def test_fingerprint_changes_with_spec_but_not_restart_annotation(self):
        be, core, apps = backend()
        a = be.fingerprint("demo", "web")
        apps.dep.spec.template.metadata.annotations["kubectl.kubernetes.io/restartedAt"] = "now"
        self.assertEqual(a, be.fingerprint("demo", "web"))
        apps.dep.spec.template.spec.containers[0].image = "app:v3"
        self.assertNotEqual(a, be.fingerprint("demo", "web"))


class Remediation(unittest.TestCase):
    def test_typed_patches(self):
        be, core, apps = backend()
        be.apply_remediation("demo", "web", "set_memory_limit", {"memory_mi": 256})
        be.apply_remediation("demo", "web", "scale_deployment", {"replicas": 3})
        be.apply_remediation("demo", "web", "restart_deployment", {})
        self.assertEqual(apps.patches[0]["spec"]["template"]["spec"]["containers"],
                         [{"name": "app", "resources": {"limits": {"memory": "256Mi"}}}])
        self.assertEqual(apps.patches[1], {"spec": {"replicas": 3}})
        self.assertIn("kubectl.kubernetes.io/restartedAt", apps.patches[2]["spec"]["template"]["metadata"]["annotations"])

    def test_rollback_uses_replicaset_template_without_hash_label(self):
        be, core, apps = backend()
        apps.rs = [make_rs("web-old", 1, "app:v1"), make_rs("web-abc", 2, "app:v2")]
        be.apply_remediation("demo", "web", "rollback_deployment", {"to_revision": 1})
        patch = apps.patches[-1]
        self.assertEqual(patch[0]["path"], "/spec/template")
        self.assertEqual(patch[0]["value"]["spec"]["containers"][0]["image"], "app:v1")
        self.assertNotIn("pod-template-hash", patch[0]["value"]["metadata"]["labels"])

    def test_arbitrary_operations_are_impossible(self):
        be, _, apps = backend()
        for kind in ("delete_deployment", "exec", "patch", "apply_yaml"):
            with self.assertRaises(BackendError):
                be.apply_remediation("demo", "web", kind, {})
        with self.assertRaises(BackendError):
            be.apply_remediation("demo", "web", "rollback_deployment", {"to_revision": 99})
        self.assertEqual(apps.patches, [])

    def test_snapshot_rollback_restores_template_and_replicas(self):
        be, core, apps = backend()
        snap = be.snapshot("demo", "web")
        be.rollback(snap)
        ops = {p["path"]: p["value"] for p in apps.patches[-1]}
        self.assertEqual(ops["/spec/replicas"], 2)
        self.assertEqual(ops["/spec/template"]["spec"]["containers"][0]["image"], "app:v2")


class Verification(unittest.TestCase):
    def test_verify_passes_only_when_ready_and_stable(self):
        be, core, apps = backend()
        t = [0.0]
        be.clock, be.sleep = lambda: t[0], lambda s: t.__setitem__(0, t[0] + s)
        apps.dep.status.ready_replicas = apps.dep.status.available_replicas = 2
        core.pods = [make_pod(f"web-abc-{i}", ready=True) for i in range(2)]
        r = be.verify_health("demo", "web", timeout_s=60, stable_s=10)
        self.assertTrue(r["passed"], r["checks"])

    def test_verify_fails_if_still_crashing_or_restarts_climb(self):
        be, core, apps = backend()
        t = [0.0]
        be.clock, be.sleep = lambda: t[0], lambda s: t.__setitem__(0, t[0] + s)
        core.pods = [make_pod(waiting="CrashLoopBackOff", restarts=4)]
        r = be.verify_health("demo", "web", timeout_s=20, stable_s=5)
        self.assertFalse(r["passed"])
        self.assertIn("no_unhealthy_pods", [c["name"] for c in r["checks"] if not c["ok"]])


class WatchStream(unittest.TestCase):
    def test_pod_events_map_to_deployment_and_errors_raise(self):
        be, core, _ = backend()

        class W:
            def __init__(self, items): self.items = items
            def stream(self, fn, timeout_seconds=0): return iter(self.items)
            def stop(self): pass
        be.watch_factory = lambda: W([{"type": "MODIFIED", "object": make_pod()}])
        self.assertEqual(list(be.watch("pods", 5)), [("MODIFIED", "demo", "web")])
        be.watch_factory = lambda: W([{"type": "ERROR", "object": {"code": 410}}])
        with self.assertRaises(BackendError):
            list(be.watch("pods", 5))


if __name__ == "__main__":
    unittest.main()
