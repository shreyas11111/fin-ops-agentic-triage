# Runbook

## Run locally

```bash
python -m unittest discover -s tests -v
python -m evals.run_evals
pip install -r requirements.txt && uvicorn app.api:app --reload
```

MCP server: `python -m app.mcp_server` (stdio). Tools `triage_transaction` (dry run unless `execute=true`) and `list_escalations`. See the README for client setup.

Endpoints: `GET /health`, `POST /v1/triage` with `{"transaction": {...}}`, `GET /v1/escalations`, `GET /v1/metrics`.

Input is rejected with a 422 when: `amount` (or `instructed_amount`, `settled_amount`) is not a finite number, `created_at` is not ISO 8601 with a timezone offset (`2026-11-02T10:00:00Z`), or `related_txn_ids` is not a list. Timestamps are stored normalised to UTC.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `LLM_PROVIDER` | `mock` | `mock` or `bedrock` |
| `BEDROCK_MODEL_ID` | none | Required for `bedrock` |
| `BEDROCK_MODEL_ID_B` | none | Second model for `run_evals --compare` |
| `AWS_REGION` | `us-east-1` | Bedrock region |
| `ORCHESTRATOR` | `langgraph` | `langgraph` (production) or `local` (no optional packages). Applies to the API, AgentCore and MCP entry points |
| `TRIAGE_DB` | `triage.db` | SQLite file for the API (relative to the working directory) and the MCP server (relative to the repo root) |
| `AUTO_LIMIT_USD` | `10000` | Nothing above this is ever auto-resolved |
| `MIN_CONFIDENCE` | `0.80` | Classification confidence required to auto-resolve |
| `AMOUNT_TOLERANCE_USD` | `1.00` | Settlement differences auto-adjusted at or below this |
| `PRICE_INPUT_PER_1K`, `PRICE_OUTPUT_PER_1K` | unset | Token prices (USD per 1,000) for model A. `--compare` shows cost as "not set" without them; `Usage.est_cost_usd` treats unset as 0 |
| `PRICE_INPUT_PER_1K_B`, `PRICE_OUTPUT_PER_1K_B` | unset | Token prices for model B |

## Deploy to AgentCore Runtime

Use `app/agentcore_entry.py` as the entry point and follow the current AgentCore CLI documentation for packaging and deployment. Give the runtime role Bedrock model access only for the configured model.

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
| Duplicate checks never confirm | History not loaded | Confirm originals are observed before duplicates arrive |

## Changing behavior safely

Every change to prompts, rules, limits or models goes through the same steps: add or update golden cases, run `python -m evals.run_evals` for both providers, and merge only if the gate passes.
