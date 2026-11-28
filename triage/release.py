"""Release controls: how much the system may do on its own, changed at runtime, no deploy.

Three stages, in the order a client would turn automation on:
- READ_ONLY:       nothing executes. Every case goes to a person, with the recommendation.
- HUMAN_APPROVED:  cases that pass every check wait for one-click approval, which then
                   executes idempotently. Everything else escalates as usual.
- LIMITED_AUTO:    cases that pass every check execute automatically (the original behaviour).
Plus a per-category allow list, so one category can be automated while the rest are not.

The stage only ever removes automation: it is applied inside the policy gate after every
other check, so no stage can make an ineligible case eligible.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from enum import Enum

from .models import Category
from .telemetry import emit


class Stage(str, Enum):
    READ_ONLY = "READ_ONLY"
    HUMAN_APPROVED = "HUMAN_APPROVED"
    LIMITED_AUTO = "LIMITED_AUTO"


AUTOMATABLE = ("ACH_RETURN", "AMOUNT_MISMATCH", "DUPLICATE_DISBURSEMENT")  # categories with an automated action


@dataclass(frozen=True)
class ReleaseControls:
    stage: Stage = Stage.LIMITED_AUTO
    auto_categories: frozenset[str] | None = None  # None: every automatable category

    @staticmethod
    def parse(stage: str, auto_categories=None) -> "ReleaseControls":
        try:
            parsed = Stage(str(stage).upper())
        except ValueError as exc:
            raise ValueError(f"unknown release stage {stage!r}; use one of {[s.value for s in Stage]}") from exc
        if auto_categories is None:
            return ReleaseControls(parsed, None)
        cats = frozenset(str(c).upper() for c in auto_categories)
        unknown = cats - {c.value for c in Category}
        if unknown:
            raise ValueError(f"unknown categories: {sorted(unknown)}")
        return ReleaseControls(parsed, cats)

    def allows(self, category: Category) -> bool:
        return self.auto_categories is None or category.value in self.auto_categories

    def to_dict(self) -> dict:
        return {"stage": self.stage.value,
                "auto_categories": None if self.auto_categories is None else sorted(self.auto_categories)}


def from_env() -> ReleaseControls:
    cats = os.getenv("AUTO_CATEGORIES")
    return ReleaseControls.parse(os.getenv("RELEASE_STAGE", "LIMITED_AUTO"),
                                 [c for c in cats.split(",") if c.strip()] if cats else None)


class ControlsSource:
    """Current controls, read on every triage so a change applies to the next transaction.

    Stored in the SQLite settings table when the store has one (survives restarts);
    otherwise fixed from the environment, and changing them at runtime is refused.
    """

    KEY = "release_controls"

    def __init__(self, store):
        self._store = store
        self._default = from_env()
        self.persistent = hasattr(store, "get_setting")

    def get(self) -> ReleaseControls:
        if not self.persistent:
            return self._default
        raw = self._store.get_setting(self.KEY)
        if raw is None:
            return self._default
        data = json.loads(raw)
        return ReleaseControls.parse(data["stage"], data.get("auto_categories"))

    def set(self, controls: ReleaseControls, changed_by: str = "unknown") -> ReleaseControls:
        if not self.persistent:
            raise RuntimeError("this store can't hold runtime settings; set RELEASE_STAGE and restart")
        self._store.set_setting(self.KEY, json.dumps(controls.to_dict()))
        emit("release_controls_changed", changed_by=changed_by, **controls.to_dict())  # the audit trail
        return controls


class ApprovalError(Exception):
    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


def approve(store, txn_id: str, approver: str, controls: ReleaseControls) -> dict:
    """Execute a pending action once. Safe to click twice: the second click reports the
    first click's outcome and executes nothing."""
    if controls.stage == Stage.READ_ONLY:
        # READ_ONLY is the kill switch: it stops approvals too, not just new automation.
        raise ApprovalError("automation is paused (READ_ONLY); nothing can be executed", 409)
    row = store.get_approval(txn_id)
    if row is None:
        raise ApprovalError(f"no approval request for {txn_id}", 404)
    if row["status"] == "PENDING" and store.decide_approval(txn_id, "APPROVED", approver):
        executed, key = store.execute_once(txn_id, row["action"])
        emit("approved", txn_id=txn_id, action=row["action"], approver=approver, executed=executed)
        return {"txn_id": txn_id, "status": "APPROVED", "action": row["action"], "executed": executed,
                "idempotency_key": key}
    row = store.get_approval(txn_id)  # someone else decided first (or it was already decided)
    return {"txn_id": txn_id, "status": row["status"], "action": row["action"], "executed": False,
            "decided_by": row["decided_by"]}


def reject(store, txn_id: str, approver: str, note: str = "") -> dict:
    """Reject a pending action: nothing executes, and the case joins the analyst queue."""
    row = store.get_approval(txn_id)
    if row is None:
        raise ApprovalError(f"no approval request for {txn_id}", 404)
    if row["status"] != "PENDING" or not store.decide_approval(txn_id, "REJECTED", approver):
        row = store.get_approval(txn_id)
        return {"txn_id": txn_id, "status": row["status"], "executed": False, "decided_by": row["decided_by"]}
    payload = json.loads(row["payload"])
    reasons = [f"approver {approver} rejected the proposed {row['action']}" + (f": {note}" if note else "")]
    store.escalate(txn_id, payload["classification"]["category"], reasons, payload)
    emit("rejected", txn_id=txn_id, action=row["action"], approver=approver)
    return {"txn_id": txn_id, "status": "REJECTED", "executed": False}
