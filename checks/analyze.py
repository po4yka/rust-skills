#!/usr/bin/env python3
"""Classify `cargo check --examples --message-format=json` output.

Most skill examples are fragments: they name types and functions that the
surrounding prose defines, so they cannot resolve on their own. A plain
pass/fail gate would drown a real defect in that noise. Every failing example is
bucketed instead:

  FRAGMENT  every error is a name that the surrounding prose defines.
            Missing harness dependencies and features are suspects.
            fragments.txt must list it, or the gate fails.
  SUSPECT   everything else: type mismatch, missing method, wrong arity, bad
            syntax, "type annotations needed", a doc comment with no item
            after it. These are real defects until shown otherwise, and
            baseline.txt must list each one, or the gate fails.

There is no third bucket. An earlier version excused "wrapper artifacts" and
"low signal" errors without any listing, so a block that failed only on
E0282 or on a `...` placeholder passed in silence. A block that does not
compile is fixed, given a prelude, or tagged.

An error code enters the excused sets only when it means "the name is defined in
the prose, not in the block". Every other code, and every code this file does
not know, is a suspect. A wider excuse list is how a real defect passes as a
harmless fragment; test_analyze.py holds the regression cases.

Four gates run before the buckets:

  every example cargo was asked to build appears in its output,
  every run example compiles without any diagnostic,
  every compile_fail example does fail,
  every error code a compile_fail fence names does occur.

`--test-pass FILE` reads a second cargo run with `--profile test`, which sets
cfg(test). The first run never type-checks a `#[test]` function, a
`#[cfg(test)]` module, or a `#[tokio::test]` body, so the test code the
testing skills teach would otherwise pass unread. The errors of the second run
join those of the first for every compile and run block, and every gate below
applies to the union.

Usage:
  analyze.py check.json                        summary plus suspect detail
  analyze.py check.json --emit-baseline        one signature per suspect
  analyze.py check.json --check-baseline FILE  exit 1 on a suspect not in FILE
  analyze.py check.json --check-ignored FILE   exit 1 on a rust,ignore block not in FILE
  analyze.py check.json --test-pass FILE       join the errors of a cfg(test) run

A signature is `file :: section :: block hash :: sorted error codes`. It carries
no line number, so it survives edits above the block, and the hash keeps two
blocks in one section apart. CI gates on signatures absent from the baseline.
"""
import argparse
import collections
import json
import pathlib
import re
import sys
import tomllib

HERE = pathlib.Path(__file__).resolve().parent


def harness_dependencies() -> dict[str, object]:
    """Return dependencies that the example harness declares."""
    manifest = tomllib.loads((HERE / "Cargo.toml").read_text(encoding="utf-8"))
    return manifest.get("dependencies", {})


HARNESS_DEPENDENCIES = harness_dependencies()
HARNESS_CRATES = {name.replace("-", "_") for name in HARNESS_DEPENDENCIES}

# Errors that mean "this name is defined in the prose, not in the block".
RESOLUTION_CODES = {
    "E0405",  # cannot find trait
    "E0412",  # cannot find type
    "E0422",  # cannot find struct
    "E0423",  # expected value, found something else with that name
    "E0425",  # cannot find value
    "E0432",  # unresolved import
    "E0433",  # failed to resolve
    "E0463",  # can't find crate
    "E0531",  # cannot find tuple struct or variant in pattern
    "E0583",  # file for module not found
}
RESOLUTION_PREFIXES = (
    "cannot find",
    "unresolved import",
    "failed to resolve",
    "use of undeclared",
    "cannot determine",
    "can't find crate",
    "maybe a missing crate",
    "unresolved module",
)
def code_of(diagnostic: dict) -> str | None:
    return (diagnostic.get("code") or {}).get("code")


def is_dependency_failure(diagnostic: dict) -> bool:
    """True when name resolution failed because the harness is incomplete."""
    message = diagnostic.get("message", "")
    patterns = (
        r"unresolved import `([^`:]+)",
        r"(?:module or crate|crate) `([^`]+)`",
    )
    for pattern in patterns:
        match = re.search(pattern, message)
        if match and match.group(1).split("::", 1)[0] in HARNESS_CRATES:
            return True
    return False


def is_resolution(diagnostic: dict) -> bool:
    if is_dependency_failure(diagnostic):
        return False
    if code_of(diagnostic) in RESOLUTION_CODES:
        return True
    message = diagnostic.get("message", "")
    return any(message.startswith(prefix) for prefix in RESOLUTION_PREFIXES)


