"""Phase 4: metrics in CloudWatch EMF, dashboards, alarms and fault injection.

Stdlib only, except the API tests at the bottom, which skip without fastapi and httpx.
"""
import importlib.util
import json
import logging
import tempfile
import unittest
from pathlib import Path

from triage import observability
from triage.llm import MockProvider
from triage.models import Route, Transaction
from triage.pipeline import TriagePipeline
from triage.runner import make_runner
from triage.telemetry import (MetricsSink, Usage, configure_logging, emit, emf, error_kinds,
                              triage_metrics)

TXN = {"txn_id": "T-1", "account_id": "A-1", "txn_type": "ACH_DEPOSIT", "amount": 500, "currency": "USD",
       "payee_name": "Jane Doe", "account_holder_name": "Jane Doe", "created_at": "2026-11-02T10:00:00Z",
       "ach_return_code": "R01"}
UNITS = {"Seconds", "Microseconds", "Milliseconds", "Bytes", "Kilobytes", "Megabytes", "Gigabytes", "Terabytes",
         "Bits", "Kilobits", "Megabits", "Gigabits", "Terabits", "Percent", "Count", "Count/Second", "None"}


def txn(**kw):
    return Transaction.from_dict({**TXN, **kw})


class RaisingProvider(MockProvider):
    def classify(self, t):
        raise PermissionError("AccessDeniedException")


class EmfFormatTests(unittest.TestCase):
    """The rules the EMF specification states, checked on a real triage record."""

    def test_triage_record_follows_the_spec(self):
        doc = triage_metrics(TriagePipeline().run(txn()))
        meta = doc["_aws"]
        self.assertIsInstance(meta["Timestamp"], int)  # milliseconds since the epoch
        self.assertGreater(meta["Timestamp"], 1_700_000_000_000)
        (directive,) = meta["CloudWatchMetrics"]
        self.assertEqual(directive["Namespace"], "FinOpsTriage")
        self.assertLessEqual(len(directive["Metrics"]), 100)
        for dimension_set in directive["Dimensions"]:
            self.assertLessEqual(len(dimension_set), 30)
            for key in dimension_set:
                self.assertIsInstance(doc[key], str)  # dimension values: top-level strings
        for metric in directive["Metrics"]:
            self.assertIn(metric["Unit"], UNITS)
            self.assertIsInstance(doc[metric["Name"]], (int, float))  # values: top-level numbers
        self.assertEqual((doc["Route"], doc["AutoResolved"], doc["Escalated"]), ("AUTO_RESOLVE", 1, 0))

    def test_empty_dimension_set_gives_service_wide_totals(self):
        self.assertEqual(emf({"X": (1, "Count")}, {})["_aws"]["CloudWatchMetrics"][0]["Dimensions"], [[]])


class ErrorKindTests(unittest.TestCase):
    def test_bad_output_and_failed_calls_are_counted_apart(self):
        bad = TriagePipeline(provider=MockProvider(fault_rate=1.0)).run(txn())
        failed = TriagePipeline(provider=RaisingProvider()).run(txn())
        self.assertEqual(error_kinds(bad.errors), (2, 0))      # intake and resolve both returned junk
        self.assertEqual(error_kinds(failed.errors)[1], 1)     # the call itself failed
        self.assertTrue(any(e.startswith("intake: model error: AccessDenied") for e in failed.errors))


class FaultInjectionTests(unittest.TestCase):
    def test_faults_never_lead_to_automation(self):
        p = TriagePipeline(provider=MockProvider(fault_rate=1.0))
        for i in range(20):
            result = p.run(txn(txn_id=f"T-{i}"))
            self.assertEqual(result.decision.route, Route.ESCALATE)
            self.assertFalse(result.executed)
        self.assertEqual(p.deps.store.counts()["auto_resolved"], 0)

    def test_an_invented_citation_from_a_fault_escalates(self):
        provider = MockProvider(fault_rate=0.0)
        provider._simulate = lambda: provider._calls.pop(0)   # good intake, bad resolve
        provider._calls = [False, True]
        result = TriagePipeline(provider=provider).run(txn())
        self.assertEqual(result.decision.route, Route.ESCALATE)
        self.assertTrue(any("unknown policy" in e for e in result.errors))

    def test_off_by_default(self):
        self.assertEqual(TriagePipeline(provider=MockProvider()).run(txn()).decision.route, Route.AUTO_RESOLVE)


def events(n, invalid_every=0, latency=5.0):
    out = []
    for i in range(n):
        bad = bool(invalid_every) and i % invalid_every == 0
        out.append({"event": "triage", "_aws": {"Timestamp": i}, "Route": "ESCALATE" if bad else "AUTO_RESOLVE",
                    "Category": "ACH_RETURN", "AutoResolved": 0 if bad else 1, "Escalated": 1 if bad else 0,
                    "InvalidModelOutputs": 1 if bad else 0, "ModelErrors": 0, "Latency": latency,
                    "decision_reasons": ["classification confidence 0.00 below 0.80"] if bad else []})
    return out


