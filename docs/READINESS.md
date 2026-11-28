# AI-readiness scorecard (synthetic use case)

A scorecard for "agentic triage of transaction exceptions" at a broker-dealer operations team, as it stands in this repository. Scores run 1 (not ready) to 5 (ready for limited production). Each comes with the evidence and what it would take to raise it. Everything here is synthetic: it shows the method, not a real client's state.

| Dimension | Score | Evidence | To raise it |
| --- | --- | --- | --- |
| **Data** | 3 | Structured fields decide everything that matters; free text is treated as untrusted (`prompts.py`, injection golden cases). Inputs are validated at the boundary: finite amounts, timezone-aware timestamps, list-typed IDs (`models.py`). Duplicate history is fed by `POST /v1/history` | Real procedures are long PDFs, not clean Markdown; retrieval quality isn't measured separately. Duplicates are found only when linked by ID |
| **Process** | 4 | Five exception categories with written procedures (`policies/`). The automatable subset is narrow and rule-defined (`rules.py`). Every other case reaches a person with reasons, findings and citations attached (Case fields, assistant) | Process owners should sign off each category's rules and the `AUTO_LIMIT_USD` value |
| **Risk and controls** | 4 | The model can't choose an action the rules forbid (`test_safety.py`). The gate requires a citation and a dollar limit. Red flags apply whatever the category. Release stages switch live and only remove automation. READ_ONLY is a kill switch. Approvals execute once. 0 unsafe auto-resolutions in the eval gate | Production sampling of auto-resolved cases; citation relevance checked in the gate (today only existence is); the two open duplicate-check gaps from the kickoff review |
| **Integration** | 3 | Salesforce Cases through an outbox with idempotent upsert, proven against a mock org that follows the documented API; field metadata ready (`salesforce/`). AWS stack synthesizes with cdk-nag clean (`infra/`) | Deploy the fields and an External Client App to a real org; deploy the stack and run the signed smoke test; move the outbox and approvals to DynamoDB |
| **Ownership and operations** | 3 | RUNBOOK with symptoms and fixes; dashboards and alarms; every stage change logged with who made it; DEMO and HANDOFF docs | Named owners for rules, prompts and the release stage; authentication on the control endpoints; on-call for the alarms |

**Overall: ready for a READ_ONLY pilot**, comparing the system's recommendations with analysts' decisions, before turning on HUMAN_APPROVED for one category.
