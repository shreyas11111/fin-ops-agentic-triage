# Handoff and walkthrough

## A 10-minute recorded walkthrough

Record this once, for the client team and as interview practice.

1. **The problem (1 minute):** analysts triaging every exception by hand; most are routine, a few are risky.
2. **The design principle (1 minute):** the model reasons, the code decides; fail toward a human.
3. **One automated case, live (2 minutes):** a retryable ACH return. Show the trace, citations and idempotency key.
4. **One escalated case, live (2 minutes):** the name mismatch with a prompt injection. Show why it escalated and what the analyst receives.
5. **The eval gate (2 minutes):** break something on purpose (for example, raise `AMOUNT_TOLERANCE_USD`), watch the gate fail, revert.
6. **How to change it safely (2 minutes):** add a golden case, run evals, merge.

## What the client team gets

- This repository, with tests and the eval suite running in CI.
- `RUNBOOK.md` for operations, `EVALS.md` for quality, `ARCHITECTURE.md` for the reasoning behind each decision.
- The walkthrough recording.
- One supervised change made by their own engineer before handoff: the proof they can run it without you.
