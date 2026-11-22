# Decisions log

Where the code met a real SDK and reality differed from what was assumed, or where a choice needed recording. Newest first.

## 2026-11-22: Phase 2, langgraph 1.2.24 and mcp 2.3.0

| Assumed | Reality in the installed version | Change |
| --- | --- | --- |
| The MCP server would use `from mcp.server.fastmcp import FastMCP` | mcp 2.x renamed it `mcp.server.mcpserver.MCPServer`. The old module still exists, but only to raise an error pointing at the migration guide | Use `MCPServer`. Requirements pin `mcp>=2.3,<3`, and the MCP tests skip unless mcp 2.x is installed. The local Anaconda Python had mcp 1.27, which is how this showed up |
| A tool error needs a custom result | `mcp.server.mcpserver.exceptions.ToolError` raised in a tool comes back as `CallToolResult(is_error=True)` with the message | Raise `ToolError` for invalid input |
| Testing the server needs a subprocess | `mcp.Client(server)` connects in-process; `Client(StdioServerParameters(...))` launches it over stdio | Unit tests use in-process; the stdio path was smoke-tested by hand |
| `ToolAnnotations` lives in `mcp.types` | Confirmed, with snake_case fields (`read_only_hint`, `destructive_hint`, `idempotent_hint`, `open_world_hint`) | None |
| `graph.py` matched LangGraph's API | Confirmed for 1.2.24: `StateGraph(schema)`, `add_node`, `add_edge`, `add_conditional_edges(source, path, path_map)`, `compile()`, `invoke(input)`. The graph and the local runner already matched on every golden case | Added the `recommend` node, and pinned `langgraph>=1.2,<2` |

Other decisions:
- **No silent fallback.** If `ORCHESTRATOR=langgraph` and langgraph is missing, startup fails. Before this phase, the API defaulted to the local runner, so a deployment could run a different orchestrator than the one tested without anyone noticing.
- **Dry run lives in the workflow, not in a fake store.** A store that ignores writes would still record duplicate-check history and would hide the mode from the trace. A `recommend` step is explicit, shows up in the trace, and is covered by the parity test.
- **The second CI job imports the optional packages before testing**, because a skipped parity test looks exactly like a passing one.

## 2026-11-22: Safety fixes found in the kickoff review

Three bugs, each reproduced before the fix and covered by tests that fail on the old code:

| Bug | Cause | Fix |
| --- | --- | --- |
| An amount of `"nan"` auto-resolved | `float("nan")` passes `amount <= 0`, and every comparison with NaN is false, so `amount > AUTO_LIMIT_USD` was false in both the rules and the gate | Reject non-finite numbers when the input is read in (`models._finite_float`). Limit checks are now written `not amount <= limit`, so NaN fails toward escalation even if it gets past input checks |
| A third-party transfer carrying R01 auto-retried | The model's category picked which rule branch ran, so a case labelled `ACH_RETURN` never had its name mismatch checked | `rules.red_flags` runs for every category and removes all automated actions. The ACH and amount-mismatch branches also check `txn_type` now |
| A bad or naive `created_at` crashed the pipeline (500) | Timestamps weren't checked when the input was read in, and the validate step wasn't wrapped | Require ISO 8601 with an offset and normalise to UTC. The validate step now turns any exception into failed checks plus an `errors` entry |

Also fixed: a string `related_txn_ids` was split into characters; it's now rejected.

Rejected alternative for the red flags: making the mock or prompt "better" at picking the category. That would fix the demo, not the system. With a real model the category is never guaranteed, so the check has to live in code.

Naive timestamps are rejected rather than assumed to be UTC. Guessing the zone could move a duplicate inside or outside its 24-hour window, and a 422 tells the upstream system to fix its feed.

## 2026-11-22: Phase 1, strands-agents 1.65.0 and botocore

Checked against the installed source (`strands/agent/agent.py`, `strands/agent/agent_result.py`, `strands/event_loop/_retry.py`, `strands/models/bedrock.py`, `strands/telemetry/metrics.py`).

| Assumed in the original code | What 1.65.0 actually does | Change |
| --- | --- | --- |
| `Agent(...)` called the model once, with no retries | `Agent` installs a `ModelRetryStrategy` by default: up to 6 attempts on `ModelThrottledException`, delays 4 s doubling to 240 s, no jitter | Pass `retry_strategy=None`, which the SDK turns into `max_attempts=1`, and retry in our own code |
| boto client did no retries | botocore retries throttling by itself (legacy mode by default) | `boto_client_config=Config(retries={"mode": "standard", "total_max_attempts": 1})`. Note: botocore's `max_attempts` means *retries*, so `max_attempts: 1` gives 2 calls; `total_max_attempts: 1` gives exactly 1. Found by checking `client.meta.config.retries` |
| Passing our own `boto_client_config` keeps the SDK's defaults | When you pass a config, `BedrockModel` merges only the user agent, so its default `read_timeout=120` is lost | Set `read_timeout=120` explicitly |
| `str(result)` returns the model text | Confirmed: `AgentResult.__str__` concatenates the text blocks of the final message (or the structured output / interrupts if present) | None |
| `result.metrics.accumulated_usage` is a dict with `inputTokens` and `outputTokens` | Confirmed: a `Usage` TypedDict on `EventLoopMetrics` | Kept. Because every call uses a fresh agent, this is per call, not cumulative across calls |
| Throttling surfaces as a botocore `ClientError` | `BedrockModel` converts `ThrottlingException` into `strands.types.exceptions.ModelThrottledException` | Retry on that exception type only |
| Conversation history for a repair turn needs the same agent instance | `Agent(messages=[...])` preloads history | Fresh agent per call with explicit history, so a throttled attempt can never leave a half-written conversation |

Other decisions this phase:

- **The model step catches every exception, not just validation errors.** Before this, an `AccessDeniedException` or exhausted throttling crashed the pipeline. Hard rule 3 says exceptions escalate, so `steps.intake` and `steps.resolve` now catch `Exception` and record it in `errors`.
- **The repair turn validates with the same parsers the pipeline uses** (`Classification.parse`, `Proposal.parse` with the known chunk IDs). The pipeline still re-validates afterwards: the provider's check exists to decide whether a repair is worthwhile, not to make decisions.
- **Python 3.13 locally, 3.12 in CI.** This machine has no 3.12 interpreter. strands-agents supports both. Install 3.12 (`brew install python@3.12`) to match CI exactly.
