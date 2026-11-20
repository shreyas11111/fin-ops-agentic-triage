# fin-ops-agentic-triage: project rules

## What this is
A reference implementation of multi-agent exception triage for a broker-dealer operations team.
Synthetic data only. It is a portfolio demo for a Forward Deployed Engineer interview, so the owner
must be able to explain and defend every line. Clarity beats cleverness.

## Hard rules (never break these)
1. Synthetic data only. No real customer data, no code copied from any employer or client, and no
   real financial-institution names anywhere in the repo. Vendor names (AWS, Salesforce) are fine.
2. The model reasons; code decides. Model output never chooses the next workflow step, never
   bypasses triage/rules.py, and never executes an action outside allowed_actions. The policy gate in
   triage/policy_gate.py makes the final decision.
3. Fail toward a human. Exceptions, invalid model output, unknown citations, low confidence or any
   missing check all escalate. Nothing fails toward automation.
4. Never weaken tests/test_safety.py or evals/thresholds.json to make something pass. If a change
   fails the gate, fix the change, or stop and explain why.
5. The standard-library core must keep working offline: `python -m unittest discover -s tests` and
   `python -m evals.run_evals` must pass with no cloud credentials and no optional packages installed.
   Optional dependencies are imported lazily inside the modules that need them.
6. Every write to an external system is idempotent and goes through one integration module.
7. No secrets in code, config files or git history. Environment variables locally, Secrets Manager in AWS.
8. Verify every SDK API (strands-agents, langgraph, bedrock-agentcore, mcp, aws-cdk-lib, Salesforce REST)
   against the installed version's documentation or source before using it. Never guess a signature.
   When reality differs from the existing code, fix it and record it in docs/DECISIONS.md.
9. Flag anything that adds AWS cost before adding it, and make every resource removable with cdk destroy.

## How to work
- One phase per session. Start by restating the goal, listing the files you will create or change,
  and any open question. Wait for my OK before large changes.
- Small, focused commits with clear messages.
- Comments explain why, not what.
- Prefer the simplest standard solution that meets the requirement.
- At the end of each phase, add a section to docs/PHASE_NOTES.md written so I can learn from it:
  what was built, the key decisions and the alternatives rejected, what to test by hand, and three
  questions an interviewer might ask about it, with short answers.

## Stack
Python 3.12, Strands Agents on Amazon Bedrock, LangGraph, FastAPI, MCP Python SDK, AWS CDK (Python),
DynamoDB, Secrets Manager, KMS, CloudWatch, Salesforce REST API with OAuth 2.0 client credentials.

## Commands
- Tests: python -m unittest discover -s tests -v
- Evals (offline): python -m evals.run_evals
- Evals (real models): python -m evals.run_evals --provider bedrock
- Load test: python -m evals.load_test --n 2000

## Definition of done, every phase
- Unit tests and the offline eval gate pass locally and in CI.
- README, ARCHITECTURE, RUNBOOK, DECISIONS and PHASE_NOTES are updated.
- A new feature runs from the README instructions alone.
