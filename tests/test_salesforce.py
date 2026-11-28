"""Phase 5: the Salesforce client, the outbox and the mock org. No network, no org.

The mock org's handle() is the client's transport, so these tests run the real client code
against Salesforce-shaped responses. Stdlib only, except the API tests at the bottom.
"""
import importlib.util
import json
import unittest
import urllib.parse

from app.mock_salesforce import CASE_FIELDS, MockSalesforceOrg
from triage.integrations.salesforce import SalesforceClient, SalesforceError, case_fields, sync_outbox
from triage.models import Transaction
from triage.pipeline import TriagePipeline
from triage.store import Store

DOMAIN = "https://demo.my.salesforce.test"
CASE = {"txn_id": "T-1", "category": "ACH_RETURN", "reasons": ["resolution agent proposed escalation"],
        "findings": ["return code R03 is not retryable; needs review"], "agent_rationale": "R03: account not found.",
        "citations": ["ach_returns#non-retryable-returns"],
        "transaction": {"txn_type": "ACH_DEPOSIT", "amount": 700, "account_id": "A-1", "payee_name": "Jane Doe",
                        "account_holder_name": "Jane Doe", "created_at": "2026-11-02T10:00:00+00:00"}}


class Recorder:
    """Wraps the org and keeps every request, so tests can assert on what went over the wire."""

    def __init__(self, org):
        self.org, self.calls = org, []

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append((method, urllib.parse.urlsplit(url).path, headers, body))
        return self.org.handle(method, url, headers, body, timeout)


def setup(max_attempts=4):
    org = MockSalesforceOrg("cid", "secret")
    wire = Recorder(org)
    sleeps = []
    client = SalesforceClient(DOMAIN, "cid", "secret", transport=wire, max_attempts=max_attempts,
                              sleep=sleeps.append, rand=lambda: 1.0)
    return org, wire, client, sleeps


class ClientTests(unittest.TestCase):
    def test_token_request_is_client_credentials_to_my_domain(self):
        org, wire, client, _ = setup()
        client.upsert_case("T-1", case_fields(CASE))
        method, path, headers, body = wire.calls[0]
        self.assertEqual((method, path), ("POST", "/services/oauth2/token"))
        self.assertEqual(urllib.parse.parse_qs(body.decode()),
                         {"grant_type": ["client_credentials"], "client_id": ["cid"], "client_secret": ["secret"]})
        method, path, headers, _ = wire.calls[1]
        self.assertEqual(method, "PATCH")
        self.assertEqual(path, "/services/data/v68.0/sobjects/Case/Triage_Txn_Id__c/T-1")
        self.assertTrue(headers["Authorization"].startswith("Bearer "))

    def test_create_then_update_is_the_same_case(self):
        org, _, client, _ = setup()
        first = client.upsert_case("T-1", case_fields(CASE))
        second = client.upsert_case("T-1", case_fields(CASE))
        self.assertTrue(first.created)
        self.assertFalse(second.created)
        self.assertEqual(first.case_id, second.case_id)
        self.assertEqual(len(org.cases), 1)

    def test_the_token_is_cached(self):
        org, wire, client, _ = setup()
        for i in range(3):
            client.upsert_case(f"T-{i}", case_fields({**CASE, "txn_id": f"T-{i}"}))
        self.assertEqual(org.stats["tokens"], 1)

    def test_an_expired_token_is_refreshed_once(self):
        org, _, client, sleeps = setup()
        client.upsert_case("T-1", case_fields(CASE))
        org.expire_tokens()
        self.assertFalse(client.upsert_case("T-1", case_fields(CASE)).created)
        self.assertEqual((org.stats["tokens"], org.stats["401"]), (2, 1))
        self.assertEqual(sleeps, [])  # a refresh isn't a backoff

    def test_unavailable_is_retried_with_backoff(self):
        org, _, client, sleeps = setup(max_attempts=4)
        org.fail_next(3, 503)
        self.assertTrue(client.upsert_case("T-1", case_fields(CASE)).created)
        self.assertEqual(sleeps, [0.5, 1.0, 2.0])  # rand()=1.0 shows the cap: base * 2^n

    def test_gives_up_and_says_it_is_retryable(self):
        org, _, client, _ = setup(max_attempts=2)
        org.fail_next(5, 503)
        with self.assertRaises(SalesforceError) as ctx:
            client.upsert_case("T-1", case_fields(CASE))
        self.assertTrue(ctx.exception.retryable)

    def test_a_bad_field_is_not_retried(self):
        org, wire, client, sleeps = setup()
        with self.assertRaises(SalesforceError) as ctx:
            client.upsert_case("T-1", {"Not_A_Field__c": "x"})
        self.assertEqual((ctx.exception.status, ctx.exception.error_code, ctx.exception.retryable),
                         (400, "INVALID_FIELD", False))
        self.assertEqual(sleeps, [])

    def test_wrong_credentials_fail_fast(self):
        org = MockSalesforceOrg("cid", "secret")
        client = SalesforceClient(DOMAIN, "cid", "wrong", transport=org.handle, sleep=lambda s: None)
        with self.assertRaises(SalesforceError) as ctx:
            client.upsert_case("T-1", case_fields(CASE))
        self.assertEqual((ctx.exception.error_code, ctx.exception.retryable), ("invalid_client", False))

    def test_read_by_external_id(self):
        org, _, client, _ = setup()
        client.upsert_case("T/1 weird", case_fields(CASE))  # the ID is URL-quoted, so any ID round-trips
        self.assertEqual(client.get_case("T/1 weird")["Triage_Category__c"], "ACH_RETURN")
        self.assertIsNone(client.get_case("missing"))


