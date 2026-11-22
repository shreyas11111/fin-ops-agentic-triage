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
