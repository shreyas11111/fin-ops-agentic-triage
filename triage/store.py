"""Idempotent action log, escalation queue and Salesforce outbox (SQLite, stdlib only).

Swap for DynamoDB or Postgres in production; the contract stays the same:
an action with the same idempotency key is executed at most once.

The outbox is the transactional-outbox pattern: an escalation and its "sync this to
Salesforce" row are written in one SQLite transaction. The sync happens later, outside
the triage path, so Salesforce being down never fails or slows a triage, and a crash
between "saved" and "synced" leaves a PENDING row that the next sync picks up.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path


def idempotency_key(txn_id: str, action: str) -> str:
    return hashlib.sha256(f"{txn_id}:{action}".encode()).hexdigest()[:32]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Store:
    def __init__(self, path: str = ":memory:"):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS actions (
                idempotency_key TEXT PRIMARY KEY, txn_id TEXT, action TEXT, at TEXT);
            CREATE TABLE IF NOT EXISTS escalations (
                txn_id TEXT PRIMARY KEY, category TEXT, reasons TEXT, payload TEXT,
                status TEXT DEFAULT 'OPEN', at TEXT);
            CREATE TABLE IF NOT EXISTS outbox (
                txn_id TEXT PRIMARY KEY, payload TEXT, status TEXT, attempts INTEGER DEFAULT 0,
                last_error TEXT, case_id TEXT, updated_at TEXT);
            CREATE TABLE IF NOT EXISTS approvals (
                txn_id TEXT PRIMARY KEY, action TEXT, payload TEXT, status TEXT DEFAULT 'PENDING',
                requested_at TEXT, decided_at TEXT, decided_by TEXT);
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT, updated_at TEXT);
            """
        )

    def _read(self, sql: str, args: tuple = ()) -> list[tuple]:
        # Reads take the lock too: the Salesforce sync thread shares this connection.
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def execute_once(self, txn_id: str, action: str) -> tuple[bool, str]:
        """Record the action. Returns (executed_now, key); False if already executed."""
        key = idempotency_key(txn_id, action)
        with self._lock:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO actions VALUES (?, ?, ?, ?)",
                (key, txn_id, action, _now()),
            )
            self._db.commit()
        return cur.rowcount == 1, key

    def escalate(self, txn_id: str, category: str, reasons: list[str], payload: dict) -> None:
        case = json.dumps({"txn_id": txn_id, "category": category, "reasons": reasons, **payload}, default=str)
        with self._lock, self._db:  # `with self._db` commits both writes together, or neither
            self._db.execute(
                "INSERT OR REPLACE INTO escalations (txn_id, category, reasons, payload, at) VALUES (?, ?, ?, ?, ?)",
                (txn_id, category, json.dumps(reasons), json.dumps(payload, default=str), _now()),
            )
            # A re-escalation re-queues the sync but keeps the known Case ID: the upsert
            # by external ID updates the same Case rather than creating a second one.
            self._db.execute(
                """INSERT INTO outbox (txn_id, payload, status, attempts, updated_at) VALUES (?, ?, 'PENDING', 0, ?)
                   ON CONFLICT(txn_id) DO UPDATE SET payload=excluded.payload, status='PENDING',
                   attempts=0, last_error=NULL, updated_at=excluded.updated_at""",
                (txn_id, case, _now()),
            )

    def open_escalations(self, limit: int = 100) -> list[dict]:
        rows = self._read(
            "SELECT txn_id, category, reasons, at FROM escalations WHERE status='OPEN' ORDER BY at DESC LIMIT ?",
            (limit,),
        )
        return [{"txn_id": r[0], "category": r[1], "reasons": json.loads(r[2]), "at": r[3]} for r in rows]

    def counts(self) -> dict:
        actions = self._read("SELECT COUNT(*) FROM actions")[0][0]
        esc = self._read("SELECT COUNT(*) FROM escalations")[0][0]
        return {"auto_resolved": actions, "escalated": esc}

    # --- Salesforce outbox -------------------------------------------------------------

    def pending_outbox(self, limit: int = 50) -> list[dict]:
        rows = self._read(
            "SELECT txn_id, payload, attempts FROM outbox WHERE status='PENDING' ORDER BY updated_at LIMIT ?", (limit,))
        return [{"txn_id": r[0], "case": json.loads(r[1]), "attempts": r[2]} for r in rows]

    def mark_synced(self, txn_id: str, case_id: str | None) -> None:
        with self._lock, self._db:
            self._db.execute(
                "UPDATE outbox SET status='SYNCED', case_id=COALESCE(?, case_id), last_error=NULL, updated_at=? "
                "WHERE txn_id=?", (case_id, _now(), txn_id))

    def mark_failed(self, txn_id: str, error: str, max_attempts: int) -> str:
        """Count a failed sync. After max_attempts the row is parked as FAILED (a
        dead letter) for a person to look at, instead of retrying forever."""
        with self._lock, self._db:
            self._db.execute(
                "UPDATE outbox SET attempts=attempts+1, last_error=?, updated_at=?, "
                "status=CASE WHEN attempts+1 >= ? THEN 'FAILED' ELSE 'PENDING' END WHERE txn_id=?",
                (error[:500], _now(), max_attempts, txn_id))
            return self._db.execute("SELECT status FROM outbox WHERE txn_id=?", (txn_id,)).fetchone()[0]

    def requeue_failed(self) -> int:
        with self._lock, self._db:
            return self._db.execute(
                "UPDATE outbox SET status='PENDING', attempts=0, updated_at=? WHERE status='FAILED'", (_now(),)).rowcount

    def outbox_counts(self) -> dict:
        counts = {"PENDING": 0, "SYNCED": 0, "FAILED": 0}
        counts.update(dict(self._read("SELECT status, COUNT(*) FROM outbox GROUP BY status")))
        return counts

    # --- approvals (HUMAN_APPROVED stage) ------------------------------------------------

    def request_approval(self, txn_id: str, action: str, payload: dict) -> None:
        with self._lock, self._db:
            # A re-triage refreshes a pending request but never reopens a decided one.
            self._db.execute(
                """INSERT INTO approvals (txn_id, action, payload, status, requested_at) VALUES (?, ?, ?, 'PENDING', ?)
                   ON CONFLICT(txn_id) DO UPDATE SET action=excluded.action, payload=excluded.payload,
                   requested_at=excluded.requested_at WHERE approvals.status='PENDING'""",
                (txn_id, action, json.dumps(payload, default=str), _now()))

    def get_approval(self, txn_id: str) -> dict | None:
        rows = self._read("SELECT txn_id, action, payload, status, requested_at, decided_at, decided_by "
                          "FROM approvals WHERE txn_id=?", (txn_id,))
        if not rows:
            return None
        keys = ("txn_id", "action", "payload", "status", "requested_at", "decided_at", "decided_by")
        return dict(zip(keys, rows[0]))

    def decide_approval(self, txn_id: str, status: str, by: str) -> bool:
        """Move PENDING to APPROVED or REJECTED. True only for the caller that won: the
        WHERE status='PENDING' makes two simultaneous clicks resolve to one decision."""
        with self._lock, self._db:
            return self._db.execute(
                "UPDATE approvals SET status=?, decided_at=?, decided_by=? WHERE txn_id=? AND status='PENDING'",
                (status, _now(), by, txn_id)).rowcount == 1

    def pending_approvals(self, limit: int = 50) -> list[dict]:
        rows = self._read("SELECT txn_id, action, payload, requested_at FROM approvals WHERE status='PENDING' "
                          "ORDER BY requested_at DESC LIMIT ?", (limit,))
        out = []
        for txn_id, action, payload, at in rows:
            p = json.loads(payload)
            out.append({"txn_id": txn_id, "action": action, "requested_at": at,
                        "category": p["classification"]["category"], "amount": p["transaction"]["amount"],
                        "findings": p["findings"], "citations": p["citations"], "agent_rationale": p["agent_rationale"]})
        return out

    def approval_counts(self) -> dict:
        counts = {"PENDING": 0, "APPROVED": 0, "REJECTED": 0}
        counts.update(dict(self._read("SELECT status, COUNT(*) FROM approvals GROUP BY status")))
        return counts

    # --- runtime settings ------------------------------------------------------------------

    def get_setting(self, key: str) -> str | None:
        rows = self._read("SELECT value FROM settings WHERE key=?", (key,))
        return rows[0][0] if rows else None

    def set_setting(self, key: str, value: str) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?, ?)", (key, value, _now()))

    def outbox_failures(self, limit: int = 20) -> list[dict]:
        rows = self._read("SELECT txn_id, attempts, last_error, status FROM outbox "
                          "WHERE last_error IS NOT NULL AND status != 'SYNCED' ORDER BY updated_at DESC LIMIT ?", (limit,))
        return [{"txn_id": r[0], "attempts": r[1], "last_error": r[2], "status": r[3]} for r in rows]


def make_persistence(sqlite_path: str) -> tuple[object, object]:
    """(store, history) for every entry point, chosen once by STORE.

    STORE=sqlite (default): the SQLite file at sqlite_path, with in-process history.
    STORE=dynamodb: DynamoDB tables named by TRIAGE_*_TABLE. Imported here so the
    stdlib core never needs boto3. An unknown value fails at startup, never silently.
    """
    kind = os.getenv("STORE", "sqlite").lower()
    if kind == "sqlite":
        return Store(sqlite_path), {}
    if kind == "dynamodb":
        from .store_dynamodb import DynamoHistory, DynamoStore
        return DynamoStore.from_env(), DynamoHistory.from_env()
    raise ValueError(f"unknown STORE: {kind!r} (use 'sqlite' or 'dynamodb')")