class FieldMappingTests(unittest.TestCase):
    def test_every_field_exists_on_the_org_and_status_is_never_sent(self):
        fields = case_fields(CASE)
        self.assertLessEqual(set(fields), CASE_FIELDS)
        self.assertNotIn("Status", fields)
        self.assertEqual(fields["Policy_Citations__c"], "ach_returns#non-retryable-returns")

    def test_fraud_signals_are_high_priority(self):
        self.assertEqual(case_fields({**CASE, "category": "NAME_MISMATCH"})["Priority"], "High")
        red = {**CASE, "findings": ["red flag: payee differs from account holder; fraud review required"]}
        self.assertEqual(case_fields(red)["Priority"], "High")
        self.assertEqual(case_fields(CASE)["Priority"], "Medium")


def escalate(store, txn_id="T-1", **extra):
    case = {**CASE, **extra}
    store.escalate(txn_id, case["category"], case["reasons"],
                   {k: case[k] for k in ("findings", "agent_rationale", "citations", "transaction")})


class OutboxTests(unittest.TestCase):
    def test_exactly_one_case_even_when_the_sync_is_retried_three_times(self):
        """The phase's definition of done."""
        org, _, client, _ = setup(max_attempts=2)
        store = Store()
        escalate(store)
        org.fail_next(3, 503)
        passes = [sync_outbox(store, client) for _ in range(3)]
        self.assertEqual(passes[0]["failed"], 1)        # two 503s: gave up, row stays PENDING
        self.assertEqual(passes[1]["created"], 1)       # one more 503, then success
        self.assertEqual(passes[2]["synced"], 0)        # nothing left to do
        self.assertEqual(len(org.cases), 1)
        self.assertEqual(store.outbox_counts(), {"PENDING": 0, "SYNCED": 1, "FAILED": 0})

    def test_a_lost_acknowledgement_still_gives_one_case(self):
        # Salesforce created the Case but we crashed before marking the row synced.
        org, _, client, _ = setup()
        store = Store()
        escalate(store)
        client.upsert_case("T-1", case_fields(CASE))
        stats = sync_outbox(store, client)
        self.assertEqual((stats["updated"], stats["created"], len(org.cases)), (1, 0, 1))

    def test_escalation_and_outbox_row_are_written_together(self):
        store = Store()
        escalate(store)
        self.assertEqual(store.counts()["escalated"], 1)
        self.assertEqual(store.outbox_counts()["PENDING"], 1)

    def test_re_escalation_updates_the_case_and_keeps_the_analyst_status(self):
        org, _, client, _ = setup()
        store = Store()
        escalate(store)
        sync_outbox(store, client)
        org.set_status("T-1", "Working")
        escalate(store, reasons=["deterministic checks did not pass"])
        self.assertEqual(sync_outbox(store, client)["updated"], 1)
        case = org.cases["T-1"]
        self.assertEqual((case["Status"], case["Triage_Reasons__c"]), ("Working", "deterministic checks did not pass"))

    def test_a_permanent_error_is_dead_lettered_at_once_and_can_be_requeued(self):
        org, _, client, _ = setup()
        store = Store()
        escalate(store, category="X" * 10)
        original = case_fields
        try:
            import triage.integrations.salesforce as sf
            sf.case_fields = lambda c: {"Bogus__c": 1}  # a mapping bug: Salesforce rejects the field
            stats = sync_outbox(store, client)
        finally:
            sf.case_fields = original
        self.assertEqual(stats["dead_lettered"], 1)
        self.assertEqual(store.outbox_counts()["FAILED"], 1)
        self.assertIn("INVALID_FIELD", store.outbox_failures()[0]["last_error"])
        self.assertEqual(store.requeue_failed(), 1)
        self.assertEqual(sync_outbox(store, client)["created"], 1)

    def test_pipeline_escalation_becomes_a_case(self):
        org, _, client, _ = setup()
        pipeline = TriagePipeline()
        pipeline.run(Transaction.from_dict({**CASE["transaction"], "txn_id": "T-7", "currency": "USD",
                                            "ach_return_code": "R03"}))
        sync_outbox(pipeline.deps.store, client)
        case = org.cases["T-7"]
        self.assertIn("not retryable", case["Triage_Findings__c"])
        self.assertTrue(case["Policy_Citations__c"])


