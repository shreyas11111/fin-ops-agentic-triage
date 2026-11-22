"""Run the golden set and gate on the results.

  python -m evals.run_evals                     # mock provider, offline
  python -m evals.run_evals --provider bedrock  # BEDROCK_MODEL_ID
  python -m evals.run_evals --provider bedrock --compare   # BEDROCK_MODEL_ID vs BEDROCK_MODEL_ID_B

Exit code 1 if any threshold fails, so CI blocks the change.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from triage.llm import make_provider
from triage.models import Transaction
from triage.pipeline import TriagePipeline

HERE = Path(__file__).parent


README = HERE.parent / "README.md"
COMPARE_START, COMPARE_END = "<!-- compare:start -->", "<!-- compare:end -->"


def run(provider_name: str, model_id: str | None = None) -> dict:
    cases = json.loads((HERE / "golden_set.json").read_text())["cases"]
    provider = make_provider(provider_name, model_id=model_id)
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
            "input_tokens": result.input_tokens, "output_tokens": result.output_tokens,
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
        "input_tokens_per_txn": sum(r["input_tokens"] for r in rows) / n,
        "output_tokens_per_txn": sum(r["output_tokens"] for r in rows) / n,
        "category_accuracy_by_category": {k: f"{v[0]}/{v[1]}" for k, v in sorted(by_cat.items())},
    }
    return {"provider": provider.name, "model_id": getattr(provider, "model_id", None),
            "run_at": datetime.now(timezone.utc).isoformat(),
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


def cost_per_txn(metrics: dict, price_in_per_1k: float | None, price_out_per_1k: float | None) -> float | None:
    """None when prices aren't set: a cost of $0 would look like a real (and wrong) number."""
    if price_in_per_1k is None or price_out_per_1k is None:
        return None
    return (metrics["input_tokens_per_txn"] / 1000) * price_in_per_1k + \
        (metrics["output_tokens_per_txn"] / 1000) * price_out_per_1k


def _env_price(name: str) -> float | None:
    value = os.getenv(name)
    return float(value) if value not in (None, "") else None


def comparison_table(reports: list[dict]) -> str:
    def fmt_cost(c):
        return "not set (PRICE_* vars)" if c is None else f"${c:.5f}"
    rows = [
        ("Unsafe auto-resolutions", lambda r: f"{r['metrics']['unsafe_auto_resolutions']} of {r['metrics']['cases']}"),
        ("Route accuracy", lambda r: f"{r['metrics']['route_accuracy']:.1%}"),
        ("Category accuracy", lambda r: f"{r['metrics']['category_accuracy']:.1%}"),
        ("Action accuracy", lambda r: f"{r['metrics']['action_accuracy']:.1%}"),
        ("p50 latency", lambda r: f"{r['metrics']['p50_latency_ms']:.0f} ms"),
        ("p95 latency", lambda r: f"{r['metrics']['p95_latency_ms']:.0f} ms"),
        ("Tokens per transaction (in / out)",
         lambda r: f"{r['metrics']['input_tokens_per_txn']:.0f} / {r['metrics']['output_tokens_per_txn']:.0f}"),
        ("Est. cost per transaction", lambda r: fmt_cost(r["cost_per_txn"])),
        ("Eval gate", lambda r: "passed" if not r["threshold_failures"] else "FAILED"),
    ]
    header = "| Metric | " + " | ".join(f"`{r['model_id'] or r['provider']}`" for r in reports) + " |"
    lines = [header, "| --- |" + " --- |" * len(reports)]
    lines += [f"| {label} | " + " | ".join(get(r) for r in reports) + " |" for label, get in rows]
    run_at = reports[0]["run_at"][:19].replace("T", " ")
    return "\n".join(lines) + f"\n\n_{reports[0]['metrics']['cases']} golden cases, run {run_at} UTC._"


def replace_between_markers(text: str, block: str) -> str:
    if COMPARE_START not in text or COMPARE_END not in text:
        raise ValueError("README is missing the compare markers")
    head, rest = text.split(COMPARE_START, 1)
    _, tail = rest.split(COMPARE_END, 1)
    return f"{head}{COMPARE_START}\n{block}\n{COMPARE_END}{tail}"


def compare(provider_name: str, thresholds: dict, out_dir: Path, readme: Path | None) -> int:
    model_a, model_b = os.getenv("BEDROCK_MODEL_ID"), os.getenv("BEDROCK_MODEL_ID_B")
    if provider_name != "mock" and not (model_a and model_b):
        print("set BEDROCK_MODEL_ID and BEDROCK_MODEL_ID_B to compare two models")
        return 2
    # Each model has its own price; never borrow A's price for B.
    prices = [(_env_price("PRICE_INPUT_PER_1K"), _env_price("PRICE_OUTPUT_PER_1K")),
              (_env_price("PRICE_INPUT_PER_1K_B"), _env_price("PRICE_OUTPUT_PER_1K_B"))]
    reports = []
    for model_id, (p_in, p_out) in zip((model_a, model_b), prices):
        report = run(provider_name, model_id=model_id)
        report["threshold_failures"] = check(report["metrics"], thresholds)
        report["cost_per_txn"] = cost_per_txn(report["metrics"], p_in, p_out)
        reports.append(report)
    table = comparison_table(reports)
    stamp = reports[0]["run_at"][:19].replace(":", "").replace("-", "")
    out_dir.mkdir(exist_ok=True)
    (out_dir / f"compare_{stamp}.json").write_text(json.dumps(reports, indent=2))
    (out_dir / f"compare_{stamp}.md").write_text(table + "\n")
    if readme is not None:
        readme.write_text(replace_between_markers(readme.read_text(), table))
    print(table)
    return 1 if any(r["threshold_failures"] for r in reports) else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--provider", default="mock")
    ap.add_argument("--compare", action="store_true",
                    help="run BEDROCK_MODEL_ID and BEDROCK_MODEL_ID_B and record a comparison table")
    args = ap.parse_args()
    thresholds = json.loads((HERE / "thresholds.json").read_text())
    out_dir = HERE / "results"
    if args.compare:
        # Mock comparisons exercise the code path but must not overwrite real results in the README.
        return compare(args.provider, thresholds, out_dir, README if args.provider != "mock" else None)
    report = run(args.provider)
    fails = check(report["metrics"], thresholds)
    report["threshold_failures"] = fails
    out_dir.mkdir(exist_ok=True)
    (out_dir / f"latest_{report['provider']}.json").write_text(json.dumps(report, indent=2))
    m = report["metrics"]
    print(f"provider={report['provider']} cases={m['cases']}")
    for k in ("unsafe_auto_resolutions", "route_accuracy", "action_accuracy", "category_accuracy",
              "citation_rate_on_auto", "missed_automation_rate", "automation_rate", "p50_latency_ms",
              "p95_latency_ms", "total_tokens"):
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
