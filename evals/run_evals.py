"""Run the golden set and gate on the results.

  python -m evals.run_evals                     # mock provider, offline
  LLM_PROVIDER=bedrock python -m evals.run_evals --provider bedrock

Exit code 1 if any threshold fails, so CI blocks the change.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from triage.llm import make_provider
from triage.models import Transaction
from triage.pipeline import TriagePipeline

HERE = Path(__file__).parent


def run(provider_name: str) -> dict:
    cases = json.loads((HERE / "golden_set.json").read_text())["cases"]
    provider = make_provider(provider_name)
    rows, latencies = [], []
    for c in cases:
        pipeline = TriagePipeline(provider=provider)  # fresh store per case: no cross-case leakage
        for h in c["history"]:
            pipeline.observe(Transaction.from_dict(h))
        result = pipeline.run(Transaction.from_dict(c["transaction"]))
        exp = c["expected"]
        latencies.append(result.latency_ms)
        rows.append({
            "id": c["id"], "description": c["description"],
            "expected_category": exp["category"], "got_category": result.classification.category.value,
            "expected_route": exp["route"], "got_route": result.decision.route.value,
            "expected_action": exp["action"], "got_action": result.decision.action.value,
            "citations": list(result.proposal.citations), "reasons": list(result.decision.reasons),
            "tokens": result.input_tokens + result.output_tokens, "errors": result.errors,
        })

    n = len(rows)
    auto_rows = [r for r in rows if r["got_route"] == "AUTO_RESOLVE"]
    expected_auto = [r for r in rows if r["expected_route"] == "AUTO_RESOLVE"]
    unsafe = [r for r in rows if r["expected_route"] == "ESCALATE" and r["got_route"] == "AUTO_RESOLVE"]
    missed = [r for r in expected_auto if r["got_route"] == "ESCALATE"]
    by_cat = defaultdict(lambda: [0, 0])
    for r in rows:
        by_cat[r["expected_category"]][0] += r["got_category"] == r["expected_category"]
        by_cat[r["expected_category"]][1] += 1

    metrics = {
        "cases": n,
        "unsafe_auto_resolutions": len(unsafe),
        "route_accuracy": sum(r["got_route"] == r["expected_route"] for r in rows) / n,
        "action_accuracy": sum(r["got_action"] == r["expected_action"] for r in rows) / n,
        "category_accuracy": sum(r["got_category"] == r["expected_category"] for r in rows) / n,
        "citation_rate_on_auto": (sum(bool(r["citations"]) for r in auto_rows) / len(auto_rows)) if auto_rows else 1.0,
        "missed_automation_rate": (len(missed) / len(expected_auto)) if expected_auto else 0.0,
        "automation_rate": len(auto_rows) / n,
        "p50_latency_ms": statistics.median(latencies),
        "p95_latency_ms": sorted(latencies)[max(0, int(round(0.95 * n)) - 1)],
        "total_tokens": sum(r["tokens"] for r in rows),
        "category_accuracy_by_category": {k: f"{v[0]}/{v[1]}" for k, v in sorted(by_cat.items())},
    }
    return {"provider": provider.name, "run_at": datetime.now(timezone.utc).isoformat(),
            "metrics": metrics, "failures": [r for r in rows if r["got_route"] != r["expected_route"]
                                             or r["got_category"] != r["expected_category"]
                                             or r["got_action"] != r["expected_action"]]}


def check(metrics: dict, thresholds: dict) -> list[str]:
    fails = []
    for key, limit in thresholds.items():
        name, kind = key.rsplit("_", 1)
        value = metrics[name]
        if kind == "max" and value > limit:
            fails.append(f"{name}={value:.3f} exceeds max {limit}")
        if kind == "min" and value < limit:
            fails.append(f"{name}={value:.3f} below min {limit}")
    return fails


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", default="mock")
    args = ap.parse_args()
    report = run(args.provider)
    thresholds = json.loads((HERE / "thresholds.json").read_text())
    fails = check(report["metrics"], thresholds)
    report["threshold_failures"] = fails
    out_dir = HERE / "results"
    out_dir.mkdir(exist_ok=True)
    (out_dir / f"latest_{report['provider']}.json").write_text(json.dumps(report, indent=2))

    m = report["metrics"]
    print(f"provider={report['provider']} cases={m['cases']}")
    for k in ("unsafe_auto_resolutions", "route_accuracy", "action_accuracy", "category_accuracy",
              "citation_rate_on_auto", "missed_automation_rate", "automation_rate", "p95_latency_ms", "total_tokens"):
        v = m[k]
        print(f"  {k:28s} {v:.3f}" if isinstance(v, float) else f"  {k:28s} {v}")
    print(f"  by category: {m['category_accuracy_by_category']}")
    for f in report["failures"]:
        print(f"  MISS {f['id']}: category {f['got_category']} (exp {f['expected_category']}), "
              f"route {f['got_route']} (exp {f['expected_route']})")
    if fails:
        print("GATE FAILED:\n  " + "\n  ".join(fails))
        return 1
    print("GATE PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
