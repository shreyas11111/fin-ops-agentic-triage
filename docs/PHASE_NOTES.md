# Phase notes

## Phase 1: real models

### What was built

- `triage/llm.py`: `StrandsBedrockProvider` now works against strands-agents 1.65.0. Each model call:
  1. builds a fresh Strands `Agent` (explicit history, SDK retries off);
  2. retries **only throttling**, up to 4 attempts, with exponential backoff and full jitter (`delay = random() × min(20 s, 1 s × 2^attempt)`);
  3. parses the JSON and validates it with the same parsers the pipeline uses;
  4. if invalid, sends **one** repair turn containing the exact validation error, then gives up.
  Token usage from both calls is summed, because both are paid for.
- `triage/steps.py`: any exception around a model call now escalates with an `errors` entry. Before, a Bedrock `AccessDeniedException` crashed the run.
- `evals/run_evals.py --compare`: runs the golden set on `BEDROCK_MODEL_ID` and `BEDROCK_MODEL_ID_B` and writes a table (unsafe auto-resolutions, route/category/action accuracy, p50/p95 latency, tokens and cost per transaction, gate status) to `evals/results/compare_<timestamp>.{md,json}` and between markers in the README.
- Tests: `tests/test_llm.py` (11 tests with a fake agent: parsing, repair, backoff, jitter, give-up, non-retryable errors, pipeline escalation) and `tests/test_evals.py` (5 tests for compare). No test touches AWS. Mock-provider eval results are unchanged.

### Key decisions and the alternatives rejected

- **We own the retry loop; the SDK's and botocore's are off.** Alternative: keep Strands' `ModelRetryStrategy`. Rejected because three stacked retry layers multiply attempts, the SDK default has no jitter and can wait up to 240 s, and we couldn't unit-test it without the SDK.
- **Full jitter rather than fixed exponential.** With many workers throttled at once, fixed delays make them all retry at the same moment and get throttled again.
- **Exactly one repair.** Alternative: loop until valid. Rejected: each loop costs tokens and latency, and a model that fails twice on the same input is telling you something a human should see.
- **Fresh agent per call, not one agent per step.** A throttled call that raised mid-conversation could leave a dangling user message in a reused agent. Explicit history is also easier to audit.
- **Cost shows "not set" without prices**, rather than $0, and model B never borrows model A's price.
- **The mock `--compare` run never writes the README**, so test runs can't overwrite real results.

### What to test by hand

1. `python -m unittest discover -s tests -v`: 25 tests pass.
2. `python -m evals.run_evals`: gate passes, same numbers as before (amt-05 is still the one safe miss).
3. `python -m evals.run_evals --compare`: offline mock comparison prints a table and writes `evals/results/compare_*.md`.
4. With AWS: set the variables from the README and run `python -m evals.run_evals --provider bedrock`, then `--compare`. Check that the README table is filled in, and read every MISS.
5. Break it on purpose: set `BEDROCK_MODEL_ID` to a model you have no access to. Every case should escalate with an `AccessDenied` error in `errors`, and nothing should crash.

### Interview questions

**Why not use the SDK's built-in retry?** It stacks with botocore's retries, it has no jitter, and it hides the behaviour inside a dependency. One retry owner in our code is bounded, logged (`model_throttled`) and unit-tested with a fake clock.

**Isn't a repair turn letting the model talk its way past validation?** No. The repair only gets a second chance to produce well-formed output. The result is validated again, then the rules, allowed-actions list and policy gate still decide. An invented citation that gets "repaired" to a real one still has to pass the gate.

**How do you compare two models fairly?** Same golden set, same code, run serially, measuring safety first (unsafe auto-resolutions must be 0), then accuracy, then latency and cost per transaction at each model's own price. A cheaper model only wins if the gate still passes.

## Between phases 1 and 2: safety fixes from the kickoff review

### What was built

- `triage/models.py`: amounts must be finite. `created_at` must be ISO 8601 with an offset and is stored in UTC. `related_txn_ids` must be a list.
- `triage/rules.py`: `red_flags()` runs whatever the claimed category: a payee who isn't the account holder (except on disbursements), a withdrawal at the review threshold, or an ACH return code on a case not triaged as an ACH return. Any flag means escalate only. The ACH and amount-mismatch branches now check `txn_type`.
- `triage/policy_gate.py` and `rules.py`: limit checks are written so NaN escalates.
- `triage/steps.py`: the validate step escalates on any exception.
- 10 new tests in `tests/test_safety.py` and golden cases `ach-09` and `ach-10`. All of them fail on the old code: the eval gate reported 2 unsafe auto-resolutions.

### Key decisions and the alternatives rejected

- **Defense in depth for NaN.** Rejecting it when the input is read in is the main fix. The NaN-safe comparison in the gate covers any other path that builds a `Transaction` directly.
- **Red flags remove automation instead of failing the checks.** This mirrors how the auto limit works: the category's own checks still report what they found, which keeps the analyst's findings readable.
- **Disbursements are exempt from the payee check**, because paying a third party is what a disbursement is.

