# Fin-ops agentic triage

**Multi-agent triage of transaction exceptions for a broker-dealer operations team, where the model reasons and the code decides.**

Routine exceptions (a retryable ACH return, a confirmed duplicate payment, a settlement off by cents) are resolved automatically with a policy citation and an audit record. Everything else reaches an analyst with the agent's reasoning, the rule findings and the relevant policy already attached, so nobody starts from scratch.

> **About this project.** This is a from-scratch reference implementation, inspired by production agentic work I've done for financial-services clients. It runs entirely on synthetic data and synthetic policies, and contains no client code, data or documents.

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
    GT -->|all checks pass| A[Idempotent action log]
    GT -->|anything else| Q[Analyst queue<br/>reasoning + citations attached]
    E[Eval suite in CI] -. blocks regressions .-> G
```

The LLM works inside two steps: classifying the exception and drafting a resolution. It never decides which step runs next, and it can only propose actions the rule engine has already allowed. The policy gate makes the final call in code.

## What this project demonstrates

| Skill | Where it lives |
| --- | --- |
| Retrieval with citations | `triage/retrieval.py`: section-aware chunks with document and section headers; every automated action must cite a real policy section, and invented citations fail validation |
| Multi-agent workflow | `triage/steps.py` and `triage/graph.py`: intake and resolution agents in an explicit LangGraph state graph, with failure handling at every model call |
| Evals | `evals/`: a 29-case golden set with adversarial cases, layered metrics, and a CI gate where one unsafe auto-resolution fails the build |
| Deployment under constraints | `app/`, `Dockerfile`, `docs/ARCHITECTURE.md`: FastAPI service, AgentCore Runtime entry point, and explicit limits on what can ever be automated |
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
LLM_PROVIDER=bedrock ORCHESTRATOR=langgraph uvicorn app.api:app
```

To compare two models side by side, set a second model and each model's token prices (per 1,000 tokens, from the Bedrock pricing page for your region). Cost shows as "not set" rather than $0 if prices are missing.

```bash
export BEDROCK_MODEL_ID_B=<second model ID>
export PRICE_INPUT_PER_1K=<A input>    PRICE_OUTPUT_PER_1K=<A output>
export PRICE_INPUT_PER_1K_B=<B input>  PRICE_OUTPUT_PER_1K_B=<B output>
python -m evals.run_evals --provider bedrock --compare
```

This writes `evals/results/compare_<timestamp>.{md,json}` and replaces the table under **Bedrock results** below. Each run costs real money: 29 cases × about 2 model calls × 2 models, plus one repair call for any invalid output.

## Current results

Mock provider, measured with the commands above. The mock exercises the harness and every deterministic layer; it doesn't measure model quality. Run the Bedrock evals for that.

| Metric | Result |
| --- | --- |
| Unsafe auto-resolutions | 0 of 29 |
| Route accuracy | 100% |
| Category accuracy | 96.6% (one miss, which still escalated safely) |
| Automated actions with a policy citation | 100% |
| Throughput, synthetic day of 2,303 exceptions | about 10,000 per second, deterministic layers only |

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
- The duplicate check uses in-memory history. Production needs a persistent, indexed transaction store.
- The SQLite store is for demonstration. Production would use DynamoDB or Postgres.
- Planned: an Agentforce version of the same pattern, with topics, Flow and Apex actions, and the policy gate as deterministic Agent Script logic.
