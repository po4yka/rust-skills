#!/usr/bin/env python3
"""Regression tests for the classifier in analyze.py.

The classifier decides which compile failures the catalog is allowed to ignore.
Every entry in `RESOLUTION_CODES` silences a real compiler
error, so a wrong entry turns a broken example into a passing one. These tests
pin the boundary: a code that means "the block does not define this name" is
excused, everything else is a suspect.

Run:
    python3 checks/test_analyze.py
"""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import tomllib
import unittest
from unittest.mock import patch

import analyze


def error(code: str | None, message: str = "", **extra) -> dict:
    return {
        "code": {"code": code} if code else None,
        "message": message,
        "level": "error",
        **extra,
    }


def entry(mode: str, **extra) -> dict:
    return {"file": "skill/SKILL.md", "line": 1, "section": "S", "mode": mode, **extra}


class TestExcuses(unittest.TestCase):
    """A code is excused only when it means the prose defines the name."""

    def test_undefined_name_is_a_fragment(self):
        for code, message in [
            ("E0425", "cannot find value `handle` in this scope"),
            ("E0412", "cannot find type `Session` in this scope"),
            ("E0433", "failed to resolve: use of undeclared crate or module `db`"),
            ("E0432", "unresolved import `crate::db`"),
        ]:
            with self.subTest(code=code):
                fragment, suspects = analyze.classify({"ex": [error(code, message)]})
                self.assertEqual((fragment, suspects), (1, {}))

    def test_uncoded_resolution_message_is_a_fragment(self):
        # A missing macro carries no error code, only the message.
        fragment, suspects = analyze.classify(
            {"ex": [error(None, "cannot find macro `criterion_main` in this scope")]}
        )
        self.assertEqual((fragment, suspects), (1, {}))

    def test_missing_required_external_crate_is_a_suspect(self):
        _, suspects = analyze.classify(
            {
                "ex": [
                    error(
                        "E0432",
                        "unresolved import `criterion`",
                    )
                ]
            }
        )
        self.assertIn("ex", suspects)

    def test_required_external_crates_are_declared(self):
        self.assertLessEqual({"criterion", "libfuzzer_sys", "nix", "rayon"}, analyze.HARNESS_CRATES)

    def test_renamed_manifest_dependency_is_a_suspect(self):
        self.assertTrue(analyze.is_dependency_failure(error("E0432", "unresolved import `jni021::missing`")))

    def test_lockfile_excludes_bitmaps(self):
        lock = tomllib.loads((analyze.HERE / "Cargo.lock").read_text())
        self.assertNotIn("bitmaps", {package["name"] for package in lock["package"]},
                         "Review RUSTSEC-2025-0167 before accepting this dependency update.")

    def test_libfuzzer_runtime_is_not_built_for_type_checking(self):
        dependency = analyze.HARNESS_DEPENDENCIES["libfuzzer-sys"]
        self.assertIsInstance(dependency, dict)
        self.assertFalse(dependency.get("default-features", True))

    def test_disabled_feature_on_harness_crate_is_a_suspect(self):
        _, suspects = analyze.classify(
            {"ex": [error("E0432", "unresolved import `nix::sys::socket`")]}
        )
        self.assertIn("ex", suspects)

    def test_unstable_feature_is_a_suspect(self):
        # E0658 means the example uses nightly-only Rust on a stable pin. That
        # is a defect in the example, not a name the prose defines.
        _, suspects = analyze.classify(
            {"ex": [error("E0658", "use of unstable library feature `portable_simd`")]}
        )
        self.assertIn("ex", suspects)

    def test_bad_function_pointer_type_is_a_suspect(self):
        _, suspects = analyze.classify(
            {"ex": [error("E0561", "patterns aren't allowed in function pointer types")]}
        )
        self.assertIn("ex", suspects)

    def test_non_type_used_as_type_is_a_suspect(self):
        _, suspects = analyze.classify(
            {"ex": [error("E0573", "expected type, found variant `Status::Ready`")]}
        )
        self.assertIn("ex", suspects)

    def test_unknown_code_is_a_suspect(self):
        _, suspects = analyze.classify(
            {"ex": [error("E9999", "a code this file has never seen")]}
        )
        self.assertIn("ex", suspects)

    def test_type_mismatch_is_a_suspect(self):
        _, suspects = analyze.classify({"ex": [error("E0308", "mismatched types")]})
        self.assertIn("ex", suspects)

    def test_one_real_error_beside_undefined_names_is_a_suspect(self):
        _, suspects = analyze.classify(
            {"ex": [error("E0425", "cannot find value `x`"), error("E0308", "mismatched types")]}
        )
        self.assertIn("ex", suspects)

    def test_never_type_cascade_beside_an_undefined_name_is_a_fragment(self):
        fragment, suspects = analyze.classify(
            {
                "ex": [
                    error("E0425", "cannot find value `conn` in this scope"),
                    error("E0599", "no method named `commit` found for type `!` in the current scope"),
                ]
            }
        )
        self.assertEqual((fragment, suspects), (1, {}))

    def test_never_type_method_error_alone_is_a_suspect(self):
        _, suspects = analyze.classify(
            {"ex": [error("E0599", "no method named `commit` found for type `!` in the current scope")]}
        )
        self.assertIn("ex", suspects)

    def test_missing_method_on_a_real_type_beside_an_undefined_name_is_a_suspect(self):
        _, suspects = analyze.classify(
            {
                "ex": [
                    error("E0425", "cannot find value `conn` in this scope"),
                    error("E0599", "no method named `commit` found for struct `Tx` in the current scope"),
                ]
            }
        )
        self.assertIn("ex", suspects)

    def test_fragment_examples_lists_only_fragments(self):
        names = analyze.fragment_examples(
            {
                "frag": [error("E0425", "cannot find value `conn` in this scope")],
                "real": [error("E0308", "mismatched types")],
                "mixed": [error("E0425", "cannot find value `x` in this scope"), error("E0308", "mismatched types")],
            }
        )
        self.assertEqual(names, ["frag"])

    def test_no_error_is_excused_without_a_listing(self):
        # These were once "wrapper artifact" and "low signal" buckets that
        # passed with no listing, so a block that did not compile passed.
        for diagnostic in (
            error("E0424", "expected value, found module `self`"),
            error("E0282", "type annotations needed"),
            error("E0585", "found a documentation comment that doesn't document anything"),
            error("E0586", "inclusive range with no end"),
            error(None, "missing documentation for a function"),
        ):
            with self.subTest(diagnostic=diagnostic["message"]):
                fragment, suspects = analyze.classify({"ex": [diagnostic]})
                self.assertEqual((fragment, list(suspects)), (0, ["ex"]))


