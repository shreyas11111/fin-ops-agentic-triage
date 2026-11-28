"""Local sequential runner: same steps and routing as the LangGraph graph."""
from __future__ import annotations

import time
from pathlib import Path

from . import steps
from .llm import LLMProvider, make_provider
from .models import TriageResult, Transaction
from .retrieval import PolicyRetriever
from .store import Store
from .telemetry import Usage

POLICY_DIR = Path(__file__).resolve().parent.parent / "policies"
FINAL_STEPS = {"act": steps.act, "escalate": steps.escalate, "recommend": steps.recommend,
               "await_approval": steps.await_approval}


class TriagePipeline:
    def __init__(self, provider: LLMProvider | None = None, store: Store | None = None,
                 policy_dir: str | Path = POLICY_DIR, history=None, controls=None):
        # controls: a callable returning the current ReleaseControls (None: LIMITED_AUTO).
        self.deps = steps.Deps(provider or make_provider(), PolicyRetriever(policy_dir), store or Store(), controls)
        # Anything with .get(txn_id) and item assignment: a dict in-process, or
        # DynamoHistory when the runtime has no memory between sessions.
        self.history = {} if history is None else history

    def observe(self, txn: Transaction) -> None:
        """Record a transaction as history (used for duplicate checks)."""
        self.history[txn.txn_id] = txn

    def initial_state(self, txn: Transaction, dry_run: bool = False) -> dict:
        return {"txn": txn, "history": self.history, "usage": Usage(), "errors": [], "trace": [],
                "dry_run": dry_run}

    def run(self, txn: Transaction, dry_run: bool = False) -> TriageResult:
        start = time.perf_counter()
        state = self.initial_state(txn, dry_run)
        for step in (steps.intake, steps.validate, steps.retrieve, steps.resolve, steps.gate):
            state.update(step(state, self.deps))
        state.update(FINAL_STEPS[steps.route_after_gate(state)](state, self.deps))
        if not dry_run:  # a dry run must leave no trace, including in duplicate-check history
            self.observe(txn)
        return to_result(state, (time.perf_counter() - start) * 1000)


def to_result(state: dict, latency_ms: float) -> TriageResult:
    return TriageResult(
        txn_id=state["txn"].txn_id,
        classification=state["classification"],
        checks=state["checks"],
        proposal=state["proposal"],
        decision=state["decision"],
        executed=state["executed"],
        idempotency_key=state["idempotency_key"],
        latency_ms=latency_ms,
        input_tokens=state["usage"].input_tokens,
        output_tokens=state["usage"].output_tokens,
        errors=list(state["errors"]),
        trace=list(state["trace"]),
    )