### What to test by hand

1. `python -m unittest discover -s tests -v`: 35 tests pass.
2. `python -m evals.run_evals`: 31 cases, 0 unsafe.
3. Revert `triage/` with `git stash push -- triage/` and run the evals again: the gate fails with 2 unsafe auto-resolutions. Then `git stash pop`.
4. `python -m evals.load_test --n 2000`: still 584 auto-resolved, so the fixes didn't cost any legitimate automation on the synthetic day.

### Interview questions

**How did a NaN get through a positive-amount check?** IEEE 754 makes every comparison with NaN false, so `nan <= 0` is false (it passes) and `nan > limit` is false (it passes too). The fix is to reject it at the boundary and to write safety checks so the false branch escalates.

**Why not let the model's category decide which checks run?** The category is model output. If it decides which checks run, a misclassification or a prompt injection can skip a fraud check. Red flags are evaluated in code for every case.

**Didn't this reduce automation?** On the 2,303-case synthetic day, no: 584 auto-resolved before and after. Each red flag targets a combination that should never be automated.

## Phase 2: orchestration and MCP tools

### What was built

- `triage/runner.py`: `make_runner()` chooses the orchestrator once for the API, AgentCore and MCP. LangGraph is the default. `ORCHESTRATOR=local` uses the sequential runner. A missing langgraph fails at startup instead of falling back.
- **Dry run.** `pipeline.run(txn, dry_run=True)` and `run_with_graph(..., dry_run=True)` end in a new `recommend` step that writes nothing. The trace records what would have happened (`"would": "act"`).
- `tests/test_parity.py`: for all 31 golden cases, executing and dry-run, the graph and the local runner produce identical results: decision, errors, citations, idempotency key, step-by-step trace and store contents. Skipped without langgraph.
- `app/mcp_server.py`: an MCP server (mcp 2.x `MCPServer`, stdio) with `triage_transaction(transaction, execute=false)` and `list_escalations(limit=20)`. Invalid input returns a tool error.
- `tests/test_mcp_server.py`: 5 tests through a real in-process MCP client. Skipped unless mcp 2.x is installed.
- CI: a second job installs `requirements.txt`, checks that the optional packages import, and runs the full suite. The first job stays dependency-free.

### Key decisions and the alternatives rejected

- **The MCP tool is recommend-only by default.** Alternative: behave like `POST /v1/triage` and always execute. Rejected because the typical MCP caller is a model, and exploring shouldn't move money. `execute=true` is explicit and shows up in the tool call. The gate still decides either way.
- **Dry run as a workflow step**, not a store that swallows writes. A swallowing store would still seed duplicate-check history and would hide the mode from the trace.
- **No silent fallback to the local runner.** Previously the API defaulted to `local`, so production might never have run the graph.
- **Keep the local runner.** It keeps CI and the evals free of dependencies, and the parity test lets it stand in for the graph.
- **Version-gated MCP tests.** The machine's Anaconda Python has mcp 1.27, where the server import fails. Skipping on "mcp importable" alone would have errored there.

### What to test by hand

1. `python -m unittest discover -s tests -v`. In the venv, 44 tests run with none skipped. Without optional packages, 7 are skipped.
2. `python -m evals.run_evals`: the gate passes (unchanged).
3. `uvicorn app.api:app` and `POST /v1/triage`: the response `trace` ends in `act` or `escalate` and comes from the graph.
4. `claude mcp add` (README command), then ask Claude Code to triage the R01 example. Expect `mode: recommend`, `route: AUTO_RESOLVE`, `executed: false`. Ask again with execute, then `list_escalations` after an R03.
5. Uninstall langgraph in a scratch venv and start the API: it should refuse to start, and `ORCHESTRATOR=local` should work.

### Interview questions

**Why keep two orchestrators?** The graph is what production runs. The local runner keeps the core and CI dependency-free, so a safety test can never be skipped because a package is missing. The parity test makes them interchangeable: if they ever diverge, CI fails.

**An MCP client is a model. How do you stop it acting on its own?** Three layers. The tool defaults to a dry run. Executing needs an explicit `execute=true` that shows up in the client's tool-call log. And even then the model only supplies the input: rules, allowed actions and the policy gate decide, exactly as for the HTTP API.

**What did you have to change because of the SDK version?** mcp 2.0 renamed `FastMCP` to `MCPServer`. Code written from older tutorials fails on import. I verified the API against the installed source, pinned `mcp>=2.3,<3`, and version-gated the tests after the machine's mcp 1.x Python surfaced the problem.

## Phase 3: infrastructure as code

### What was built

