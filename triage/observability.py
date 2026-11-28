"""Dashboards and alarms computed from the EMF metric lines.

This is the local stand-in for CloudWatch: the same EMF lines, read back and aggregated.
The executive view answers "is it worth it?", the engineering view "is it healthy?".
Alarms follow CloudWatch's states (OK, ALARM, INSUFFICIENT_DATA) and are evaluated over
the most recent window of transactions, so a fault shows up quickly and clears once fixed.
"""
from __future__ import annotations

import json
import os
import re
from collections import Counter
from pathlib import Path

from .telemetry import STEPS

# Stated as an assumption on the dashboard, never presented as measured.
MINUTES_PER_MANUAL_CASE = float(os.getenv("MINUTES_PER_MANUAL_CASE", "12"))

ALARM_WINDOW = int(os.getenv("ALARM_WINDOW", "50"))   # most recent transactions
ALARM_MIN_DATAPOINTS = 10                            # fewer than this: INSUFFICIENT_DATA
ALARMS = {
    # name: (metric, threshold, comparison, description)
    "invalid-output-rate": ("invalid_output_rate", float(os.getenv("ALARM_INVALID_OUTPUT_RATE", "0.05")), ">",
                            "Share of transactions where a model output failed validation"),
    "model-error-rate": ("model_error_rate", float(os.getenv("ALARM_MODEL_ERROR_RATE", "0.05")), ">",
                         "Share of transactions where a model call failed (throttling, access, network)"),
    "p95-latency": ("p95_latency_ms", float(os.getenv("ALARM_P95_LATENCY_MS", "1500")), ">",
                    "95th percentile end-to-end latency, milliseconds"),
}

# Gate reasons carry numbers ("confidence 0.42 below 0.80"); group them by meaning.
REASON_BUCKETS = (
    ("release stage", "Release controls"),
    ("confidence", "Low classification confidence"),
    ("deterministic checks did not pass", "Rule checks failed"),
    ("not permitted by the rules", "Action not permitted"),
    ("no policy citation", "No policy citation"),
    ("auto-resolution limit", "Above auto-resolution limit"),
    ("resolution agent proposed escalation", "Needs a person (rules allow no automated action)"),
)


def bucket(reason: str) -> str:
    for needle, label in REASON_BUCKETS:
        if needle in reason:
            return label
    return re.sub(r"\d+(\.\d+)?", "#", reason)


def load_events(path: str | Path | None, kind: str = "triage") -> list[dict]:
    """Read EMF lines of one kind. A malformed line is skipped, never fatal: a dashboard
    that crashes on one bad line is worse than one that undercounts by one."""
    if not path or not Path(path).exists():
        return []
    events = []
    with Path(path).open(encoding="utf-8") as fh:
        for line in fh:
            try:
                doc = json.loads(line)
            except ValueError:
                continue
            if doc.get("event") == kind:
                events.append(doc)
    return events


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(p * len(ordered)) - 1))]


def _rates(events: list[dict]) -> dict:
    n = len(events)
    latencies = [e.get("Latency", 0.0) for e in events]
    return {
        "transactions": n,
        "invalid_output_rate": sum(1 for e in events if e.get("InvalidModelOutputs", 0)) / n if n else 0.0,
        "model_error_rate": sum(1 for e in events if e.get("ModelErrors", 0)) / n if n else 0.0,
        "p50_latency_ms": percentile(latencies, 0.50),
        "p95_latency_ms": percentile(latencies, 0.95),
    }


def evaluate_alarms(events: list[dict]) -> list[dict]:
    window = events[-ALARM_WINDOW:]
    rates = _rates(window)
    out = []
    for name, (metric, threshold, comparison, description) in ALARMS.items():
        value = rates[metric]
        if len(window) < ALARM_MIN_DATAPOINTS:
            state = "INSUFFICIENT_DATA"
        else:
            state = "ALARM" if value > threshold else "OK"
        out.append({"name": name, "state": state, "value": round(value, 4), "threshold": threshold,
                    "comparison": comparison, "window": len(window), "description": description})
    return out


def summarize(events: list[dict], store_counts: dict | None = None, outbox: dict | None = None) -> dict:
    """Both dashboards as one JSON document (served at /v1/observability)."""
    n = len(events)
    auto = sum(e.get("AutoResolved", 0) for e in events)
    escalated = sum(e.get("Escalated", 0) for e in events)
    pending = sum(e.get("PendingApproval", 0) for e in events)
    # Each case counts once per distinct reason, so one case with two reasons shows in both rows.
    reasons = Counter(label for e in events if e.get("Route") != "AUTO_RESOLVE"
                      for label in dict.fromkeys(bucket(r) for r in e.get("decision_reasons", [])))
    categories = Counter(e.get("Category", "UNKNOWN") for e in events)
    by_category_route = Counter((e.get("Category", "UNKNOWN"), e.get("Route", "")) for e in events)
    tokens_in = sum(e.get("InputTokens", 0) for e in events)
    tokens_out = sum(e.get("OutputTokens", 0) for e in events)
    rates = _rates(events)
    timeline = [{"t": e["_aws"]["Timestamp"], "latency_ms": e.get("Latency", 0.0), "route": e.get("Route"),
                 "invalid": bool(e.get("InvalidModelOutputs", 0)), "error": bool(e.get("ModelErrors", 0))}
                for e in events[-200:]]
    return {
        "executive": {
            "transactions": n,
            "auto_resolved": auto,
            "escalated": escalated,
            "pending_approval": pending,
            "automation_rate": auto / n if n else 0.0,
            "escalations_by_reason": reasons.most_common(),
            "by_category": [{"category": c, "total": t,
                             "auto": by_category_route[(c, "AUTO_RESOLVE")]} for c, t in categories.most_common()],
            "salesforce_cases": outbox or {},
            "analyst_minutes_saved": auto * MINUTES_PER_MANUAL_CASE,
            "minutes_per_manual_case_assumption": MINUTES_PER_MANUAL_CASE,
        },
        "engineering": {
            **rates,
            "latency_by_step_ms": {s: {"p50": percentile([e.get(f"{s.capitalize()}Latency", 0.0) for e in events], 0.5),
                                       "p95": percentile([e.get(f"{s.capitalize()}Latency", 0.0) for e in events], 0.95)}
                                   for s in STEPS},
            "invalid_outputs": sum(e.get("InvalidModelOutputs", 0) for e in events),
            "model_errors": sum(e.get("ModelErrors", 0) for e in events),
            "input_tokens": tokens_in,
            "output_tokens": tokens_out,
            "estimated_cost_usd": round(sum(e.get("EstimatedCostUSD", 0.0) for e in events), 6),
            "timeline": timeline,
        },
        "alarms": evaluate_alarms(events),
        "store": store_counts or {},
    }
