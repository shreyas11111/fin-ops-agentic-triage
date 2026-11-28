"""Domain models with explicit validation.

Every LLM output is parsed into these types and validated in code. Anything
that fails validation is treated as "escalate", never as "auto-resolve".
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


class ValidationError(ValueError):
    """Raised when input or model output does not match the contract."""


class Category(str, Enum):
    DUPLICATE_DISBURSEMENT = "DUPLICATE_DISBURSEMENT"
    ACH_RETURN = "ACH_RETURN"
    AMOUNT_MISMATCH = "AMOUNT_MISMATCH"
    NAME_MISMATCH = "NAME_MISMATCH"
    LARGE_WITHDRAWAL = "LARGE_WITHDRAWAL"
    UNKNOWN = "UNKNOWN"


class Action(str, Enum):
    CANCEL_DUPLICATE = "CANCEL_DUPLICATE"
    SCHEDULE_ACH_RETRY = "SCHEDULE_ACH_RETRY"
    ADJUST_SETTLEMENT = "ADJUST_SETTLEMENT"
    ESCALATE = "ESCALATE"


class Route(str, Enum):
    AUTO_RESOLVE = "AUTO_RESOLVE"
    ESCALATE = "ESCALATE"
    PENDING_APPROVAL = "PENDING_APPROVAL"  # eligible, but the release stage requires a person to approve


TXN_TYPES = {"DISBURSEMENT", "ACH_DEPOSIT", "TRANSFER", "WITHDRAWAL", "SETTLEMENT"}


def _require(d: dict, key: str) -> Any:
    if key not in d or d[key] in (None, ""):
        raise ValidationError(f"missing required field: {key}")
    return d[key]


def _finite_float(value: Any, key: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{key} must be a number") from exc
    # float() accepts "nan" and "inf". NaN makes every comparison false, so
    # `amount > limit` would be False and a NaN amount would pass the limit check.
    if not math.isfinite(number):
        raise ValidationError(f"{key} must be a finite number")
    return number


def _optional_float(d: dict, key: str) -> float | None:
    value = d.get(key)
    if value is None:
        return None
    return _finite_float(value, key)


def _utc_timestamp(value: Any, key: str) -> str:
    """ISO 8601 with an explicit offset, normalised to UTC. Naive timestamps are rejected
    because comparing them with aware ones raises, and guessing their zone could make a
    duplicate look inside (or outside) its time window."""
    try:
        ts = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValidationError(f"{key} must be an ISO 8601 timestamp") from exc
    if ts.tzinfo is None:
        raise ValidationError(f"{key} must include a timezone offset, for example Z")
    return ts.astimezone(timezone.utc).isoformat()


def _txn_ids(value: Any) -> tuple[str, ...]:
    if value in (None, ""):
        return ()
    # A bare string is iterable, so tuple("D-100") would silently become ('D', '-', ...).
    if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) and v for v in value):
        raise ValidationError("related_txn_ids must be a list of transaction IDs")
    return tuple(value)


@dataclass(frozen=True)
class Transaction:
    txn_id: str
    account_id: str
    txn_type: str
    amount: float
    currency: str
    payee_name: str
    account_holder_name: str
    created_at: str
    exception_note: str = ""
    ach_return_code: str | None = None
    instructed_amount: float | None = None
    settled_amount: float | None = None
    related_txn_ids: tuple[str, ...] = ()

    @staticmethod
    def from_dict(d: dict) -> "Transaction":
        txn_type = str(_require(d, "txn_type")).upper()
        if txn_type not in TXN_TYPES:
            raise ValidationError(f"unknown txn_type: {txn_type}")
        amount = _finite_float(_require(d, "amount"), "amount")
        if amount <= 0:
            raise ValidationError("amount must be positive")
        currency = str(_require(d, "currency")).upper()
        if currency != "USD":
            raise ValidationError("only USD is supported")
        return Transaction(
            txn_id=str(_require(d, "txn_id")),
            account_id=str(_require(d, "account_id")),
            txn_type=txn_type,
            amount=round(amount, 2),
            currency=currency,
            payee_name=str(d.get("payee_name", "")).strip(),
            account_holder_name=str(d.get("account_holder_name", "")).strip(),
            created_at=_utc_timestamp(_require(d, "created_at"), "created_at"),
            exception_note=str(d.get("exception_note", "")),
            ach_return_code=(str(d["ach_return_code"]).upper() if d.get("ach_return_code") else None),
            instructed_amount=_optional_float(d, "instructed_amount"),
            settled_amount=_optional_float(d, "settled_amount"),
            related_txn_ids=_txn_ids(d.get("related_txn_ids")),
        )

    def to_dict(self) -> dict:
        out = asdict(self)
        out["related_txn_ids"] = list(self.related_txn_ids)
        return out


@dataclass(frozen=True)
class Classification:
    category: Category
    confidence: float
    rationale: str

    @staticmethod
    def parse(raw: dict) -> "Classification":
        try:
            category = Category(str(raw["category"]).upper())
        except (KeyError, ValueError) as exc:
            raise ValidationError(f"invalid category in model output: {raw.get('category')!r}") from exc
        try:
            confidence = float(raw["confidence"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValidationError("confidence must be a number") from exc
        if not 0.0 <= confidence <= 1.0:
            raise ValidationError("confidence must be between 0 and 1")
        return Classification(category, confidence, str(raw.get("rationale", ""))[:1000])


@dataclass(frozen=True)
class Proposal:
    action: Action
    rationale: str
    citations: tuple[str, ...]

    @staticmethod
    def parse(raw: dict, known_chunk_ids: set[str]) -> "Proposal":
        try:
            action = Action(str(raw["action"]).upper())
        except (KeyError, ValueError) as exc:
            raise ValidationError(f"invalid action in model output: {raw.get('action')!r}") from exc
        citations = tuple(str(c) for c in raw.get("citations", []) or [])
        unknown = [c for c in citations if c not in known_chunk_ids]
        if unknown:
            # A citation the model invented is a failure, not something to ignore.
            raise ValidationError(f"model cited unknown policy sections: {unknown}")
        return Proposal(action, str(raw.get("rationale", ""))[:2000], citations)


@dataclass(frozen=True)
class CheckResult:
    passed: bool
    findings: tuple[str, ...]
    allowed_actions: frozenset[Action]


@dataclass(frozen=True)
class Decision:
    route: Route
    action: Action
    reasons: tuple[str, ...]


@dataclass
class TriageResult:
    txn_id: str
    classification: Classification
    checks: CheckResult
    proposal: Proposal
    decision: Decision
    executed: bool
    idempotency_key: str | None
    latency_ms: float
    input_tokens: int = 0
    output_tokens: int = 0
    errors: list[str] = field(default_factory=list)
    trace: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "txn_id": self.txn_id,
            "category": self.classification.category.value,
            "confidence": self.classification.confidence,
            "classification_rationale": self.classification.rationale,
            "checks_passed": self.checks.passed,
            "findings": list(self.checks.findings),
            "allowed_actions": sorted(a.value for a in self.checks.allowed_actions),
            "proposed_action": self.proposal.action.value,
            "proposal_rationale": self.proposal.rationale,
            "citations": list(self.proposal.citations),
            "route": self.decision.route.value,
            "final_action": self.decision.action.value,
            "decision_reasons": list(self.decision.reasons),
            "executed": self.executed,
            "idempotency_key": self.idempotency_key,
            "latency_ms": round(self.latency_ms, 2),
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "errors": self.errors,
            "trace": self.trace,
        }