class AlarmTests(unittest.TestCase):
    def state(self, evs, name="invalid-output-rate"):
        return next(a["state"] for a in observability.evaluate_alarms(evs) if a["name"] == name)

    def test_too_few_datapoints(self):
        self.assertEqual(self.state(events(5)), "INSUFFICIENT_DATA")

    def test_healthy_traffic_is_ok(self):
        self.assertEqual(self.state(events(30)), "OK")

    def test_injected_faults_fire_the_alarm_and_recovery_clears_it(self):
        broken = events(30, invalid_every=2)
        self.assertEqual(self.state(broken), "ALARM")
        self.assertEqual(self.state(broken + events(observability.ALARM_WINDOW)), "OK")

    def test_slow_responses_fire_the_latency_alarm(self):
        self.assertEqual(self.state(events(30, latency=5000.0), "p95-latency"), "ALARM")


class SummaryTests(unittest.TestCase):
    def test_executive_numbers(self):
        s = observability.summarize(events(10, invalid_every=5))
        ex = s["executive"]
        self.assertEqual((ex["transactions"], ex["auto_resolved"], ex["escalated"]), (10, 8, 2))
        self.assertAlmostEqual(ex["automation_rate"], 0.8)
        self.assertEqual(ex["escalations_by_reason"], [("Low classification confidence", 2)])
        self.assertEqual(ex["analyst_minutes_saved"], 8 * observability.MINUTES_PER_MANUAL_CASE)

    def test_reasons_with_numbers_are_grouped(self):
        self.assertEqual(observability.bucket("classification confidence 0.42 below 0.80"),
                         observability.bucket("classification confidence 0.10 below 0.80"))


class SinkAndRunnerTests(unittest.TestCase):
    def test_sink_round_trip_and_bad_lines_are_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.jsonl"
            sink = MetricsSink(path)
            sink.write(triage_metrics(TriagePipeline().run(txn())))
            with path.open("a") as fh:
                fh.write("not json\n")
            self.assertEqual(len(observability.load_events(path)), 1)

    def test_runner_reports_every_result_once(self):
        seen = []
        run = make_runner(TriagePipeline(), "local", on_result=lambda r, dry: seen.append((r.txn_id, dry)))
        run(txn())
        run(txn(txn_id="T-2"), dry_run=True)
        self.assertEqual(seen, [("T-1", False), ("T-2", True)])

    def test_events_are_logged_once_logging_is_configured(self):
        configure_logging()
        with self.assertLogs("triage", level="INFO") as logs:
            emit("hello", x=1)
        self.assertEqual(json.loads(logs.records[0].getMessage()), {"event": "hello", "x": 1})

    def test_cost_uses_configured_prices(self):
        self.assertEqual(Usage(0, 0).est_cost_usd, 0.0)


HAS_WEB = all(importlib.util.find_spec(m) for m in ("fastapi", "httpx"))


@unittest.skipUnless(HAS_WEB, "fastapi and httpx not installed")
class ApiObservabilityTests(unittest.TestCase):
    def client(self, demo_mode=True):
        from fastapi.testclient import TestClient

        from app.api import build_app
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        app = build_app(TriagePipeline(), metrics_path=str(Path(self.tmp.name) / "m.jsonl"), demo_mode=demo_mode,
                        orchestrator="local")  # the parity test covers the graph; this tests the HTTP layer
        return TestClient(app)

    def test_triage_shows_up_on_the_dashboard_feed(self):
        c = self.client()
        self.assertEqual(c.post("/v1/triage", json={"transaction": TXN}).status_code, 200)
        c.post("/v1/triage", json={"transaction": TXN}, params={})
        view = c.get("/v1/observability").json()
        self.assertEqual(view["executive"]["transactions"], 2)
        self.assertEqual(view["store"]["auto_resolved"], 1)  # the retry didn't execute twice
        self.assertIn("<title>Triage Dashboard</title>", c.get("/dashboard").text)

    def test_fault_controls_exist_only_in_demo_mode(self):
        c = self.client()
        self.assertEqual(c.put("/v1/demo/faults", json={"fault_rate": 1.0}).json()["fault_rate"], 1.0)
        routed = c.post("/v1/triage", json={"transaction": {**TXN, "txn_id": "T-9"}}).json()
        self.assertEqual((routed["route"], routed["executed"]), ("ESCALATE", False))
        # Outside demo mode the route doesn't exist at all.
        self.assertEqual(self.client(demo_mode=False).put("/v1/demo/faults", json={"fault_rate": 1.0}).status_code, 404)

    def test_history_feed_confirms_a_later_duplicate_and_is_not_triaged(self):
        c = self.client()
        disb = {**TXN, "txn_type": "DISBURSEMENT", "amount": 2000, "payee_name": "Acme Corp", "ach_return_code": None}
        self.assertEqual(c.post("/v1/history", json={"transaction": {**disb, "txn_id": "D-1"}}).status_code, 202)
        dup = c.post("/v1/triage", json={"transaction": {**disb, "txn_id": "D-2", "related_txn_ids": ["D-1"]}}).json()
        self.assertEqual(dup["final_action"], "CANCEL_DUPLICATE")
        self.assertEqual(c.get("/v1/observability").json()["executive"]["transactions"], 1)  # D-1 wasn't triaged

    def test_escalation_limit_is_bounded(self):
        self.assertEqual(self.client().get("/v1/escalations", params={"limit": -1}).status_code, 422)


if __name__ == "__main__":
    unittest.main()
