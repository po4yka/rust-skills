#!/usr/bin/env python3
"""Run the workflow's summary program against failed and successful measurements."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parent.parent


class TestEvalSummary(unittest.TestCase):
    def run_summary(self, content, expected=None, suite="outcome"):
        workflow = (ROOT / ".github/workflows/plugin-eval.yml").read_text()
        start = workflow.index("          import json, math, os, re, subprocess\n")
        end = workflow.index("          PY\n", start)
        script = textwrap.dedent(workflow[start:end])
        with tempfile.TemporaryDirectory() as tmp:
            for name, runs in (expected or {"case": 1}).items():
                case = Path(tmp) / "evals" / suite / name
                case.mkdir(parents=True)
                (case / "case.yaml").write_text(f"runs: {runs}\n")
            if content is not None:
                (Path(tmp) / "eval-results.json").write_text(content)
            env = {**os.environ, "SUITE": suite, "MODEL": "test", "JUDGE_MODEL": "test"}
            return subprocess.run(["python3", "-c", script], cwd=tmp, env=env,
                                  capture_output=True, text=True, timeout=10)

    def test_missing_result_fails(self):
        result = self.run_summary(None)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("No result file", result.stdout)

    def test_invalid_json_fails(self):
        result = self.run_summary("{broken")
        self.assertNotEqual(result.returncode, 0)

    def test_no_plugin_fails(self):
        result = self.run_summary(json.dumps({"suite": {"plugins": []},
            "cases": [{"name": "case", "arms": {"with": [{"score": 0}]}}]}))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("No plugin loaded", result.stdout)

    def test_empty_measurements_fail(self):
        for cases in ([], [{"name": "case", "arms": {"with": [], "without": []}}],
                      [{"name": "case", "arms": {"with": [{}]}}]):
            with self.subTest(cases=cases):
                result = self.run_summary(json.dumps({"partial": True,
                    "suite": {"plugins": [{"name": "rust-skills"}]}, "cases": cases}))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("No valid measurements", result.stdout)

    def test_execution_error_with_numeric_score_fails(self):
        result = self.run_summary(json.dumps({
            "suite": {"plugins": [{"name": "rust-skills"}]},
            "cases": [{"name": "case", "arms": {"with": [{
                "score": 0, "error": "execution.env key is not allowed"}]}}],
        }))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Execution errors", result.stdout)

    def test_shell_sandbox_failure_in_a_completed_trace_fails(self):
        result = self.run_summary(json.dumps({
            "suite": {"plugins": [{"name": "rust-skills"}]},
            "cases": [{"name": "case", "arms": {"with": [{
                "score": 0.5, "error": None, "graders": [{"evidence":
                    "apply-seccomp: write /proc/self/setgroups: Permission denied"}]}]}}],
        }))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("shell sandbox failed", result.stdout)

    def test_blocked_compiler_library_in_a_completed_trace_fails(self):
        result = self.run_summary(json.dumps({
            "suite": {"plugins": [{"name": "rust-skills"}]},
            "cases": [{"name": "case", "arms": {"with": [{
                "score": 0.5, "error": None, "graders": [{"evidence":
                    "Library not loaded: @rpath/librustc_driver.dylib (blocked by sandbox)"}]}]}}],
        }))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("compiler libraries were blocked", result.stdout)

    def test_partial_measurements_and_empty_comparison_arms_fail(self):
        for partial, without in ((True, [{"score": 1}]), (False, [])):
            with self.subTest(partial=partial, without=without):
                result = self.run_summary(json.dumps({
                    "suite": {"plugins": [{"name": "rust-skills"}]},
                    "partial": partial,
                    "cases": [{"name": "case", "arms": {"with": [{"score": 1}], "without": without}}],
                }))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Incomplete evaluation", result.stdout)

    def test_missing_case_or_missing_run_fails_even_without_partial_flag(self):
        result_file = {"suite": {"plugins": [{"name": "rust-skills"}]}, "partial": False,
                       "cases": [{"name": "case", "arms": {"with": [{"score": 1}], "without": [{"score": 1}]}}]}
        for required in ({"case": 2}, {"case": 1, "second": 1}):
            result = self.run_summary(json.dumps(result_file), required)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Incomplete evaluation", result.stdout)

    def test_plugin_selection_is_independent_of_the_answer_score(self):
        def run(passed):
            return {"score": 1, "graders": [{"name": "skill-fired", "passed": passed, "scored": False}]}

        for verdicts, valid in (([False, False], False), ([False, True], True),
                                ([True, None], False), ([1, False], False)):
            with self.subTest(verdicts=verdicts):
                arms = {"with": [run(v) if v is not None else {"score": 1} for v in verdicts],
                        "without": [{"score": 1}, {"score": 1}]}
                data = {"suite": {"plugins": [{"name": "rust-skills"}]},
                        "cases": [{"name": "case", "arms": arms}]}
                result = self.run_summary(json.dumps(data), {"case": 2}, suite="plugin")
                self.assertEqual(result.returncode == 0, valid, result.stdout)
                self.assertIn("| case | 1.00 | 1.00 |", result.stdout)
                if valid:
                    self.assertIn("| case | 1/2 | unavailable |", result.stdout)
                if verdicts == [False, False]:
                    self.assertIn("| case | 0/2 | unavailable |", result.stdout)
                    self.assertEqual(self.run_summary(json.dumps(data), {"case": 2}).returncode, 0)

    def test_valid_low_score_remains_a_measurement(self):
        result = self.run_summary(json.dumps({
            "suite": {"plugins": [{"name": "rust-skills"}], "ablation": True},
            "partial": False,
            "cases": [{"name": "case", "arms": {
                "with": [{"score": 0, "error": None, "graders": [{"evidence": "error[E0308]: mismatched types"}]}], "without": [{"score": 0.5, "error": None}]}}],
        }))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("| case | 0.00 | 0.50 |", result.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
