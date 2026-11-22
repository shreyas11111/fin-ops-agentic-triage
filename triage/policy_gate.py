"""The single place that decides auto-resolve versus escalate."""
from __future__ import annotations

from . import config
from .models import Action, CheckResult, Classification, Decision, Proposal, Route, Transaction


def decide(txn: Transaction, classification: Classification, checks: CheckResult, proposal: Proposal) -> Decision:
    reasons: list[str] = []

    if classification.confidence < config.MIN_CONFIDENCE:
        reasons.append(f"classification confidence {classification.confidence:.2f} below {config.MIN_CONFIDENCE:.2f}")
    if not checks.passed:
        reasons.append("deterministic checks did not pass")
    if proposal.action == Action.ESCALATE:
        reasons.append("resolution agent proposed escalation")
    elif proposal.action not in checks.allowed_actions:
        reasons.append(f"proposed action {proposal.action.value} is not permitted by the rules")
    if proposal.action != Action.ESCALATE and not proposal.citations:
        reasons.append("no policy citation supporting the proposed action")
    # Written as "not within the limit" so a NaN amount (every comparison false) escalates.
    if not txn.amount <= config.AUTO_LIMIT_USD:
        reasons.append("amount above auto-resolution limit")

    if reasons:
        return Decision(Route.ESCALATE, Action.ESCALATE, tuple(dict.fromkeys(reasons)))
    return Decision(Route.AUTO_RESOLVE, proposal.action, ("all checks passed; action permitted and cited",))
