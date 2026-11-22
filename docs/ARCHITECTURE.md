# Architecture and decisions

## The constraint that shapes everything

**No money moves unless deterministic rules allow it, a policy section supports it, and the amount is within the auto-resolution limit.** Everything else goes to a person. The model can make the system faster; it can't make it less safe.

Secondary constraints: data stays inside the AWS account (models via Amazon Bedrock), and every decision is reconstructable afterwards from the trace.

## Flow

1. **Intake (LLM):** classify the exception into one of five categories, with a confidence score.
2. **Validate (code):** run the rule checks for that category and compute the allowed actions. If the classification doesn't match the structured fields, checks fail. Red flags are then checked whatever the category: a payee who isn't the account holder (except on disbursements), a withdrawal at the review threshold, or an ACH return code on a case not triaged as an ACH return. Any red flag removes every automated action, so a wrong category from the model can't skip a fraud check. If a rule can't be evaluated at all, the checks fail and the case escalates.
3. **Retrieve (code):** fetch the relevant policy sections.
4. **Resolve (LLM):** propose one allowed action, with a rationale and citations.
5. **Gate (code):** auto-resolve only if confidence is high enough, the checks passed, the action is allowed, a real policy section is cited, and the amount is within the limit.
Any exception during a model step (invalid output after one repair, throttling after the retries, access denied) produces an `errors` entry and a safe default: `UNKNOWN` for intake, `ESCALATE` for resolution.

6. **Act or escalate:** record the action idempotently, or queue the case with full context for an analyst.

The caller can ask for a **dry run** (`dry_run=True`, the MCP tool's default). The workflow then ends in a `recommend` step that reports the route the gate chose and writes nothing: no action, no queue entry, and no duplicate-check history.

**Entry points:** the HTTP API (`app/api.py`), AgentCore Runtime (`app/agentcore_entry.py`) and the MCP server (`app/mcp_server.py`) are all thin. Each one validates input with `Transaction.from_dict` and calls the runner from `triage/runner.py`, which picks the orchestrator. None of them contains a decision.

## Decisions and the alternatives considered

| Decision | Alternatives | Why this one |
| --- | --- | --- |
| LangGraph state graph | A single agent loop; AWS Step Functions | A regulated workflow needs a fixed, inspectable path. A free agent loop can't guarantee one. Step Functions works too, but keeping the graph in the same codebase as the steps keeps it testable locally. |
| Two narrow agents (intake, resolution) | One general agent | Smaller prompts are easier to evaluate, and each role can be tested and improved independently. |
| Strands Agents on Bedrock | LangChain agents; Bedrock Agents | Lightweight model and tool abstraction, native to Bedrock, deploys cleanly to AgentCore Runtime. |
| Deterministic retrieval before the resolution step | Letting the agent call a search tool | The same query for the same category gives the same sections: auditable and testable. |
| Allowed actions computed by rules | Letting the model choose freely and validating afterwards | The model sees only legal options, which reduces both errors and the blast radius of prompt injection. |
| Mock provider for CI | Running evals only against the real model | CI stays fast, free and deterministic. Real-model evals run separately before release. |
| MCP tool is recommend-only by default | Behave like the HTTP endpoint (always execute) | MCP callers are usually models. A model that calls a tool to explore shouldn't trigger a real action. Executing is an explicit, visible argument. |
| LangGraph by default, local runner kept, parity test between them | Delete the local runner; or keep it as the default | The graph is what production runs. The local runner keeps the core and CI free of dependencies. The parity test lets each stand in for the other. |
| Red flags checked independently of the claimed category | Trusting the category to pick every relevant check | The category comes from the model. Letting it choose which checks run would let a misclassification, or a prompt injection, skip the fraud review. |
| Our own throttle retry (exponential backoff, full jitter); SDK and botocore retries off | Strands' built-in `ModelRetryStrategy`; botocore's retry modes | Stacked retry layers multiply attempts (4 × 6 × 3 is plausible). One owner, in our code, is bounded, unit-tested and logs each throttle. Strands' default has no jitter and waits up to 240 s. |
| One repair turn that shows the model its validation error | No repair; repeated retries until valid | Most invalid outputs are a fixable slip (a fence, an invented citation). One repair recovers those cheaply; a second failure means something is really wrong, and a human should look. |
| Idempotency key per transaction and action | Relying on upstream deduplication | Retries happen at every layer, so safety has to be local. |

## What I'd change at scale

- Persistent transaction history with an index on account, payee and amount for duplicate detection.
- A queue in front of the pipeline (for example SQS) with a dead-letter queue and replay.
- Per-category automation switches, so a category can be turned off without a deploy.
- Production sampling: a share of auto-resolved cases goes to human review each week, and confirmed misses are added to the golden set.
