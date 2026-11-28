"""One contract, two stores: SQLite and DynamoDB must behave the same way.

The DynamoDB store runs against an in-memory fake client, so nothing here touches AWS
or needs boto3. The fake only accepts the exact expressions the store sends, and when
botocore is installed every request is also checked against the real DynamoDB API
model, so a misspelt parameter fails here rather than in the cloud.
"""
import os
import time
import unittest
from unittest.mock import patch

from triage.models import Action, Route, Transaction
from triage.pipeline import TriagePipeline
from triage.store import Store, make_persistence
from triage.store_dynamodb import DynamoHistory, DynamoStore

try:
    from botocore.session import get_session
    from botocore.validate import ParamValidator
    _DDB_MODEL = get_session().get_service_model("dynamodb")
except ImportError:  # the stdlib CI job has no botocore; the fake still runs
    _DDB_MODEL = None


class ConditionFailed(Exception):
    """Shaped like botocore's ClientError for a failed condition."""
    response = {"Error": {"Code": "ConditionalCheckFailedException"}}


class AccessDenied(Exception):
    response = {"Error": {"Code": "AccessDeniedException"}}


class FakeDynamoDB:
    def __init__(self, keys: dict[str, str], page_size: int = 2):
        self.keys = keys  # table name -> partition key attribute
        self.tables = {name: {} for name in keys}
        self.page_size = page_size  # small, so scan pagination is exercised
        self.fail_with = None

    def _check(self, operation, params):
        if _DDB_MODEL is not None:
            report = ParamValidator().validate(params, _DDB_MODEL.operation_model(operation).input_shape)
            if report.has_errors():
                raise AssertionError(report.generate_report())
        if self.fail_with:
            raise self.fail_with

    def put_item(self, **p):
        self._check("PutItem", p)
        table, item = self.tables[p["TableName"]], p["Item"]
        key = item[self.keys[p["TableName"]]]["S"]
        if "ConditionExpression" in p:
            assert p["ConditionExpression"] == f"attribute_not_exists({self.keys[p['TableName']]})"
            if key in table:
                raise ConditionFailed()
        table[key] = item
        return {}

    def get_item(self, **p):
        self._check("GetItem", p)
        item = self.tables[p["TableName"]].get(p["Key"][self.keys[p["TableName"]]]["S"])
        return {"Item": item} if item else {}

    def query(self, **p):
        self._check("Query", p)
        assert (p["IndexName"], p["KeyConditionExpression"], p["ExpressionAttributeNames"]) == \
            ("by_status", "#s = :open", {"#s": "status"})
        rows = [i for i in self.tables[p["TableName"]].values() if i["status"] == p["ExpressionAttributeValues"][":open"]]
        rows.sort(key=lambda i: i["at"]["S"], reverse=not p.get("ScanIndexForward", True))
        return {"Items": rows[:p["Limit"]]}

    def scan(self, **p):
        self._check("Scan", p)
        assert p["Select"] == "COUNT"
        keys = sorted(self.tables[p["TableName"]])
        start = keys.index(p["ExclusiveStartKey"]["k"]["S"]) + 1 if "ExclusiveStartKey" in p else 0
        page = keys[start:start + self.page_size]
        resp = {"Count": len(page)}
        if start + self.page_size < len(keys):
            resp["LastEvaluatedKey"] = {"k": {"S": page[-1]}}
        return resp


def fake_dynamo():
    client = FakeDynamoDB({"actions": "idempotency_key", "escalations": "txn_id", "history": "txn_id"})
    return client, DynamoStore(client, "actions", "escalations"), DynamoHistory(client, "history")


def txn(**kw):
    base = {"txn_id": "T-1", "account_id": "A-1", "txn_type": "ACH_DEPOSIT", "amount": 500, "currency": "USD",
            "payee_name": "Jane Doe", "account_holder_name": "Jane Doe", "created_at": "2026-11-02T10:00:00Z",
            "ach_return_code": "R01"}
    return Transaction.from_dict({**base, **kw})


