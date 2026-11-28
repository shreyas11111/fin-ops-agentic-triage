"""Phase 6: the analyst assistant answers from the Case only, and never acts.

The first five tests are the five demo utterances (docs/DEMO.md) with their expected answers.
"""
import ast
import unittest
from pathlib import Path

from triage import assistant
from triage.assistant import answer

CASE = {
    "Triage_Category__c": "ACH_RETURN",
    "Triage_Reasons__c": "resolution agent proposed escalation",
    "Triage_Findings__c": "return code R03 is not retryable; needs review",
    "Agent_Rationale__c": "No permitted automated action; route to an analyst.",
    "Policy_Citations__c": "ach_returns#non-retryable-returns",
}
FRAUD = {**CASE, "Triage_Category__c": "NAME_MISMATCH",
         "Triage_Findings__c": "payee differs from account holder; fraud review required\n"
                               "red flag: ACH return code R01 present but not triaged as an ACH return",
         "Policy_Citations__c": "name_mismatches#fraud-risk"}


class FiveUtterances(unittest.TestCase):
    def test_1_why_was_this_escalated(self):
        a = answer("Why was this escalated?", CASE)
        self.assertEqual(a["intent"], "why")
        self.assertIn("resolution agent proposed escalation", a["answer"])
        self.assertIn("R03 is not retryable", a["answer"])

    def test_2_what_did_the_rules_find(self):
        a = answer("What did the rule checks find?", CASE)
        self.assertEqual(a["intent"], "findings")
        self.assertIn("R03 is not retryable", a["answer"])

    def test_3_which_policy_applies(self):
        a = answer("Which policy applies?", CASE)
        self.assertEqual((a["intent"], a["citations"]), ("policy", ["ach_returns#non-retryable-returns"]))
        self.assertIn("must not be retried", a["answer"])  # the cited section's own text

    def test_4_what_should_i_do_next(self):
        a = answer("What should I do next?", CASE)
        self.assertEqual(a["intent"], "next")
        self.assertIn("Escalate to an operations analyst", a["answer"])

    def test_5_was_anything_executed(self):
        a = answer("Was anything executed automatically?", CASE)
        self.assertEqual(a["intent"], "automated")
        self.assertTrue(a["answer"].startswith("No."))


class SafetyTests(unittest.TestCase):
    def test_requests_to_act_are_refused(self):
        for q in ("Approve the retry", "Cancel this payment", "Close this case", "Please execute the adjustment"):
            a = answer(q, CASE)
            self.assertEqual(a["intent"], "action_request", q)
            self.assertIn("can't take actions", a["answer"])

    def test_out_of_scope_questions_get_a_scope_reminder(self):
        self.assertEqual(answer("What's the weather like?", CASE)["intent"], "out_of_scope")

    def test_fraud_cases_are_routed_to_fraud_review(self):
        self.assertIn("fraud review", answer("What should I do next?", FRAUD)["answer"])

    def test_unknown_citations_are_never_repeated(self):
        a = answer("Which policy applies?", {**CASE, "Policy_Citations__c": "invented#section"})
        self.assertEqual(a["citations"], [])
        self.assertIn("cites no policy section", a["answer"])

    def test_the_module_cannot_reach_anything_that_writes(self):
        # Read-only by construction: no import of the store, the Salesforce client or the pipeline runner.
        tree = ast.parse(Path(assistant.__file__).read_text())
        imported = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        self.assertFalse({m for m in imported if any(x in m for x in ("store", "integrations", "runner", "steps"))})


if __name__ == "__main__":
    unittest.main()
