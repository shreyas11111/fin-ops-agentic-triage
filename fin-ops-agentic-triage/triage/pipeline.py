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


class TriagePipeline:
    def __init__(self, provider: LLMProvider | None = None, store: Store | None = None,
                 policy_dir: str | Path = POLICY_DIR):
        self.deps = steps.Deps(provider or make_provider(), PolicyRetriever(policy_dir), store or Store())
        self.history: dict[str, Transaction] = {}

    def observe(self, txn: Transaction) -> None:
        """Record a transaction as history (used for duplicate checks)."""
        self.history[txn.txn_id] = txn

    def initial_state(self, txn: Transaction) -> dict:
        return {"txn": txn, "history": self.history, "usage": Usage(), "errors": [], "trace": []}

    def run(self, txn: Transaction) -> TriageResult:
        start = time.perf_counter()
        state = self.initial_state(txn)
        for step in (steps.intake, steps.validate, steps.retrieve, steps.resolve, steps.gate):
            state.update(step(state, self.deps))
        nxt = steps.act if steps.route_after_gate(state) == "act" else steps.escalate
        state.update(nxt(state, self.deps))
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
