"""HTTP service layer (FastAPI). Thin: it validates input, calls the runner, and serves
read-only views. It contains no decisions.

  uvicorn app.api:app --reload            # then open http://localhost:8000/dashboard

build_app() is a factory so tests can build the service with an in-memory store.
Demo-only controls (fault injection) exist only when DEMO_MODE=1.
"""
from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from triage import observability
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
              demo_mode: bool | None = None, orchestrator: str | None = None) -> FastAPI:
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
    app = FastAPI(title="Fin-ops agentic triage", version="0.2.0")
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
        return observability.summarize(observability.load_events(metrics_path),
                                       store_counts=pipeline.deps.store.counts())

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
