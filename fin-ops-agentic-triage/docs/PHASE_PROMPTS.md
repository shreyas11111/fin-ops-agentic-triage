# Claude Code prompts, one session per phase

Run `claude` in the repo root. CLAUDE.md is read automatically. Paste the kickoff prompt first,
then one phase prompt per session. Review and run everything before starting the next phase.

## Kickoff (first session)

```text
Read CLAUDE.md, README.md and every file in triage/, evals/, tests/ and docs/. Then give me:
(1) a short explanation of how a transaction flows through the system, file by file;
(2) anything that looks wrong, fragile or untested;
(3) your plan for the phase I name next, as a file-by-file list.
Don't change any code in this step.
```

## Phase 1: real models

```text
Phase 1: real models. Make StrandsBedrockProvider work end to end and produce real eval results.
- Check the installed strands-agents API (Agent, BedrockModel, how to read the response text and token
  usage) and fix triage/llm.py to match.
- Parse model JSON robustly, with one repair retry that resends the validation error. Retry throttling
  with exponential backoff and jitter.
- Add `--compare` to evals/run_evals.py: run the golden set on BEDROCK_MODEL_ID and BEDROCK_MODEL_ID_B,
  and write a comparison table (unsafe auto-resolutions, route/category accuracy, p50/p95 latency,
  tokens and estimated cost per transaction from the PRICE_* variables) to evals/results/ and the README.
- Unit tests use a fake agent; no test calls AWS. Mock-provider behavior must not change.
Done when: I can run both commands from the README and the results are recorded.
```

## Phase 2: orchestration and MCP tools

```text
Phase 2: orchestration and tools.
- Make the LangGraph graph the default orchestrator in app/api.py and app/agentcore_entry.py; keep the
  local runner for offline tests.
- Add tests/test_parity.py: when langgraph is installed, the graph and the local runner produce
  identical decisions on every golden case (skip cleanly when it isn't installed).
- Add app/mcp_server.py using the MCP Python SDK: tools `triage_transaction` and `list_escalations`,
  both calling the same pipeline. Validate inputs with the existing models.
- Document how to connect an MCP client to it in the README.
Done when: the parity test passes and an MCP client can call both tools locally.
```

## Phase 3: infrastructure as code

```text
Phase 3: infrastructure as code with AWS CDK (Python), in infra/.
- First, check the current Amazon Bedrock AgentCore Runtime documentation for private VPC support in my
  region. If it fits, run the workflow on AgentCore Runtime; if not, use ECS Fargate. Record the decision
  and the evidence in docs/DECISIONS.md before writing the stack.
- VPC across two AZs. Workload subnets have no internet route. Interface endpoints for the AWS services the
  service uses (Bedrock runtime, ECR, CloudWatch Logs, Secrets Manager, KMS, STS) and gateway endpoints
  for S3 and DynamoDB. Run the Salesforce sync in its own integration subnet, the only subnet routed to a
  NAT gateway; note in docs that a NAT gateway doesn't restrict destinations, so production adds an egress
  firewall allowlist or private connectivity.
- DynamoDB tables for the action log and escalations (customer-managed KMS key, point-in-time recovery).
  Add triage/store_dynamodb.py implementing the same interface as triage/store.py, with a conditional
  write for idempotency; select it with STORE=dynamodb.
- A Secrets Manager secret for the Salesforce credentials (values set by me, never in code).
- Expose the API through API Gateway with IAM authorization and a VPC link; nothing is public.
- Least-privilege IAM: invoke only the configured model ARNs, read and write only the two tables, read
  only the one secret.
- Run cdk-nag AwsSolutions checks; fix findings or document each suppression.
- Demo-friendly removal: cdk destroy removes everything that bills.
Done when: cdk deploy and cdk destroy both work, and a signed request reaches the service.
```

## Phase 4: observability

```text
Phase 4: observability.
- Emit CloudWatch embedded-metric-format logs from triage/telemetry.py: per-step latency, route,
  category, escalation reason, invalid model outputs, model errors and throttles, tokens and estimated cost.
- In CDK, two dashboards. Executive: transactions, automation rate, escalations by reason, Salesforce
  Cases created, estimated analyst minutes saved (from MINUTES_PER_MANUAL_CASE, labeled on the dashboard
  as an assumption). Engineering: p50/p95 latency by step, invalid-output rate, errors, throttles,
  tokens and cost.
- Alarms on invalid-output rate, error rate and p95 latency.
- Extend evals/load_test.py with a rate-limited mode that calls the deployed endpoint.
Done when: a load-test run fills both dashboards and a forced failure fires an alarm.
```

## Phase 5: Salesforce integration

```text
Phase 5: Salesforce integration.
- Add salesforce/ with source-format metadata for custom Case fields: Triage_Txn_Id__c (external ID,
  unique), Triage_Category__c, Triage_Reasons__c, Agent_Rationale__c, Policy_Citations__c, plus
  setup steps for an OAuth client-credentials app in a Developer Edition org.
- Add triage/integrations/salesforce.py: token caching, upsert of a Case by the Triage_Txn_Id__c external
  ID, retries with backoff, and clear errors. Check the current Salesforce REST API docs first.
- Use an outbox: the escalation is saved first, then synced to Salesforce; failed syncs are retried and
  never create duplicates.
- Tests use a fake HTTP layer; no test calls Salesforce.
Done when: one escalation creates exactly one Case, even when the sync is retried three times.
```

## Phase 6 (stretch): Agentforce analyst assistant

```text
Phase 6 (stretch): an Agentforce agent in salesforce/ that explains an escalated Case to an analyst:
why it escalated, the rule findings and the cited policy, read from the Case fields. Keep it to one
topic and one read-only action (a Flow or an Apex invocable method). Check the current Agentforce
developer documentation for how to define and deploy it, and write the setup and test steps,
including five test utterances with expected answers.
Done when: asking "why was this escalated?" on a Case returns the reasons with citations.
```

## Phase 7: release controls and hand-off

```text
Phase 7: release controls and hand-off.
- A release stage, read at runtime, with three values: READ_ONLY (never execute; every case goes to a
  person with the recommendation), HUMAN_APPROVED (auto-eligible cases wait for one-click approval through
  POST /v1/approvals/{txn_id}, which executes idempotently), LIMITED_AUTO (current behavior). Plus a
  per-category allow list. Changing the stage needs no deploy. Add tests for each stage.
- docs/READINESS.md: an AI-readiness scorecard for this synthetic use case (data, process, risk,
  integration, ownership), each scored with evidence.
- docs/DECISIONS.md: every key decision with alternatives and reasons.
- docs/DEMO.md: the three demo moments step by step, with exact commands and expected output.
- scripts/teardown.sh and a pre-demo checklist.
Done when: I can switch READ_ONLY to HUMAN_APPROVED live and the demo runs from DEMO.md alone.
```

## After every phase

```text
Explain this phase's changes to me as if I'll be questioned on them in an interview.
Then quiz me with five questions, one at a time.
```
