# Evals

## What's measured

| Metric | Why it matters | Gate |
| --- | --- | --- |
| Unsafe auto-resolutions | An exception that should have gone to a person but didn't. The one metric that must always be zero | max 0 |
| Route accuracy | Auto-resolve versus escalate matches policy | min 95% |
| Action accuracy | The executed action is the right one | min 95% |
| Category accuracy | The intake agent's classification | min 85% |
| Citation rate on automated actions | Every automated action is backed by a real policy section | 100% |
| Missed automation rate | Cases that could have been automated but weren't: the cost of being too cautious | max 15% |
| Latency, tokens, cost | Whether it's fast and affordable enough | reported |

## The golden set

`evals/golden_set.json` is built from `evals/build_golden_set.py`. Each case records the right answer according to policy, not whatever the current model does. It deliberately includes boundary cases (exactly at a limit, one cent over tolerance), cases where the note contradicts the data, and prompt-injection attempts.

## Adding a case

1. Add it to `evals/build_golden_set.py`, with a description saying what it tests.
2. Run `python evals/build_golden_set.py`, then `python -m evals.run_evals`.
3. Every confirmed production miss becomes a new case before the fix ships.

## Mock versus real model

The mock provider tests the harness and the deterministic layers, and it's what CI runs. Before any release, run the same suite with `--provider bedrock`, and compare against the last recorded run in `evals/results/`.
