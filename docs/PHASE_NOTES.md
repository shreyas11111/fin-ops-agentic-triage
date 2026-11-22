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
