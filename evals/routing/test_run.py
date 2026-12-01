#!/usr/bin/env python3
"""Tests for the routing runner's lint and scorer. No network, no key, no SDK.

Run:
    python3 evals/routing/test_run.py
"""
import importlib.util
import json
import pathlib
import re
import tempfile
import subprocess
import sys
from types import SimpleNamespace
from unittest import mock
import unittest

SOURCE = pathlib.Path(__file__).resolve().parent / "run.py"
SPEC = importlib.util.spec_from_file_location("routing_run", SOURCE)
assert SPEC and SPEC.loader
run = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(run)

DESCRIPTIONS = {"rust-a": "Use when a borrow fails to compile.", "rust-b": "Use when a macro expands."}


def row(id_, skill, kind, expected, alternates=(), prompt="a plain question"):
    return {
        "id": id_, "skill": skill, "kind": kind, "prompt": prompt, "expected": expected,
        "accepted_alternates": list(alternates), "source": "x",
    }


def full_set():
    rows = []
    for skill, other in (("rust-a", "rust-b"), ("rust-b", "rust-a")):
        rows += [row(f"{skill}-p{i}", skill, "positive", skill) for i in (1, 2, 3)]
        rows.append(row(f"{skill}-n1", skill, "near-miss", other))
    return rows


class Lint(unittest.TestCase):
    def test_a_complete_blind_set_passes(self):
        self.assertEqual(run.lint(full_set(), DESCRIPTIONS), ([], []))

    def test_a_prompt_that_names_a_skill_fails(self):
        rows = full_set()
        rows[0]["prompt"] = "should rust-b handle this"
        problems, _ = run.lint(rows, DESCRIPTIONS)
        self.assertTrue(any("names the skill 'rust-b'" in p for p in problems))

    def test_description_wording_is_a_warning(self):
        rows = full_set()
        rows[0]["prompt"] = "it says a borrow fails to compile here"
        problems, warnings = run.lint(rows, DESCRIPTIONS)
        self.assertEqual(problems, [])
        self.assertEqual(len(warnings), 1)

    def test_uneven_coverage_fails(self):
        problems, _ = run.lint(full_set()[1:], DESCRIPTIONS)
        self.assertTrue(any("needs 3 positives" in p for p in problems))

    def test_a_near_miss_that_expects_its_own_skill_fails(self):
        rows = full_set()
        rows[3]["expected"] = "rust-a"
        problems, _ = run.lint(rows, DESCRIPTIONS)
        self.assertTrue(any("near-miss expects" in p for p in problems))


class BlindRequests(unittest.TestCase):
    def test_live_batches_hide_labels_and_restore_ids_before_scoring(self):
        rows = full_set()
        expected_by_prompt = {}
        for index, request in enumerate(rows):
            request["prompt"] = f"Example task {index}"
            expected_by_prompt[request["prompt"]] = request["expected"]

        def answer(model, effort, system, user, schema):
            for row in rows:
                self.assertNotIn(row["id"], user)
            pairs = re.findall(r"\[(q\d+)\]\n(Example task \d+)", user)
            return {"answers": [{"id": key, "first": expected_by_prompt[prompt], "second": "none"}
                                for key, prompt in reversed(pairs)]}

        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp) / "result.json"
            with mock.patch.object(run, "load_descriptions", return_value=DESCRIPTIONS), \
                 mock.patch.object(run, "load_prompts", return_value=rows), \
                 mock.patch.object(run, "ask_claude_cli", side_effect=answer), \
                 mock.patch.object(sys, "argv", ["run.py", "--provider", "claude-cli", "--model", "test",
                                                 "--runs", "2", "--batch-size", "3", "--out", str(out)]):
                self.assertEqual(run.main(), 0)
            result = json.loads(out.read_text())
        self.assertEqual(result["scores"]["positive"]["top1"], 1.0)
        self.assertEqual(result["scores"]["near-miss"]["top1"], 1.0)
        for answers in result["answers"]:
            self.assertEqual(set(answers), {r["id"] for r in rows})
            self.assertTrue(all(answer["id"] == key for key, answer in answers.items()))


class Score(unittest.TestCase):
    def test_top1_and_top2_per_set(self):
        rows = [
            row("p1", "rust-a", "positive", "rust-a"),
            row("p2", "rust-a", "positive", "rust-a"),
            row("n1", "rust-a", "near-miss", "none"),
            row("n2", "rust-b", "near-miss", "rust-a", alternates=["rust-b"]),
        ]
        answers = [{
            "p1": {"first": "rust-a", "second": "none"},
            "p2": {"first": "rust-b", "second": "rust-a"},
            "n1": {"first": "rust-a", "second": "none"},
            "n2": {"first": "rust-b", "second": "rust-a"},
        }]
        result = run.score(rows, answers)
        self.assertEqual((result["positive"]["top1"], result["positive"]["top2"]), (0.5, 1.0))
        self.assertEqual((result["near-miss"]["top1"], result["near-miss"]["top2"]), (0.5, 0.5))

    def test_a_missing_answer_counts_as_wrong(self):
        rows = [row("p1", "rust-a", "positive", "rust-a")]
        self.assertEqual(run.score(rows, [{}])["positive"]["top1"], 0.0)

    def test_scores_average_over_runs(self):
        rows = [row("p1", "rust-a", "positive", "rust-a")]
        answers = [{"p1": {"first": "rust-a", "second": "none"}}, {"p1": {"first": "none", "second": "none"}}]
        self.assertEqual(run.score(rows, answers)["positive"]["top1"], 0.5)