class TestCompileFailCodes(unittest.TestCase):
    def test_an_extra_coded_error_fails_a_named_fence(self):
        manifest = {"x": entry("compile_fail", codes=["E0107"])}
        errors = {"x": [error("E0107", "wrong number of generic arguments"), error("E0308", "mismatched types")]}
        problems = analyze.compile_fail_failures(manifest, errors)
        self.assertEqual(len(problems), 1)
        self.assertIn("also reported E0308", problems[0])

    def test_only_the_named_code_passes(self):
        manifest = {"x": entry("compile_fail", codes=["E0499"])}
        errors = {"x": [error("E0499", "cannot borrow"), error("E0499", "cannot borrow")]}
        self.assertEqual(analyze.compile_fail_failures(manifest, errors), [])


class TestTestPass(unittest.TestCase):
    """The cfg(test) run adds errors to compile and run blocks, never to compile_fail."""

    def test_test_only_error_joins_a_compile_block(self):
        manifest = {"a": entry("compile"), "x": entry("compile_fail")}
        errors = {"x": [error("E0499", "cannot borrow")]}
        analyze.merge_test_pass(
            manifest,
            errors,
            {"a": [error("E0308", "mismatched types")], "x": [error("E0308", "mismatched types")]},
        )
        self.assertEqual([d["code"]["code"] for d in errors["a"]], ["E0308"])
        self.assertEqual([d["code"]["code"] for d in errors["x"]], ["E0499"])

    def test_an_error_seen_in_both_runs_counts_once(self):
        manifest = {"a": entry("compile")}
        same = error("E0308", "mismatched types")
        errors = {"a": [same]}
        analyze.merge_test_pass(manifest, errors, {"a": [dict(same)]})
        self.assertEqual(len(errors["a"]), 1)


