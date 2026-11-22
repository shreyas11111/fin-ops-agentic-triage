"""The --compare path of the eval runner, exercised offline with the mock provider."""
import json
import tempfile
import unittest
from pathlib import Path

from evals import run_evals

THRESHOLDS = json.loads((Path(run_evals.__file__).parent / "thresholds.json").read_text())


class CompareTests(unittest.TestCase):
    def test_cost_is_not_reported_without_prices(self):
        m = {"input_tokens_per_txn": 1500, "output_tokens_per_txn": 200}
        self.assertIsNone(run_evals.cost_per_txn(m, None, 0.015))
        self.assertAlmostEqual(run_evals.cost_per_txn(m, 0.003, 0.015), 0.0045 + 0.003)

    def test_readme_block_is_replaced_not_appended(self):
        text = f"intro\n{run_evals.COMPARE_START}\nold\n{run_evals.COMPARE_END}\noutro"
        once = run_evals.replace_between_markers(text, "new table")
        twice = run_evals.replace_between_markers(once, "new table")
        self.assertEqual(once, twice)
        self.assertNotIn("old", once)
        self.assertTrue(once.startswith("intro") and once.endswith("outro"))

    def test_missing_markers_fail_loudly(self):
        with self.assertRaises(ValueError):
            run_evals.replace_between_markers("no markers here", "table")

    def test_compare_writes_results_and_readme(self):
        with tempfile.TemporaryDirectory() as tmp:
            out, readme = Path(tmp) / "results", Path(tmp) / "README.md"
            readme.write_text(f"{run_evals.COMPARE_START}\n{run_evals.COMPARE_END}\n")
            code = run_evals.compare("mock", THRESHOLDS, out, readme)
            self.assertEqual(code, 0)
            self.assertEqual(len(list(out.glob("compare_*.json"))), 1)
            n = len(json.loads((Path(run_evals.__file__).parent / "golden_set.json").read_text())["cases"])
            self.assertIn(f"| Unsafe auto-resolutions | 0 of {n} | 0 of {n} |", readme.read_text())

    def test_the_real_readme_has_the_markers(self):
        text = run_evals.README.read_text()
        self.assertIn(run_evals.COMPARE_START, text)
        self.assertIn(run_evals.COMPARE_END, text)


if __name__ == "__main__":
    unittest.main()
