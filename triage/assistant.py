"""Analyst assistant: explains an escalated Case. The local stand-in for an Agentforce agent
with one topic ("explain this escalation") and one read-only action ("read the Case").

Two rules make it safe to put in front of analysts:
- Read-only. It gets a Case dict and returns text. It has no store, no client, no way to
  act, and when asked to act it says so and points to the person who can.
- Grounded. Every answer is built from the Case's triage fields and the policy sections
  the Case cites. Nothing is invented, so there's nothing to hallucinate.

It's deterministic (keyword intents), which is what a demo and a test need. With a real
Agentforce agent the model would phrase the answer; the action would still return only
these fields, so its grounding would be the same.
"""
from __future__ import annotations

from functools import lru_cache

# Phrased as commands, so "was anything executed?" is a question and "execute the retry" a request.
ACTION_WORDS = ("approve", "close the", "close this", "cancel", "execute the", "execute it", "execute this",
                "retry it", "retry the", "resolve it", "resolve this", "reopen", "delete", "send ", "pay ", "release")
INTENTS = (  # first match wins; order matters ("why" beats "policy" in "why, per policy?")
    ("automated", ("automat", "executed", "did the agent", "did it act", "money move", "already")),
    ("why", ("why", "reason", "escalat")),
    ("findings", ("rule", "check", "finding", "flag", "found")),
    ("policy", ("policy", "cite", "citation", "source", "procedure")),
    ("next", ("next", "should i", "what do i do", "how do i", "recommend", "handle")),
)
POLICY_DOC = {"ACH_RETURN": "ach_returns", "DUPLICATE_DISBURSEMENT": "duplicate_disbursements",
              "AMOUNT_MISMATCH": "settlement_mismatches", "NAME_MISMATCH": "name_mismatches",
              "LARGE_WITHDRAWAL": "large_withdrawals"}


@lru_cache(maxsize=1)
def _chunks() -> dict:
    from .pipeline import POLICY_DIR
    from .retrieval import PolicyRetriever
    return {c.chunk_id: c for c in PolicyRetriever(POLICY_DIR).chunks}


def _lines(case: dict, field: str) -> list[str]:
    return [line for line in str(case.get(field) or "").splitlines() if line.strip()]


def intent_of(question: str) -> str:
    q = question.lower()
    if any(w in q for w in ACTION_WORDS):
        return "action_request"
    for name, words in INTENTS:
        if any(w in q for w in words):
            return name
    return "out_of_scope"


def answer(question: str, case: dict) -> dict:
    intent = intent_of(question)
    category = case.get("Triage_Category__c", "UNKNOWN")
    reasons, findings = _lines(case, "Triage_Reasons__c"), _lines(case, "Triage_Findings__c")
    citations = [c for c in _lines(case, "Policy_Citations__c") if c in _chunks()]
    sources = ["Triage_Category__c"]

    if intent == "action_request":
        text = ("I can't take actions: I only explain how this Case was triaged. Any change, including "
                "approving or cancelling a payment, is made by an analyst through the normal process.")
    elif intent == "automated":
        text = ("No. Nothing was executed automatically for this transaction: it was escalated, so the "
                "decision is yours. Automated actions only run when every rule check passes, the action is "
                "permitted, a policy section supports it and the amount is within the limit.")
    elif intent == "why":
        sources += ["Triage_Reasons__c", "Triage_Findings__c"]
        text = (f"This {category} case was escalated because: " + "; ".join(reasons or ["no reason recorded"]) + "."
                + (f" The rule checks found: {'; '.join(findings)}." if findings else ""))
    elif intent == "findings":
        sources.append("Triage_Findings__c")
        text = ("The rule checks found: " + "; ".join(findings) + ".") if findings else \
            "No rule findings were recorded on this Case."
    elif intent == "policy":
        sources.append("Policy_Citations__c")
        if citations:
            text = "The relevant policy: " + " ".join(
                f"[{c}] {_chunks()[c].header}: {_chunks()[c].text}" for c in citations)
        else:
            text = "This Case cites no policy section, which is one reason it couldn't be automated."
    elif intent == "next":
        sources += ["Triage_Category__c", "policy"]
        doc = POLICY_DOC.get(category)
        steps = [c for c in _chunks().values() if doc and c.chunk_id.startswith(doc + "#")
                 and "scalat" in c.text]
        if steps:
            citations = list(dict.fromkeys(citations + [s.chunk_id for s in steps]))
            text = "Per policy: " + " ".join(f"[{s.chunk_id}] {s.text}" for s in steps)
        else:
            text = ("There's no specific procedure for this category. Review the transaction and the rule "
                    "findings, and follow the general operations escalation process.")
        if any(f.startswith("red flag") for f in findings):
            text += " A fraud red flag was raised, so route this to fraud review first."
    else:
        text = ("I can explain this Case's triage: why it was escalated, what the rule checks found, "
                "which policy applies, or what to check next.")
    return {"intent": intent, "answer": text, "citations": citations, "sources": sources, "read_only": True}