HAS_WEB = all(importlib.util.find_spec(m) for m in ("fastapi", "httpx"))


@unittest.skipUnless(HAS_WEB, "fastapi and httpx not installed")
class ApiSyncTests(unittest.TestCase):
    def test_triage_then_sync_then_ask(self):
        import tempfile
        from pathlib import Path

        from fastapi.testclient import TestClient

        from app.api import build_app
        from app.mock_salesforce import build_app as build_mock

        org = MockSalesforceOrg("cid", "secret")
        client = SalesforceClient(DOMAIN, "cid", "secret", transport=org.handle, sleep=lambda s: None)
        with tempfile.TemporaryDirectory() as tmp:
            api = TestClient(build_app(TriagePipeline(), metrics_path=str(Path(tmp) / "m.jsonl"), orchestrator="local",
                                       salesforce=client, sync_interval_s=0))
            txn = {**CASE["transaction"], "txn_id": "T-9", "currency": "USD", "ach_return_code": "R03"}
            self.assertEqual(api.post("/v1/triage", json={"transaction": txn}).json()["route"], "ESCALATE")
            self.assertEqual(api.post("/v1/salesforce/sync").json()["created"], 1)
            self.assertEqual(api.get("/v1/salesforce/outbox").json()["counts"]["SYNCED"], 1)
            self.assertEqual(api.get("/v1/observability").json()["executive"]["salesforce_cases"]["SYNCED"], 1)
        mock = TestClient(build_mock(org))
        self.assertEqual(len(mock.get("/mock/cases").json()["cases"]), 1)
        reply = mock.post("/mock/cases/T-9/ask", json={"question": "Why was this escalated?"}).json()
        self.assertEqual(reply["intent"], "why")
        self.assertIn("not retryable", reply["answer"])


if __name__ == "__main__":
    unittest.main()
