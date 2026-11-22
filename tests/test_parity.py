"""The LangGraph graph and the local runner must make identical decisions.

The local runner is what CI's dependency-free job and the evals use; the graph is what
production runs. This test is what lets the cheap one stand in for the real one.
Skipped cleanly when langgraph isn't installed.
"""
import importlib.util
import json
import unittest
from pathlib import Path

from triage.models import Transaction
from triage.pipeline import TriagePipeline
from triage.runner import make_runner

HAS_LANGGRAPH = importlib.util.find_spec("langgraph") is not None
CASES = json.loads((Path(__file__).parent.parent / "evals" / "golden_set.json").read_text())["cases"]


def outcome(orchestrator: str, case: dict, dry_run: bool) -> tuple[dict, dict]:
    pipeline = TriagePipeline()
    for h in case["history"]:
        pipeline.observe(Transaction.from_dict(h))
    result = make_runner(pipeline, orchestrator)(Transaction.from_dict(case["transaction"]), dry_run=dry_run)
    out = result.to_dict()
    out.pop("latency_ms")
    out["trace"] = [{k: v for k, v in step.items() if k != "ms"} for step in out["trace"]]  # timings differ
    return out, pipeline.deps.store.counts()


@unittest.skipUnless(HAS_LANGGRAPH, "langgraph not installed")
class ParityTests(unittest.TestCase):
    def test_every_golden_case_matches(self):
        for case in CASES:
            for dry_run in (False, True):
                with self.subTest(case=case["id"], dry_run=dry_run):
                    self.assertEqual(outcome("local", case, dry_run), outcome("langgraph", case, dry_run))

    def test_dry_run_writes_nothing_on_the_graph(self):
        for case in CASES:
            result, counts = outcome("langgraph", case, dry_run=True)
            self.assertFalse(result["executed"])
            self.assertEqual(result["trace"][-1]["step"], "recommend")
            self.assertEqual(counts, {"auto_resolved": 0, "escalated": 0}, case["id"])


class RunnerTests(unittest.TestCase):
    """These run without langgraph."""

    def test_local_dry_run_writes_nothing_but_reports_the_route(self):
        pipeline = TriagePipeline()
        case = next(c for c in CASES if c["id"] == "ach-01")
        result = make_runner(pipeline, "local")(Transaction.from_dict(case["transaction"]), dry_run=True)
        self.assertEqual(result.decision.route.value, "AUTO_RESOLVE")
        self.assertFalse(result.executed)
        self.assertEqual(result.trace[-1], {**result.trace[-1], "step": "recommend", "would": "act"})
        self.assertEqual(pipeline.deps.store.counts(), {"auto_resolved": 0, "escalated": 0})
        self.assertEqual(pipeline.history, {})  # a dry run must not seed duplicate checks

    def test_unknown_orchestrator_is_rejected(self):
        with self.assertRaises(ValueError):
            make_runner(TriagePipeline(), "stepfunctions")
