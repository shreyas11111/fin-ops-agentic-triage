# Fin-ops agentic triage

**Multi-agent triage of transaction exceptions for a broker-dealer operations team, where the model reasons and the code decides.**

Routine exceptions (a retryable ACH return, a confirmed duplicate payment, a settlement off by cents) are resolved automatically with a policy citation and an audit record. Everything else reaches an analyst with the agent's reasoning, the rule findings and the relevant policy already attached, so nobody starts from scratch.

> **About this project.** This is a from-scratch reference implementation, inspired by production agentic work I've done for financial-services clients. It runs entirely on synthetic data and synthetic policies, and contains no client code, data or documents.

## Run the demo (one command, no cloud accounts)

```bash
python3.12 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt
python scripts/demo.py
```

Then open the **dashboard** at `http://localhost:8000/dashboard` and the **Case console** at `http://localhost:8001/`. A synthetic day flows through triage:

- Routine cases auto-resolve, and escalations sync to Salesforce Cases (a local mock org).
- The executive and engineering dashboards fill, and alarms evaluate.
- An analyst assistant explains any Case from its fields.
- Release controls switch READ_ONLY → HUMAN_APPROVED → LIMITED_AUTO live.

The model is the deterministic mock, so nothing needs AWS, Bedrock or a Salesforce org. [docs/DEMO.md](docs/DEMO.md) is the 15-minute script, with expected output.

## Architecture

```mermaid
flowchart LR
    U[Upstream ops systems] --> API[FastAPI service layer]
    subgraph G[LangGraph workflow: every step and edge defined in code]
        I[Intake agent<br/>Strands on Bedrock] --> R[Rule checks<br/>deterministic]
        R --> P[Policy retrieval<br/>section-aware chunks]
        P --> S[Resolution agent<br/>Strands on Bedrock]
        S --> GT{Policy gate<br/>deterministic}
    end
    API --> I
    RC[Release controls<br/>READ_ONLY / HUMAN_APPROVED / LIMITED_AUTO] --> GT
    GT -->|eligible, LIMITED_AUTO| A[Idempotent action log]
    GT -->|eligible, HUMAN_APPROVED| AP[One-click approval] --> A
    GT -->|anything else| Q[Analyst queue + outbox]
    Q -->|upsert by Triage_Txn_Id__c| SF[Salesforce Case<br/>+ read-only analyst assistant]
    G -. EMF metrics .-> O[Dashboards + alarms]
    E[Eval suite in CI] -. blocks regressions .-> G
```

The LLM works inside two steps: classifying the exception and drafting a resolution. It never decides which step runs next, and it can only propose actions the rule engine has already allowed. The policy gate makes the final call in code, and the release stage can only take automation away.

## What this project demonstrates

| Skill | Where it lives |
| --- | --- |
| Retrieval with citations | `triage/retrieval.py`: section-aware chunks with document and section headers; every automated action must cite a real policy section, and invented citations fail validation |
| Multi-agent workflow | `triage/steps.py` and `triage/graph.py`: intake and resolution agents in an explicit LangGraph state graph, with failure handling at every model call |
| Evals | `evals/`: a 31-case golden set with adversarial cases, layered metrics, and a CI gate where one unsafe auto-resolution fails the build |
| Deployment under constraints | `app/`, `Dockerfile`, `docs/ARCHITECTURE.md`: FastAPI service, AgentCore Runtime entry point, and explicit limits on what can ever be automated |
| Tools for other agents (MCP) | `app/mcp_server.py`: the pipeline as two MCP tools; recommend-only unless the caller asks to execute |
| Infrastructure as code | `infra/`: AWS CDK stack with AgentCore Runtime in a VPC with no internet route, KMS-encrypted DynamoDB, least-privilege IAM, and cdk-nag failing synth on any unexplained finding |
| Observability | `triage/telemetry.py`, `triage/observability.py`, `/dashboard`: CloudWatch embedded-metric-format lines, executive and engineering views, three alarms, and fault injection that proves bad model output escalates |
| Salesforce integration | `triage/integrations/salesforce.py`: OAuth client credentials, Case upsert by external ID through a transactional outbox, retries with backoff; `salesforce/` holds the Case field metadata |
| Analyst assistant (Agentforce pattern) | `triage/assistant.py`: one topic, one read-only action, answers only from the Case fields and cited policy, refuses to act |
| Release controls | `triage/release.py`: READ_ONLY, HUMAN_APPROVED and LIMITED_AUTO plus a category allow list, switched live with no deploy; approvals execute exactly once |
| Client handoff | `docs/RUNBOOK.md`, `docs/EVALS.md`, `docs/HANDOFF.md`: how to operate, change and extend it without the original author |

