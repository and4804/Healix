from ..config import Settings
from .base import ClusterBackend


def make_backend(s: Settings) -> ClusterBackend:
    if s.live:
        from .kubernetes import KubernetesClusterBackend
        return KubernetesClusterBackend(kubeconfig=s.kubeconfig, context=s.kube_context, in_cluster=s.in_cluster)
    from .mock import MockClusterBackend
    return MockClusterBackend()
