# Decisions log

Where the code met a real SDK and reality differed from what was assumed, or where a choice needed recording. Newest first.

## 2026-11-28: Phase 3, where the workflow runs: AgentCore Runtime in a private VPC

**Decision: AgentCore Runtime in VPC mode, in us-east-1. Not ECS Fargate.** Recorded before any stack code was written, as the phase asks.

Evidence (AWS docs read on 2026-11-28, and the installed packages):

| Question | What the evidence says | Source |
| --- | --- | --- |
| Does Runtime support private VPC mode in us-east-1? | Yes. Runtime, Code Interpreter and Browser support VPC mode. In us-east-1 the subnets must be in AZ IDs `use1-az1`, `use1-az2`, `use1-az4`, or `use1-az6` (platform V2 only). Subnets in other AZs fail at creation | [Configure AgentCore Runtime and tools for VPC](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/agentcore-vpc.html) |
| Can it run with no internet route? | Yes, if the VPC has endpoints for ECR (`ecr.api`, `ecr.dkr`), S3 (gateway, for image layers) and CloudWatch Logs. The docs call these required when the VPC has no internet access | same page |
| How is it invoked? | `InvokeAgentRuntime`, `POST /runtimes/{agentRuntimeArn}/invocations`, needs `bedrock-agentcore:InvokeAgentRuntime`. botocore 1.44.9's model confirms signing name `bedrock-agentcore` (SigV4) | [InvokeAgentRuntime API](https://docs.aws.amazon.com/bedrock-agentcore/latest/APIReference/API_InvokeAgentRuntime.html) |
| What must the container do? | Serve HTTP on port 8080 on 0.0.0.0, with `POST /invocations` and `GET /ping`. Image must be ARM64. `bedrock-agentcore` 1.28.0's `BedrockAgentCoreApp.run(port=8080)` already serves both routes on `0.0.0.0` | [HTTP protocol contract](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-http-protocol-contract.html), installed source |
| Is there a CDK construct? | Yes, stable in `aws-cdk-lib` 2.278.0: `aws_cdk.aws_bedrockagentcore.Runtime`, `RuntimeNetworkConfiguration.using_vpc(scope, vpc=, vpc_subnets=)`, `RuntimeAuthorizerConfiguration.using_iam()`, `AgentRuntimeArtifact.from_asset(directory, platform=, target=)`. `ec2.InterfaceVpcEndpointAwsService` has the ECR, Logs and Bedrock runtime endpoints | installed source (`inspect.signature`) |
| What does the execution role need? | ECR pull, CloudWatch Logs under `/aws/bedrock-agentcore/runtimes/*`, X-Ray, `cloudwatch:PutMetricData` in the `bedrock-agentcore` namespace, and Bedrock invoke for model calls | [Runtime permissions](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-permissions.html) |

Why AgentCore over Fargate: the service is already written for it (`app/agentcore_entry.py`). Invocation is IAM-authorized by the service, so there's no load balancer to run and pay for. It has no idle tasks either.

Consequences, and where this departs from the phase prompt:

- **No API Gateway or VPC link.** The prompt assumed a service behind a load balancer. AgentCore Runtime has no load balancer to link to, and its own invoke API is already IAM-only (`RuntimeAuthorizerConfiguration.using_iam()`). Putting API Gateway in front would add a second auth layer, a second bill and a proxy integration to maintain, with no gain in what is reachable. "Nothing is public" means here: no public subnets, no internet gateway, no NAT, and the only way in is a SigV4-signed call from a principal granted `InvokeAgentRuntime`. The stack creates one such role. The AgentCore data-plane API endpoint is a regional AWS endpoint, like DynamoDB's. A private ingress path (an AgentCore interface endpoint for callers inside a VPC) can be added later. The docs mention one, but I couldn't confirm the Runtime data-plane service name, so it isn't built.
- **Fewer interface endpoints than the prompt listed.** Only what the runtime calls: ECR api and dkr, CloudWatch Logs, and Bedrock runtime (only when a real model is configured). Gateway endpoints for S3 and DynamoDB. Left out: KMS, because DynamoDB calls KMS on the caller's behalf, so the container never calls it; STS, because AgentCore supplies the role credentials; Secrets Manager, because nothing reads the secret until Phase 5. Each interface endpoint costs about $7.30 per AZ per month, so each one left out saves about $15/month.
- **No integration subnet or NAT gateway yet** (decided with the owner). Phase 5 adds them with the Salesforce sync.
- **AZs are pinned by name through CDK context** (`-c azs=...`), because names map to different AZ IDs in each account. The RUNBOOK gives the command that finds the names for the supported IDs.
- **Duplicate-check history moves to DynamoDB too** (decided with the owner). Otherwise every runtime session starts with empty history, and duplicates can never be confirmed in the cloud.

### Where the installed versions differed from what was assumed

aws-cdk-lib 2.278.0, cdk-nag 3.1.0, bedrock-agentcore 1.28.0, boto3/botocore 1.44.9.

| Assumed | Reality | Change |
| --- | --- | --- |
| cdk-nag runs as an Aspect: `Aspects.of(app).add(AwsSolutionsChecks())`, suppressed with `NagSuppressions` | cdk-nag 3 is a CDK policy-validation plugin. The Aspect form fails synth with `aspect.visit is not a function`, and `NagSuppressions` no longer exists | `Validations.of(app).add_plugins(AwsSolutionsChecks(app))`. An unacknowledged finding raises `ValidationFailed` at synth, which is the CI gate |
| `Validations.of(x).acknowledge(id=..., reason=...)`, as cdk-nag's README shows | aws-cdk-lib 2.278.0's signature is `acknowledge(*rules: Acknowledgment)`, and IDs take the form `AwsSolutions::AwsSolutions-IAM5[<finding>]` | Use `Acknowledgment(id=, reason=)`. Each wildcard finding is acknowledged by exact ID, so a new one still fails |
| `python -m infra.app` writes to `cdk.out` | Without the CDK CLI, `App()` synthesizes to a temp directory unless `CDK_OUTDIR` is set | `cdk.json` sets the output for the CLI. Tests synthesize in memory |
| `bedrock-agentcore` was installed with `requirements.txt` | It wasn't in `.venv`, so the AgentCore entry point had never been imported locally | Installed and pinned `>=1.28,<2` after checking `BedrockAgentCoreApp.run(port=8080)` and its `/ping` and `/invocations` routes |
| The L2 `Runtime` might grant broad Bedrock access by default | Its generated role matches AWS's documented baseline (ECR, logs, X-Ray, metrics, workload identity) and has no Bedrock permission | Bedrock is added only with `-c model_id`, scoped to that model's ARNs. `tests/test_infra.py` asserts this |
| `RuntimeAuthorizerConfiguration.using_iam()` writes an authorizer block | IAM is the runtime's default, so the template has no `AuthorizerConfiguration` at all | Kept the explicit call for readability; the test asserts no JWT authorizer is present |
| DynamoDB request shapes from memory | Checked against botocore's API model: `status` is a reserved word, `ExclusiveStartKey` values are typed attribute maps | The contract test validates every fake-client request against botocore's model whenever botocore is installed |
| The old Dockerfile ran | `/app` is owned by root and the process runs as `appuser`, so creating `triage.db` there would fail | `TRIAGE_DB=/home/appuser/triage.db`; a multi-stage Dockerfile with `agentcore` and `api` targets |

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
