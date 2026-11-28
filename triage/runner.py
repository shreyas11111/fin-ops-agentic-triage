"""Choose the orchestrator once, in one place, for every entry point (HTTP, AgentCore, MCP).

ORCHESTRATOR=langgraph (default) runs the LangGraph graph; ORCHESTRATOR=local runs the
sequential runner, which needs no optional packages. Both execute the same step functions
and are checked against each other by tests/test_parity.py.
"""
from __future__ import annotations

import os
from typing import Callable

from .models import TriageResult, Transaction
from .pipeline import TriagePipeline

Runner = Callable[..., TriageResult]  # (txn, dry_run=False) -> TriageResult


def make_runner(pipeline: TriagePipeline, orchestrator: str | None = None,
                on_result: Callable[[TriageResult, bool], None] | None = None) -> Runner:
    """on_result(result, dry_run) is called after every run, whichever orchestrator ran it.
    The entry points use it to record metrics in exactly one place."""
    orchestrator = (orchestrator or os.getenv("ORCHESTRATOR", "langgraph")).lower()
    if orchestrator == "local":
        base = pipeline.run
    elif orchestrator == "langgraph":
        # Imported here so the local runner never needs langgraph. A missing package fails
        # at startup, loudly, rather than silently falling back to a different orchestrator.
        from .graph import build_graph, run_with_graph
        graph = build_graph(pipeline)

        def base(txn: Transaction, dry_run: bool = False) -> TriageResult:
            return run_with_graph(pipeline, graph, txn, dry_run)
    else:
        raise ValueError(f"unknown ORCHESTRATOR: {orchestrator!r} (use 'langgraph' or 'local')")
    if on_result is None:
        return base

    def run(txn: Transaction, dry_run: bool = False) -> TriageResult:
        result = base(txn, dry_run=dry_run)
        on_result(result, dry_run)
        return result
    return run
