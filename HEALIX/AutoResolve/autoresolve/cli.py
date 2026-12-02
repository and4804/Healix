"""Command line: serve, demo, evaluate, and process-spanning incident commands."""
from __future__ import annotations

import argparse
import json
import os
import sys

from . import evaluate
from .approval import ApprovalError
from .cluster import Cluster
from .engine import Engine, EngineError
from .scenarios import SCENARIO_LIST
from .server import make_server
from .store import Store

DEFAULT_DB = os.environ.get("AUTORESOLVE_DB", "autoresolve.db")


def _engine(args) -> Engine:
    return Engine(Store(args.db), seed=getattr(args, "seed", 0) or 0)


def _show(v: dict):
    print(f"{v['id']}  {v['state']:<18} {v['namespace']}/{v['deployment']}  [{v['severity']}]")
    if v.get("diagnosis"):
        d = v["diagnosis"]
        print(f"  diagnosis : {d['category']} (confidence {d['confidence']})")
    if v.get("plan"):
        for a in v["plan"]["actions"]:
            print(f"  plan      : {a['kind']} {json.dumps(a['params'])}  risk={v['plan']['risk']}")
        for ch in v.get("preview") or []:
            print(f"  preview   : {ch['field']}: {ch['from']} -> {ch['to']}")
    if v.get("escalation_reason"):
        print(f"  reason    : {v['escalation_reason']}")
    if v.get("result") and v["result"].get("verification"):
        ver = v["result"]["verification"]
        print(f"  verified  : {'passed' if ver['passed'] else 'FAILED'} after {ver['ticks']} ticks")


def cmd_serve(a):
    eng = _engine(a)
    token = os.environ.get("AUTORESOLVE_APPROVER_TOKEN") or None
    srv = make_server(eng, a.host, a.port, token=token, allow_reset=a.allow_reset)
    print(f"AutoResolve dashboard: http://{a.host}:{srv.server_address[1]}  (db: {a.db})")
    if token:
        print("approver token required for approve/reject/close")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")


def cmd_demo(a):
    eng = Engine(Store(a.db if a.db != DEFAULT_DB else ":memory:"), Cluster.baseline(a.seed))
    for sc in SCENARIO_LIST:
        print(f"\n== {sc.id}: {sc.title}")
        iid = eng.inject(sc.id)
        v = eng.view(iid)
        _show(v)
        if v["state"] == "AWAITING_APPROVAL":
            print(f"  -> approving as {a.approver}")
            _show(eng.approve(iid, a.approver, "demo run"))
    print("\naudit:", json.dumps(eng.audit(), indent=2))


def cmd_eval(a):
    rep = evaluate.run(a.seeds)
    evaluate.write_reports(rep, a.out)
    m = rep["metrics"]
    print(evaluate.to_markdown(rep))
    print(f"reports written to {a.out}/eval_report.json and eval_report.md")
    return 0 if m["all_passed"] else 1


def cmd_scenarios(a):
    for s in SCENARIO_LIST:
        print(f"{s.id:<22} {s.namespace}/{s.deployment:<12} {s.title}")


def cmd_inject(a):
    eng = _engine(a)
    _show(eng.view(eng.inject(a.scenario)))


def cmd_list(a):
    for i in _engine(a).list():
        print(f"{i['id']}  {i['state']:<18} {i['namespace']}/{i['deployment']:<12} {i['category'] or ''}")


def cmd_show(a):
    _show(_engine(a).view(a.id))


def cmd_approve(a):
    _show(_engine(a).approve(a.id, a.by, a.reason))


def cmd_reject(a):
    _show(_engine(a).reject(a.id, a.by, a.reason))


def cmd_audit(a):
    rep = _engine(a).audit()
    print(json.dumps(rep, indent=2))
    return 0 if rep["chain"]["ok"] and not rep["executions_without_approval"] else 1


def cmd_reset(a):
    for ext in ("", "-wal", "-shm"):
        if os.path.exists(a.db + ext):
            os.remove(a.db + ext)
    print(f"removed {a.db}")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="autoresolve", description=__doc__)
    p.add_argument("--db", default=DEFAULT_DB, help="SQLite file (default: autoresolve.db)")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve"); s.add_argument("--host", default="127.0.0.1"); s.add_argument("--port", type=int, default=8080)
    s.add_argument("--allow-reset", action="store_true"); s.set_defaults(fn=cmd_serve)
    s = sub.add_parser("demo"); s.add_argument("--seed", type=int, default=0); s.add_argument("--approver", default="demo-oncall"); s.set_defaults(fn=cmd_demo)
    s = sub.add_parser("evaluate"); s.add_argument("--seeds", type=int, default=5); s.add_argument("--out", default="reports"); s.set_defaults(fn=cmd_eval)
    sub.add_parser("scenarios").set_defaults(fn=cmd_scenarios)
    s = sub.add_parser("inject"); s.add_argument("scenario"); s.set_defaults(fn=cmd_inject)
    sub.add_parser("list").set_defaults(fn=cmd_list)
    s = sub.add_parser("show"); s.add_argument("id"); s.set_defaults(fn=cmd_show)
    for name, fn in (("approve", cmd_approve), ("reject", cmd_reject)):
        s = sub.add_parser(name); s.add_argument("id"); s.add_argument("--by", required=True)
        s.add_argument("--reason", default=""); s.set_defaults(fn=fn)
    sub.add_parser("audit").set_defaults(fn=cmd_audit)
    sub.add_parser("reset").set_defaults(fn=cmd_reset)
    args = p.parse_args(argv)
    try:
        return args.fn(args) or 0
    except (ApprovalError, EngineError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
