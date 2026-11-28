"""Phase 7: release stages and one-click approval. Stages only ever remove automation."""
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from triage import release
from triage.models import Route, Transaction
from triage.pipeline import TriagePipeline
from triage.release import ControlsSource, ReleaseControls, Stage
from triage.runner import make_runner
from triage.store import Store

BASE = {"account_id": "A-1", "txn_type": "ACH_DEPOSIT", "amount": 500, "currency": "USD",
        "payee_name": "Jane Doe", "account_holder_name": "Jane Doe", "created_at": "2026-11-02T10:00:00Z"}


def txn(txn_id="T-1", **kw):
    return Transaction.from_dict({**BASE, "txn_id": txn_id, "ach_return_code": "R01", **kw})


def pipeline(stage, cats=None):
    controls = ReleaseControls.parse(stage, cats)
    return TriagePipeline(controls=lambda: controls), controls


class StageTests(unittest.TestCase):
    def test_limited_auto_is_the_default_and_unchanged(self):
        self.assertEqual(TriagePipeline().run(txn()).decision.route, Route.AUTO_RESOLVE)

    def test_read_only_executes_nothing_and_keeps_the_recommendation(self):
        p, _ = pipeline("READ_ONLY")
        result = p.run(txn())
        self.assertEqual((result.decision.route, result.executed), (Route.ESCALATE, False))
        self.assertIn("READ_ONLY: recommended SCHEDULE_ACH_RETRY", result.decision.reasons[0])
        self.assertEqual(p.deps.store.counts(), {"auto_resolved": 0, "escalated": 1})
        case = p.deps.store.pending_outbox()[0]["case"]
        self.assertEqual(case["proposed_action"], "SCHEDULE_ACH_RETRY")  # the analyst sees what would have run

    def test_human_approved_waits_then_executes_exactly_once(self):
        p, controls = pipeline("HUMAN_APPROVED")
        result = p.run(txn())
        self.assertEqual((result.decision.route, result.executed), (Route.PENDING_APPROVAL, False))
        self.assertEqual(p.deps.store.counts()["auto_resolved"], 0)
        first = release.approve(p.deps.store, "T-1", "ops.lead", controls)
        second = release.approve(p.deps.store, "T-1", "someone.else", controls)
        self.assertEqual((first["executed"], second["executed"]), (True, False))
        self.assertEqual(second["decided_by"], "ops.lead")
        self.assertEqual(p.deps.store.counts()["auto_resolved"], 1)

    def test_rejection_executes_nothing_and_queues_the_case(self):
        p, controls = pipeline("HUMAN_APPROVED")
        p.run(txn())
        self.assertEqual(release.reject(p.deps.store, "T-1", "ops.lead", "client called")["status"], "REJECTED")
        self.assertEqual(p.deps.store.counts(), {"auto_resolved": 0, "escalated": 1})
        self.assertIn("rejected", p.deps.store.open_escalations()[0]["reasons"][0])
        self.assertEqual(release.approve(p.deps.store, "T-1", "x", controls)["status"], "REJECTED")

    def test_ineligible_cases_never_reach_approval(self):
        p, _ = pipeline("HUMAN_APPROVED")
        self.assertEqual(p.run(txn(ach_return_code="R03")).decision.route, Route.ESCALATE)
        self.assertEqual(p.deps.store.approval_counts()["PENDING"], 0)

    def test_category_allow_list(self):
        p, _ = pipeline("LIMITED_AUTO", ["AMOUNT_MISMATCH"])
        result = p.run(txn())
        self.assertEqual(result.decision.route, Route.ESCALATE)
        self.assertIn("ACH_RETURN is not enabled", result.decision.reasons[0])

    def test_read_only_also_blocks_pending_approvals(self):
        p, _ = pipeline("HUMAN_APPROVED")
        p.run(txn())
        with self.assertRaises(release.ApprovalError) as ctx:
            release.approve(p.deps.store, "T-1", "ops.lead", ReleaseControls(Stage.READ_ONLY))
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(p.deps.store.counts()["auto_resolved"], 0)

    def test_unreadable_controls_mean_read_only(self):
        def broken():
            raise ValueError("corrupt settings")
        result = TriagePipeline(controls=broken).run(txn())
        self.assertEqual((result.decision.route, result.executed), (Route.ESCALATE, False))
        self.assertTrue(any("release controls unreadable" in e for e in result.errors))

    def test_dry_run_reports_the_approval_route_and_writes_nothing(self):
        p, _ = pipeline("HUMAN_APPROVED")
        result = p.run(txn(), dry_run=True)
        self.assertEqual(result.trace[-1]["would"], "await_approval")
        self.assertEqual(p.deps.store.approval_counts()["PENDING"], 0)


