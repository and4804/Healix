"""SQLite persistence.

* incidents  - current state of each incident (state changes are compare-and-set and must
               follow models.TRANSITIONS)
* events     - append-only audit log; each row hashes the previous row, and SQL triggers
               refuse UPDATE/DELETE, so edits are blocked and, if bypassed, detectable
* approvals  - one immutable decision per incident, bound to the plan hash
* kv         - the mock cluster state, so the system survives restarts
"""
from __future__ import annotations

import json
import sqlite3
import threading

from .models import TRANSITIONS, canonical, sha256

JSON_COLS = ("diagnosis", "plan", "preview", "safety", "snapshot", "result")

SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents (
  id TEXT PRIMARY KEY, scenario TEXT, namespace TEXT, deployment TEXT, title TEXT, severity TEXT,
  state TEXT NOT NULL, created_at REAL, updated_at REAL, detected_tick INTEGER, resolved_tick INTEGER,
  diagnosis TEXT, plan TEXT, plan_hash TEXT, preview TEXT, safety TEXT, snapshot TEXT, result TEXT,
  escalation_reason TEXT, expires_at REAL
);
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY, incident_id TEXT, ts REAL, type TEXT, actor TEXT, data TEXT,
  prev_hash TEXT, hash TEXT
);
CREATE TABLE IF NOT EXISTS approvals (
  incident_id TEXT PRIMARY KEY, decision TEXT NOT NULL, approver TEXT NOT NULL, reason TEXT,
  plan_hash TEXT NOT NULL, decided_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
  BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
  BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS approvals_no_update BEFORE UPDATE ON approvals
  BEGIN SELECT RAISE(ABORT, 'approvals are immutable'); END;
CREATE TRIGGER IF NOT EXISTS approvals_no_delete BEFORE DELETE ON approvals
  BEGIN SELECT RAISE(ABORT, 'approvals are immutable'); END;
"""

GENESIS = "0" * 64


class StoreError(Exception):
    pass


class Store:
    def __init__(self, path: str = ":memory:"):
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        if path != ":memory:":
            self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=FULL")
        self.conn.executescript(SCHEMA)

    def close(self):
        self.conn.close()

    # ---- helpers ---------------------------------------------------------------------
    @staticmethod
    def _row(r: sqlite3.Row | None) -> dict | None:
        if r is None:
            return None
        d = dict(r)
        for c in JSON_COLS:
            if d.get(c) is not None:
                d[c] = json.loads(d[c])
        return d

    @staticmethod
    def _enc(fields: dict) -> dict:
        return {k: (canonical(v) if k in JSON_COLS and v is not None else v) for k, v in fields.items()}

    # ---- incidents -------------------------------------------------------------------
    def create_incident(self, *, scenario, namespace, deployment, title, severity, detected_tick, now) -> str:
        with self.lock:
            n = self.conn.execute("SELECT COUNT(*) FROM incidents").fetchone()[0] + 1
            iid = f"INC-{n:04d}"
            self.conn.execute(
                "INSERT INTO incidents (id, scenario, namespace, deployment, title, severity, state,"
                " created_at, updated_at, detected_tick) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (iid, scenario, namespace, deployment, title, severity, "DETECTED", now, now, detected_tick))
            return iid

    def get_incident(self, iid: str) -> dict | None:
        with self.lock:
            return self._row(self.conn.execute("SELECT * FROM incidents WHERE id=?", (iid,)).fetchone())

    def list_incidents(self) -> list[dict]:
        with self.lock:
            rows = self.conn.execute("SELECT * FROM incidents ORDER BY rowid DESC").fetchall()
            return [self._row(r) for r in rows]

    def update_incident(self, iid: str, now: float, **fields):
        fields = self._enc({**fields, "updated_at": now})
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.lock:
            self.conn.execute(f"UPDATE incidents SET {cols} WHERE id=?", (*fields.values(), iid))

    def cas_state(self, iid: str, froms, to: str, now: float, **fields) -> bool:
        """Atomically move an incident to `to` only if it is currently in one of `froms`."""
        froms = [froms] if isinstance(froms, str) else list(froms)
        for f in froms:
            if to not in TRANSITIONS[f]:
                raise StoreError(f"illegal transition {f} -> {to}")
        fields = self._enc({**fields, "state": to, "updated_at": now})
        cols = ", ".join(f"{k}=?" for k in fields)
        marks = ",".join("?" * len(froms))
        with self.lock:
            cur = self.conn.execute(f"UPDATE incidents SET {cols} WHERE id=? AND state IN ({marks})",
                                    (*fields.values(), iid, *froms))
            return cur.rowcount == 1

    # ---- audit events ----------------------------------------------------------------
    def add_event(self, incident_id: str | None, type_: str, actor: str, data: dict, ts: float) -> int:
        with self.lock:
            last = self.conn.execute("SELECT seq, hash FROM events ORDER BY seq DESC LIMIT 1").fetchone()
            seq = last["seq"] + 1 if last else 1
            prev = last["hash"] if last else GENESIS
            body = canonical({"seq": seq, "incident_id": incident_id, "ts": ts, "type": type_,
                              "actor": actor, "data": data})
            self.conn.execute(
                "INSERT INTO events (seq, incident_id, ts, type, actor, data, prev_hash, hash)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (seq, incident_id, ts, type_, actor, canonical(data), prev, sha256(prev + body)))
            return seq

    def events(self, incident_id: str | None = None, limit: int | None = None, newest_first=False) -> list[dict]:
        q, args = "SELECT * FROM events", []
        if incident_id:
            q += " WHERE incident_id=?"
            args.append(incident_id)
        q += " ORDER BY seq " + ("DESC" if newest_first else "ASC")
        if limit:
            q += f" LIMIT {int(limit)}"
        with self.lock:
            out = []
            for r in self.conn.execute(q, args).fetchall():
                d = dict(r)
                d["data"] = json.loads(d["data"])
                out.append(d)
            return out

    def verify_chain(self) -> dict:
        with self.lock:
            prev, n = GENESIS, 0
            for r in self.conn.execute("SELECT * FROM events ORDER BY seq ASC").fetchall():
                n += 1
                body = canonical({"seq": r["seq"], "incident_id": r["incident_id"], "ts": r["ts"],
                                  "type": r["type"], "actor": r["actor"], "data": json.loads(r["data"])})
                if r["seq"] != n or r["prev_hash"] != prev or r["hash"] != sha256(prev + body):
                    return {"ok": False, "checked": n, "first_bad_seq": r["seq"]}
                prev = r["hash"]
            return {"ok": True, "checked": n, "first_bad_seq": None, "head": prev}

    # ---- approvals -------------------------------------------------------------------
    def put_approval(self, incident_id, decision, approver, reason, plan_hash, now) -> bool:
        try:
            with self.lock:
                self.conn.execute(
                    "INSERT INTO approvals (incident_id, decision, approver, reason, plan_hash, decided_at)"
                    " VALUES (?,?,?,?,?,?)", (incident_id, decision, approver, reason, plan_hash, now))
            return True
        except sqlite3.IntegrityError:
            return False

    def get_approval(self, incident_id: str) -> dict | None:
        with self.lock:
            r = self.conn.execute("SELECT * FROM approvals WHERE incident_id=?", (incident_id,)).fetchone()
            return dict(r) if r else None

    # ---- key/value -------------------------------------------------------------------
    def kv_put(self, key: str, value) -> None:
        with self.lock:
            self.conn.execute("INSERT INTO kv (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                              (key, json.dumps(value)))

    def kv_get(self, key: str):
        with self.lock:
            r = self.conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            return json.loads(r["value"]) if r else None

    # ---- demo reset ------------------------------------------------------------------
    def reset(self):
        """Wipe everything (demo only; exposed through the API only with --allow-reset)."""
        with self.lock:
            for trig in ("events_no_update", "events_no_delete", "approvals_no_update", "approvals_no_delete"):
                self.conn.execute(f"DROP TRIGGER IF EXISTS {trig}")
            for t in ("incidents", "events", "approvals", "kv"):
                self.conn.execute(f"DROP TABLE IF EXISTS {t}")
            self.conn.executescript(SCHEMA)
