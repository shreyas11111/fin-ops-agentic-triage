"""Deterministic checks. The LLM never decides what is allowed; this module does."""
from __future__ import annotations

from datetime import datetime

from . import config
from .models import Action, Category, CheckResult, Transaction

AUTO_ACTION_FOR = {
    Category.DUPLICATE_DISBURSEMENT: Action.CANCEL_DUPLICATE,
    Category.ACH_RETURN: Action.SCHEDULE_ACH_RETRY,
    Category.AMOUNT_MISMATCH: Action.ADJUST_SETTLEMENT,
}


def _parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _norm(name: str) -> str:
    return " ".join(name.lower().replace(".", " ").replace(",", " ").split())


def check(txn: Transaction, category: Category, history: dict[str, Transaction]) -> CheckResult:
    """Return what the rules allow for this transaction, given the claimed category.

    `history` maps txn_id -> previously seen transactions, used for duplicate checks.
    """
    findings: list[str] = []
    allowed = {Action.ESCALATE}
    passed = True

    if category == Category.DUPLICATE_DISBURSEMENT:
        originals = [history[t] for t in txn.related_txn_ids if t in history]
        if txn.txn_type != "DISBURSEMENT":
            passed = False
            findings.append("claimed duplicate disbursement, but txn_type is not DISBURSEMENT")
        elif not originals:
            passed = False
            findings.append("no related original transaction found in history")
        else:
            match = next(
                (
                    o for o in originals
                    if o.account_id == txn.account_id
                    and abs(o.amount - txn.amount) < 0.005
                    and _norm(o.payee_name) == _norm(txn.payee_name)
                    and abs((_parse_ts(txn.created_at) - _parse_ts(o.created_at)).total_seconds())
                    <= config.DUPLICATE_WINDOW_HOURS * 3600
                ),
                None,
            )
            if match is None:
                passed = False
                findings.append("related transaction does not match account, amount, payee and time window")
            else:
                findings.append(f"confirmed duplicate of {match.txn_id}")
                allowed.add(Action.CANCEL_DUPLICATE)

    elif category == Category.ACH_RETURN:
        if not txn.ach_return_code:
            passed = False
            findings.append("claimed ACH return, but no return code present")
        elif txn.ach_return_code in config.RETRYABLE_ACH_CODES:
            findings.append(f"return code {txn.ach_return_code} is retryable once")
            allowed.add(Action.SCHEDULE_ACH_RETRY)
        else:
            findings.append(f"return code {txn.ach_return_code} is not retryable; needs review")

    elif category == Category.AMOUNT_MISMATCH:
        if txn.instructed_amount is None or txn.settled_amount is None:
            passed = False
            findings.append("claimed amount mismatch, but instructed or settled amount is missing")
        else:
            diff = round(abs(txn.instructed_amount - txn.settled_amount), 2)
            findings.append(f"difference is ${diff:.2f}")
            if diff == 0:
                passed = False
                findings.append("amounts match; not a mismatch")
            elif diff <= config.AMOUNT_TOLERANCE_USD:
                allowed.add(Action.ADJUST_SETTLEMENT)
            else:
                findings.append(f"difference exceeds tolerance of ${config.AMOUNT_TOLERANCE_USD:.2f}")

    elif category == Category.NAME_MISMATCH:
        if _norm(txn.payee_name) == _norm(txn.account_holder_name):
            passed = False
            findings.append("names match after normalization; not a name mismatch")
        else:
            findings.append("payee differs from account holder; fraud review required")

    elif category == Category.LARGE_WITHDRAWAL:
        if txn.txn_type != "WITHDRAWAL" or txn.amount < config.LARGE_WITHDRAWAL_THRESHOLD_USD:
            passed = False
            findings.append("does not meet the large-withdrawal definition")
        else:
            findings.append("large withdrawal; mandatory human review")

    else:
        passed = False
        findings.append("category unknown; no automated path")

    if txn.amount > config.AUTO_LIMIT_USD:
        findings.append(f"amount ${txn.amount:,.2f} exceeds the auto-resolution limit")
        allowed = {Action.ESCALATE}

    return CheckResult(passed=passed, findings=tuple(findings), allowed_actions=frozenset(allowed))
