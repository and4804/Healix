"""healix command line: check connectivity, run the service, inspect configuration."""
from __future__ import annotations

import argparse
import json
import os
import sys

from .backends.base import BackendError
from .backends.factory import make_backend
from .config import ConfigError, Settings


def cmd_config(a):
    s = Settings.from_env()
    print(json.dumps({k: v for k, v in s.__dict__.items() if k != "extra"}, indent=2, default=list))
    print(f"\ndata source: {s.data_source}   mode: {s.mode}")


def cmd_check(a):
    """Read-only connectivity check against the configured backend. Never modifies anything."""
    s = Settings.from_env()
    be = make_backend(s)
    print(f"backend: {be.name} ({s.data_source}), mode: {s.mode}")
    try:
        nss = be.list_namespaces()
        deps = be.list_deployments()
    except BackendError as e:
        print(f"FAILED: {e}", file=sys.stderr)
        return 2
    print(f"namespaces: {len(nss)}  deployments: {len(deps)}")
    for d in deps:
        h = "ok " if d.rollout_complete and not d.progress_failed else "BAD"
        print(f"  [{h}] {d.key:<40} {d.ready_replicas}/{d.replicas} ready  rev={d.revision}  {', '.join(d.images)}")
    return 0


def cmd_serve(a):
    import uvicorn

    from .api import AuthError, app_from_env
    try:
        app = app_from_env()
    except (ConfigError, AuthError, BackendError) as e:
        print(f"refusing to start: {e}", file=sys.stderr)
        return 2
    s = Settings.from_env()
    print(f"HEALIX {s.data_source} | mode {s.mode} | http://{a.host}:{a.port}/docs")
    uvicorn.run(app, host=a.host, port=a.port, log_level="info")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="healix", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("config").set_defaults(fn=cmd_config)
    sub.add_parser("check").set_defaults(fn=cmd_check)
    s = sub.add_parser("serve")
    s.add_argument("--host", default=os.environ.get("HEALIX_HOST", "127.0.0.1"))
    s.add_argument("--port", type=int, default=int(os.environ.get("HEALIX_PORT", "8000")))
    s.set_defaults(fn=cmd_serve)
    args = p.parse_args(argv)
    try:
        return args.fn(args) or 0
    except ConfigError as e:
        print(f"configuration error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
