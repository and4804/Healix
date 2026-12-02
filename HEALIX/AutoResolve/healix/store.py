"""SQLite persistence for HEALIX: incidents, append-only hash-chained audit log, immutable approvals.

(PostgreSQL for production is a planned backend; this schema is deliberately portable.)
"""
from __future__ import annotations

import json
import sqlite3
import threading

from autoresolve.models import TRANSITIONS

from .util import canonical, sha256

GENESIS = "0" * 64
JSON_FIELDS = ("signals", "evidence", "diagnosis", "plan", "safety", "snapshot", "result", "timeline_meta")
SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
  id TEXT PRIMARY KEY, target TEXT NOT NULL, namespace TEXT, deployment TEXT, state TEXT NOT NULL,
  severity TEXT, type TEXT, title TEXT, correlation_id TEXT, created_at REAL, updated_at REAL,
  resolved_at REAL, plan_hash TEXT, expires_at REAL, escalation_reason TEXT, mode TEXT, source TEXT,
  signals TEXT, evidence TEXT, diagnosis TEXT, plan TEXT, safety TEXT, snapshot TEXT, result TEXT, timeline_meta TEXT
);
CREATE INDEX IF NOT EXISTS idx_inc_target ON incidents(target, state);
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY, incident_id TEXT, ts REAL, type TEXT, actor TEXT, data TEXT, prev_hash TEXT, hash TEXT
);
CREATE TABLE IF NOT EXISTS approvals (
  incident_id TEXT PRIMARY KEY, decision TEXT NOT NULL, approver TEXT NOT NULL, reason TEXT,
  plan_hash TEXT NOT NULL, decided_at REAL NOT NULL
);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS approvals_no_update BEFORE UPDATE ON approvals BEGIN SELECT RAISE(ABORT, 'approvals are immutable'); END;
CREATE TRIGGER IF NOT EXISTS approvals_no_delete BEFORE DELETE ON approvals BEGIN SELECT RAISE(ABORT, 'approvals are immutable'); END;
"""


class StoreError(Exception):
    pass


class HealixStore:
    def __init__(self, path: str = ":memory:"):
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        if path != ":memory:":
            self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.executescript(SCHEMA)

    def close(self):
        self.conn.close()

    @staticmethod
    def _row(r):
        if r is None:
            return None
        d = dict(r)
        for c in JSON_FIELDS:
            if d.get(c) is not None:
                d[c] = json.loads(d[c])
        return d

    @staticmethod
    def _enc(f: dict) -> dict:
        return {k: (canonical(v) if k in JSON_FIELDS and v is not None else v) for k, v in f.items()}

    # ---- incidents
    def create_incident(self, *, target, namespace, deployment, severity, type_, title, now, mode, source,
                        correlation_id=None, signals=None) -> str:
        with self.lock:
            n = self.conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] + 1
            iid = f"HX-{n:05d}"
            self.conn.execute(
                "INSERT INTO incidents (id,target,namespace,deployment,state,severity,type,title,correlation_id,"
                "created_at,updated_at,mode,source,signals) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (iid, target, namespace, deployment, "DETECTED", severity, type_, title, correlation_id, now, now,
                 mode, source, canonical(signals or [])))
            return iid

    def get_incident(self, iid):
        with self.lock:
            return self._row(self.conn.execute("SELECT * FROM incidents WHERE id=?", (iid,)).fetchone())

    def list_incidents(self, state=None, namespace=None, type_=None, q=None, limit=200) -> list[dict]:
        sql, args = "SELECT * FROM incidents WHERE 1=1", []
        for col, val in (("state", state), ("namespace", namespace), ("type", type_)):
            if val:
                sql += f" AND {col}=?"
                args.append(val)
        if q:
            sql += " AND (title LIKE ? OR target LIKE ? OR diagnosis LIKE ?)"
            args += [f"%{q}%"] * 3
        sql += " ORDER BY rowid DESC LIMIT ?"
        args.append(int(limit))
        with self.lock:
            return [self._row(r) for r in self.conn.execute(sql, args).fetchall()]

    def active_for(self, target: str):
        inactive = ("RESOLVED", "EXPIRED", "CLOSED")
        with self.lock:
            r = self.conn.execute(f"SELECT * FROM incidents WHERE target=? AND state NOT IN ({','.join('?' * 3)}) "
                                  "ORDER BY rowid DESC LIMIT 1", (target, *inactive)).fetchone()
            return self._row(r)

    def recent_in_namespace(self, namespace: str, since: float):
        with self.lock:
            r = self.conn.execute("SELECT correlation_id, id FROM incidents WHERE namespace=? AND created_at>=? "
                                  "ORDER BY rowid DESC LIMIT 1", (namespace, since)).fetchone()
            return dict(r) if r else None

    def update_incident(self, iid, now, **fields):
        fields = self._enc({**fields, "updated_at": now})
        with self.lock:
            self.conn.execute(f"UPDATE incidents SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?",
                              (*fields.values(), iid))

    def cas_state(self, iid, froms, to, now, **fields) -> bool:
        froms = [froms] if isinstance(froms, str) else list(froms)
        for f in froms:
            if to not in TRANSITIONS[f]:
                raise StoreError(f"illegal transition {f} -> {to}")
        fields = self._enc({**fields, "state": to, "updated_at": now})
        with self.lock:
            cur = self.conn.execute(
                f"UPDATE incidents SET {', '.join(f'{k}=?' for k in fields)} WHERE id=? AND state IN ({','.join('?' * len(froms))})",
                (*fields.values(), iid, *froms))
            return cur.rowcount == 1

    # ---- audit
    def add_event(self, incident_id, type_, actor, data, ts) -> int:
        with self.lock:
            last = self.conn.execute("SELECT seq, hash FROM events ORDER BY seq DESC LIMIT 1").fetchone()
            seq, prev = (last["seq"] + 1, last["hash"]) if last else (1, GENESIS)
            body = canonical({"seq": seq, "incident_id": incident_id, "ts": ts, "type": type_, "actor": actor, "data": data})
            self.conn.execute("INSERT INTO events (seq,incident_id,ts,type,actor,data,prev_hash,hash) VALUES (?,?,?,?,?,?,?,?)",
                              (seq, incident_id, ts, type_, actor, canonical(data), prev, sha256(prev + body)))
            return seq

    def events(self, incident_id=None, limit=None, newest_first=False, type_=None, since=None) -> list[dict]:
        sql, args = "SELECT * FROM events WHERE 1=1", []
        if incident_id:
            sql += " AND incident_id=?"; args.append(incident_id)
        if type_:
            sql += " AND type=?"; args.append(type_)
        if since is not None:
            sql += " AND ts>=?"; args.append(since)
        sql += " ORDER BY seq " + ("DESC" if newest_first else "ASC")
        if limit:
            sql += f" LIMIT {int(limit)}"
        with self.lock:
            out = []
            for r in self.conn.execute(sql, args).fetchall():
                d = dict(r)
                d["data"] = json.loads(d["data"])
                out.append(d)
            return out

    def verify_chain(self) -> dict:
        with self.lock:
            prev, n = GENESIS, 0
            for r in self.conn.execute("SELECT * FROM events ORDER BY seq ASC").fetchall():
                n += 1
                body = canonical({"seq": r["seq"], "incident_id": r["incident_id"], "ts": r["ts"], "type": r["type"],
                                  "actor": r["actor"], "data": json.loads(r["data"])})
                if r["seq"] != n or r["prev_hash"] != prev or r["hash"] != sha256(prev + body):
                    return {"ok": False, "checked": n, "first_bad_seq": r["seq"]}
                prev = r["hash"]
            return {"ok": True, "checked": n, "first_bad_seq": None, "head": prev}

    # ---- approvals
    def put_approval(self, incident_id, decision, approver, reason, plan_hash, now) -> bool:
        try:
            with self.lock:
                self.conn.execute("INSERT INTO approvals VALUES (?,?,?,?,?,?)",
                                  (incident_id, decision, approver, reason, plan_hash, now))
            return True
        except sqlite3.IntegrityError:
            return False

    def get_approval(self, incident_id):
        with self.lock:
            r = self.conn.execute("SELECT * FROM approvals WHERE incident_id=?", (incident_id,)).fetchone()
            return dict(r) if r else None
