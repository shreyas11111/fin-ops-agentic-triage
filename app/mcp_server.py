"""MCP server: the triage pipeline as tools for MCP clients (an AI assistant, an analyst's tooling).

  python -m app.mcp_server          # stdio transport; the client launches this process

Requires: pip install mcp (2.x; FastMCP was renamed MCPServer in 2.0). Another thin entry
point, like app/api.py: same pipeline, same rules, same policy gate. Nothing here decides
anything.

triage_transaction is recommend-only unless the caller passes execute=true. The caller is
often a model, and a model that calls a tool "to see what happens" should not move money.
Even with execute=true, the policy gate still makes the final decision.
"""
from __future__ import annotations

import os
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from triage.models import Transaction, ValidationError
from triage.pipeline import TriagePipeline
from triage.runner import Runner, make_runner
from triage.store import make_persistence

# MCP clients start the server from their own working directory, so a relative path
# would scatter databases around the filesystem. Default to the repo root.
DEFAULT_DB = Path(__file__).resolve().parent.parent / "triage.db"
MAX_ESCALATIONS = 100


def build_server(pipeline: TriagePipeline | None = None, run: Runner | None = None) -> MCPServer:
    if pipeline is None:
        store, history = make_persistence(os.getenv("TRIAGE_DB", str(DEFAULT_DB)))  # STORE=sqlite|dynamodb
        pipeline = TriagePipeline(store=store, history=history)
    run = run or make_runner(pipeline)
    server = MCPServer(
        "fin-ops-triage",
        instructions="Triage broker-dealer transaction exceptions. triage_transaction returns a "
                     "recommendation and writes nothing unless execute is true. Code, not the model, "
                     "decides whether anything is automated.",
    )

    @server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                             idempotent_hint=True, open_world_hint=False))
    def triage_transaction(transaction: dict, execute: bool = False) -> dict:
        """Triage one transaction exception.

        With execute=false (the default) this is a dry run: it returns the classification,
        rule findings, cited policy and the route the policy gate would take, and records
        nothing. With execute=true an auto-resolvable case is executed idempotently and
        anything else is queued for an analyst.

        transaction fields: txn_id, account_id, txn_type (DISBURSEMENT, ACH_DEPOSIT, TRANSFER,
        WITHDRAWAL, SETTLEMENT), amount, currency (USD), payee_name, account_holder_name,
        created_at (ISO 8601 with offset), and optionally exception_note, ach_return_code,
        instructed_amount, settled_amount, related_txn_ids.
        """
        try:
            txn = Transaction.from_dict(transaction)
        except ValidationError as exc:
            # A ToolError comes back to the client as is_error=true with this message,
            # so the calling model can fix its input.
            raise ToolError(f"invalid transaction: {exc}") from exc
        result = run(txn, dry_run=not execute).to_dict()
        return {"mode": "execute" if execute else "recommend", **result}

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False))
    def list_escalations(limit: int = 20) -> dict:
        """List open escalations waiting for an analyst, newest first (limit 1 to 100)."""
        if not 1 <= limit <= MAX_ESCALATIONS:
            raise ToolError(f"limit must be between 1 and {MAX_ESCALATIONS}")
        return {"open": pipeline.deps.store.open_escalations(limit)}

    return server


if __name__ == "__main__":
    # stdout carries the protocol; our logs go to stderr through the logging module.
    build_server().run("stdio")
