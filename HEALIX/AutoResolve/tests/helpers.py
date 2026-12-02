from autoresolve.cluster import Cluster
from autoresolve.engine import Engine
from autoresolve.evaluate import FakeClock
from autoresolve.store import Store


def make(seed=0, ttl=900.0, path=":memory:"):
    clock = FakeClock()
    return Engine(Store(path), Cluster.baseline(seed), clock=clock, approval_ttl=ttl), clock
