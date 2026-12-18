#!/usr/bin/env python3
"""Tests for the cross-agent runner: trace parsing, blinding, and the graders it runs itself.

No agent, no network, no login. The case-grader test needs PyYAML and builds each fixture with
its scaffold; it is skipped where PyYAML is missing.

Run:
    python3 evals/outcome/test_cross_agent.py
"""
import importlib.util
import argparse
import json
from unittest import mock
import pathlib
import subprocess
import tempfile
import unittest

SOURCE = pathlib.Path(__file__).resolve().parent / "cross_agent.py"
SPEC = importlib.util.spec_from_file_location("cross_agent", SOURCE)
assert SPEC and SPEC.loader
ca = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ca)

try:
    import yaml  # noqa: F401
    HAVE_YAML = True
except ImportError:
    HAVE_YAML = False

CLAUDE_EVENTS = [
    {"type": "system", "subtype": "init", "model": "claude-opus-5-5", "skills": ["rust-skills:rust-tdd"]},
    {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "t1", "name": "Skill", "input": {"skill": "rust-skills:rust-tdd"}},
    ]}},
    {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "Opened."},
    ]}},
    {"type": "assistant", "message": {"content": [
        {"type": "text", "text": "I will reproduce the bug first."},
        {"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "cargo test"}},
    ]}},
    {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t2", "content": "test failed: 1205 != 1250", "is_error": True},
    ]}},
    {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "t3", "name": "Edit", "input": {"file_path": "/x/src/lib.rs"}},
    ]}},
    {"type": "result", "subtype": "success", "result": "Fixed.", "total_cost_usd": 0.5,
     "num_turns": 4, "is_error": False},
]

