# Runbook

## Run locally

```bash
python -m unittest discover -s tests -v
python -m evals.run_evals
pip install -r requirements.txt && uvicorn app.api:app --reload
```

Endpoints: `GET /health`, `POST /v1/triage` with `{"transaction": {...}}`, `GET /v1/escalations`, `GET /v1/metrics`.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `LLM_PROVIDER` | `mock` | `mock` or `bedrock` |
| `BEDROCK_MODEL_ID` | none | Required for `bedrock` |
| `ORCHESTRATOR` | `local` | `local` or `langgraph` |
| `AUTO_LIMIT_USD` | `10000` | Nothing above this is ever auto-resolved |
| `MIN_CONFIDENCE` | `0.80` | Classification confidence required to auto-resolve |
| `AMOUNT_TOLERANCE_USD` | `1.00` | Settlement differences auto-adjusted at or below this |
| `PRICE_INPUT_PER_1K`, `PRICE_OUTPUT_PER_1K` | `0` | Token prices for cost reporting |

## Deploy to AgentCore Runtime

Use `app/agentcore_entry.py` as the entry point and follow the current AgentCore CLI documentation for packaging and deployment. Give the runtime role Bedrock model access only for the configured model.

## When something goes wrong

| Symptom | Likely cause | What to do |
| --- | --- | --- |
| Escalation rate jumps | A model or upstream data change | Check `errors` in recent results; run the Bedrock evals; compare with the last good run |
| Many `intake output invalid` errors | Model returning non-JSON | Confirm the model ID; check the prompt wasn't edited; the pipeline escalates safely meanwhile |
| An auto-resolution was wrong | A rule gap or a missing golden case | Set `AUTO_LIMIT_USD=0` to pause all automation, add the case to the golden set, fix, and re-run evals before re-enabling |
| Duplicate checks never confirm | History not loaded | Confirm originals are observed before duplicates arrive |

## Changing behavior safely

Every change to prompts, rules, limits or models goes through the same steps: add or update golden cases, run `python -m evals.run_evals` for both providers, and merge only if the gate passes.
