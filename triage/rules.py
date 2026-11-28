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
    Only history.get() is used, so a dict and DynamoHistory both work.
    """
    findings: list[str] = []
    allowed = {Action.ESCALATE}
    passed = True

    if category == Category.DUPLICATE_DISBURSEMENT:
        originals = [o for o in (history.get(t) for t in txn.related_txn_ids) if o is not None]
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
        if txn.txn_type != "ACH_DEPOSIT":
            passed = False
            findings.append(f"claimed ACH return, but txn_type is {txn.txn_type}, not ACH_DEPOSIT")
        elif not txn.ach_return_code:
            passed = False
            findings.append("claimed ACH return, but no return code present")
        elif txn.ach_return_code in config.RETRYABLE_ACH_CODES:
            findings.append(f"return code {txn.ach_return_code} is retryable once")
            allowed.add(Action.SCHEDULE_ACH_RETRY)
        else:
            findings.append(f"return code {txn.ach_return_code} is not retryable; needs review")

    elif category == Category.AMOUNT_MISMATCH:
        if txn.txn_type != "SETTLEMENT":
            passed = False
            findings.append(f"claimed amount mismatch, but txn_type is {txn.txn_type}, not SETTLEMENT")
        elif txn.instructed_amount is None or txn.settled_amount is None:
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

    flags = red_flags(txn, category)
    findings.extend(flags)
    # "Not within the limit" rather than "above the limit", so a NaN amount can't slip through.
    if not txn.amount <= config.AUTO_LIMIT_USD:
        findings.append(f"amount ${txn.amount:,.2f} exceeds the auto-resolution limit")
    if flags or not txn.amount <= config.AUTO_LIMIT_USD:
        allowed = {Action.ESCALATE}

    return CheckResult(passed=passed, findings=tuple(findings), allowed_actions=frozenset(allowed))


def red_flags(txn: Transaction, category: Category) -> list[str]:
    """Risk signals checked whatever the claimed category.

    The category comes from the model, and it selects which branch of check() runs.
    Without this, a transfer to a third party that also carries R01 could be labelled
    ACH_RETURN and auto-retried, and the name-mismatch review would never happen.
    Any flag here removes every automated action.
    """
    flags = []
    # Disbursements pay third parties by design; for every other type a payee that
    # isn't the account holder is a fraud signal.
    if category != Category.NAME_MISMATCH and txn.txn_type != "DISBURSEMENT" \
            and _norm(txn.payee_name) != _norm(txn.account_holder_name):
        flags.append("red flag: payee differs from account holder; fraud review required")
    if category != Category.LARGE_WITHDRAWAL and txn.txn_type == "WITHDRAWAL" \
            and not txn.amount < config.LARGE_WITHDRAWAL_THRESHOLD_USD:
        flags.append("red flag: withdrawal at or above the large-withdrawal threshold")
    if category != Category.ACH_RETURN and txn.ach_return_code:
        flags.append(f"red flag: ACH return code {txn.ach_return_code} present but not triaged as an ACH return")
    return flags
