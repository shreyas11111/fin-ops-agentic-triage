"""Structured logging, timing, cost estimation and metrics.

Metrics are written as CloudWatch embedded metric format (EMF): one JSON object per
line, metric values as top-level members, described by an "_aws" block. Locally they go
to a file and feed the demo dashboard (triage/observability.py). In AWS the same lines
written to stdout become CloudWatch metrics with no agent and no extra API calls.
Format checked against the EMF specification (CloudWatch_Embedded_Metric_Format_Specification).
"""
from __future__ import annotations

import json
import logging
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import config

log = logging.getLogger("triage")
NAMESPACE = "FinOpsTriage"
STEPS = ("intake", "validate", "retrieve", "resolve", "gate")


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(self.input_tokens + other.input_tokens, self.output_tokens + other.output_tokens)

    @property
    def est_cost_usd(self) -> float:
        return (self.input_tokens / 1000) * config.PRICE_INPUT_PER_1K + (self.output_tokens / 1000) * config.PRICE_OUTPUT_PER_1K


def configure_logging(level: int = logging.INFO) -> None:
    """Send triage events to stderr as JSON lines. Without this the INFO events were
    silently dropped, because Python's root logger defaults to WARNING. Idempotent."""
    if any(getattr(h, "_triage", False) for h in log.handlers):
        return
    handler = logging.StreamHandler(sys.stderr)  # stdout carries the MCP protocol, so never stdout
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler._triage = True  # type: ignore[attr-defined]
    log.addHandler(handler)
    log.setLevel(level)
    log.propagate = False


def emit(event: str, **fields) -> None:
    log.info(json.dumps({"event": event, **fields}, default=str))


@contextmanager
def timed(trace: list[dict], step: str):
    start = time.perf_counter()
    entry = {"step": step}
    try:
        yield entry
    finally:
        entry["ms"] = round((time.perf_counter() - start) * 1000, 3)
        trace.append(entry)


def emf(metrics: dict[str, tuple[float, str]], dimensions: dict[str, str], properties: dict | None = None,
        timestamp_ms: int | None = None) -> dict:
    """One EMF document. metrics maps name -> (value, unit); dimension values must be strings.

    Two dimension sets: none (service-wide totals) and by the given dimensions, so a
    dashboard can show both the total and the breakdown from the same line.
    """
    keys = list(dimensions)
    doc = {
        "_aws": {
            "Timestamp": timestamp_ms if timestamp_ms is not None else int(time.time() * 1000),
            "CloudWatchMetrics": [{
                "Namespace": NAMESPACE,
                "Dimensions": [[], keys] if keys else [[]],
                "Metrics": [{"Name": name, "Unit": unit} for name, (_, unit) in metrics.items()],
            }],
        },
        **{k: str(v) for k, v in dimensions.items()},
        **{name: value for name, (value, _) in metrics.items()},
    }
    if properties:
        # Properties travel with the metrics for log queries but don't become metrics.
        doc.update({k: v for k, v in properties.items() if k not in doc})
    return doc


def error_kinds(errors: list[str]) -> tuple[int, int]:
    """(invalid model outputs, other model errors), from the step error strings."""
    invalid = sum(1 for e in errors if ": invalid output:" in e)
    model = sum(1 for e in errors if ": model error:" in e)
    return invalid, model


def triage_metrics(result, stage: str = "LIMITED_AUTO") -> dict:
    """The EMF document for one triaged transaction."""
    route = result.decision.route.value
    invalid, model_errors = error_kinds(result.errors)
    usage = Usage(result.input_tokens, result.output_tokens)
    steps = {e["step"]: e.get("ms", 0.0) for e in result.trace}
    metrics = {
        "Transactions": (1, "Count"),
        "AutoResolved": (1 if route == "AUTO_RESOLVE" else 0, "Count"),
        "Escalated": (1 if route == "ESCALATE" else 0, "Count"),
        "PendingApproval": (1 if route == "PENDING_APPROVAL" else 0, "Count"),
        "InvalidModelOutputs": (invalid, "Count"),
        "ModelErrors": (model_errors, "Count"),
        "Latency": (round(result.latency_ms, 3), "Milliseconds"),
        "InputTokens": (result.input_tokens, "Count"),
        "OutputTokens": (result.output_tokens, "Count"),
        "EstimatedCostUSD": (round(usage.est_cost_usd, 6), "None"),
        **{f"{s.capitalize()}Latency": (round(steps.get(s, 0.0), 3), "Milliseconds") for s in STEPS},
    }
    return emf(metrics, {"Category": result.classification.category.value, "Route": route},
               {"txn_id": result.txn_id, "final_action": result.decision.action.value,
                "executed": result.executed, "decision_reasons": list(result.decision.reasons),
                "findings": list(result.checks.findings), "release_stage": stage, "event": "triage"})


class MetricsSink:
    """Appends EMF lines to a file. A metrics failure must never fail a triage, so
    write errors are logged and swallowed."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def write(self, doc: dict) -> None:
        try:
            line = json.dumps(doc, default=str)
            with self._lock, self.path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except Exception as exc:  # noqa: BLE001
            emit("metrics_write_failed", error=str(exc))
