"""Entry point for Amazon Bedrock AgentCore Runtime.

Requires: pip install bedrock-agentcore. Deploy with the AgentCore CLI; see
docs/RUNBOOK.md. Payload: {"transaction": {...}}.
"""
from bedrock_agentcore import BedrockAgentCoreApp

from triage.graph import build_graph, run_with_graph
from triage.models import Transaction, ValidationError
from triage.pipeline import TriagePipeline

app = BedrockAgentCoreApp()
pipeline = TriagePipeline()
graph = build_graph(pipeline)


@app.entrypoint
def invoke(payload: dict) -> dict:
    try:
        txn = Transaction.from_dict(payload.get("transaction", {}))
    except ValidationError as exc:
        return {"error": str(exc)}
    return run_with_graph(pipeline, graph, txn).to_dict()


if __name__ == "__main__":
    app.run()