- **The decision first.** `docs/DECISIONS.md` records why the service runs on AgentCore Runtime in VPC mode rather than Fargate, with the AWS docs and installed-source evidence, before any stack code.
- `infra/` (AWS CDK, Python): one stack, `FinOpsTriage`, in three constructs.
  - `network.py`: a VPC across two pinned AZs with isolated subnets only (no internet gateway, no NAT). Gateway endpoints for S3 and DynamoDB. Interface endpoints for ECR api, ECR dkr and CloudWatch Logs, plus Bedrock runtime only when a model is configured. Flow logs of rejected traffic.
  - `storage.py`: a customer-managed KMS key; actions, escalations (with a `by_status` index) and history (with a TTL) tables, on demand with point-in-time recovery; the Salesforce secret, created with a placeholder.
  - `agent_runtime.py`: the ARM64 image built from the Dockerfile's `agentcore` target, running in the isolated subnets and invokable only through IAM. Exact DynamoDB actions per table. Bedrock only for the configured model. An invoker role that can do one thing.
- `triage/store_dynamodb.py`: `DynamoStore` (a conditional put for idempotency) and `DynamoHistory`. `make_persistence()` picks SQLite or DynamoDB once from `STORE`, for every entry point.
- `scripts/invoke_runtime.py`: one SigV4-signed `InvokeAgentRuntime` call, made as the invoker role.
- Tests: `tests/test_store_contract.py` (the same contract run on SQLite and on a fake DynamoDB client, with requests validated against botocore's model) and `tests/test_infra.py` (synth with cdk-nag, plus assertions on network, encryption and IAM). CI gains an `infra-synth` job.

### Key decisions and the alternatives rejected

- **AgentCore over Fargate.** The entry point already existed, invocation is IAM-authorized by the service, and there's no load balancer or idle task. Fargate would have needed a private load balancer, autoscaling and a service to keep warm.
- **No API Gateway, a deliberate departure from the phase prompt.** A VPC link needs a load balancer to target, and AgentCore doesn't have one. Its invoke API is already IAM-only, so a gateway would be a second auth layer and a second bill, and no fewer principals could reach the service.
- **Only the endpoints the runtime calls.** KMS isn't needed because DynamoDB calls it for us, STS because AgentCore supplies the credentials, Secrets Manager because nothing reads the secret yet. Each endpoint left out saves about $15/month.
- **NAT and the integration subnet deferred to Phase 5**, when something actually needs to leave the VPC.
- **History moved to DynamoDB**, because otherwise a fresh runtime session could never confirm a duplicate.
- **Acknowledge cdk-nag findings by exact ID, next to the resource.** The alternative, a stack-level `AwsSolutions-IAM5` suppression, would also hide the next wildcard someone adds.
- **The mock provider when no model is passed.** You can deploy and prove the network, IAM and data path with zero model cost and zero Bedrock permission.

### What to test by hand

1. `python -m unittest discover -s tests -v`. In the venv with `infra/requirements.txt` installed, 68 tests run with none skipped. With the standard library alone, 16 skip.
2. `python -m evals.run_evals`: the gate passes, unchanged.
3. Break the gate: in `infra/agent_runtime.py`, change the escalations grant to `storage.escalations.grant_read_write_data(role)` and run `python -m unittest tests.test_infra`. The exact-actions test fails. Then delete one `Acknowledgment` and watch synth fail with `ValidationFailed`. Revert both.
4. `npx aws-cdk@2.1149.0 synth -c azs=...` and read `cdk.out/FinOpsTriage.template.json`: no `InternetGateway`, no `NatGateway`, `NetworkMode: VPC`.
5. With AWS (RUNBOOK, Deploy to AWS): deploy, run `invoke_runtime.py` for `r01` twice (`executed` true, then false) and for `r03` (one row in the escalations table), call it *without* `--role-arn` as a principal that has no invoke permission (expect `AccessDeniedException`), then destroy and check what's left.

### Interview questions

**"Nothing is public", but the AgentCore endpoint is on the internet. Isn't that a contradiction?** The workload has no route to the internet in either direction: no public subnets, no internet gateway, no NAT. Callers reach a regional AWS API, like DynamoDB's, that only accepts SigV4 requests from principals granted `InvokeAgentRuntime` on this runtime. If even that is too open, the next step is an AgentCore interface endpoint, so callers inside a VPC never leave it.

**How do you keep idempotency once there are many containers?** The guarantee moved from a SQLite primary key to a DynamoDB conditional write, `attribute_not_exists(idempotency_key)`. The check and the write are one atomic operation, so two concurrent retries can't both execute. The same contract tests run against both stores.

**Why did you acknowledge cdk-nag findings instead of fixing them?** Each acknowledged finding is either AWS's documented baseline for an AgentCore runtime (log-group prefixes, `ecr:GetAuthorizationToken`, X-Ray, which can't be scoped) or a CDK-standard KMS grant on a single key. Each is named by its exact ID with a reason, so a reviewer can challenge the reason, and any new wildcard still fails CI.
