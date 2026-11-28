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

## Deployment on AWS (`infra/`)

```mermaid
flowchart LR
    C[Caller with the invoker role] -- SigV4 InvokeAgentRuntime --> R
    subgraph V[VPC: isolated subnets in 2 AZs, no internet gateway, no NAT]
        R[AgentCore Runtime<br/>app/agentcore_entry.py, ARM64]
        R --> GE[Gateway endpoints<br/>S3, DynamoDB]
        R --> IE[Interface endpoints<br/>ECR api + dkr, Logs, Bedrock runtime*]
    end
    GE --> D[(DynamoDB: actions, escalations, history<br/>KMS customer-managed key, PITR)]
    IE --> B[Amazon Bedrock*]
    S[Secrets Manager: Salesforce credentials<br/>unread until Phase 5]
```

\* Only when a model is configured (`-c model_id`). Without one the runtime uses the mock provider and has no Bedrock permission at all.

- **The route table is the network control.** The subnets have no route out, so the only reachable services are the ones with an endpoint. Security groups add nothing to that, which is why the runtime's egress rule is left at the default.
- **IAM is the only way in.** The runtime has no JWT authorizer, so every call is SigV4-signed. The stack creates one invoker role that can call `InvokeAgentRuntime` on this runtime and nothing else.
- **Least privilege you can read.** The runtime role gets exactly `PutItem`/`Scan` on actions, `PutItem`/`Query`/`Scan` on escalations, and `GetItem`/`PutItem` on history, plus the table key and the AgentCore baseline (ECR pull, logs, X-Ray, metrics in its own namespace). `tests/test_infra.py` asserts all of it.
- **cdk-nag fails synth.** cdk-nag 3 runs as a CDK validation plugin. Each finding is acknowledged by its exact ID, next to the resource, with a reason, so a new wildcard fails CI instead of slipping in under a blanket suppression.
- **Everything is removable.** Tables, the key and the secret use `RemovalPolicy.DESTROY`. A production stack would retain the tables and turn on deletion protection.

## Observability, Salesforce, assistant and release controls (phases 4 to 7)

```mermaid
flowchart LR
    T[Triage run] -->|one EMF line| M[(metrics.jsonl / CloudWatch)]
    M --> D[Executive + engineering views<br/>alarms: invalid output, model errors, p95]
    T -->|escalate| ST[(escalations + outbox<br/>one transaction)]
    ST --> W[Sync worker] -->|token, then PATCH upsert<br/>by Triage_Txn_Id__c| SF[Salesforce Case]
    SF --> AS[Analyst assistant<br/>reads Case only]
    RC[(settings: release stage)] -->|read every run| G{Policy gate}
    G -->|HUMAN_APPROVED| AP[(approvals)] -->|one click| X[execute_once]
```

- **Metrics are emitted once, in the runner.** Both orchestrators go through `make_runner(on_result=...)`, so a metric can't be recorded twice or skipped by one of them. Each line is CloudWatch embedded metric format: written to stdout in AWS it becomes metrics with no agent or API calls, and locally the same lines feed the dashboard.
- **Invalid output and failed calls are counted apart.** Both escalate, but they need different fixes: prompt or model for one, quota or permissions for the other.
- **The outbox decouples Salesforce from triage.** The escalation and its sync row commit together. Salesforce being slow or down never fails or slows a triage, and a crash between "saved" and "synced" leaves a PENDING row for the next pass.
- **Upsert by external ID makes every retry safe.** A retried call, a replayed outbox row or a lost acknowledgement all land on the same Case. Permanent errors are dead-lettered for a person instead of retried forever. The sync never sends `Status`, so an analyst's progress survives re-syncs.
- **The assistant can't act.** It receives a Case dict and returns text; it imports nothing that writes, and a test enforces that.
- **The release stage only removes automation.** It's applied inside the policy gate after every other check. It's read on every transaction, so a change applies to the next one with no restart. A setting that can't be read is treated as READ_ONLY. READ_ONLY also blocks pending approvals, so it works as a kill switch.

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
| AgentCore Runtime in VPC mode | ECS Fargate behind a private load balancer | Supported in us-east-1 with no internet route. Invocation is IAM-authorized by the service, so there's no load balancer or idle task to pay for. Evidence in DECISIONS.md. |
| IAM-authorized `InvokeAgentRuntime`, no API Gateway | API Gateway with IAM auth and a VPC link | AgentCore has no load balancer for a VPC link to target, and its invoke API is already IAM-only. A gateway would add a second auth layer and a second bill without narrowing who can reach the service. |
| DynamoDB with a conditional put for idempotency | Read-then-write; a transaction | One atomic `attribute_not_exists` write means two concurrent retries can't both execute. |
| Duplicate-check history in DynamoDB with a 7-day TTL | Keep it in memory | Each runtime session starts empty, so in-memory history would never confirm a duplicate in the cloud. TTL bounds the table for free. |
| One stack | Separate network, data and service stacks | One deploy, one destroy, no cross-stack exports to untangle at teardown. Constructs keep the code split by concern. |
| CloudWatch embedded metric format | `PutMetricData` calls; Prometheus | No API calls on the hot path and no agent: the log line *is* the metric. Locally the same lines feed the demo dashboard, so local and AWS behave alike. |
| Alarms over the last 50 transactions | Fixed time windows | Demo traffic is bursty; a count window fires within seconds of a fault and clears once traffic is healthy again. CloudWatch alarms over time periods replace it in AWS. |
| Transactional outbox for Salesforce | Calling Salesforce inside the triage request | A Salesforce outage would fail or slow triage, and a crash after the call could lose or duplicate the Case. |
| Upsert by `Triage_Txn_Id__c` | Create, then remember the Case ID | Idempotent by construction: any retry, replay or lost acknowledgement updates the same Case. |
| A mock org that answers like the documented API | A real Developer Edition org for the demo | The demo needs no account, credentials or network, and the mock rejects unknown fields like a real org. Its handler is the client's transport in tests, so tests and demo use one fake. |
| Deterministic assistant over Case fields | A model-written answer | It can't hallucinate and it's testable. A real Agentforce agent would phrase the answer, grounded on the same read-only action. |
| Release stage inside the policy gate | A separate switch in the API layer | Hard rule 2: the gate makes the final decision. Inside the gate, the stage runs after every check, so it can only take automation away. |

## What I'd change at scale

- An index on account, payee and amount, so duplicates can be found even when nobody linked them (history today is looked up by ID).
- A private ingress path (an AgentCore interface endpoint for callers inside a VPC), and retained tables with deletion protection.
- A queue in front of the pipeline (for example SQS) with a dead-letter queue and replay.
- Per-category automation switches, so a category can be turned off without a deploy.
- Production sampling: a share of auto-resolved cases goes to human review each week, and confirmed misses are added to the golden set.
