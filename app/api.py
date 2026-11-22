"""HTTP service layer (FastAPI). The only entry point to the pipeline.

  uvicorn app.api:app --reload
"""
from __future__ import annotations

import os

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from triage.models import Transaction, ValidationError
from triage.pipeline import TriagePipeline
from triage.runner import make_runner
from triage.store import Store

app = FastAPI(title="Fin-ops agentic triage", version="0.1.0")
pipeline = TriagePipeline(store=Store(os.getenv("TRIAGE_DB", "triage.db")))
_run = make_runner(pipeline)  # LangGraph unless ORCHESTRATOR=local


class TriageRequest(BaseModel):
    transaction: dict


@app.get("/health")
def health():
    return {"status": "ok", "provider": pipeline.deps.provider.name}


@app.post("/v1/triage")
def triage(req: TriageRequest):
    try:
        txn = Transaction.from_dict(req.transaction)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return _run(txn).to_dict()


@app.get("/v1/escalations")
def escalations(limit: int = 100):
    return {"open": pipeline.deps.store.open_escalations(limit)}


@app.get("/v1/metrics")
def metrics():
    return pipeline.deps.store.counts()