class ControlsSourceTests(unittest.TestCase):
    def test_a_change_applies_to_the_next_transaction_without_a_restart(self):
        store = Store()
        source = ControlsSource(store)
        p = TriagePipeline(store=store, controls=source.get)
        self.assertEqual(p.run(txn("T-1")).decision.route, Route.AUTO_RESOLVE)
        source.set(ReleaseControls(Stage.READ_ONLY), "test")
        self.assertEqual(p.run(txn("T-2")).decision.route, Route.ESCALATE)

    def test_the_stage_survives_a_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "t.db")
            ControlsSource(Store(path)).set(ReleaseControls(Stage.HUMAN_APPROVED, frozenset({"ACH_RETURN"})))
            self.assertEqual(ControlsSource(Store(path)).get(), ReleaseControls(Stage.HUMAN_APPROVED, frozenset({"ACH_RETURN"})))

    def test_environment_defaults_and_validation(self):
        with patch.dict(os.environ, {"RELEASE_STAGE": "read_only", "AUTO_CATEGORIES": "ACH_RETURN"}):
            self.assertEqual(release.from_env(), ReleaseControls(Stage.READ_ONLY, frozenset({"ACH_RETURN"})))
        with self.assertRaises(ValueError):
            ReleaseControls.parse("FULL_AUTO")
        with self.assertRaises(ValueError):
            ReleaseControls.parse("LIMITED_AUTO", ["NOT_A_CATEGORY"])


@unittest.skipUnless(importlib.util.find_spec("langgraph"), "langgraph not installed")
class GraphParityForApprovals(unittest.TestCase):
    def test_graph_and_local_runner_agree_in_human_approved(self):
        outcomes = []
        for orchestrator in ("local", "langgraph"):
            p, _ = pipeline("HUMAN_APPROVED")
            out = make_runner(p, orchestrator)(txn()).to_dict()
            out.pop("latency_ms")
            out["trace"] = [{k: v for k, v in s.items() if k != "ms"} for s in out["trace"]]
            outcomes.append((out, p.deps.store.approval_counts()))
        self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(outcomes[0][0]["trace"][-1]["step"], "await_approval")


HAS_WEB = all(importlib.util.find_spec(m) for m in ("fastapi", "httpx"))


@unittest.skipUnless(HAS_WEB, "fastapi and httpx not installed")
class ApiReleaseTests(unittest.TestCase):
    def test_switch_live_then_approve(self):
        from fastapi.testclient import TestClient

        from app.api import build_app
        with tempfile.TemporaryDirectory() as tmp:
            c = TestClient(build_app(TriagePipeline(), metrics_path=str(Path(tmp) / "m.jsonl"), orchestrator="local"))
            self.assertEqual(c.put("/v1/release-controls", json={"stage": "HUMAN_APPROVED"}).json()["stage"],
                             "HUMAN_APPROVED")
            body = {"transaction": {**BASE, "txn_id": "T-5", "ach_return_code": "R01"}}
            self.assertEqual(c.post("/v1/triage", json=body).json()["route"], "PENDING_APPROVAL")
            self.assertEqual([a["txn_id"] for a in c.get("/v1/approvals").json()["pending"]], ["T-5"])
            approved = c.post("/v1/approvals/T-5", json={"approver": "ops.lead"}).json()
            self.assertTrue(approved["executed"])
            self.assertEqual(c.get("/v1/observability").json()["executive"]["pending_approval"], 1)
            self.assertEqual(c.put("/v1/release-controls", json={"stage": "nope"}).status_code, 422)
            self.assertEqual(c.post("/v1/approvals/missing", json={"approver": "x"}).status_code, 404)
            stages = [json.loads(line).get("release_stage") for line in (Path(tmp) / "m.jsonl").read_text().splitlines()]
            self.assertEqual(stages, ["HUMAN_APPROVED"])


if __name__ == "__main__":
    unittest.main()
