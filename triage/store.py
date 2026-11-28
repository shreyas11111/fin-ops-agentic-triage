"""Idempotent action log and escalation queue (SQLite, stdlib only).

Swap for DynamoDB or Postgres in production; the contract stays the same:
an action with the same idempotency key is executed at most once.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from datetime import datetime, timezone


def idempotency_key(txn_id: str, action: str) -> str:
    return hashlib.sha256(f"{txn_id}:{action}".encode()).hexdigest()[:32]


class Store:
    def __init__(self, path: str = ":memory:"):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS actions (
                idempotency_key TEXT PRIMARY KEY, txn_id TEXT, action TEXT, at TEXT);
            CREATE TABLE IF NOT EXISTS escalations (
                txn_id TEXT PRIMARY KEY, category TEXT, reasons TEXT, payload TEXT,
                status TEXT DEFAULT 'OPEN', at TEXT);
            """
        )

    def execute_once(self, txn_id: str, action: str) -> tuple[bool, str]:
        """Record the action. Returns (executed_now, key); False if already executed."""
        key = idempotency_key(txn_id, action)
        with self._lock:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO actions VALUES (?, ?, ?, ?)",
                (key, txn_id, action, datetime.now(timezone.utc).isoformat()),
            )
            self._db.commit()
        return cur.rowcount == 1, key

    def escalate(self, txn_id: str, category: str, reasons: list[str], payload: dict) -> None:
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO escalations (txn_id, category, reasons, payload, at) VALUES (?, ?, ?, ?, ?)",
                (txn_id, category, json.dumps(reasons), json.dumps(payload, default=str),
                 datetime.now(timezone.utc).isoformat()),
            )
            self._db.commit()

    def open_escalations(self, limit: int = 100) -> list[dict]:
        rows = self._db.execute(
            "SELECT txn_id, category, reasons, at FROM escalations WHERE status='OPEN' ORDER BY at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [{"txn_id": r[0], "category": r[1], "reasons": json.loads(r[2]), "at": r[3]} for r in rows]

    def counts(self) -> dict:
        actions = self._db.execute("SELECT COUNT(*) FROM actions").fetchone()[0]
        esc = self._db.execute("SELECT COUNT(*) FROM escalations").fetchone()[0]
        return {"auto_resolved": actions, "escalated": esc}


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
