"""Entry point for Amazon Bedrock AgentCore Runtime.

Requires: pip install bedrock-agentcore. BedrockAgentCoreApp serves the runtime's HTTP
contract: POST /invocations and GET /ping on 0.0.0.0:8080. Deployed by the CDK stack in
infra/; see docs/RUNBOOK.md. Payload: {"transaction": {...}}.

Runtime sessions keep nothing between them, so in AWS this runs with STORE=dynamodb:
the action log, the escalation queue and duplicate-check history all live in DynamoDB.
"""
import os

from bedrock_agentcore import BedrockAgentCoreApp

from triage.models import Transaction, ValidationError
from triage.pipeline import TriagePipeline
from triage.runner import make_runner
from triage.store import make_persistence

app = BedrockAgentCoreApp()
_store, _history = make_persistence(os.getenv("TRIAGE_DB", "/tmp/triage.db"))
pipeline = TriagePipeline(store=_store, history=_history)
run = make_runner(pipeline)  # LangGraph unless ORCHESTRATOR=local


@app.entrypoint
def invoke(payload: dict) -> dict:
    try:
        txn = Transaction.from_dict(payload.get("transaction", {}))
    except ValidationError as exc:
        return {"error": str(exc)}
    return run(txn).to_dict()


if __name__ == "__main__":
    app.run()
