"""The same workflow as an explicit LangGraph state graph.

Requires: pip install langgraph. Every step and edge is defined in code, so the
path a transaction takes is predictable and inspectable. The LLM works inside
the intake and resolve steps; it never chooses the next step.
"""
from __future__ import annotations

import time
from typing import Any, TypedDict

from . import steps
from .models import TriageResult, Transaction
from .pipeline import TriagePipeline, to_result


class TriageState(TypedDict, total=False):
    txn: Any
    history: Any
    usage: Any
    errors: list
    trace: list
    classification: Any
    checks: Any
    chunks: Any
    proposal: Any
    decision: Any
    executed: bool
    idempotency_key: Any
    dry_run: bool


def _node(fn, deps):
    def run(state):
        update = fn(state, deps)
        update.setdefault("trace", state["trace"])  # carry the step timings forward explicitly
        return update
    return run


def build_graph(pipeline: TriagePipeline):
    try:
        from langgraph.graph import END, START, StateGraph
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise RuntimeError("install langgraph to use the graph orchestrator") from exc

    deps = pipeline.deps
    g = StateGraph(TriageState)
    for name, fn in (("intake", steps.intake), ("validate", steps.validate), ("retrieve", steps.retrieve),
                     ("resolve", steps.resolve), ("gate", steps.gate), ("act", steps.act),
                     ("escalate", steps.escalate), ("recommend", steps.recommend),
                     ("await_approval", steps.await_approval)):
        g.add_node(name, _node(fn, deps))
    g.add_edge(START, "intake")
    g.add_edge("intake", "validate")
    g.add_edge("validate", "retrieve")
    g.add_edge("retrieve", "resolve")
    g.add_edge("resolve", "gate")
    finals = ("act", "escalate", "recommend", "await_approval")
    g.add_conditional_edges("gate", steps.route_after_gate, {f: f for f in finals})
    for final in finals:
        g.add_edge(final, END)
    return g.compile()


def run_with_graph(pipeline: TriagePipeline, graph, txn: Transaction, dry_run: bool = False) -> TriageResult:
    start = time.perf_counter()
    final = graph.invoke(pipeline.initial_state(txn, dry_run))
    if not dry_run:
        pipeline.observe(txn)
    return to_result(final, (time.perf_counter() - start) * 1000)
