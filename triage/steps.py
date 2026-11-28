"""Workflow steps. Each takes the current state and returns an update.

The same functions run in two places: the local sequential runner (tests, evals,
CI) and the LangGraph graph (graph.py). One implementation, two orchestrators.
"""
from __future__ import annotations

from dataclasses import dataclass

from . import policy_gate, rules
from .llm import LLMProvider
from .models import (Action, Category, CheckResult, Classification, Decision, Proposal,
                     Route)
from .retrieval import PolicyRetriever
from .store import Store
from .telemetry import Usage, emit, timed

CATEGORY_QUERY = {
    Category.DUPLICATE_DISBURSEMENT: "duplicate disbursement cancel original payee amount",
    Category.ACH_RETURN: "ach return retry insufficient uncollected funds",
    Category.AMOUNT_MISMATCH: "settlement amount mismatch tolerance adjust",
    Category.NAME_MISMATCH: "payee name mismatch fraud transfer",
    Category.LARGE_WITHDRAWAL: "large withdrawal review threshold",
    Category.UNKNOWN: "escalate operations analyst",
}


def _kind(exc: Exception) -> str:
    """Label a model-step failure for metrics: bad output (parsing or validation, which
    raise ValueError, KeyError or TypeError) versus the call itself failing (throttling,
    access denied, network). Both escalate; they're counted apart because they have
    different fixes (prompt or model versus quota or permissions)."""
    return "invalid output" if isinstance(exc, (ValueError, KeyError, TypeError)) else "model error"


@dataclass
class Deps:
    provider: LLMProvider
    retriever: PolicyRetriever
    store: Store


def intake(state: dict, deps: Deps) -> dict:
    txn, trace = state["txn"], state["trace"]
    with timed(trace, "intake") as t:
        try:
            raw, usage = deps.provider.classify(txn)
            classification = Classification.parse(raw)
        # Any failure in or around the model call (invalid output, throttling that outlived
        # its retries, access denied, network) fails toward a human, never toward automation.
        except Exception as exc:  # noqa: BLE001
            classification = Classification(Category.UNKNOWN, 0.0, "intake output invalid")
            usage, errors = Usage(), [f"intake: {_kind(exc)}: {exc}"]
        else:
            errors = []
        t["category"] = classification.category.value
    return {"classification": classification, "usage": state["usage"] + usage,
            "errors": state["errors"] + errors}


def validate(state: dict, deps: Deps) -> dict:
    errors = []
    with timed(state["trace"], "validate") as t:
        try:
            checks = rules.check(state["txn"], state["classification"].category, state["history"])
        except Exception as exc:  # noqa: BLE001
            # A rule that can't be evaluated is a missing check, and missing checks escalate.
            checks = CheckResult(False, (f"rule checks could not run: {exc}",), frozenset({Action.ESCALATE}))
            errors = [f"validate: {exc}"]
        t["passed"] = checks.passed
    return {"checks": checks, "errors": state["errors"] + errors}


def retrieve(state: dict, deps: Deps) -> dict:
    txn, category = state["txn"], state["classification"].category
    query = " ".join([CATEGORY_QUERY[category], txn.ach_return_code or ""])
    with timed(state["trace"], "retrieve") as t:
        chunks = deps.retriever.retrieve(query, k=3)
        t["chunks"] = [c.chunk_id for c in chunks]
    return {"chunks": chunks}


def resolve(state: dict, deps: Deps) -> dict:
    checks: CheckResult = state["checks"]
    chunks = state["chunks"]
    with timed(state["trace"], "resolve") as t:
        try:
            raw, usage = deps.provider.propose(
                state["txn"], state["classification"].category, list(checks.findings),
                sorted(a.value for a in checks.allowed_actions), chunks)
            proposal = Proposal.parse(raw, known_chunk_ids={c.chunk_id for c in chunks})
        # Any failure in or around the model call (invalid output, throttling that outlived
        # its retries, access denied, network) fails toward a human, never toward automation.
        except Exception as exc:  # noqa: BLE001
            proposal = Proposal(Action.ESCALATE, "resolution output invalid", ())
            usage, errors = Usage(), [f"resolve: {_kind(exc)}: {exc}"]
        else:
            errors = []
        t["action"] = proposal.action.value
    return {"proposal": proposal, "usage": state["usage"] + usage,
            "errors": state["errors"] + errors}


def gate(state: dict, deps: Deps) -> dict:
    with timed(state["trace"], "gate") as t:
        decision: Decision = policy_gate.decide(state["txn"], state["classification"], state["checks"], state["proposal"])
        t["route"] = decision.route.value
    return {"decision": decision}


def route_after_gate(state: dict) -> str:
    # The next step is chosen by code from the gate's decision and the caller's mode, never by the model.
    if state.get("dry_run"):
        return "recommend"
    return "act" if state["decision"].route == Route.AUTO_RESOLVE else "escalate"


def recommend(state: dict, deps: Deps) -> dict:
    """Dry run: report what would happen and write nothing (no action, no queue entry)."""
    with timed(state["trace"], "recommend") as t:
        t["would"] = route_after_gate({**state, "dry_run": False})
    return {"executed": False, "idempotency_key": None}


def act(state: dict, deps: Deps) -> dict:
    txn, decision = state["txn"], state["decision"]
    with timed(state["trace"], "act") as t:
        executed, key = deps.store.execute_once(txn.txn_id, decision.action.value)
        t["executed"] = executed
    emit("auto_resolved", txn_id=txn.txn_id, action=decision.action.value, executed=executed)
    return {"executed": executed, "idempotency_key": key}


def escalate(state: dict, deps: Deps) -> dict:
    txn, decision = state["txn"], state["decision"]
    with timed(state["trace"], "escalate"):
        payload = {
            "transaction": txn.to_dict(),
            "classification": state["classification"].__dict__ | {"category": state["classification"].category.value},
            "findings": list(state["checks"].findings),
            "agent_rationale": state["proposal"].rationale,
            "citations": list(state["proposal"].citations),
        }
        deps.store.escalate(txn.txn_id, state["classification"].category.value, list(decision.reasons), payload)
    emit("escalated", txn_id=txn.txn_id, reasons=list(decision.reasons))
    return {"executed": False, "idempotency_key": None}
