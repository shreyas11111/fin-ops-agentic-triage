"""Run the whole demo locally: no AWS, no Bedrock, no Salesforce org. Synthetic data only.

  python scripts/demo.py                 # start everything, send a synthetic day, keep running
  python scripts/demo.py --n 300 --rate 25
  python scripts/demo.py --no-seed       # start with empty dashboards
  python scripts/demo.py --clean         # delete local demo data and exit

Starts two local processes:
  http://localhost:8001         mock Salesforce org: Case console and analyst assistant
  http://localhost:8000/dashboard   triage service: dashboards, alarms, release controls
then sends synthetic transactions over HTTP. Ctrl-C stops both. docs/DEMO.md is the script.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "logs" / "demo"
sys.path.insert(0, str(ROOT))  # so `python scripts/demo.py` can import the project


def port_free(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


def wait_healthy(url: str, seconds: float = 30.0) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1) as r:
                if r.status == 200:
                    return True
        except OSError:
            time.sleep(0.3)
    return False


def missing_packages(orchestrator: str) -> list[str]:
    # Checked up front because a missing package otherwise surfaces only as a
    # health-check timeout and a traceback in service.log.
    import importlib.util
    needed = ["fastapi", "uvicorn"] + (["langgraph"] if orchestrator == "langgraph" else [])
    return [name for name in needed if importlib.util.find_spec(name) is None]


def main() -> int:
    sys.stdout.reconfigure(line_buffering=True)  # progress shows up even when piped to a file
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--n", type=int, default=150, help="synthetic transactions to send (default 150)")
    ap.add_argument("--rate", type=float, default=15.0, help="requests per second (default 15)")
    ap.add_argument("--api-port", type=int, default=8000)
    ap.add_argument("--sf-port", type=int, default=8001)
    ap.add_argument("--orchestrator", choices=["langgraph", "local"], default="langgraph")
    ap.add_argument("--latency-ms", type=float, default=40.0, help="simulated mock-model latency")
    ap.add_argument("--keep", action="store_true", help="keep data from the previous run")
    ap.add_argument("--no-seed", action="store_true", help="start the services but send nothing")
    ap.add_argument("--clean", action="store_true", help="delete local demo data and exit")
    args = ap.parse_args()

    if args.clean or not args.keep:
        shutil.rmtree(DATA, ignore_errors=True)
        if args.clean:
            print(f"removed {DATA}")
            return 0
    missing = missing_packages(args.orchestrator)
    if missing:
        venv = ROOT / ".venv" / "bin" / "python"
        print(f"{sys.executable} is missing: {', '.join(missing)}")
        if venv.exists():
            print(f"use the project venv:  {venv.relative_to(ROOT)} scripts/demo.py")
        else:
            print("install them:  pip install -r requirements.txt")
        if missing == ["langgraph"]:
            print("or skip LangGraph:  python scripts/demo.py --orchestrator local")
        return 2
    DATA.mkdir(parents=True, exist_ok=True)
    for port in (args.api_port, args.sf_port):
        if not port_free(port):
            print(f"port {port} is in use; stop whatever is on it or pass --api-port / --sf-port")
            return 2

    sf_url, api_url = f"http://127.0.0.1:{args.sf_port}", f"http://127.0.0.1:{args.api_port}"
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "DEMO_MODE": "1", "LLM_PROVIDER": "mock", "ORCHESTRATOR": args.orchestrator,
        "MOCK_LATENCY_MS": str(args.latency_ms),
        "STORE": "sqlite", "TRIAGE_DB": str(DATA / "triage.db"), "METRICS_FILE": str(DATA / "metrics.jsonl"),
        # Local mock org only. These are demo values for a fake server, not credentials.
        "SALESFORCE_SYNC": "1", "SF_MY_DOMAIN_URL": sf_url,
        "SF_CLIENT_ID": "demo-client-id", "SF_CLIENT_SECRET": "demo-client-secret",
    }
    uvicorn = [sys.executable, "-m", "uvicorn", "--log-level", "warning", "--host", "127.0.0.1"]
    procs = [
        subprocess.Popen(uvicorn + ["--port", str(args.sf_port), "--factory", "app.mock_salesforce:build_app"],
                         cwd=ROOT, env=env),
        subprocess.Popen(uvicorn + ["--port", str(args.api_port), "app.api:app"], cwd=ROOT, env=env,
                         stderr=(DATA / "service.log").open("w")),  # JSON events; tail it to watch
    ]

    def stop(*_):
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()

    signal.signal(signal.SIGTERM, lambda *_: (stop(), sys.exit(0)))
    try:
        if not (wait_healthy(f"{sf_url}/mock/cases") and wait_healthy(f"{api_url}/health")):
            print(f"services didn't start; see {DATA / 'service.log'}")
            stop()
            return 1
        health = json.loads(urllib.request.urlopen(f"{api_url}/health").read())
        print(f"triage service up: provider={health['provider']} stage={health['release_stage']} "
              f"orchestrator={args.orchestrator}")
        print(f"  dashboard:    http://localhost:{args.api_port}/dashboard")
        print(f"  Case console: http://localhost:{args.sf_port}/")
        if not args.no_seed:
            from data.generate import generate
            from evals.load_test import run_over_http
            print(f"sending {args.n} synthetic transactions at {args.rate}/s ...")
            results = run_over_http(generate(args.n), api_url, args.rate)
            routes = Counter(r["route"] for r in results)
            print(f"done: {dict(routes)}")
            time.sleep(3)  # one sync interval, so Cases are there when you look
            outbox = json.loads(urllib.request.urlopen(f"{api_url}/v1/salesforce/outbox").read())["counts"]
            print(f"Salesforce outbox: {outbox}")
        print("\nRunning. Follow docs/DEMO.md. Send more traffic with:\n"
              f"  python -m evals.load_test --n 200 --endpoint {api_url} --rate 15\n"
              "Ctrl-C to stop.")
        while all(p.poll() is None for p in procs):
            time.sleep(1)
        print("a service exited; see logs/demo/service.log")
        return 1
    except KeyboardInterrupt:
        print("\nstopping")
        return 0
    finally:
        stop()


if __name__ == "__main__":
    sys.exit(main())
