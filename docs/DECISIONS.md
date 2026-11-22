# Decisions log

Where the code met a real SDK and reality differed from what was assumed, or where a choice needed recording. Newest first.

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
