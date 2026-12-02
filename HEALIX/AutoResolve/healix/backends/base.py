"""Backend-neutral data model and the ClusterBackend interface.

The engine only talks to ClusterBackend; it never sees Kubernetes client objects.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field, asdict


class BackendError(Exception):
    """Cluster API failure (network, auth, 5xx). Callers treat it as 'unknown', never 'healthy'."""


class NotFound(BackendError):
    pass


@dataclass
class ContainerInfo:
    name: str
    image: str
    ready: bool = False
    restarts: int = 0
    state: str = ""               # Running | Waiting | Terminated
    reason: str = ""              # CrashLoopBackOff, ImagePullBackOff, OOMKilled, ...
    last_reason: str = ""         # reason of last terminated state
    last_exit_code: int | None = None
    memory_limit_mi: int | None = None
    memory_request_mi: int | None = None
    cpu_limit_m: int | None = None
    cpu_request_m: int | None = None


@dataclass
class PodInfo:
    name: str
    namespace: str
    phase: str
    ready: bool
    node: str | None = None
    owner: str | None = None
    created: str | None = None
    unschedulable_message: str | None = None
    containers: list[ContainerInfo] = field(default_factory=list)

    @property
    def restarts(self) -> int:
        return sum(c.restarts for c in self.containers)


@dataclass
class DeploymentInfo:
    name: str
    namespace: str
    replicas: int
    ready_replicas: int
    updated_replicas: int
    available_replicas: int
    generation: int
    observed_generation: int
    revision: int | None
    images: list[str]
    conditions: list[dict] = field(default_factory=list)   # type/status/reason/message
    paused: bool = False
    progress_deadline_s: int | None = None
    labels: dict = field(default_factory=dict)
    selector: dict = field(default_factory=dict)

    @property
    def rollout_complete(self) -> bool:
        return (self.observed_generation >= self.generation and self.updated_replicas == self.replicas
                and self.ready_replicas == self.replicas and self.available_replicas == self.replicas)

    @property
    def progress_failed(self) -> bool:
        return any(c.get("type") == "Progressing" and c.get("status") == "False"
                   and c.get("reason") == "ProgressDeadlineExceeded" for c in self.conditions)

    @property
    def key(self) -> str:
        return f"{self.namespace}/{self.name}"


@dataclass
class EventInfo:
    namespace: str
    kind: str
    name: str
    type: str          # Normal | Warning
    reason: str
    message: str
    count: int
    last_seen: str | None

    def line(self) -> str:
        return f"{self.last_seen or '?'} {self.type} {self.reason} {self.kind}/{self.name}: {self.message}"


@dataclass
class RevisionInfo:
    revision: int
    replicaset: str
    images: list[str]
    created: str | None
    replicas: int


def to_dict(obj) -> dict:
    return asdict(obj)


class ClusterBackend(ABC):
    """Everything HEALIX needs from a cluster. Observation methods never mutate."""

    name: str = "abstract"
    live: bool = False

    # ---- observation
    @abstractmethod
    def list_namespaces(self) -> list[str]: ...
    @abstractmethod
    def list_deployments(self, namespace: str | None = None) -> list[DeploymentInfo]: ...
    @abstractmethod
    def list_pods(self, namespace: str | None = None, selector: dict | None = None) -> list[PodInfo]: ...
    @abstractmethod
    def get_deployment(self, namespace: str, name: str) -> DeploymentInfo: ...
    @abstractmethod
    def get_pod_logs(self, namespace: str, pod: str, container: str | None = None, tail: int = 100) -> list[str]: ...
    @abstractmethod
    def get_previous_container_logs(self, namespace: str, pod: str, container: str | None = None, tail: int = 100) -> list[str]: ...
    @abstractmethod
    def get_events(self, namespace: str, name: str | None = None) -> list[EventInfo]: ...
    @abstractmethod
    def get_metrics(self, namespace: str, name: str) -> dict: ...
    @abstractmethod
    def get_health(self, namespace: str, name: str) -> dict: ...
    @abstractmethod
    def list_revisions(self, namespace: str, name: str) -> list[RevisionInfo]: ...
    @abstractmethod
    def fingerprint(self, namespace: str, name: str) -> str: ...
    @abstractmethod
    def snapshot(self, namespace: str, name: str) -> dict: ...

    def watch(self, kind: str, timeout_s: int = 300):
        """Yield (event_type, namespace, deployment_name) tuples. Optional; reconcile is the fallback."""
        raise NotImplementedError(f"{self.name} backend has no watch support")

    # ---- mutation (called only by the executor after policy checks)
    @abstractmethod
    def apply_remediation(self, namespace: str, name: str, kind: str, params: dict) -> dict: ...
    @abstractmethod
    def rollback(self, snapshot: dict) -> dict: ...
    @abstractmethod
    def verify_health(self, namespace: str, name: str, timeout_s: float = 120.0, stable_s: float = 15.0) -> dict: ...
