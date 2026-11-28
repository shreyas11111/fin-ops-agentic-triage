"""HTTP service layer (FastAPI). Thin: it validates input, calls the runner, and serves
read-only views. It contains no decisions.

  uvicorn app.api:app --reload            # then open http://localhost:8000/dashboard

build_app() is a factory so tests can build the service with an in-memory store.
Demo-only controls (fault injection) exist only when DEMO_MODE=1.
"""
from __future__ import annotations

import os
import threading
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from triage import observability
from triage.integrations.salesforce import SalesforceClient, sync_outbox
from triage.models import Transaction, ValidationError
from triage.pipeline import TriagePipeline
from triage.runner import make_runner
from triage.store import make_persistence
from triage.telemetry import MetricsSink, configure_logging, emit, triage_metrics

STATIC = Path(__file__).resolve().parent / "static"


class TriageRequest(BaseModel):
    transaction: dict


class FaultSettings(BaseModel):
    fault_rate: float = Field(ge=0.0, le=1.0)
    latency_ms: float = Field(default=0.0, ge=0.0, le=10_000)


def _page(name: str) -> HTMLResponse:
    return HTMLResponse((STATIC / name).read_text(encoding="utf-8"))


def build_app(pipeline: TriagePipeline | None = None, *, metrics_path: str | None = None,
              demo_mode: bool | None = None, orchestrator: str | None = None,
              salesforce: SalesforceClient | None = None, sync_interval_s: float | None = None) -> FastAPI:
    """salesforce: a client for the outbox sync (default: from SF_* env when SALESFORCE_SYNC=1).
    sync_interval_s: background sync period; 0 disables the worker (tests sync by hand)."""
    if sync_interval_s is None:
        sync_interval_s = float(os.getenv("SALESFORCE_SYNC_INTERVAL_S", "2"))
    configure_logging()
    if pipeline is None:
        store, history = make_persistence(os.getenv("TRIAGE_DB", "triage.db"))  # STORE=sqlite|dynamodb
        pipeline = TriagePipeline(store=store, history=history)
    metrics_path = metrics_path or os.getenv("METRICS_FILE", "logs/metrics.jsonl")
    demo_mode = os.getenv("DEMO_MODE") == "1" if demo_mode is None else demo_mode
    sink = MetricsSink(metrics_path)

    def record(result, dry_run: bool) -> None:
        if not dry_run:  # a dry run is a question, not a transaction; it isn't counted
            sink.write(triage_metrics(result))

    run = make_runner(pipeline, orchestrator, on_result=record)  # LangGraph unless ORCHESTRATOR=local
    store = pipeline.deps.store

    if salesforce is None and os.getenv("SALESFORCE_SYNC") == "1":
        salesforce = SalesforceClient.from_env()
    if salesforce is not None and not hasattr(store, "pending_outbox"):
        # The outbox lives in the SQLite store; refusing beats silently never syncing.
        raise RuntimeError("Salesforce sync needs STORE=sqlite (the DynamoDB store has no outbox yet)")
    sync_lock = threading.Lock()  # one sync pass at a time; upserts make overlap safe anyway

    def sync_now() -> dict:
        with sync_lock:
            return sync_outbox(store, salesforce)

    @asynccontextmanager
    async def lifespan(_app):
        stop = threading.Event()
        worker = None
        if salesforce is not None and sync_interval_s > 0:
            def loop():
                while not stop.wait(sync_interval_s):
                    try:
                        sync_now()
                    except Exception as exc:  # noqa: BLE001 - the worker must outlive one bad pass
                        emit("salesforce_sync_pass_failed", error=str(exc))
            worker = threading.Thread(target=loop, name="salesforce-sync", daemon=True)
            worker.start()
        yield
        stop.set()
        if worker:
            worker.join(timeout=5)

    app = FastAPI(title="Fin-ops agentic triage", version="0.2.0", lifespan=lifespan)
    app.state.pipeline = pipeline

    @app.get("/health")
    def health():
        return {"status": "ok", "provider": pipeline.deps.provider.name, "demo_mode": demo_mode}

    @app.post("/v1/triage")
    def triage(req: TriageRequest):
        try:
            txn = Transaction.from_dict(req.transaction)
        except ValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        return run(txn).to_dict()

    @app.get("/v1/escalations")
    def escalations(limit: int = 100):
        if not 1 <= limit <= 500:  # SQLite treats a negative LIMIT as "no limit"
            raise HTTPException(status_code=422, detail="limit must be between 1 and 500")
        return {"open": pipeline.deps.store.open_escalations(limit)}

    @app.get("/v1/metrics")
    def metrics():
        return pipeline.deps.store.counts()

    @app.get("/v1/observability")
    def observability_view():
        outbox = store.outbox_counts() if hasattr(store, "outbox_counts") else None
        return observability.summarize(observability.load_events(metrics_path),
                                       store_counts=store.counts(), outbox=outbox)

    @app.get("/v1/salesforce/outbox")
    def outbox_view():
        if not hasattr(store, "outbox_counts"):
            raise HTTPException(status_code=404, detail="this store has no outbox")
        return {"enabled": salesforce is not None, "counts": store.outbox_counts(),
                "recent_failures": store.outbox_failures()}

    @app.post("/v1/salesforce/sync")
    def trigger_sync():
        if salesforce is None:
            raise HTTPException(status_code=409, detail="Salesforce sync is off (set SALESFORCE_SYNC=1)")
        return sync_now()

    @app.post("/v1/salesforce/requeue-failed")
    def requeue_failed():
        if not hasattr(store, "requeue_failed"):
            raise HTTPException(status_code=404, detail="this store has no outbox")
        return {"requeued": store.requeue_failed()}

    @app.get("/dashboard", response_class=HTMLResponse)
    def dashboard():
        return _page("dashboard.html")

    if demo_mode:
        provider = pipeline.deps.provider

        @app.get("/v1/demo/faults")
        def get_faults():
            return {"fault_rate": getattr(provider, "fault_rate", None),
                    "latency_ms": getattr(provider, "latency_ms", None)}

        @app.put("/v1/demo/faults")
        def set_faults(settings: FaultSettings):
            # Only the mock model can be told to misbehave; a real model never is.
            if provider.name != "mock":
                raise HTTPException(status_code=409, detail="fault injection needs LLM_PROVIDER=mock")
            provider.fault_rate, provider.latency_ms = settings.fault_rate, settings.latency_ms
            emit("demo_faults_set", fault_rate=settings.fault_rate, latency_ms=settings.latency_ms)
            return get_faults()

    return app


def __getattr__(name: str):
    # `uvicorn app.api:app` reads this attribute; building it on first access, not at
    # import, means tests that import build_app never create triage.db or a metrics file.
    if name == "app":
        globals()["app"] = build_app()
        return globals()["app"]
    raise AttributeError(name)
