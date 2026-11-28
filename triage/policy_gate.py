"""The single place that decides auto-resolve versus escalate."""
from __future__ import annotations

from . import config
from .models import Action, CheckResult, Classification, Decision, Proposal, Route, Transaction
from .release import ReleaseControls, Stage


def decide(txn: Transaction, classification: Classification, checks: CheckResult, proposal: Proposal,
           controls: ReleaseControls | None = None) -> Decision:
    """controls: the release stage and category allow list (default: LIMITED_AUTO, all
    categories, which is the behaviour before release controls existed)."""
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

    # Release controls run last and can only take automation away: by this point the case
    # has already passed every check, so no stage can let an ineligible case through.
    controls = controls or ReleaseControls()
    if not controls.allows(classification.category):
        return Decision(Route.ESCALATE, Action.ESCALATE,
                        (f"release stage: {classification.category.value} is not enabled for automation",))
    if controls.stage == Stage.READ_ONLY:
        return Decision(Route.ESCALATE, Action.ESCALATE,
                        (f"release stage READ_ONLY: recommended {proposal.action.value}, nothing executed",))
    if controls.stage == Stage.HUMAN_APPROVED:
        return Decision(Route.PENDING_APPROVAL, proposal.action,
                        ("release stage HUMAN_APPROVED: all checks passed; awaiting one-click approval",))
    return Decision(Route.AUTO_RESOLVE, proposal.action, ("all checks passed; action permitted and cited",))