class StoreContract:
    """Mixed into one TestCase per implementation; make_store() returns a fresh store."""

    def make_store(self):
        raise NotImplementedError

    def test_an_action_executes_at_most_once(self):
        s = self.make_store()
        first, second = s.execute_once("T-1", "SCHEDULE_ACH_RETRY"), s.execute_once("T-1", "SCHEDULE_ACH_RETRY")
        self.assertEqual((first[0], second[0]), (True, False))
        self.assertEqual(first[1], second[1])

    def test_open_escalations_are_newest_first_and_limited(self):
        s = self.make_store()
        for i in range(3):
            s.escalate(f"T-{i}", "ACH_RETURN", ["reason"], {"n": i})
            time.sleep(0.002)  # distinct timestamps, so the order is defined
        self.assertEqual([e["txn_id"] for e in s.open_escalations(2)], ["T-2", "T-1"])
        self.assertEqual(s.open_escalations(1)[0]["reasons"], ["reason"])

    def test_re_escalating_overwrites_the_case(self):
        s = self.make_store()
        s.escalate("T-1", "ACH_RETURN", ["first"], {})
        s.escalate("T-1", "ACH_RETURN", ["second"], {})
        self.assertEqual([e["reasons"] for e in s.open_escalations()], [["second"]])

    def test_counts(self):
        s = self.make_store()
        for i in range(5):
            s.execute_once(f"T-{i}", "SCHEDULE_ACH_RETRY")
        s.escalate("T-9", "UNKNOWN", [], {})
        self.assertEqual(s.counts(), {"auto_resolved": 5, "escalated": 1})


class SqliteStoreContract(StoreContract, unittest.TestCase):
    def make_store(self):
        return Store()


class DynamoStoreContract(StoreContract, unittest.TestCase):
    def make_store(self):
        return fake_dynamo()[1]

    def test_other_errors_are_raised_not_read_as_already_done(self):
        # Reading an AccessDenied as "already executed" would report a success that never happened.
        client, store, _ = fake_dynamo()
        client.fail_with = AccessDenied()
        with self.assertRaises(AccessDenied):
            store.execute_once("T-1", "SCHEDULE_ACH_RETRY")


class DynamoHistoryTests(unittest.TestCase):
    def test_round_trip_and_missing(self):
        _, _, history = fake_dynamo()
        self.assertIsNone(history.get("T-1"))
        history["T-1"] = txn()
        self.assertEqual(history.get("T-1"), txn())

    def test_pipeline_on_dynamodb_confirms_duplicates_and_executes_once(self):
        _, store, history = fake_dynamo()
        p = TriagePipeline(store=store, history=history)
        disb = dict(txn_type="DISBURSEMENT", amount=2000, payee_name="Acme Corp", ach_return_code=None)
        p.observe(txn(txn_id="D-1", created_at="2026-11-02T08:00:00Z", **disb))
        # A second pipeline sharing the tables stands in for a fresh runtime session.
        fresh = TriagePipeline(store=store, history=history)
        dup = txn(txn_id="D-2", related_txn_ids=["D-1"], **disb)
        first, again = fresh.run(dup), fresh.run(dup)
        self.assertEqual(first.decision.action, Action.CANCEL_DUPLICATE)
        self.assertEqual((first.executed, again.executed), (True, False))

    def test_dry_run_writes_no_history(self):
        _, store, history = fake_dynamo()
        result = TriagePipeline(store=store, history=history).run(txn(), dry_run=True)
        self.assertEqual(result.decision.route, Route.AUTO_RESOLVE)
        self.assertIsNone(history.get("T-1"))


class MakePersistenceTests(unittest.TestCase):
    def test_sqlite_is_the_default(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("STORE", None)
            store, history = make_persistence(":memory:")
        self.assertIsInstance(store, Store)
        self.assertEqual(history, {})

    def test_unknown_store_fails_loudly(self):
        with patch.dict(os.environ, {"STORE": "postgres"}):
            with self.assertRaises(ValueError):
                make_persistence(":memory:")

    def test_dynamodb_without_table_names_fails_at_startup(self):
        env = {"STORE": "dynamodb", "TRIAGE_ACTIONS_TABLE": "", "TRIAGE_ESCALATIONS_TABLE": ""}
        with patch.dict(os.environ, env):
            with self.assertRaises(RuntimeError):
                make_persistence(":memory:")


if __name__ == "__main__":
    unittest.main()
