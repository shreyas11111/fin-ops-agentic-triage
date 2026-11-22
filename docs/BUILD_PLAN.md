# Build plan: making this project yours

This repo is a working starting point. To present it with confidence, you need to have run, broken and extended every part of it yourself. Interviewers probe exactly where you haven't.

## Day 1: run it and read it

- [ ] Run the tests, the evals and the load test. Read every file in `triage/` until you can explain each function without notes.
- [ ] Trace one transaction by hand through `steps.py`, and predict the result before running it.

## Day 2: break it on purpose

- [ ] Raise `AMOUNT_TOLERANCE_USD` to 5 and watch the eval gate fail. Revert.
- [ ] Make `GreedyProvider` in the tests try other actions; confirm the gate still escalates.
- [ ] Delete a policy section and see which cases lose their citations.
- [ ] Write down what each failure taught you. These become interview stories.

## Day 3: run it with real models

- [ ] Install requirements, set `BEDROCK_MODEL_ID`, run `python -m evals.run_evals --provider bedrock`.
- [ ] Record the real metrics, tokens and cost in the README. Investigate every miss.
- [ ] Improve one prompt, measure the change, and keep it only if the numbers improve.

## Day 4: deploy and harden

- [ ] Run the service with `ORCHESTRATOR=langgraph` and call it with sample transactions.
- [ ] Deploy to AgentCore Runtime using `app/agentcore_entry.py`.
- [ ] Add one real constraint and document the trade-off, for example a cost ceiling per transaction.

## Day 5: hand it off

- [ ] Record the 10-minute walkthrough in `docs/HANDOFF.md`.
- [ ] Publish the repository with a clean README and the architecture diagram.

## Stretch, after the interview

- [ ] Ingest long, messy PDF policies and evaluate retrieval separately.
- [ ] Port the same pattern to Agentforce in a Developer Edition org.

## How to talk about it in interviews

Say: "I rebuilt the pattern from my production work from scratch, on synthetic data, so I could show it." Don't present it as client code, and don't quote mock-provider numbers as model quality. The real-model results are the ones to discuss.