## Quickstart

The core pipeline, tests and evals use only the Python standard library (3.11+), so they run anywhere, including CI, with no cloud access.

```bash
python -m unittest discover -s tests -v     # safety and rule tests
python -m evals.run_evals                   # golden set + threshold gate (mock provider)
python -m evals.load_test --n 2000          # a synthetic day through the pipeline
```

With real models on Amazon Bedrock (needs AWS credentials with `bedrock:InvokeModel` and model access enabled in the console):

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export AWS_REGION=us-east-1
export BEDROCK_MODEL_ID=<model or inference-profile ID you have access to>
python -m evals.run_evals --provider bedrock
LLM_PROVIDER=bedrock uvicorn app.api:app        # LangGraph orchestrator by default
```

To compare two models side by side, set a second model and each model's token prices (per 1,000 tokens, from the Bedrock pricing page for your region). Cost shows as "not set" rather than $0 if prices are missing.

```bash
export BEDROCK_MODEL_ID_B=<second model ID>
export PRICE_INPUT_PER_1K=<A input>    PRICE_OUTPUT_PER_1K=<A output>
export PRICE_INPUT_PER_1K_B=<B input>  PRICE_OUTPUT_PER_1K_B=<B output>
python -m evals.run_evals --provider bedrock --compare
```

This writes `evals/results/compare_<timestamp>.{md,json}` and replaces the table under **Bedrock results** below. Each run costs real money: 31 cases × about 2 model calls × 2 models, plus one repair call for any invalid output.

## Use it from an MCP client

`app/mcp_server.py` exposes the pipeline to any MCP client (Claude Desktop, Claude Code, the MCP Inspector) over stdio. It needs the packages from `requirements.txt` (mcp 2.x).

| Tool | What it does |
| --- | --- |
| `triage_transaction(transaction, execute=false)` | Runs the full pipeline. By default it's a **dry run**: it returns the classification, findings, citations and the route the gate *would* take, and writes nothing. Pass `execute=true` to act (idempotently) or queue for an analyst. The policy gate decides either way. |
| `list_escalations(limit=20)` | Open escalations, newest first (read-only). |

Claude Code, from the repo root (uses the mock provider, so no AWS needed):

```bash
claude mcp add fin-ops-triage -e LLM_PROVIDER=mock -e PYTHONPATH="$PWD" -- "$PWD/.venv/bin/python" -m app.mcp_server
```

Claude Desktop: add this to `claude_desktop_config.json`, with absolute paths. `PYTHONPATH` lets `-m app.mcp_server` resolve whatever directory the client starts in:

```json
{
  "mcpServers": {
    "fin-ops-triage": {
      "command": "/absolute/path/to/fin-ops-agentic-triage/.venv/bin/python",
      "args": ["-m", "app.mcp_server"],
      "env": {"LLM_PROVIDER": "mock", "PYTHONPATH": "/absolute/path/to/fin-ops-agentic-triage"}
    }
  }
}
```

Then ask, for example: "Triage this ACH return: txn_id T-1, account A-1, ACH_DEPOSIT, $500 USD, payee and holder Jane Doe, created 2026-11-02T10:00:00Z, return code R01." The client should report an `AUTO_RESOLVE` recommendation with `executed: false`.

Set `LLM_PROVIDER=bedrock` plus the Bedrock variables to use real models. The database defaults to `triage.db` in the repo root; override it with `TRIAGE_DB`.

## Deploy to AWS

`infra/` is one CDK stack in us-east-1: the service on Amazon Bedrock AgentCore Runtime in isolated subnets (no internet gateway, no NAT), reachable only by a SigV4-signed `InvokeAgentRuntime` call. The action log, the escalation queue and duplicate-check history live in DynamoDB. Without `-c model_id` it runs the mock provider, so you can check the whole path with no model cost.

```bash
pip install -r requirements.txt -r infra/requirements.txt
python -m unittest tests.test_infra -v                     # synth + cdk-nag, offline
npx aws-cdk@2.1149.0 deploy -c azs=<az-a>,<az-b>           # needs AWS credentials and Docker
python scripts/invoke_runtime.py --runtime-arn <RuntimeArn> --role-arn <InvokerRoleArn> --case r01
npx aws-cdk@2.1149.0 destroy -c azs=<az-a>,<az-b>
```

**It costs money while deployed:** about $45/month for three interface endpoints across two AZs, plus about $1.40/month for the KMS key and the secret, plus usage (AgentCore, DynamoDB on demand, logs). Passing a model adds a fourth endpoint (about $15/month) and Bedrock tokens. `cdk destroy` removes everything the stack created. [docs/RUNBOOK.md](docs/RUNBOOK.md#deploy-to-aws) has the full steps: choosing AZs, bootstrapping, setting the secret, and what's left after destroy.

## Current results

Mock provider, measured with the commands above. The mock exercises the harness and every deterministic layer; it doesn't measure model quality. Run the Bedrock evals for that.

| Metric | Result |
| --- | --- |
| Unsafe auto-resolutions | 0 of 31 |
| Route accuracy | 100% |
| Category accuracy | 96.8% (one miss, which still escalated safely) |
| Automated actions with a policy citation | 100% |
| Synthetic day (`load_test --n 2000`) | 2,000 exceptions triaged (plus 303 settled payments to the history feed): 584 auto-resolved, 1,416 escalated |
| Throughput | about 20,000 per second in-process, deterministic layers only |

**Bedrock results:** written by `python -m evals.run_evals --provider bedrock --compare`.

<!-- compare:start -->
_Not run yet._
<!-- compare:end -->

## Design decisions

The key ones, with alternatives, are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md). In short:

1. **Policy lives in code, not prompts.** Limits sit in `triage/config.py` and rules in `triage/rules.py`, reviewed like any other code.
2. **Explicit orchestration.** A LangGraph state graph, so every transaction's path is predictable and traceable.
3. **Fail toward a human.** Invalid model output, low confidence, a missing citation or an unpermitted action all escalate. Nothing fails toward automation.
4. **Safe to retry.** Every action has an idempotency key, so a retry never executes twice.
5. **Evals gate every change.** Prompt, model or rule changes can't merge if quality or safety drops.

## Known limitations and next steps

- Policies are short, clean Markdown. Real procedures are long, messy PDFs; the next step is ingesting those and measuring retrieval quality separately.
- Duplicate-check history is in DynamoDB when deployed (`STORE=dynamodb`) and in memory locally. It's looked up by the IDs the transaction lists; finding duplicates nobody linked would need an index on account, payee and amount.
- Locally the store is SQLite; in AWS it's DynamoDB. Both pass the same contract tests (`tests/test_store_contract.py`). The outbox, approvals and runtime settings exist only in the SQLite store so far; the service refuses to start with Salesforce sync or HUMAN_APPROVED on DynamoDB rather than silently misbehave.
- The Salesforce side is proven against a mock org that answers like the documented REST API, not against a live org. `salesforce/README.md` lists the steps to connect a Developer Edition org.
- The analyst assistant is a deterministic stand-in for an Agentforce agent. A real agent would phrase answers with a model, grounded on the same read-only Case action.
- The release-control and approval endpoints have no authentication in the local demo. In production they belong to the operations lead's role only.
- The kickoff review found two duplicate-check weaknesses still open: a disbursement listing its own ID as the original, and an original that was itself cancelled, are not excluded.
