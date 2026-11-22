"""Entry point for Amazon Bedrock AgentCore Runtime.

Requires: pip install bedrock-agentcore. Deploy with the AgentCore CLI; see
docs/RUNBOOK.md. Payload: {"transaction": {...}}.
"""
from bedrock_agentcore import BedrockAgentCoreApp

from triage.models import Transaction, ValidationError
from triage.pipeline import TriagePipeline
from triage.runner import make_runner

app = BedrockAgentCoreApp()
pipeline = TriagePipeline()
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
