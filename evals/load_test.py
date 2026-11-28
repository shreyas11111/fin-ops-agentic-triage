"""Push a synthetic day through the pipeline and report throughput and route mix.

  python -m evals.load_test --n 2000                                       # in-process
  python -m evals.load_test --n 300 --endpoint http://localhost:8000 --rate 20   # over HTTP

In-process with the mock provider this measures the deterministic layers only.
--endpoint sends rate-limited requests to a running service (the local demo, or a
deployed one behind the same API), which is what fills the dashboards.
"""
import argparse
import json
import statistics
import time
import urllib.error
import urllib.request
from collections import Counter

from data.generate import generate


def run_in_process(rows, provider: str) -> list[dict]:
    from triage.llm import make_provider
    from triage.models import Transaction
    from triage.pipeline import TriagePipeline
    pipeline = TriagePipeline(provider=make_provider(provider))
    out = []
    for r in rows:
        if r.get("feed") == "history":  # a settled payment: record it for duplicate checks only
            pipeline.observe(Transaction.from_dict(r))
            continue
        res = pipeline.run(Transaction.from_dict(r))
        out.append({"status": 200, "route": res.decision.route.value, "category": res.classification.category.value,
                    "latency_ms": res.latency_ms, "tokens": res.input_tokens + res.output_tokens})
    print(f"store={pipeline.deps.store.counts()}")
    return out


def post(endpoint: str, txn: dict, timeout: float = 30.0, path: str = "/v1/triage") -> dict:
    body = json.dumps({"transaction": txn}).encode()
    req = urllib.request.Request(f"{endpoint.rstrip('/')}{path}", data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    start = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read())
            status = resp.status
    except urllib.error.HTTPError as exc:
        data, status = {}, exc.code
    except (urllib.error.URLError, TimeoutError) as exc:
        data, status = {"error": str(exc)}, 0
    return {"status": status, "route": data.get("route", "ERROR"), "category": data.get("category", "-"),
            "latency_ms": (time.perf_counter() - start) * 1000,
            "tokens": data.get("input_tokens", 0) + data.get("output_tokens", 0)}


def run_over_http(rows, endpoint: str, rate: float) -> list[dict]:
    """Sequential, paced to `rate` requests per second: steady load, not a burst."""
    interval = 1.0 / rate if rate > 0 else 0.0
    out, next_at = [], time.perf_counter()
    for i, r in enumerate(rows, 1):
        if r.get("feed") == "history":  # settled payments go to the history feed, not to triage
            post(endpoint, r, path="/v1/history")
            continue
        out.append(post(endpoint, r))
        if i % 50 == 0:
            print(f"  sent {i}/{len(rows)}")
        next_at += interval
        delay = next_at - time.perf_counter()
        if delay > 0:
            time.sleep(delay)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=2000)
    ap.add_argument("--provider", default="mock", help="in-process mode only")
    ap.add_argument("--endpoint", help="base URL of a running service, e.g. http://localhost:8000")
    ap.add_argument("--rate", type=float, default=20.0, help="requests per second with --endpoint")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--id-prefix", help="transaction-ID prefix (default: T in-process, a fresh one per HTTP run)")
    args = ap.parse_args()
    # A long-running service remembers every ID it has seen. A fresh prefix per HTTP run keeps
    # a second run from replaying the first run's IDs with different contents.
    prefix = args.id_prefix or (time.strftime("L%H%M%S") if args.endpoint else "T")
    rows = generate(args.n, seed=args.seed, prefix=prefix)
    start = time.perf_counter()
    results = run_over_http(rows, args.endpoint, args.rate) if args.endpoint else run_in_process(rows, args.provider)
    elapsed = time.perf_counter() - start
    routes = Counter(r["route"] for r in results)
    lat = sorted(r["latency_ms"] for r in results)
    mode = f"endpoint={args.endpoint}" if args.endpoint else f"provider={args.provider}"
    print(f"{mode} transactions={len(results)} elapsed_s={elapsed:.2f} throughput_per_s={len(results) / elapsed:.0f}")
    print(f"p50_ms={statistics.median(lat):.2f} p95_ms={lat[int(0.95 * len(lat)) - 1]:.2f} "
          f"tokens={sum(r['tokens'] for r in results)}")
    print(f"routes={dict(routes)}  automation_rate={routes['AUTO_RESOLVE'] / len(results):.1%}")
    print(f"categories={dict(Counter(r['category'] for r in results))}")
    failed = Counter(r["status"] for r in results if r["status"] != 200)
    if failed:
        print(f"non-200 responses: {dict(failed)}")


if __name__ == "__main__":
    main()
