# Runbook

## Run locally

```bash
python -m unittest discover -s tests -v
python -m evals.run_evals
pip install -r requirements.txt && uvicorn app.api:app --reload    # dashboard at /dashboard
python scripts/demo.py                                             # the full local demo (docs/DEMO.md)
```

MCP server: `python -m app.mcp_server` (stdio). Tools `triage_transaction` (dry run unless `execute=true`) and `list_escalations`. See the README for client setup.

Mock Salesforce org: `uvicorn app.mock_salesforce:build_app --factory --port 8001`. It serves the Case console at `/`.

| Endpoint | What it does |
| --- | --- |
| `GET /health` | Provider, demo mode, current release stage |
| `POST /v1/triage` | `{"transaction": {...}}`: triage one exception |
| `POST /v1/history` | `{"transaction": {...}}`: record a settled payment for duplicate checks (never triaged) |
| `GET /v1/escalations`, `GET /v1/metrics` | Open escalations (limit 1 to 500); store counts |
| `GET /v1/observability`, `GET /dashboard` | Executive and engineering views and alarms as JSON; the dashboard page |
| `GET /v1/salesforce/outbox`, `POST /v1/salesforce/sync`, `POST /v1/salesforce/requeue-failed` | Outbox counts and recent failures; sync now; retry dead letters |
| `GET`/`PUT /v1/release-controls` | Current stage and category allow list; change them (applies to the next transaction) |
| `GET /v1/approvals`, `POST /v1/approvals/{txn_id}`, `POST /v1/approvals/{txn_id}/reject` | Pending approvals; approve (executes once) or reject (to the analyst queue). Body `{"approver": "..."}` |
| `GET`/`PUT /v1/demo/faults` | `DEMO_MODE=1` and the mock provider only: fault rate and simulated latency |

Input is rejected with a 422 when: `amount` (or `instructed_amount`, `settled_amount`) is not a finite number, `created_at` is not ISO 8601 with a timezone offset (`2026-11-02T10:00:00Z`), or `related_txn_ids` is not a list. Timestamps are stored normalised to UTC.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `LLM_PROVIDER` | `mock` | `mock` or `bedrock` |
| `BEDROCK_MODEL_ID` | none | Required for `bedrock` |
| `BEDROCK_MODEL_ID_B` | none | Second model for `run_evals --compare` |
| `AWS_REGION` | `us-east-1` | Bedrock region |
| `ORCHESTRATOR` | `langgraph` | `langgraph` (production) or `local` (no optional packages). Applies to the API, AgentCore and MCP entry points |
| `TRIAGE_DB` | `triage.db` | SQLite file for the API (relative to the working directory) and the MCP server (relative to the repo root). The container sets `/home/appuser/triage.db` |
| `STORE` | `sqlite` | `sqlite` (local) or `dynamodb` (set by the stack in AWS). Anything else fails at startup |
| `TRIAGE_ACTIONS_TABLE`, `TRIAGE_ESCALATIONS_TABLE`, `TRIAGE_HISTORY_TABLE` | none | DynamoDB table names, required with `STORE=dynamodb`; the stack sets them |
| `METRICS_FILE` | `logs/metrics.jsonl` | Where the API appends EMF metric lines (the dashboard reads them back) |
| `MINUTES_PER_MANUAL_CASE` | `12` | Assumption behind "analyst hours saved"; the dashboard labels it as one |
| `ALARM_WINDOW`, `ALARM_INVALID_OUTPUT_RATE`, `ALARM_MODEL_ERROR_RATE`, `ALARM_P95_LATENCY_MS` | `50`, `0.05`, `0.05`, `1500` | Alarm window (transactions) and thresholds |
| `SALESFORCE_SYNC` | off | `1` starts the outbox sync worker; needs the three `SF_*` variables and `STORE=sqlite` |
| `SF_MY_DOMAIN_URL`, `SF_CLIENT_ID`, `SF_CLIENT_SECRET` | none | My Domain URL and the External Client App's consumer key and secret. Environment only, never in code |
| `SALESFORCE_SYNC_INTERVAL_S` | `2` | Seconds between sync passes |
| `RELEASE_STAGE` | `LIMITED_AUTO` | Starting stage until someone changes it at runtime (`READ_ONLY`, `HUMAN_APPROVED`, `LIMITED_AUTO`) |
| `AUTO_CATEGORIES` | all | Comma-separated categories allowed to automate, for example `AMOUNT_MISMATCH,ACH_RETURN` |
| `DEMO_MODE` | off | `1` enables the fault-injection endpoints |
| `MOCK_FAULT_RATE`, `MOCK_LATENCY_MS` | `0`, `0` | Mock provider only: share of calls returning invalid output; simulated latency |
| `AUTO_LIMIT_USD` | `10000` | Nothing above this is ever auto-resolved |
| `MIN_CONFIDENCE` | `0.80` | Classification confidence required to auto-resolve |
| `AMOUNT_TOLERANCE_USD` | `1.00` | Settlement differences auto-adjusted at or below this |
| `PRICE_INPUT_PER_1K`, `PRICE_OUTPUT_PER_1K` | unset | Token prices (USD per 1,000) for model A. `--compare` shows cost as "not set" without them; `Usage.est_cost_usd` treats unset as 0 |
| `PRICE_INPUT_PER_1K_B`, `PRICE_OUTPUT_PER_1K_B` | unset | Token prices for model B |