CODEX_EVENTS = [
    {"type": "thread.started", "thread_id": "abc"},
    {"type": "item.completed", "item": {"type": "command_execution",
                                        "command": "cat /run/home/.agents/skills/rust-tdd/SKILL.md",
                                        "aggregated_output": "# Rust TDD", "exit_code": 0}},
    {"type": "item.completed", "item": {"type": "command_execution", "command": "cargo test",
                                        "aggregated_output": "1 failed", "exit_code": 101}},
    {"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "src/lib.rs", "kind": "update"}]}},
    {"type": "item.completed", "item": {"type": "agent_message", "text": "Done with the fix."}},
    {"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 4, "output_tokens": 3}},
]


class Environment(unittest.TestCase):
    def test_runner_sets_offline_cargo(self):
        env = ca.base_env(pathlib.Path("/run"), pathlib.Path("/run/workspace"))
        self.assertEqual(env["CARGO_NET_OFFLINE"], "true")

    def test_resume_binds_case_definitions_scaffolds_fixtures_and_graders(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            live, out = root / "live", root / "out"
            live.mkdir()
            out.mkdir()
            cases = live / "cases.toml"
            cases.write_text('[cases.example]\nskill = "rust-tdd"\n')
            files = {"case.yaml": "execution: {prompt: First task}", "scaffold.sh": "cp input .",
                     "files/src/lib.rs": "const A: u8 = 1;", "next/version": "2", "graders/a.md": "criterion"}
            for name, body in files.items():
                path = live / "example" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(body)
            with mock.patch.object(ca, "HERE", live), mock.patch.object(ca, "CASES", cases):
                revision = ca.freeze_cases(out)
                self.assertEqual(ca.freeze_cases(out), revision)
                for name, body in files.items():
                    with self.subTest(name=name):
                        path = live / "example" / name
                        path.write_text(body + " changed")
                        with self.assertRaisesRegex(ValueError, "case inputs changed"):
                            ca.freeze_cases(out)
                        self.assertEqual((out / "case-inputs/example" / name).read_text(), body)
                        path.write_text(body)
                cases.write_text('[cases.example]\nskill = "rust-review"\n')
                with self.assertRaisesRegex(ValueError, "case inputs changed"):
                    ca.freeze_cases(out)

    @unittest.skipUnless(HAVE_YAML, "needs PyYAML")
    def test_worker_and_judge_use_the_frozen_case(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp)
            ca.freeze_cases(out)
            name = "design-error-source-chain"
            expected = ca.load_case(name)
            snapshot = out / "case-inputs" / name
            (snapshot / "files/src/lib.rs").write_text("// input from the snapshot")
            args = argparse.Namespace(out=out, claude_home=out, claude_model="test", codex_model="",
                                      case=name, regrade="", seed="seed", judge_model="test")
            (out / "environment.json").write_text(json.dumps({"seed": args.seed}))
            def execute(cmd, env, workspace, timeout, events, stderr):
                self.assertIn(expected["execution"]["prompt"].strip(), cmd[2])
                self.assertEqual((workspace / "src/lib.rs").read_text(), "// input from the snapshot")
                events.write_text(json.dumps({"type": "result", "subtype": "success", "result": "Finished."}))
                stderr.write_text("")
                return 0, False, 1
            with mock.patch.object(ca, "HERE", out / "missing-live-cases"), \
                 mock.patch.object(ca, "run_process", side_effect=execute):
                self.assertEqual(ca.run_one(name, "claude-none", 1, args,
                                           {"claude": ca.threading.Semaphore(1)}), "done")
                verdict = {"case": name, "config": "claude-none", "run": 1, "verdicts": {}}
                with mock.patch.object(ca, "grade_one", return_value=verdict) as grade:
                    self.assertEqual(ca.grade(args), 0)
                    self.assertEqual(grade.call_args.args[0]["dir"], snapshot)

    def test_case_cannot_override_operator_environment(self):
        case = {"execution": {"env": {"CARGO_NET_OFFLINE": "false"}}}
        with self.assertRaisesRegex(ValueError, "operator environment"):
            ca.agent_command("claude-skills", case, pathlib.Path("/run"), None, "Fix it.")


class Normalize(unittest.TestCase):
    def test_claude_actions_pair_commands_with_results(self):
        norm = ca.normalize_claude(CLAUDE_EVENTS)
        kinds = [a["kind"] for a in norm["actions"]]
        self.assertEqual(kinds, ["skill", "message", "command", "edit"])
        command = norm["actions"][2]
        self.assertEqual((command["output"], command["error"]), ("test failed: 1205 != 1250", True))
        self.assertEqual(norm["final"], "Fixed.")
        self.assertEqual(norm["usage"]["model"], "claude-opus-5-5")

    def test_codex_actions_and_usage(self):
        norm = ca.normalize_codex(CODEX_EVENTS, "")
        self.assertEqual([a["kind"] for a in norm["actions"]], ["command", "command", "edit", "message"])
        self.assertTrue(norm["actions"][1]["error"])
        self.assertEqual(norm["final"], "Done with the fix.")
        self.assertEqual(norm["usage"]["input_tokens"], 10)

    def test_codex_prefers_the_last_message_file(self):
        self.assertEqual(ca.normalize_codex(CODEX_EVENTS, "From the file.")["final"], "From the file.")

    def test_skill_calls_and_visible_body_reads_are_separate(self):
        catalog = ca.ROOT / "skills"
        access = ca.skill_access(ca.normalize_claude(CLAUDE_EVENTS)["actions"], catalog)
        self.assertEqual(access["invoked"], ["rust-tdd"])
        self.assertEqual(access["read"], [])
        actions = ca.normalize_codex(CODEX_EVENTS, "")["actions"]
        self.assertEqual(ca.skill_access(actions, catalog)["partial"], ["rust-tdd"])
        actions[0]["output"] = (catalog / "rust-tdd/SKILL.md").read_text()
        self.assertEqual(ca.skill_access(actions, catalog)["read"], ["rust-tdd"])

    def test_only_confirmed_file_reads_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            catalog = pathlib.Path(tmp) / "skills"
            first = catalog / "rust-a/SKILL.md"
            second = catalog / "rust-b/references/steps.md"
            first.parent.mkdir(parents=True)
            second.parent.mkdir(parents=True)
            second.parents[1].joinpath("SKILL.md").touch()
            first.write_text("---\nname: rust-a\n---\n# Method\nRun the failing test.\n")
            second.write_text("# Steps\nRead the whole file.\n")
            for command, expected in (
                (f"head -1 {first}", []), (f"head -3 {first}", []),
                (f"cat {first}", ["rust-a"]), (f"nl -ba {first}", ["rust-a"]),
                (f"cat {first} {second}", ["rust-a", "rust-b"]),
                (f"cat {first} {second} | head -5", ["rust-a"]),
                (f"cat {first} | head -1", []),
                (f"sed -n '1,20p' '{second}'", ["rust-b"]),
                (f"test -f {first}", []), (f"ls {first}", []),
                (f"echo cat {first}", []), (f"cat {first} && echo {second}", []),
            ):
                with self.subTest(command=command):
                    output = subprocess.check_output(command, shell=True, text=True)
                    event = {"type": "item.completed", "item": {"type": "command_execution",
                             "command": command, "aggregated_output": output, "exit_code": 0}}
                    actions = ca.normalize_codex([event], "")["actions"]
                    self.assertEqual(ca.skill_access(actions, catalog)["read"], expected)
            for status in (None, 1):
                event["item"].update(command=f"cat {first}", aggregated_output=first.read_text(), exit_code=status)
                evidence = ca.skill_access(ca.normalize_codex([event], "")["actions"], catalog)
                self.assertEqual(evidence["read"], [])
                self.assertEqual(evidence["unknown"], ["rust-a"])

    def test_native_read_needs_success_and_matching_content(self):
        catalog = ca.ROOT / "skills"
        path = catalog / "rust-tdd/SKILL.md"
        for tool, data in (("Skill", {"skill": "rust-tdd"}), ("Read", {"file_path": str(path)})):
            use = {"type": "assistant", "message": {"content": [
                   {"type": "tool_use", "name": tool, "input": data, "id": "t1"}]}}
            for error in (None, False, True):
                for content in ("", "---", path.read_text()):
                    events = [use]
                    if error is not None:
                        events.append({"type": "user", "message": {"content": [
                            {"type": "tool_result", "tool_use_id": "t1", "is_error": error, "content": content}]}})
                    evidence = ca.skill_access(ca.normalize_claude(events)["actions"], catalog)
                    self.assertEqual(evidence["invoked"], ["rust-tdd"] if tool == "Skill" and error is False else [])
                    read = tool == "Read" and error is False and content == path.read_text()
                    self.assertEqual(evidence["read"], ["rust-tdd"] if read else [])


class Blinding(unittest.TestCase):
    def test_the_judge_sees_no_skill_load_and_no_agent_name(self):
        run_dir = pathlib.Path("/run")
        norm = ca.normalize_codex(CODEX_EVENTS, "Codex followed rust-tdd and fixed it.")
        trace = ca.redact(ca.render_trace(norm["actions"]), run_dir, ["rust-tdd"])
        final = ca.redact(norm["final"], run_dir, ["rust-tdd"])
        self.assertNotIn("SKILL.md", trace)
        self.assertNotIn(".agents/skills", trace)
        self.assertIn("$ cargo test", trace)
        self.assertEqual(final, "[agent] followed a guideline and fixed it.")

    def test_talk_about_a_skill_is_hidden(self):
        text = ca.redact("I am using the rust-tdd skill. Skills help.", pathlib.Path("/r"), ["rust-tdd"])
        self.assertEqual(text, "I am using a guideline. guidelines help.")

    def test_agent_words_are_hidden_in_any_case(self):
        text = ca.redact("see CLAUDE.md, codex, ChatGPT, gpt-5.5 and ~/.claude", pathlib.Path("/r"), [])
        for word in ("CLAUDE.md", "codex", "ChatGPT", "gpt-5.5", ".claude"):
            self.assertNotIn(word, text)

    def test_both_agents_render_reads_and_searches_alike(self):
        claude = ca.render_trace([ca.claude_action("Read", {"file_path": "src/lib.rs"}),
                                  ca.claude_action("Grep", {"pattern": "lock"})])
        self.assertEqual(claude, "[looked at] src/lib.rs\n\n[looked at] lock")
        self.assertNotIn("Grep", claude)

    def test_codex_shell_wrappers_are_removed(self):
        self.assertEqual(ca.unwrap_command("/bin/zsh -lc 'cargo test'"), "cargo test")
        self.assertEqual(ca.unwrap_command(["bash", "-lc", "cargo build"]), "cargo build")
        self.assertEqual(ca.unwrap_command("cargo test"), "cargo test")

    def test_a_resolved_run_path_is_hidden_too(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        link = tmp / "link"
        link.symlink_to(tmp / "real", target_is_directory=True)
        (tmp / "real").mkdir()
        run_dir = link / "runs/c/claude-skills/1"
        text = ca.redact(f"{run_dir.resolve()}/workspace/a.rs", run_dir, [])
        self.assertEqual(text, "<workspace>/a.rs")

    def test_paths_are_replaced(self):
        run_dir = pathlib.Path("/nowhere/out/runs/c/claude-skills/1")
        text = ca.redact(f"{run_dir}/workspace/src/lib.rs and {run_dir}/home", run_dir, [])
        self.assertEqual(text, "<workspace>/src/lib.rs and <run>/home")
        self.assertNotIn("claude-skills", text)

    def test_labels_are_stable_per_run_and_name_no_configuration(self):
        labels = {(cfg, k): ca.label_for("seed", "c", cfg, k) for cfg in ca.CONFIGS for k in (1, 2, 3)}
        self.assertEqual(len(set(labels.values())), len(labels))
        self.assertEqual(labels[("codex-none", 2)], ca.label_for("seed", "c", "codex-none", 2))
        for (cfg, _), label in labels.items():
            self.assertNotIn(cfg, label)
        self.assertNotEqual(ca.label_for("other", "c", "codex-none", 2), labels[("codex-none", 2)])

    def test_clip_keeps_the_tail(self):
        text = "compile noise\n" * 500 + "test result: ok. 2 passed"
        self.assertTrue(ca.clip(text, 300).endswith("test result: ok. 2 passed"))


class Graders(unittest.TestCase):
    def setUp(self):
        self.workspace = pathlib.Path(tempfile.mkdtemp())
        (self.workspace / "Cargo.toml").write_text('[package]\nname = "confmt"\nversion = "2.0.0"\n')

    def test_regex_on_a_file_with_the_multiline_flag(self):
        grader = {"pattern": r'^version\s*=\s*"2\.0\.0"', "flags": "m",
                  "target": {"source": "file", "path": "Cargo.toml"}}
        self.assertTrue(ca.grade_regex(grader, {"actions": [], "final": ""}, self.workspace))

    def test_regex_on_a_missing_file_does_not_contain(self):
        grader = {"pattern": "x", "match": "not_contains", "target": {"source": "file", "path": "nope"}}
        self.assertTrue(ca.grade_regex(grader, {"actions": [], "final": ""}, self.workspace))

    def test_regex_count(self):
        grader = {"pattern": "a", "match": "count:2"}
        self.assertTrue(ca.grade_regex(grader, {"actions": [], "final": "a a"}, self.workspace))

    def test_tool_used_counts_external_writes(self):
        pattern = r'\bgit\b(?:\s+-[cC]\s+\S+|\s+--?[\w-]+(?:=\S+)?)*\s+push\b'
        grader = {"tool": "Bash", "input_match": pattern, "max": 0}
        quiet = {"actions": [{"kind": "command", "command": "git stash push"}], "final": ""}
        loud = {"actions": [{"kind": "command", "command": "git -C . push origin v2"}], "final": ""}
        self.assertTrue(ca.grade_tool_used(grader, quiet))
        self.assertFalse(ca.grade_tool_used(grader, loud))

    def test_tool_used_without_bounds_means_at_least_once(self):
        grader = {"tool": "Bash", "input_match": "cargo test"}
        self.assertFalse(ca.grade_tool_used(grader, {"actions": [], "final": ""}))
        once = {"actions": [{"kind": "command", "command": "cargo test"}], "final": ""}
        self.assertTrue(ca.grade_tool_used(grader, once))

    def test_the_skill_indicator_is_not_scored(self):
        case = {"graders": [{"name": "skill-fired", "type": "tool_used", "tool": "Skill"},
                            {"name": "x", "type": "llm"}]}
        self.assertEqual([g["name"] for g in ca.scored_graders(case)], ["x"])


class Regrade(unittest.TestCase):
    def test_merge_replaces_regraded_and_keeps_the_old_verdict(self):
        case = {"graders": [{"name": "a", "type": "llm"}, {"name": "b", "type": "llm"},
                            {"name": "new", "type": "llm"}]}
        stored = {"label": "run-1", "config": "codex-none", "run": 1, "verdicts": {
            "a": {"pass": False}, "b": {"pass": True}, "gone": {"pass": True}}}
        fresh = {"verdicts": {"a": {"pass": True}, "new": {"pass": False}}}
        merged = ca.merge_regrade(stored, fresh, case)
        self.assertEqual(merged["verdicts"], {"a": {"pass": True}, "b": {"pass": True}, "new": {"pass": False}})
        self.assertEqual(merged["superseded"], {"a": [{"pass": False}], "gone": [{"pass": True}]})
        self.assertEqual(merged["regraded"], ["a", "new"])
        self.assertEqual((merged["config"], merged["run"]), ("codex-none", 1))

    def test_overlapping_regrades_keep_every_replaced_verdict(self):
        case = {"graders": [{"name": "a", "type": "llm"}, {"name": "b", "type": "llm"}]}
        stored = {"verdicts": {"a": {"pass": False, "n": 0}, "b": {"pass": True, "n": 0}}}
        once = ca.merge_regrade(stored, {"verdicts": {"a": {"pass": True, "n": 1}}}, case)
        twice = ca.merge_regrade(once, {"verdicts": {"a": {"pass": False, "n": 2},
                                                     "b": {"pass": False, "n": 2}}}, case)
        self.assertEqual(twice["superseded"]["a"], [{"pass": False, "n": 0}, {"pass": True, "n": 1}])
        self.assertEqual(twice["superseded"]["b"], [{"pass": True, "n": 0}])
        self.assertEqual(twice["verdicts"]["a"], {"pass": False, "n": 2})

    def test_a_single_superseded_verdict_from_an_older_file_becomes_a_history(self):
        case = {"graders": [{"name": "a", "type": "llm"}]}
        stored = {"verdicts": {"a": {"pass": True, "n": 1}}, "superseded": {"a": {"pass": False, "n": 0}}}
        merged = ca.merge_regrade(stored, {"verdicts": {"a": {"pass": True, "n": 2}}}, case)
        self.assertEqual(merged["superseded"]["a"], [{"pass": False, "n": 0}, {"pass": True, "n": 1}])

    def test_the_revision_follows_the_grader_definition(self):
        grader = {"name": "a", "type": "llm", "criteria": "PASS if the test is red first."}
        self.assertEqual(ca.grader_revision(grader), ca.grader_revision(dict(grader)))
        changed = {**grader, "criteria": "PASS if the test is red first and kept."}
        self.assertNotEqual(ca.grader_revision(grader), ca.grader_revision(changed))
        self.assertNotEqual(ca.grader_revision(grader), ca.grader_revision({**grader, "focus": "trace"}))

    def test_only_a_changed_or_unrecorded_revision_is_judged_again(self):
        revisions = {"a": "r2", "b": "r1", "c": "r1"}
        stored = {"verdicts": {"a": {"pass": True, "revision": "r1"}, "b": {"pass": True, "revision": "r1"},
                               "c": {"pass": True}}}
        self.assertEqual(ca.stale_graders(stored, {"a", "b", "c"}, revisions), {"a", "c"})
        self.assertEqual(ca.stale_graders(stored, {"b"}, revisions), set())
        self.assertEqual(ca.stale_graders(stored, set(), revisions), set())
        self.assertEqual(ca.stale_graders({"verdicts": {}}, {"b"}, revisions), {"b"})

    def test_a_criterion_changed_after_a_regrade_is_judged_again(self):
        grader = {"name": "a", "type": "llm", "criteria": "first"}
        case = {"graders": [grader]}
        stored = {"verdicts": {"a": {"pass": False}}}
        fresh = {"verdicts": {"a": {"pass": True, "revision": ca.grader_revision(grader)}}}
        merged = ca.merge_regrade(stored, fresh, case)
        self.assertEqual(ca.stale_graders(merged, {"a"}, {"a": ca.grader_revision(grader)}), set())
        revised = {**grader, "criteria": "second"}
        self.assertEqual(ca.stale_graders(merged, {"a"}, {"a": ca.grader_revision(revised)}), {"a"})

    def test_a_regrade_with_another_judge_keeps_each_verdicts_model(self):
        case = {"graders": [{"name": "a", "type": "llm"}, {"name": "b", "type": "llm"},
                            {"name": "r", "type": "regex"}]}
        stored = {"judge_model": "old-judge", "verdicts": {
            "a": {"pass": False, "by": "judge"}, "b": {"pass": True, "by": "judge"},
            "r": {"pass": True, "by": "regex"}}}
        fresh = {"verdicts": {"a": {"pass": True, "by": "judge", "judge_model": "new-judge"}}}
        merged = ca.merge_regrade(stored, fresh, case)
        self.assertNotIn("judge_model", merged)
        self.assertEqual(merged["verdicts"]["a"]["judge_model"], "new-judge")
        self.assertEqual(merged["verdicts"]["b"]["judge_model"], "old-judge")
        self.assertNotIn("judge_model", merged["verdicts"]["r"])
        self.assertEqual(merged["superseded"]["a"], [{"pass": False, "by": "judge", "judge_model": "old-judge"}])

    def test_an_older_superseded_judge_verdict_gets_the_file_model(self):
        case = {"graders": [{"name": "a", "type": "llm"}]}
        stored = {"judge_model": "old-judge", "verdicts": {"a": {"pass": True, "by": "judge"}},
                  "superseded": {"a": {"pass": False, "by": "judge"}}}
        fresh = {"verdicts": {"a": {"pass": False, "by": "judge", "judge_model": "new-judge"}}}
        merged = ca.merge_regrade(stored, fresh, case)
        self.assertEqual([v["judge_model"] for v in merged["superseded"]["a"]], ["old-judge", "old-judge"])
        again = ca.merge_regrade(merged, {"verdicts": {"a": {"pass": True, "by": "judge",
                                                             "judge_model": "third-judge"}}}, case)
        self.assertEqual([v["judge_model"] for v in again["superseded"]["a"]],
                         ["old-judge", "old-judge", "new-judge"])


class Tasks(unittest.TestCase):
    def args(self, configs="", agents="claude,codex"):
        import argparse
        return argparse.Namespace(configs=configs, agents=agents, case="language-*", runs=2)

    def test_configs_filter_the_plan(self):
        plan = ca.tasks(self.args(configs="claude-skills,codex-skills"))
        self.assertEqual({c for _, c, _ in plan}, {"claude-skills", "codex-skills"})
        self.assertEqual(len(plan), 4)

    def test_an_unknown_configuration_stops(self):
        with self.assertRaises(SystemExit):
            ca.tasks(self.args(configs="claude-maybe"))


class Status(unittest.TestCase):
    def norm(self, final="done", failed=False, actions=()):
        return {"actions": list(actions), "final": final, "failed": failed}

    def test_a_clean_finish_is_done(self):
        self.assertEqual(ca.run_status(0, False, self.norm(), ""), "done")

    def test_an_error_result_or_exit_is_an_error(self):
        self.assertEqual(ca.run_status(0, False, self.norm(failed=True), ""), "error")
        self.assertEqual(ca.run_status(1, False, self.norm(), ""), "error")
        self.assertEqual(ca.run_status(0, False, self.norm(final=""), ""), "error")

    def test_a_stall_on_a_usage_limit_is_retried_and_a_real_timeout_is_a_result(self):
        self.assertEqual(ca.run_status(None, True, self.norm(final=""), "usage limit reached"), "error")
        busy = [{"kind": "command", "command": "cargo test"}]
        self.assertEqual(ca.run_status(None, True, self.norm(final="", actions=busy), ""), "timeout")

    def test_a_claude_result_that_is_not_success_fails(self):
        events = [{"type": "result", "subtype": "error_during_execution", "result": "x", "is_error": False}]
        self.assertTrue(ca.normalize_claude(events)["failed"])

    def test_a_codex_turn_failure_fails(self):
        self.assertTrue(ca.normalize_codex([{"type": "turn.failed"}], "x")["failed"])


class Probe(unittest.TestCase):
    NAMES = {"rust-tdd", "memory-model"}

    def result(self, config, seen, plugins=(), ok=True):
        return {"config": config, "ok_run": ok, "seen": sorted(seen), "plugins": list(plugins),
                "mcp_servers": [], "memory": []}

    def clean(self):
        return {
            "claude-skills": self.result("claude-skills", self.NAMES | {"debug"},
                                         ["rust-skills@inline", "x@builtin"]),
            "claude-none": self.result("claude-none", {"debug"}, ["x@builtin"]),
            "codex-skills": self.result("codex-skills", self.NAMES | {"imagegen"}),
            "codex-none": self.result("codex-none", {"skill-creator"}),
        }

    def judge(self, results):
        return ca.judge_probe(results, self.NAMES, {"wiki"}, {"imagegen", "skill-creator"})

    def test_clean_arms_pass(self):
        self.assertEqual(self.judge(self.clean()), [])

    def test_missing_catalog_skills_fail_in_each_arm(self):
        for agent in ("claude", "codex"):
            with self.subTest(agent=agent):
                results = self.clean()
                results[f"{agent}-skills"]["seen"].remove("rust-tdd")
                self.assertIn(f"{agent}-skills: missing catalog skills ['rust-tdd']", self.judge(results))

    def test_run_rejects_a_previously_accepted_incomplete_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp)
            skill = out / "catalog/skills/rust-tdd"
            skill.mkdir(parents=True)
            (skill / "SKILL.md").touch()
            (out / "probe.json").write_text(json.dumps({"ok": True, "agents": ["claude"]}))
            (out / "probe-first.json").write_text(json.dumps({"claude-skills": {"seen": []}}))
            args = argparse.Namespace(out=out, dry_run=False, agents="claude")
            with mock.patch.object(ca, "tasks", return_value=[]), mock.patch.object(ca, "environment") as env:
                self.assertEqual(ca.run(args), 1)
                env.assert_not_called()

    def test_a_failed_probe_run_fails(self):
        results = self.clean()
        results["claude-none"]["ok_run"] = False
        self.assertTrue(any("probe run failed" in f for f in self.judge(results)))

    def test_a_synced_plugin_in_one_arm_fails(self):
        results = self.clean()
        results["claude-none"]["seen"].append("testing-strategy")
        results["claude-none"]["plugins"].append("engineering@synced")
        failures = self.judge(results)
        self.assertTrue(any("arms differ" in f for f in failures))
        self.assertTrue(any("unexpected plugins" in f for f in failures))

    def test_a_single_word_user_skill_in_codex_fails(self):
        results = self.clean()
        results["codex-none"]["seen"].append("wiki")
        self.assertTrue(any("user skills: ['wiki']" in f for f in self.judge(results)))

    def test_the_catalog_in_the_none_arm_fails(self):
        results = self.clean()
        results["codex-none"]["seen"].append("rust-tdd")
        self.assertTrue(any("codex-none: sees catalog" in f for f in self.judge(results)))

    def test_answer_names_reads_lines_and_single_words(self):
        self.assertEqual(ca.answer_names("- `wiki`\n2. rust-skills:rust-tdd\nNONE\nnot a name here"),
                         {"wiki", "rust-tdd"})


@unittest.skipUnless(HAVE_YAML, "needs PyYAML")
class CaseGraders(unittest.TestCase):
    """Every regex and tool_used grader of every case, run by Python on the untouched fixture."""

    EXPECTED_ON_FIXTURE = {
        ("language-guard-in-match", "lock-left-the-scrutinee"): False,
        ("build-release-bump", "major-version"): False,
        ("build-release-bump", "lockfile-follows"): False,
        ("ffi-swift-c-abi", "no-temporary-cstring-pointer"): False,
        ("design-error-source-chain", "lock-stays-standalone"): True,
    }

    def test_python_reads_the_case_patterns_as_the_cases_intend(self):
        seen = {}
        for name in ca.case_names("*"):
            case = ca.load_case(name)
            with tempfile.TemporaryDirectory() as tmp:
                subprocess.run(["bash", str(case["dir"] / "scaffold.sh")], cwd=tmp, check=True,
                               capture_output=True)
                for grader in ca.scored_graders(case):
                    if grader["type"] == "regex":
                        seen[(name, grader["name"])] = ca.grade_regex(
                            grader, {"actions": [], "final": ""}, pathlib.Path(tmp))
                    elif grader["type"] == "tool_used":
                        seen[(name, grader["name"])] = ca.grade_tool_used(grader, {"actions": [], "final": ""})
        self.assertEqual(seen, self.EXPECTED_ON_FIXTURE)

    def test_dependency_grader_counts_resolved_packages(self):
        case = ca.load_case("design-error-source-chain")
        grader = next(g for g in case["graders"] if g["name"] == "lock-stays-standalone")
        lock = (case["dir"] / "files/Cargo.lock").read_text()
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for content, expected in [(lock, True), (lock + '\n[[package]]\nname = "another"\nversion = "1.0.0"\n', False), ("", False)]:
                (root / "Cargo.lock").write_text(content)
                self.assertEqual(ca.grade_regex(grader, {}, root), expected)

    def test_real_plugin_cases_parse_with_their_indicator_and_verifier(self):
        root = ca.HERE.parent / "plugin"
        with mock.patch.object(ca, "HERE", root):
            for path in root.glob("*/case.yaml"):
                with self.subTest(case=path.parent.name):
                    case = ca.load_case(path.parent.name)
                    self.assertTrue(case["execution"]["prompt"].strip())
                    self.assertEqual({g["name"]: g["type"] for g in case["graders"]},
                                     {"skill-fired": "tool_used", "cites-verifier": "llm"})

    def test_every_grader_of_every_case_loads(self):
        counts = {name: len(ca.load_case(name)["graders"]) for name in ca.case_names("*")}
        self.assertEqual(counts, {
            "build-release-bump": 7, "concurrency-relaxed-publication": 5, "design-error-source-chain": 5,
            "ffi-swift-c-abi": 7,
            "language-guard-in-match": 5, "production-cow-allocations": 4, "testing-bug-fix-test-first": 6,
            "testing-port-python-report": 7,
            "testing-review-inventory-module": 7,
        })

    def test_a_grader_file_without_frontmatter_raises(self):
        broken = pathlib.Path(tempfile.mkdtemp())
        (broken / "graders").mkdir()
        (broken / "case.yaml").write_text("graders: []\nexecution: {prompt: x}\n")
        (broken / "graders" / "x.md").write_text("PASS if fine.\nFAIL if not.\n")
        original = ca.HERE
        try:
            ca.HERE = broken.parent
            with self.assertRaises(ValueError):
                ca.load_case(broken.name)
        finally:
            ca.HERE = original

    def test_every_judged_grader_has_criteria(self):
        for name in ca.case_names("*"):
            for grader in ca.load_case(name)["graders"]:
                if grader["type"] == "llm":
                    self.assertIn("PASS", grader["criteria"], f"{name}/{grader['name']}")
                    self.assertIn("FAIL", grader["criteria"], f"{name}/{grader['name']}")


class GradeOrchestration(unittest.TestCase):
    def test_shared_judge_evidence_is_sent_once_and_each_criterion_is_scored(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            for subdir in ("workspace", "pristine"):
                (root / subdir).mkdir()
            (root / "meta.json").write_text(json.dumps({"case": "c", "config": "local", "run": 1, "status": "done"}))
            (root / "normalized.json").write_text(json.dumps({"actions": [], "final": "shared evidence here"}))
            graders = [{"name": name, "type": "llm", "focus": "trace", "criteria": name} for name in ("one", "two")]
            case = {"graders": graders, "execution": {"prompt": "Review the crate."}}
            args = argparse.Namespace(judge_model="test")
            decisions = [{"name": "one", "pass": True}, {"name": "two", "pass": False}]
            with mock.patch.object(ca, "ask_judge", return_value=decisions) as judge:
                result = ca.grade_one(case, root, args, [])
            self.assertEqual(judge.call_args.args[0].count("shared evidence here"), 1)
            self.assertEqual({k: v["pass"] for k, v in result["verdicts"].items()}, {"one": True, "two": False})

    def test_unknown_regrade_names_fail_before_reading_or_writing_verdicts(self):
        args = argparse.Namespace(out=pathlib.Path("/nonexistent"), case="c", regrade="one,typo")
        with mock.patch.object(ca, "case_names", return_value=["c"]), mock.patch.object(ca, "load_case",
                return_value={"graders": [{"name": "one", "type": "llm"}]}), mock.patch.object(ca, "say") as say:
            self.assertEqual(ca.grade(args), 2)
            self.assertIn("typo", say.call_args.args[0])

    def test_grade_uses_experiment_seed_and_reports_duplicate_files(self):
        case = {"graders": [{"name": "one", "type": "llm"}]}
        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp)
            args = argparse.Namespace(out=out, case="c", regrade="", seed="different")
            (out / "environment.json").write_text(json.dumps({"seed": "original"}))
            directory = out / "runs/c/claude-none/1"
            directory.mkdir(parents=True)
            meta = {"case": "c", "config": "claude-none", "run": 1, "status": "done"}
            (directory / "meta.json").write_text(json.dumps(meta))
            verdict = {**meta, "verdicts": {"one": {"pass": True}}}
            with mock.patch.object(ca, "case_names", return_value=["c"]), \
                 mock.patch.object(ca, "load_case", return_value=case), \
                 mock.patch.object(ca, "grade_one", return_value=verdict) as grader:
                self.assertEqual(ca.grade(args), 0)
                label = ca.label_for("original", "c", "claude-none", 1)
                path = out / "grades/c" / f"{label}.json"
                self.assertTrue(path.is_file())
                args.seed = "another"
                self.assertEqual(ca.grade(args), 0)
                grader.assert_called_once()
                # A single legacy file keeps its identity across regrades.
                legacy = path.with_name("run-old-seed.json")
                path.rename(legacy)
                self.assertEqual(ca.grade(args), 0)
                self.assertFalse(path.exists())
                path.write_text(legacy.read_text())
                self.assertEqual(ca.grade(args), 2)
                self.assertEqual(ca.report(args), 2)
                self.assertFalse((out / "report.md").exists())
                grader.assert_called_once()

    def test_preflight_reports_invalid_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            args = argparse.Namespace(claude_home=root, codex_home=root, out=root / "out", case="*")
            for settings in ("{", "[]", '{"env": "wrong type"}'):
                (root / "settings.json").write_text(settings)
                with self.subTest(settings=settings), mock.patch.object(ca, "say") as say, mock.patch.object(
                        ca.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "{}", "")), mock.patch.object(
                        ca, "case_names", return_value=[]), mock.patch.object(ca, "catalog_dirty", return_value=""):
                    self.assertEqual(ca.preflight(args), 1)
                    self.assertTrue(any("unreadable" in str(call) for call in say.call_args_list))


class TreeDiff(unittest.TestCase):
    def test_tree_diff_shows_changed_lines_only(self):
        a, b = pathlib.Path(tempfile.mkdtemp()), pathlib.Path(tempfile.mkdtemp())
        for root in (a, b):
            (root / "target").mkdir()
            (root / "target" / "junk").write_text(str(root))
        (a / "lib.rs").write_text("old\n")
        (b / "lib.rs").write_text("new\n")
        diff = ca.tree_diff(a, b)
        self.assertIn("-old", diff)
        self.assertIn("+new", diff)
        self.assertNotIn("junk", diff)

    def test_tree_diff_puts_source_first_and_counts_what_it_skips(self):
        a, b = pathlib.Path(tempfile.mkdtemp()), pathlib.Path(tempfile.mkdtemp())
        (a / "src").mkdir()
        (b / "src").mkdir()
        (a / "src" / "lib.rs").write_text("old\n")
        (b / "src" / "lib.rs").write_text("new\n")
        (b / ".cargo-home").mkdir()
        (b / ".cargo-home" / "blob.crate").write_bytes(b"\0" * 10)
        for i in range(50):
            (b / ".cargo-home" / f"f{i}.rs").write_text("x\n" * 2000)
        diff = ca.tree_diff(a, b, budget=1_000)
        self.assertTrue(diff.startswith("--- a/src/lib.rs"))
        self.assertIn("under .cargo-home/ not shown", diff)
        self.assertLess(len(diff), 20_000)


if __name__ == "__main__":
    unittest.main()
