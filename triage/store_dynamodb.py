"""DynamoDB implementation of the Store contract, plus duplicate-check history.

Same contract as triage/store.py: an action with a given idempotency key is executed
at most once. Here that guarantee comes from a conditional write, so it holds across
every runtime session and container, not only inside one process.

Uses the low-level boto3 client with explicit attribute types, so there's no Decimal
conversion to get wrong. The client is injected: tests pass a fake, and only
from_env() imports boto3, so the stdlib core never needs it.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any

from .models import Transaction
from .store import idempotency_key

# History only has to cover the duplicate window (24 h). A week leaves room for
# replays; DynamoDB's TTL deletes older rows for free.
HISTORY_TTL = timedelta(days=7)


def _is_conditional_failure(exc: Exception) -> bool:
    # botocore's ClientError carries the service error code in .response. Checked by
    # code rather than by class so this module never imports botocore.
    return getattr(exc, "response", {}).get("Error", {}).get("Code") == "ConditionalCheckFailedException"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class DynamoStore:
    def __init__(self, client: Any, actions_table: str, escalations_table: str):
        self._db = client
        self._actions = actions_table
        self._escalations = escalations_table

    @classmethod
    def from_env(cls) -> "DynamoStore":
        actions, escalations = _env("TRIAGE_ACTIONS_TABLE"), _env("TRIAGE_ESCALATIONS_TABLE")
        return cls(_client(), actions, escalations)

    def execute_once(self, txn_id: str, action: str) -> tuple[bool, str]:
        """Record the action. Returns (executed_now, key); False if already executed."""
        key = idempotency_key(txn_id, action)
        try:
            self._db.put_item(
                TableName=self._actions,
                Item={"idempotency_key": {"S": key}, "txn_id": {"S": txn_id},
                      "action": {"S": action}, "at": {"S": _now()}},
                # The write and the "already done?" check are one atomic operation, so
                # two concurrent retries can't both win.
                ConditionExpression="attribute_not_exists(idempotency_key)",
            )
        except Exception as exc:  # noqa: BLE001
            if _is_conditional_failure(exc):
                return False, key
            raise
        return True, key

    def escalate(self, txn_id: str, category: str, reasons: list[str], payload: dict) -> None:
        # An unconditional put, matching SQLite's INSERT OR REPLACE: a re-triage overwrites the case.
        self._db.put_item(
            TableName=self._escalations,
            Item={"txn_id": {"S": txn_id}, "category": {"S": category},
                  "reasons": {"S": json.dumps(reasons)}, "payload": {"S": json.dumps(payload, default=str)},
                  "status": {"S": "OPEN"}, "at": {"S": _now()}},
        )

    def open_escalations(self, limit: int = 100) -> list[dict]:
        # Newest first through the by_status index (status, at), so no table scan.
        resp = self._db.query(
            TableName=self._escalations,
            IndexName="by_status",
            KeyConditionExpression="#s = :open",
            ExpressionAttributeNames={"#s": "status"},  # "status" is a DynamoDB reserved word
            ExpressionAttributeValues={":open": {"S": "OPEN"}},
            ScanIndexForward=False,
            Limit=limit,
        )
        return [{"txn_id": i["txn_id"]["S"], "category": i["category"]["S"],
                 "reasons": json.loads(i["reasons"]["S"]), "at": i["at"]["S"]} for i in resp.get("Items", [])]

    def counts(self) -> dict:
        # A full count is a scan: fine for a demo, wrong at scale. Phase 4's metrics replace it.
        return {"auto_resolved": self._count(self._actions), "escalated": self._count(self._escalations)}

    def _count(self, table: str) -> int:
        total, start = 0, None
        while True:
            kwargs = {"TableName": table, "Select": "COUNT"}
            if start:
                kwargs["ExclusiveStartKey"] = start
            resp = self._db.scan(**kwargs)
            total += resp["Count"]
            start = resp.get("LastEvaluatedKey")
            if not start:
                return total


class DynamoHistory:
    """Previously seen transactions, for duplicate checks. Supports what the pipeline
    uses: history.get(txn_id) and history[txn_id] = txn."""

    def __init__(self, client: Any, table: str):
        self._db = client
        self._table = table

    @classmethod
    def from_env(cls) -> "DynamoHistory":
        table = _env("TRIAGE_HISTORY_TABLE")
        return cls(_client(), table)

    def get(self, txn_id: str, default: Transaction | None = None) -> Transaction | None:
        # Strongly consistent: a duplicate can arrive seconds after its original.
        resp = self._db.get_item(TableName=self._table, Key={"txn_id": {"S": txn_id}}, ConsistentRead=True)
        item = resp.get("Item")
        if item is None:
            return default
        # Re-validated on the way out, so a bad row fails as a ValidationError
        # (and the validate step escalates) instead of reaching the rules half-formed.
        return Transaction.from_dict(json.loads(item["txn"]["S"]))

    def __setitem__(self, txn_id: str, txn: Transaction) -> None:
        expires = int((datetime.now(timezone.utc) + HISTORY_TTL).timestamp())
        self._db.put_item(
            TableName=self._table,
            Item={"txn_id": {"S": txn_id}, "txn": {"S": json.dumps(txn.to_dict())},
                  "expires_at": {"N": str(expires)}},
        )


def _env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"STORE=dynamodb needs {name} set to a table name")
    return value


def _client():
    try:
        import boto3
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise RuntimeError("install boto3 to use STORE=dynamodb") from exc
    return boto3.client("dynamodb", region_name=os.getenv("AWS_REGION", "us-east-1"))