## Deploy to AWS

One CDK stack, `FinOpsTriage`, in us-east-1. Run every command from the repo root with the venv active.

**Cost while deployed (us-east-1 list prices, check before deploying):**

| Item | Approx. cost |
| --- | --- |
| 3 interface endpoints × 2 AZs | about $45/month |
| Bedrock runtime endpoint (only with `-c model_id`) | about $15/month more |
| KMS key + secret | about $1.40/month |
| AgentCore Runtime, DynamoDB on demand, logs, Bedrock tokens | usage only |

No NAT gateway, no load balancer, nothing idle except the endpoints.

**1. Tools, once.** AWS CLI v2, Docker (the image is built for ARM64: native on Apple Silicon, needs buildx/QEMU on x86) and Node 18+. Then:

```bash
pip install -r requirements.txt -r infra/requirements.txt
python -m unittest tests.test_infra -v       # synth + cdk-nag, no AWS needed
aws sts get-caller-identity                  # confirms which account you're about to deploy to
```

**2. Choose the AZs.** AgentCore only accepts subnets in AZ IDs `use1-az1`, `use1-az2` and `use1-az4` (`use1-az6` needs platform V2). AZ names map to different IDs in each account, so look yours up and pick two:

```bash
aws ec2 describe-availability-zones --region us-east-1 --zone-ids use1-az1 use1-az2 use1-az4 --query "AvailabilityZones[].ZoneName" --output text
```

**3. Bootstrap, once per account and region.** This creates CDK's asset bucket and ECR repository:

```bash
npx aws-cdk@2.1149.0 bootstrap aws://<account-id>/us-east-1
```

**4. Deploy.** Leave out `model_id` to run the mock provider (no Bedrock cost or permission). The deploying principal needs `iam:CreateServiceLinkedRole`, because AgentCore creates `AWSServiceRoleForBedrockAgentCoreNetwork` for its network interfaces.

```bash
npx aws-cdk@2.1149.0 deploy -c azs=<az-a>,<az-b>
npx aws-cdk@2.1149.0 deploy -c azs=<az-a>,<az-b> -c model_id=<Bedrock model or inference-profile ID>
```

The outputs give `RuntimeArn`, `InvokerRoleArn`, `SalesforceSecretArn` and the table names.

**5. A signed request.** Called as the invoker role, which can do nothing but invoke this runtime:

```bash
python scripts/invoke_runtime.py --runtime-arn <RuntimeArn> --role-arn <InvokerRoleArn> --case r01
python scripts/invoke_runtime.py --runtime-arn <RuntimeArn> --role-arn <InvokerRoleArn> --case r03
aws dynamodb scan --table-name <EscalationsTable> --select COUNT
```

Expect `r01` → `AUTO_RESOLVE`, `executed: true` (`false` if you run it again, which proves idempotency). Expect `r03` → `ESCALATE`, with one item in the escalations table. Assuming the role needs `sts:AssumeRole` on it in your own IAM policy.

**6. The Salesforce secret (optional before Phase 5).** It's created with a random placeholder. Set the real values by hand, never in code:

```bash
aws secretsmanager put-secret-value --secret-id <SalesforceSecretArn> --secret-string file://sf-credentials.json
```

**7. Destroy.** Pass the same context you deployed with:

```bash
npx aws-cdk@2.1149.0 destroy -c azs=<az-a>,<az-b>
```

What's left afterwards, on purpose or outside the stack's control:

| Left behind | Why | Cost |
| --- | --- | --- |
| KMS key | Waits 7 days in pending deletion, the shortest window AWS allows | |
| CDK bootstrap stack and its images | Shared by every CDK app in the account; remove with `aws cloudformation delete-stack --stack-name CDKToolkit` once the bucket and repository are empty | pennies |
| Log groups under `/aws/bedrock-agentcore/runtimes/` | Created by the service, not the stack | pennies; delete by hand |

## When something goes wrong

