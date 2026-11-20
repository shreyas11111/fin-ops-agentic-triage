"""Push a synthetic day through the pipeline and report throughput and route mix.

  python -m evals.load_test --n 2000

With the mock provider this measures the deterministic layers and overhead
only. Run with --provider bedrock to measure real latency, tokens and cost.
"""
import argparse
import statistics
import time
from collections import Counter

from data.generate import generate
from triage.llm import make_provider
from triage.models import Transaction
from triage.pipeline import TriagePipeline


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=2000)
    ap.add_argument("--provider", default="mock")
    args = ap.parse_args()
    pipeline = TriagePipeline(provider=make_provider(args.provider))
    rows = [Transaction.from_dict(r) for r in generate(args.n)]
    routes, cats, lat = Counter(), Counter(), []
    tokens = 0
    start = time.perf_counter()
    for t in rows:
        r = pipeline.run(t)
        routes[r.decision.route.value] += 1
        cats[r.classification.category.value] += 1
        lat.append(r.latency_ms)
        tokens += r.input_tokens + r.output_tokens
    elapsed = time.perf_counter() - start
    lat.sort()
    print(f"provider={args.provider} transactions={len(rows)} elapsed_s={elapsed:.2f} "
          f"throughput_per_s={len(rows) / elapsed:.0f}")
    print(f"p50_ms={statistics.median(lat):.2f} p95_ms={lat[int(0.95 * len(lat)) - 1]:.2f} tokens={tokens}")
    print(f"routes={dict(routes)}  automation_rate={routes['AUTO_RESOLVE'] / len(rows):.1%}")
    print(f"categories={dict(cats)}")
    print(f"store={pipeline.deps.store.counts()}")


if __name__ == "__main__":
    main()
