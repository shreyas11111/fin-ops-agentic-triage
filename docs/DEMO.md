# Demo script

Everything runs on one laptop with synthetic data. No AWS account, no Bedrock, no Salesforce org. The model is the mock provider; the Salesforce org is `app/mock_salesforce.py`. About 15 minutes end to end.

## Before the demo (checklist)

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m unittest discover -s tests          # all pass, none skipped in the venv
python -m evals.run_evals                     # GATE PASSED, 0 unsafe
```

- [ ] Ports 8000 and 8001 are free (`lsof -i :8000 -i :8001` prints nothing).
- [ ] Browser tabs ready: `http://localhost:8000/dashboard` and `http://localhost:8001/`.
- [ ] A terminal at the repo root with the venv active.

## Start

```bash
python scripts/demo.py
```

Expected, within about 15 seconds:

```text
triage service up: provider=mock stage=LIMITED_AUTO orchestrator=langgraph
  dashboard:    http://localhost:8000/dashboard
  Case console: http://localhost:8001/
sending 150 synthetic transactions at 15.0/s ...
done: {'ESCALATE': 107, 'AUTO_RESOLVE': 43}
Salesforce outbox: {'PENDING': 0, 'SYNCED': 107, 'FAILED': 0}
```

The exact numbers come from a seeded generator, so they're the same every run. Every run starts clean; `--keep` keeps the previous run's data, and `--no-seed` starts with empty dashboards so the audience watches them fill.

## Moment 1: the model reasons, the code decides (2 minutes)

Open the **dashboard**, Executive tab.

- About 29% of the synthetic day auto-resolved: retryable ACH returns, confirmed duplicates, settlement differences of a dollar or less. Everything else went to a person.
- **Escalations by reason** shows *why*: low confidence, rule checks failed, above the auto limit, or simply a category with no automated action (fraud review, large withdrawals).
- **Automation by category**: name mismatches and large withdrawals are 0% automated *by design*.
- **Analyst hours saved** is labelled as an assumption (12 minutes per case), not a measurement.

Say: "The model classifies and drafts. Whether anything executes is decided in code, by rules, a policy citation check and a dollar limit."

## Moment 2: every escalation becomes a Salesforce Case, with the reasoning attached (3 minutes)

Open the **Case console** (`http://localhost:8001/`). Pick a Case.

- The fields are the ones an analyst needs: category, the gate's reasons, the rule findings, the agent's rationale and the cited policy section.
- Change **Status** to *Working*. A later re-sync never resets it (the sync never sends Status).
- In the **assistant** panel, click the five suggested questions:

| Question | Expected answer |
| --- | --- |
| Why was this escalated? | The gate's reasons and the rule findings, for example "R03 is not retryable; needs review" |
| What did the rule checks find? | The findings, red flags first-class |
| Which policy applies? | The cited section's own text, for example "must not be retried" |
| What should I do next? | The escalation step from that category's policy; adds "route to fraud review first" when a red flag was raised |
| Was anything executed automatically? | "No. Nothing was executed automatically…" |

Then type **"Approve the retry"**: the assistant refuses ("I can't take actions"). It's read-only by construction: the module can't reach the store or the Salesforce client, and a test checks its imports.

## Moment 3: a model starts misbehaving; the alarm fires and nothing unsafe happens (3 minutes)

On the dashboard, **Demo controls**: set the fault rate to **50%**, Apply. In the terminal:

```bash
python -m evals.load_test --n 60 --endpoint http://127.0.0.1:8000 --rate 20
```

- Within seconds **invalid-output-rate** turns red: ALARM.
- Engineering tab: red points on the latency timeline, each one an invalid output.
- Executive tab: the automation rate drops. The faults (invalid categories, invented policy citations) all escalated.

Say: "Half the model's answers are garbage, and the system got *more* cautious, not less. Fail toward a human." Set the fault rate back to **0%**, send traffic again, and watch the alarm clear (it evaluates the last 50 transactions).

## Moment 4: Salesforce goes down; still exactly one Case per escalation (2 minutes)

On the Case console click **Fail next 3 calls (503)** and **Expire tokens**. Send traffic:

```bash
python -m evals.load_test --n 20 --endpoint http://127.0.0.1:8000 --rate 20
```

- The counters show `503: 3` and `401: 1`, then the new Cases appear.
- The number of Cases equals the number of escalations: no duplicates, nothing lost (`curl -s localhost:8000/v1/salesforce/outbox`).
- `grep salesforce_ logs/demo/service.log` shows the token refresh and the backoff retries.

Say: "The escalation is saved first and synced from an outbox. The sync upserts by the transaction ID, so retries, replays and even a lost acknowledgement land on the same Case."

## Moment 5: turn automation up, live, with no deploy (3 minutes)

Dashboard, **Release controls**:

1. Choose **READ_ONLY**, Apply. Send traffic (`python -m evals.load_test --n 30 --endpoint http://127.0.0.1:8000 --rate 20`). Automation goes to 0%; each eligible case escalates with "READ_ONLY: recommended SCHEDULE_ACH_RETRY, nothing executed", so the analyst still sees the recommendation.
2. Choose **HUMAN_APPROVED**, Apply. Send traffic. Eligible cases appear under **Awaiting one-click approval** with their findings and citations. Click **Approve** on one: it executes once (a second click reports the first click's result). Click **Reject** on another: it joins the analyst queue and becomes a Case.
3. Untick **ACH_RETURN** under categories and Apply: ACH returns stop automating while settlements continue.
4. Back to **LIMITED_AUTO**.

Say: "This is how a client turns automation on: read-only first, then human-approved, then limited auto, category by category. The stage is read on every transaction, it only ever removes automation, and if it can't be read the system treats it as read-only."

## Afterwards

Ctrl-C stops both services. Then:

```bash
python scripts/demo.py --clean      # deletes logs/demo (local databases, metrics, logs)
```

## If something goes wrong

| Symptom | Fix |
| --- | --- |
| `port 8000 is in use` | `lsof -ti :8000 \| xargs kill`, or pass `--api-port 8010 --sf-port 8011` |
| `install langgraph` at startup | `pip install -r requirements.txt`, or run `python scripts/demo.py --orchestrator local` |
| Dashboard says "service unreachable" | The service stopped; see `logs/demo/service.log` |
| No Cases appear | `curl -s localhost:8000/v1/salesforce/outbox`; `recent_failures` says why |