# Since Rust 1.99, rustc's error recovery gives the result of an expression that
# involves an unresolved name the type `!`, and a later method call on it then
# reports E0599 "no method named `m` found for type `!`". That error is a
# cascade of the missing name, so it is excused only next to a resolution
# error in the same example. Alone, it is a suspect.
NEVER_TYPE_CASCADE = re.compile(r"^no method named `[^`]+` found for type `!`")


def is_resolution_cascade(diagnostic: dict) -> bool:
    return code_of(diagnostic) == "E0599" and bool(
        NEVER_TYPE_CASCADE.match(diagnostic.get("message", ""))
    )


def token(diagnostic: dict) -> str:
    code = code_of(diagnostic)
    if code:
        return code
    # A parse error carries no code. Use a short normalized stem so the
    # signature stays stable across unrelated edits.
    words = diagnostic.get("message", "").lower().split()
    return "P:" + " ".join(words[:5])


def parse(path: str) -> tuple[dict[str, list[dict]], set[str], bool]:
    """Return the errors per example, the targets cargo touched, and whether it finished."""
    errors: dict[str, list[dict]] = collections.defaultdict(list)
    seen: set[str] = set()
    finished = False
    with open(path, encoding="utf-8") as handle:
        for raw in handle:
            raw = raw.strip()
            if not raw.startswith("{"):
                continue
            try:
                record = json.loads(raw)
            except json.JSONDecodeError:
                continue
            reason = record.get("reason")
            if reason == "build-finished":
                finished = True
                continue
            target = (record.get("target") or {}).get("name")
            if reason == "compiler-artifact":
                if target:
                    seen.add(target)
                continue
            if reason != "compiler-message":
                continue
            if not target:
                continue
            seen.add(target)
            message = record.get("message", {})
            if message.get("level") == "error":
                errors[target].append(message)
    return errors, seen, finished


def diagnostic_key(diagnostic: dict) -> tuple:
    spans = diagnostic.get("spans") or [{}]
    return (code_of(diagnostic), diagnostic.get("message", ""), spans[0].get("line_start"))


def merge_test_pass(manifest: dict, errors: dict, test_errors: dict) -> None:
    """Add the cfg(test) errors of every compile and run block to `errors`.

    A compile_fail block fails in both runs by design, so only the first run
    judges it.
    """
    for name, diagnostics in test_errors.items():
        if manifest.get(name, {}).get("mode") not in ("compile", "run"):
            continue
        known = {diagnostic_key(d) for d in errors.get(name, [])}
        for diagnostic in diagnostics:
            if diagnostic_key(diagnostic) not in known:
                errors.setdefault(name, []).append(diagnostic)
                known.add(diagnostic_key(diagnostic))


def unbuilt(manifest: dict, seen: set[str]) -> list[str]:
    """Examples that were generated but never appear in cargo's output."""
    return sorted(
        name
        for name, info in manifest.items()
        if info.get("mode") != "ignore" and name not in seen
    )


def compile_fail_failures(manifest: dict, errors: dict[str, list[dict]]) -> list[str]:
    """compile_fail examples that compiled, or missed the codes their fence names."""
    problems = []
    for name, info in sorted(manifest.items()):
        if info.get("mode") != "compile_fail":
            continue
        where = f"{info.get('file', '?')}:{info.get('line', 0)}"
        found = {code_of(d) for d in errors.get(name, [])}
        if not errors.get(name):
            problems.append(f"{where}: tagged compile_fail, but it compiles")
            continue
        expected = info.get("codes", [])
        missing = [c for c in expected if c not in found]
        if missing:
            seen = ",".join(sorted(c for c in found if c)) or "no coded error"
            problems.append(
                f"{where}: fence expects {','.join(missing)}, cargo reported {seen}"
            )
            continue
        # A named code proves what the prose says only when it is the failure.
        # Another coded error in the same block is a second defect the reader
        # cannot tell from the lesson, so name it too or remove it.
        # An unresolved name is excused here as it is everywhere: the prose
        # defines it, and the gate cannot judge it either way.
        extra = sorted(
            {code_of(d) for d in errors.get(name, []) if not is_resolution(d)}
            - set(expected)
            - {None}
        )
        if expected and extra:
            problems.append(
                f"{where}: fence expects {','.join(expected)}, and cargo also reported "
                f"{','.join(extra)}; fix the block or name the code in the fence"
            )
    return problems