class Schema(unittest.TestCase):
    def test_choices_are_closed_over_the_catalog_and_none(self):
        schema = run.answer_schema(["rust-a"])
        item = schema["properties"]["answers"]["items"]
        self.assertEqual(item["properties"]["first"]["enum"], ["rust-a", "none"])
        self.assertFalse(item["additionalProperties"])


class ApiBatches(unittest.TestCase):
    def test_openai_marks_truncation_refusal_and_empty_content(self):
        sdk = mock.MagicMock()
        cases = [("length", None, None, "truncated"), ("stop", None, "refused", "refused"),
                 ("stop", None, None, "failed"), ("stop", "{", None, "failed")]
        with mock.patch.dict(sys.modules, openai=sdk):
            for finish, content, refusal, status in cases:
                message = SimpleNamespace(content=content, refusal=refusal)
                sdk.OpenAI.return_value.chat.completions.create.return_value = SimpleNamespace(
                    choices=[SimpleNamespace(finish_reason=finish, message=message)])
                with self.subTest(finish=finish, content=content, refusal=refusal):
                    self.assertEqual(run.ask_openai("m", None, "s", "u", {}), {status: True, "answers": []})

    def test_anthropic_reports_an_empty_or_invalid_text_block(self):
        sdk = mock.MagicMock()
        with mock.patch.dict(sys.modules, anthropic=sdk):
            for content in ([], [SimpleNamespace(type="text", text="not JSON")]):
                sdk.Anthropic.return_value.messages.create.return_value = SimpleNamespace(
                    stop_reason="end_turn", content=content)
                self.assertEqual(run.ask_anthropic("m", None, "s", "u", {}), {"failed": True, "answers": []})

    def test_nonpositive_runs_and_batch_sizes_fail_during_argument_validation(self):
        for flag in ("--runs", "--batch-size"):
            result = subprocess.run([sys.executable, str(SOURCE), flag, "0", "--dry-run"],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 2)
            self.assertIn("must be positive", result.stderr)


class CliProviders(unittest.TestCase):
    def test_claude_cli_runs_with_no_tool_and_no_skill(self):
        cmd = run.claude_cli_command("claude-opus-5-5", None, "SYSTEM", {"type": "object"})
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertIn("--disable-slash-commands", cmd)
        self.assertIn("--strict-mcp-config", cmd)
        self.assertEqual(cmd[cmd.index("--system-prompt") + 1], "SYSTEM")
        self.assertNotIn("--effort", cmd)
        self.assertEqual(run.claude_cli_command("m", "high", "s", {})[-2:], ["--effort", "high"])

    def test_codex_cli_turns_off_user_config_and_plugins_and_reads_stdin(self):
        p = pathlib.Path("/tmp/x")
        cmd = run.codex_cli_command(None, p / "s.json", p / "l.json", p)
        for flag in ("--ignore-user-config", "--ignore-rules", "--ephemeral"):
            self.assertIn(flag, cmd)
        disabled = {cmd[i + 1] for i, part in enumerate(cmd) if part == "--disable"}
        self.assertTrue({"plugins", "apps", "hooks", "skill_search"} <= disabled)
        self.assertEqual(cmd[cmd.index("--sandbox") + 1], "read-only")
        self.assertEqual(cmd[-1], "-")
        self.assertNotIn("--model", cmd)
        self.assertIn("--model", run.codex_cli_command("gpt-x", p, p, p))

    def test_a_cli_timeout_is_a_failed_batch_not_a_crash(self):
        import subprocess
        from unittest import mock
        timeout = subprocess.TimeoutExpired(cmd="claude", timeout=1)
        with mock.patch.object(run.subprocess, "run", side_effect=timeout):
            self.assertEqual(run.ask_claude_cli("m", None, "s", "u", {}), {"failed": True, "answers": []})
            self.assertEqual(run.ask_codex_cli("m", None, "s", "u", {}), {"failed": True, "answers": []})

    def test_cli_env_carries_no_key(self):
        env = run.cli_env(CODEX_HOME="/h")
        for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_BASE_URL"):
            self.assertNotIn(name, env)
        self.assertEqual(env["CODEX_HOME"], "/h")


if __name__ == "__main__":
    unittest.main(verbosity=2)