| Symptom | Likely cause | What to do |
| --- | --- | --- |
| Escalation rate jumps | A model or upstream data change | Check `errors` in recent results; run the Bedrock evals; compare with the last good run |
| Many `intake output invalid` errors | Model returning non-JSON | Confirm the model ID; check the prompt wasn't edited; the pipeline escalates safely meanwhile |
| An auto-resolution was wrong | A rule gap or a missing golden case | Set `AUTO_LIMIT_USD=0` to pause all automation, add the case to the golden set, fix, and re-run evals before re-enabling |
| `model_throttled` events in the logs | Bedrock quota for the model | Each call retries up to 4 times with jittered backoff, then escalates. Lower concurrency, or request a quota increase |
| `model_output_repair` events | The model's first reply failed validation | Expected occasionally. If frequent, compare models with `--compare` and look at the error text in the event |
| Errors like `AccessDeniedException` | Model access not enabled, or wrong model or region | Enable the model in the Bedrock console; some models need an inference-profile ID (for example `us.` prefix) instead of the base model ID |
| Findings start with `red flag:` | A fraud or risk signal outside the claimed category | Working as designed: the case needs a person. If it fires on legitimate traffic, change `rules.red_flags` with a golden case, never by loosening the gate |
| Errors starting `validate:` | A rule raised, usually on bad history data | The case escalated safely. Fix the data or the rule, and add a golden case |
| Service fails at startup with `install langgraph` | `ORCHESTRATOR=langgraph` (the default) without the package | `pip install -r requirements.txt`, or set `ORCHESTRATOR=local` deliberately. It never falls back on its own |
| MCP server fails with `No module named 'mcp.server.fastmcp'` or `mcp.server.mcpserver` | mcp 1.x installed | `pip install 'mcp>=2.3,<3'` |
| An MCP client "triaged" something but nothing changed | The tool defaults to a dry run (`mode: recommend`) | Working as designed. Pass `execute=true` to act |
| Duplicate checks never confirm | History not loaded | Confirm originals are observed before duplicates arrive. In AWS, check that `STORE=dynamodb` and that the original is in the history table (rows expire after 7 days) |
| `cdk synth` fails with `ValidationFailed` and an `AwsSolutions-...` ID | cdk-nag found something new | Fix it. Only if it's genuinely needed, acknowledge that exact ID next to the resource with a reason |
| Deploy fails creating the runtime, mentioning subnets or AZs | Subnets in an AZ ID AgentCore doesn't support | Redo step 2 and pass the right `-c azs=` |
| Runtime fails to start, image pull or log errors | A missing endpoint or a non-ARM64 image | The stack builds `--platform linux/arm64`; check the ECR, S3 and Logs endpoints exist and the image built for arm64 |
| `invoke_runtime.py` returns `AccessDeniedException` | Calling without the invoker role, or not allowed to assume it | Pass `--role-arn <InvokerRoleArn>` and allow `sts:AssumeRole` on it |
| Startup fails: `STORE=dynamodb needs TRIAGE_..._TABLE` | Table env vars missing outside the stack | Set all three, or use `STORE=sqlite` |
| Alarm `invalid-output-rate` in ALARM | The model is returning output that fails validation (or demo faults are on) | Every one escalated, so nothing unsafe happened. Check `PUT /v1/demo/faults` is 0 in a demo; otherwise compare models with `--compare` and read `errors` |
| Alarm `model-error-rate` in ALARM | Throttling, access denied or network to the model | Check `model_throttled` events and the model's quota or access |
| Escalations jump to 100% after a change | Someone switched to READ_ONLY, or a category was unticked | `GET /v1/release-controls`; the `release_controls_changed` event in the log says who and when |
| Outbox `PENDING` keeps growing | Salesforce unreachable or rejecting the token | `GET /v1/salesforce/outbox` → `recent_failures`; check the `SF_*` variables and the integration user |
| Outbox rows `FAILED` | A permanent error, such as a bad field or permission, or retries exhausted | Fix the cause, then `POST /v1/salesforce/requeue-failed`. Re-syncing is safe: it upserts by transaction ID |
| Startup fails: `Salesforce sync needs STORE=sqlite` or `HUMAN_APPROVED needs STORE=sqlite` | The DynamoDB store has no outbox or approvals table yet | Use SQLite for these features, or turn them off |
| An approval returns 409 | The stage is READ_ONLY, which blocks approvals too | Switch to HUMAN_APPROVED or LIMITED_AUTO first |

## Changing behavior safely

Every change to prompts, rules, limits or models goes through the same steps: add or update golden cases, run `python -m evals.run_evals` for both providers, and merge only if the gate passes.