def weak_compile_fail(manifest: dict, errors: dict[str, list[dict]]) -> list[str]:
    """compile_fail examples that fail only because a name does not resolve.

    These do not demonstrate what the prose says they demonstrate. Naming the
    expected code in the fence is the fix, and the gate fails on them. A block
    that names its code is not weak: a fragment that also carries the intended
    error is common and legitimate.
    """
    weak = []
    for name, info in sorted(manifest.items()):
        if info.get("mode") != "compile_fail" or info.get("codes"):
            continue
        diagnostics = errors.get(name, [])
        if diagnostics and all(is_resolution(d) for d in diagnostics):
            weak.append(f"{info.get('file', '?')}:{info.get('line', 0)}")
    return weak


def require_cargo_ran(path: str, finished: bool, seen: set[str]) -> None:
    """Exit non-zero when the output does not prove cargo compiled something."""
    if finished and seen:
        return
    print("FAIL: the compile check did not run.\n")
    if not finished:
        print(f"  {path} carries no build-finished record.")
    if not seen:
        print(f"  {path} names no target at all.")
    stderr_path = pathlib.Path(path).with_suffix(".err")
    if stderr_path.is_file():
        tail = stderr_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
        if tail:
            print(f"\ncargo wrote to {stderr_path.name}:\n")
            for line in tail[-20:]:
                print(f"  {line}")
    print(
        "\nThis is a broken harness, not a clean catalog. Common causes: a"
        " dependency in\nchecks/Cargo.toml does not resolve, the manifest is"
        " malformed, or the pinned\ntoolchain is unavailable."
    )
    sys.exit(1)


def bucket(diagnostics: list[dict]) -> tuple[str, list[dict]]:
    """Return the bucket of one failing example and, for a suspect, its errors."""
    unresolved = [d for d in diagnostics if not is_resolution(d)]
    if len(unresolved) < len(diagnostics):
        unresolved = [d for d in unresolved if not is_resolution_cascade(d)]
    if not unresolved:
        return "fragment", []
    return "suspect", unresolved


def classify(errors: dict[str, list[dict]]):
    fragment = 0
    suspects: dict[str, list[dict]] = {}
    for example, diagnostics in errors.items():
        kind, real = bucket(diagnostics)
        if kind == "fragment":
            fragment += 1
        else:
            suspects[example] = real
    return fragment, suspects


def fragment_examples(errors: dict[str, list[dict]]) -> list[str]:
    """Names of the examples whose every error is an unresolved name.

    rustc gives an unresolved name an error type and type-checks the rest of
    the block with it, so every expression that touches that name escapes the
    check. A fragment is a block the gate cannot judge, and it fails the run
    unless fragments.txt lists it. The fix is a prelude in checks/preludes/.
    """
    return sorted(name for name, diagnostics in errors.items() if bucket(diagnostics)[0] == "fragment")


def load_signatures(path: str) -> set[str]:
    return {
        line.strip()
        for line in open(path, encoding="utf-8")
        if line.strip() and not line.startswith("#")
    }


def run_failures(manifest: dict, errors: dict[str, list[dict]]) -> list[str]:
    """A behavior probe must compile cleanly before check.sh executes it."""
    problems = []
    for name, info in manifest.items():
        if info.get("mode") != "run" or name not in errors:
            continue
        codes = sorted({code_of(d) or "uncoded error" for d in errors[name]})
        problems.append(
            f"{info.get('file', '?')}:{info.get('line', 0)}: "
            f"rust,run does not compile ({', '.join(codes)})"
        )
    return problems