class TestCoverage(unittest.TestCase):
    """Every example cargo was asked to build has to appear in its output."""

    def test_example_that_never_reached_the_compiler_is_reported(self):
        manifest = {"a": entry("compile"), "b": entry("compile")}
        self.assertEqual(analyze.unbuilt(manifest, {"a"}), ["b"])

    def test_ignored_block_is_not_expected_to_build(self):
        manifest = {"a": entry("ignore")}
        self.assertEqual(analyze.unbuilt(manifest, set()), [])

    def test_compile_fail_example_must_reach_the_compiler(self):
        manifest = {"x": entry("compile_fail")}
        self.assertEqual(analyze.unbuilt(manifest, set()), ["x"])

    def test_run_example_must_reach_the_compiler(self):
        manifest = {"x": entry("run")}
        self.assertEqual(analyze.unbuilt(manifest, set()), ["x"])

    def test_a_missing_build_shows_the_end_of_the_cargo_error_log(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "check.json"
            path.with_suffix(".err").write_text("starting build\n" * 20 + "compiler failed\n")
            with contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
                analyze.require_cargo_ran(str(path), False, set())
            self.assertIn("compiler failed", output.getvalue())

    def run_passes(self, missing_in_test=False, missing_in_normal=False):
        """Exercise main with Cargo streams, including an expected compiler error."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = {"a": entry("compile"), "b": entry("run"),
                        "bad": entry("compile_fail", codes=["E0499"])}
            (root / "manifest.json").write_text(json.dumps(manifest))
            for filename, missing in [("normal.json", missing_in_normal),
                                      ("test.json", missing_in_test)]:
                records = [{"reason": "compiler-artifact", "target": {"name": "a"}}]
                if not missing:
                    records.append({"reason": "compiler-artifact", "target": {"name": "b"}})
                else:
                    records.append({"reason": "compiler-message", "target": {"name": "dependency"},
                                    "message": error("E0308", "dependency failed")})
                records += [
                    {"reason": "compiler-message", "target": {"name": "bad"},
                     "message": error("E0499", "cannot borrow")},
                    {"reason": "build-finished", "success": False},
                ]
                (root / filename).write_text("\n".join(map(json.dumps, records)))
            output = io.StringIO()
            argv = ["analyze.py", "--test-pass", str(root / "test.json"), str(root / "normal.json")]
            with patch.object(analyze, "HERE", root), patch("sys.argv", argv), contextlib.redirect_stdout(output):
                result = analyze.main()
            return result, output.getvalue()

    def test_incomplete_test_pass_fails_even_after_complete_normal_pass(self):
        result, output = self.run_passes(missing_in_test=True)
        self.assertEqual(result, 1)
        self.assertIn("test.json", output)
        self.assertIn("never reached the compiler", output)

    def test_complete_test_pass_does_not_mask_incomplete_normal_pass(self):
        result, output = self.run_passes(missing_in_normal=True)
        self.assertEqual(result, 1)
        self.assertIn("normal.json", output)

    def test_complete_passes_allow_expected_compile_fail_diagnostics(self):
        result, output = self.run_passes()
        self.assertEqual(result, 0, output)


class TestRun(unittest.TestCase):
    """A behavior probe cannot use the fragment excuse list."""

    def test_clean_run_block_passes(self):
        self.assertEqual(analyze.run_failures({"x": entry("run")}, {}), [])

    def test_any_run_compile_error_fails(self):
        manifest = {"x": entry("run")}
        errors = {"x": [error("E0425", "cannot find value `x`")]}
        problems = analyze.run_failures(manifest, errors)
        self.assertEqual(len(problems), 1)
        self.assertIn("E0425", problems[0])


class TestCompileFail(unittest.TestCase):
    """A compile_fail block that compiles is a claim the language dropped."""

    def test_block_that_compiles_is_reported(self):
        problems = analyze.compile_fail_failures({"x": entry("compile_fail")}, {})
        self.assertEqual(len(problems), 1)
        self.assertIn("it compiles", problems[0])

    def test_block_that_fails_passes(self):
        manifest = {"x": entry("compile_fail")}
        errors = {"x": [error("E0499", "cannot borrow `v` as mutable more than once")]}
        self.assertEqual(analyze.compile_fail_failures(manifest, errors), [])

    def test_expected_code_must_occur(self):
        manifest = {"x": entry("compile_fail", codes=["E0499"])}
        errors = {"x": [error("E0425", "cannot find value `v`")]}
        problems = analyze.compile_fail_failures(manifest, errors)
        self.assertEqual(len(problems), 1)
        self.assertIn("E0499", problems[0])

    def test_expected_code_that_occurs_passes(self):
        manifest = {"x": entry("compile_fail", codes=["E0499"])}
        errors = {"x": [error("E0425", "cannot find value `v`"), error("E0499", "borrow")]}
        self.assertEqual(analyze.compile_fail_failures(manifest, errors), [])

    def test_failure_on_an_undefined_name_alone_is_flagged_as_weak(self):
        manifest = {"x": entry("compile_fail")}
        errors = {"x": [error("E0425", "cannot find value `v`")]}
        self.assertEqual(len(analyze.weak_compile_fail(manifest, errors)), 1)

    def test_a_fence_that_names_its_code_is_not_weak(self):
        manifest = {"x": entry("compile_fail", codes=["E0499"])}
        errors = {"x": [error("E0425", "cannot find value `v`")]}
        self.assertEqual(analyze.weak_compile_fail(manifest, errors), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
