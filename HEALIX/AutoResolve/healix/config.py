"""Environment-based configuration with strict validation (fail closed)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field

OBSERVE, APPROVAL, AUTONOMOUS = "OBSERVE", "APPROVAL", "AUTONOMOUS"
MODES = (OBSERVE, APPROVAL, AUTONOMOUS)
BACKENDS = ("mock", "kubernetes")
DEFAULT_PROTECTED = ("kube-system", "kube-public", "kube-node-lease", "healix-system")


class ConfigError(ValueError):
    pass


def _csv(v: str | None, default=()) -> tuple:
    return tuple(x.strip() for x in v.split(",") if x.strip()) if v else tuple(default)


def _num(env, name, default, lo, hi, cast=float):
    raw = env.get(name)
    try:
        val = cast(raw) if raw not in (None, "") else default
    except ValueError:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from None
    if not lo <= val <= hi:
        raise ConfigError(f"{name}={val} outside allowed range {lo}-{hi}")
    return val


@dataclass(frozen=True)
class Settings:
    backend: str = "mock"
    mode: str = APPROVAL
    kubeconfig: str | None = None
    kube_context: str | None = None
    in_cluster: bool = False
    watch_namespaces: tuple = ()            # empty = all non-excluded namespaces
    protected_namespaces: tuple = DEFAULT_PROTECTED
    remediation_namespaces: tuple = ()      # empty = remediation allowed nowhere
    reconcile_interval_s: float = 30.0
    unhealthy_grace_s: float = 60.0
    restart_threshold: int = 3
    watch_timeout_s: int = 300
    backoff_initial_s: float = 1.0
    backoff_max_s: float = 60.0
    max_replicas: int = 10
    min_replicas: int = 1
    max_memory_mi: int = 2048
    action_timeout_s: float = 180.0
    rate_limit_per_hour: int = 6
    approval_ttl_s: float = 900.0
    db_path: str = "healix.db"
    prometheus_url: str | None = None
    loki_url: str | None = None
    grafana_url: str | None = None
    extra: dict = field(default_factory=dict)

    @classmethod
    def from_env(cls, env=None) -> "Settings":
        e = os.environ if env is None else env
        backend = e.get("HEALIX_BACKEND", "mock").lower()
        mode = e.get("HEALIX_MODE", APPROVAL).upper()
        if backend not in BACKENDS:
            raise ConfigError(f"HEALIX_BACKEND must be one of {BACKENDS}")
        if mode not in MODES:
            raise ConfigError(f"HEALIX_MODE must be one of {MODES}")
        s = cls(
            backend=backend, mode=mode,
            kubeconfig=e.get("HEALIX_KUBECONFIG") or None,
            kube_context=e.get("HEALIX_KUBE_CONTEXT") or None,
            in_cluster=e.get("HEALIX_IN_CLUSTER", "").lower() in ("1", "true", "yes"),
            watch_namespaces=_csv(e.get("HEALIX_WATCH_NAMESPACES")),
            protected_namespaces=tuple(sorted(set(DEFAULT_PROTECTED) | set(_csv(e.get("HEALIX_PROTECTED_NAMESPACES"))))),
            remediation_namespaces=_csv(e.get("HEALIX_REMEDIATION_NAMESPACES")),
            reconcile_interval_s=_num(e, "HEALIX_RECONCILE_INTERVAL_S", 30.0, 1, 3600),
            unhealthy_grace_s=_num(e, "HEALIX_UNHEALTHY_GRACE_S", 60.0, 0, 3600),
            restart_threshold=_num(e, "HEALIX_RESTART_THRESHOLD", 3, 1, 100, int),
            watch_timeout_s=_num(e, "HEALIX_WATCH_TIMEOUT_S", 300, 10, 3600, int),
            backoff_initial_s=_num(e, "HEALIX_BACKOFF_INITIAL_S", 1.0, 0.01, 60),
            backoff_max_s=_num(e, "HEALIX_BACKOFF_MAX_S", 60.0, 1, 600),
            max_replicas=_num(e, "HEALIX_MAX_REPLICAS", 10, 1, 100, int),
            min_replicas=_num(e, "HEALIX_MIN_REPLICAS", 1, 1, 100, int),
            max_memory_mi=_num(e, "HEALIX_MAX_MEMORY_MI", 2048, 64, 65536, int),
            action_timeout_s=_num(e, "HEALIX_ACTION_TIMEOUT_S", 180.0, 5, 3600),
            rate_limit_per_hour=_num(e, "HEALIX_RATE_LIMIT_PER_HOUR", 6, 1, 1000, int),
            approval_ttl_s=_num(e, "HEALIX_APPROVAL_TTL_S", 900.0, 30, 86400),
            db_path=e.get("HEALIX_DB", "healix.db"),
            prometheus_url=e.get("HEALIX_PROMETHEUS_URL") or None,
            loki_url=e.get("HEALIX_LOKI_URL") or None,
            grafana_url=e.get("HEALIX_GRAFANA_URL") or None,
        )
        s.validate()
        return s

    def validate(self):
        if self.min_replicas > self.max_replicas:
            raise ConfigError("HEALIX_MIN_REPLICAS must not exceed HEALIX_MAX_REPLICAS")
        if self.backoff_initial_s > self.backoff_max_s:
            raise ConfigError("backoff initial must not exceed backoff max")
        overlap = set(self.remediation_namespaces) & set(self.protected_namespaces)
        if overlap:
            raise ConfigError(f"remediation namespaces overlap protected namespaces: {sorted(overlap)}")
        if self.mode == AUTONOMOUS and not self.remediation_namespaces:
            raise ConfigError("AUTONOMOUS mode requires HEALIX_REMEDIATION_NAMESPACES (explicit allow-list)")

    @property
    def live(self) -> bool:
        return self.backend == "kubernetes"

    @property
    def data_source(self) -> str:
        return "LIVE CLUSTER" if self.live else "SIMULATION"