def main() -> int:
    manifest_path = HERE / "manifest.json"
    if not manifest_path.is_file():
        print("no manifest.json; run gen.py first", file=sys.stderr)
        return 1
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    parser = argparse.ArgumentParser(description="Classify compiler diagnostics from the example harness.")
    parser.add_argument("path", nargs="?", default="check.json")
    parser.add_argument("--test-pass", metavar="FILE")
    parser.add_argument("--emit-fragments", action="store_true")
    parser.add_argument("--emit-baseline", action="store_true")
    parser.add_argument("--check-fragments", metavar="FILE")
    parser.add_argument("--check-ignored", metavar="FILE")
    parser.add_argument("--check-baseline", metavar="FILE")
    args = parser.parse_args()
    path = args.path
    errors, seen, finished = parse(path)
    require_cargo_ran(path, finished, seen)
    passes = [(path, seen)]
    if args.test_pass:
        test_path = args.test_pass
        test_errors, test_seen, test_finished = parse(test_path)
        require_cargo_ran(test_path, test_finished, test_seen)
        passes.append((test_path, test_seen))
        merge_test_pass(manifest, errors, test_errors)

    for pass_path, pass_seen in passes:
        missing = unbuilt(manifest, pass_seen)
        if missing:
            print(f"FAIL: {len(missing)} generated example(s) never reached the compiler in {pass_path}:\n")
            for name in missing[:20]:
                info = manifest[name]
                print(f"  {info.get('file', '?')}:{info.get('line', 0)}")
            print("\nCoverage dropped without a fence tag saying so. Do not accept this run.")
            return 1

    broken = compile_fail_failures(manifest, errors)
    if broken:
        print(f"FAIL: {len(broken)} compile_fail block(s) do not fail as tagged:\n")
        for problem in broken:
            print(f"  {problem}")
        print(
            "\nA compile_fail block that compiles is a claim the language no"
            " longer supports.\nFix the block, retag it, or correct the expected"
            " code in the fence."
        )
        return 1

    broken_runs = run_failures(manifest, errors)
    if broken_runs:
        print(f"FAIL: {len(broken_runs)} rust,run block(s) do not compile cleanly:\n")
        for problem in broken_runs:
            print(f"  {problem}")
        print("\nA behavior probe cannot fall back to a fragment or a baseline entry.")
        return 1

    # Only the compile-mode examples take part in the buckets below. A
    # compile_fail example is expected to fail and was gated above.
    compile_errors = {
        name: diagnostics
        for name, diagnostics in errors.items()
        if manifest.get(name, {}).get("mode") == "compile"
    }
    fragment, suspects = classify(compile_errors)

    def signature(example: str, diagnostics: list[dict]) -> str:
        info = manifest.get(example, {})
        tokens = ",".join(sorted({token(d) for d in diagnostics}))
        return (
            f"{info.get('file', '?')} :: {info.get('section', '?')}"
            f" :: {info.get('hash', '?')} :: {tokens}"
        )

    signatures = sorted({signature(e, d) for e, d in suspects.items()})

    def fragment_signature(example: str) -> str:
        info = manifest.get(example, {})
        return f"{info.get('file', '?')} :: {info.get('section', '?')} :: {info.get('hash', '?')}"

    fragments = fragment_examples(compile_errors)
    fragment_signatures = sorted({fragment_signature(e) for e in fragments})

    if args.emit_fragments:
        print("# Fragments accepted as known: blocks whose every error is an unresolved name.")
        print("# Regenerate with:")
        print("#   python3 checks/analyze.py check.json --emit-fragments > checks/fragments.txt")
        print("\n".join(fragment_signatures))
        return 0

    if args.emit_baseline:
        print("# Compile suspects accepted as known. Regenerate with:")
        print("#   python3 checks/analyze.py check.json --emit-baseline > checks/baseline.txt")
        print("# CI fails on any signature that is not listed here.")
        print("\n".join(signatures))
        return 0

    modes = collections.Counter(info.get("mode") for info in manifest.values())
    checked = modes["compile"]
    clean = checked - len(compile_errors)

    if args.check_fragments:
        known_fragments = load_signatures(args.check_fragments)
        new_fragments = [s for s in fragment_signatures if s not in known_fragments]
        if new_fragments:
            print(f"FAIL: {len(new_fragments)} new fragment(s) not in fragments.txt:\n")
            print("\n".join(f"  + {s}" for s in new_fragments))
            print("\nPrelude keys (file, section, block) for these blocks:\n")
            for example in fragments:
                if fragment_signature(example) in new_fragments:
                    info = manifest.get(example, {})
                    print(f"  file = {info.get('file')!r}, section = {info.get('section')!r}, block = {info.get('block')}")
            print(
                "\nEvery error in these blocks is a name the block does not define. rustc"
                " checks\nnothing that touches such a name, so a wrong call or a type"
                " mismatch there\npasses. Add the names to checks/preludes/<skill>.toml (see"
                " checks/README.md), or\nmake the block complete."
            )
            return 1
        stale_fragments = sorted(known_fragments - set(fragment_signatures))
        if stale_fragments:
            print(f"note: {len(stale_fragments)} fragments.txt entr(ies) no longer occur; remove them:")
            print("\n".join(f"  - {s}" for s in stale_fragments))

    if args.check_ignored:
        accepted = load_signatures(args.check_ignored)
        ignored = {fragment_signature(n) for n, info in manifest.items() if info.get("mode") == "ignore"}
        unlisted = sorted(ignored - accepted)
        if unlisted:
            print(f"FAIL: {len(unlisted)} rust,ignore block(s) not in ignored.txt:\n")
            print("\n".join(f"  + {s}" for s in unlisted))
            print(
                "\nrust,ignore takes a block out of every gate. AGENTS.md allows it only for"
                " code\nno cargo check can judge. Fix the example, or add the signature to"
                " checks/ignored.txt\nwith the reason."
            )
            return 1
        stale = sorted(accepted - ignored)
        if stale:
            print(f"note: {len(stale)} ignored.txt entr(ies) no longer occur; remove them:")
            print("\n".join(f"  - {s}" for s in stale))

    if args.check_baseline:
        baseline_path = args.check_baseline
        known = load_signatures(baseline_path)
        new = [s for s in signatures if s not in known]
        stale = sorted(known - set(signatures))
        if new:
            print(f"FAIL: {len(new)} new compile suspect(s) not in the baseline:\n")
            print("\n".join(f"  + {s}" for s in new))
            print(
                "\nIf the example is wrong, fix the example. If it is a new"
                " deliberate fragment, tag the fence ```rust,ignore, or"
                " regenerate the baseline:\n"
                "  python3 checks/analyze.py check.json --emit-baseline > checks/baseline.txt"
            )
            return 1
        if stale:
            # Not a failure. A fixed example should shrink the baseline, and
            # saying so is how the baseline stops growing forever.
            print(f"note: {len(stale)} baseline entr(ies) no longer occur; consider regenerating:")
            print("\n".join(f"  - {s}" for s in stale))
        # A compile_fail block with no code that fails only on an undefined name
        # proves nothing about the lesson: a typo would fail it the same way.
        weak = weak_compile_fail(manifest, errors)
        if weak:
            print(f"FAIL: {len(weak)} compile_fail block(s) with no code fail only on an undefined name:\n")
            print("\n".join(f"  {where}" for where in weak))
            print(
                "\nName the expected code in the fence, or give the block a prelude so the"
                " error it shows is the one that fails it."
            )
            return 1
        print(
            f"OK: {clean}/{checked} compile blocks build clean,"
            f" {modes['run']} run blocks compile clean,"
            f" {modes['compile_fail']} compile_fail blocks fail as tagged,"
            f" {modes['ignore']} not checked"
        )
        print(f"OK: no new compile suspects ({len(signatures)} known, all in the baseline)")
        with_prelude = sum(1 for info in manifest.values() if info.get("prelude"))
        print(
            f"OK: {len(fragments)} fragment(s), all listed in fragments.txt;"
            f" {with_prelude} block(s) type-checked with a prelude"
        )
        return 0

    total = sum(modes.values())
    print("== catalog coverage ==")
    print(f"rust blocks                 : {total}")
    print(f"  must compile              : {checked}")
    print(f"  must compile and run      : {modes['run']}")
    print(f"  must not compile          : {modes['compile_fail']}")
    print(f"  not checked (ignore)      : {modes['ignore']}")
    print()
    print("== compile-check summary ==")
    print(f"compiled clean              : {clean}")
    print(f"fragments (undefined syms)  : {fragment}")
    print(f"SUSPECT (review these)      : {len(suspects)}")

    rows = []
    for example, diagnostics in suspects.items():
        info = manifest.get(example, {})
        rows.append((info.get("file", "?"), info.get("line", 0), info.get("section", "?"), diagnostics))
    for file, line, section, diagnostics in sorted(rows):
        print(f"\n--- {file}:{line}  [{section}]")
        seen_lines = set()
        for diagnostic in diagnostics:
            code = code_of(diagnostic) or "----"
            first = diagnostic.get("message", "").splitlines()[0]
            if (code, first) in seen_lines:
                continue
            seen_lines.add((code, first))
            print(f"    {code}: {first}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
