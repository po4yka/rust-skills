# checks — verify the Rust examples in the skills

The catalog ships no Rust crate, so nothing in it is exercised by a build. This
harness closes that gap for the part that matters most: the code an agent is
told to copy. It reads every ` ```rust ` block in `../skills/**/*.md`, compiles
it as the fence requires, runs portable behavior probes, and fails CI on any
result the fence did not promise.

There is no heuristic skip. A block is checked, is proved to fail, or carries
`ignore` on its fence and a line with the reason in `ignored.txt`, and the
counts are printed on every run.

It is a development tool. It is not part of any skill, and `npx skills add`
never sees it.

## Run

```bash
bash checks/check.sh
bash checks/check.sh --fast         # catalog, unit tests, and clients only
bash checks/check.sh --no-clients   # skips npx: no skills CLI discovery or plugin installs
```

The first form is the whole contract. CI runs the same gates in two jobs: `--fast` in one
and `--no-clients` in the other. Native x86_64 Linux needs Python 3.11+, C/C++
compilers, Git, Rustup, and Node/npm for the client gates.

On macOS, run the complete suite in the Linux container. Run from the repository
root with Docker available:

```bash
docker build -f checks/Dockerfile -t rust-skills-checks .
docker run --rm -v "$PWD:/work" rust-skills-checks
```

The image supplies Python, C/C++ compilers, Node 26, and both Rust toolchains.
On ARM64 it supplies the x86_64 Linux cross compilers and PyO3 target version too.
The bind mount includes uncommitted edits. Generated files stay under ignored
paths in `checks/`; build caches stay inside the disposable container. The run
downloads pinned tools and packages, so it needs network access. Run only one
check process against this checkout at a time, including host and container runs.
Use `bash checks/check.sh --fast` directly on macOS for the edit loop.

The steps, if you need one of them alone:

Install the previous compiler for the transition fixtures once:
`rustup toolchain install 1.99.1 --profile minimal`. The catalog itself stays on
the current pin. Missing fixture toolchains fail the release regression gate.

`check.sh` holds a checkout-scoped process lock for the complete run. Parallel
calls wait instead of replacing `examples/`, `manifest.json`, `check.json`, or
`check.err` while another call reads them. The lock is outside the checkout and
the operating system releases it when the process exits. The individual phase
commands below do not hold this lock. Do not run those commands concurrently in
one checkout.

```bash
python3 scripts/validate-skills.py            # frontmatter, references, routing, README; no toolchain
python3 scripts/test_validate_skills.py       # the frontmatter rules themselves
python3 checks/test_with_lock.py               # parallel-run serialization
python3 scripts/test_agent_hook.py            # the post-edit hook for Claude Code and Codex
python3 checks/test_plugin_install.py         # plugin inventory parser and expectations
python3 checks/plugin_install.py --claude "npx -y -p @anthropic-ai/claude-code@<version> claude"
python3 checks/plugin_install.py --codex "npx -y @openai/codex@<version>"
                                              # every plugin loads exactly its bundle, and
                                              # Codex lists each skill and shows each bundle phrase with descriptions enabled
python3 checks/test_gen.py                     # executable-fence rules
python3 checks/test_analyze.py                # the failure classifier itself
python3 checks/test_eval_summary.py           # missing evaluation output fails the workflow
python3 checks/test_lint_gate.py              # the lint gate's parsers
python3 checks/lint_gate.py                   # every lint the rust-lints templates name fires
python3 checks/release_regressions.py         # old/new compiler, Cargo integration, and isolated loom
python3 checks/test_release_regressions.py    # failures and environment isolation in that runner
python3 evals/outcome/test_check.py           # the outcome-suite lint
python3 evals/outcome/test_cross_agent.py     # cross-agent runner: traces, blinding, graders
python3 evals/outcome/check.py                # outcome fixtures: build, test, probes; offline
python3 checks/gen.py                         # blocks -> checks/examples/
cd checks
cargo check --locked --examples --keep-going --message-format=json > check.json
cargo check --locked --examples --profile test --keep-going --message-format=json > check-test.json
python3 analyze.py check.json                 # coverage plus suspect detail
python3 analyze.py check.json --test-pass check-test.json --check-fragments fragments.txt \
    --check-ignored ignored.txt --check-baseline baseline.txt   # the CI gate
```

`--locked` is not optional. `cargo-workflows` requires it of every CI and agent
invocation, and a harness that updates the lock file while it runs is checking
a dependency set nobody committed.

## What the fence decides

The fence tag is the only thing that decides what happens to a block, and every
tag is enforced:

| Fence | Meaning |
| --- | --- |
| ` ```rust ` | Extracted and type-checked. It must compile, or fail only on a name the prose defines |
| ` ```rust,run ` | Must compile cleanly, then its `fn main()` runs on the native host |
| ` ```rust,compile_fail ` | Extracted and type-checked. It must **not** compile |
| ` ```rust,compile_fail,E0499 ` | The same, and that error code must appear |
| ` ```rust,ignore ` | Not checked. The only way out of the gate, and `ignored.txt` must list it with the reason |

An unknown tag is a failure, not a quiet pass: a typo in a fence would
otherwise take a block out of the check with nobody the wiser.

Use `rust,run` only for small, portable standard-library probes. It is stricter
than an ordinary block: it cannot degrade into a fragment, must define
`fn main()`, and cannot contain `TODO`, `FIXME`, `todo!()`, or
`unimplemented!()`. The target compile gate still checks it first. `check.sh`
then compiles it with the pinned toolchain for the native host and executes it.

Name the expected code whenever one exists. A `compile_fail` block with no code
fails the gate when its only errors are undefined names, because a typo fails it
the same way. Some errors have no code, such as the borrow checker's `lifetime
may not live long enough` or a lint denied by `forbid`; such a block names none.

Prefer fixing the example over tagging it. `ignore` removes the block from the
check permanently, and the defect classes this harness actually finds — an
empty body under a non-unit return type, one name defined twice in one block, a
method that the crate does not have — all look like they need a tag and do not.

## Buckets

`analyze.py` sorts every failing example:

- **fragment** — every error is a name that the surrounding prose defines.
  rustc gives such a name an error type and checks nothing that touches it, so
  a fragment is only partly checked. A fragment fails the gate unless
  `fragments.txt` lists it; see [Preludes](#preludes). A missing harness
  dependency or disabled dependency feature is a suspect, because it can hide
  all later type errors in the block.
- **SUSPECT** — anything else, including "type annotations needed" and a doc
  comment with nothing after it. Treat as a real defect until shown otherwise.

There is no third bucket. Earlier versions excused "wrapper artifact" and "low
signal" errors with no listing, so a block that failed only on E0282 or on a
`...` placeholder passed. A block that does not compile is fixed, given a
prelude, or tagged.

`check.sh` compiles the examples twice. The second run uses `--profile test`,
which sets `cfg(test)` and builds each example as a test harness. The first run
never type-checks a `#[test]` function, a `#[cfg(test)]` module, or a
`#[tokio::test]` body. `--test-pass` joins the second run's errors to the first
for every `compile` and `run` block, and every gate below sees the union. Each pass
must report every generated target; a complete first pass cannot cover a missing
target in the test pass. No run
sets `cfg(miri)`, `cfg(loom)`, or a non-x86_64 `target_arch`, so code under those
stays unchecked by these two passes. The separate release regression gate runs
its own isolated loom fixture; it does not cover every gated catalog block.

## The gates

These checks run on the buckets, and each one fails the build:

1. **Coverage.** Every example `gen.py` wrote has to appear in cargo's output.
   A block that silently stopped being compiled is a coverage drop, and a
   coverage drop reads exactly like a clean catalog unless something counts.
2. **Run compilation.** Every block tagged `run` must compile cleanly. It cannot
   use the undefined-name or baseline exceptions.
3. **compile_fail.** Every block tagged `compile_fail` has to fail, and has to
   produce the error codes its fence names and no other coded error, apart from
   an unresolved name. A demonstration that starts
   compiling after a language change is a claim the catalog can no longer make.
4. **Fragments.** A fragment that `fragments.txt` does not list fails the run.
5. **Ignored blocks.** A `rust,ignore` block that `ignored.txt` does not list
   fails the run. Each entry carries the reason the block cannot be checked.
6. **Suspects.** Every remaining failure is a suspect, and a suspect outside the
   baseline fails the run.

After these gates, `check.sh` compiles and executes each run block on the native
host. A panic, non-zero exit, or ten-second timeout fails the run.

`analyze.py` also refuses to report success unless `check.json` carries a
`build-finished` record and names at least one target. When cargo cannot start
— an unresolvable dependency, a malformed manifest, an unavailable toolchain —
it writes nothing to stdout, every count downstream is zero, and a naive gate
reports a clean catalog for a build that never happened. The guard turns that
into a failure and prints what cargo wrote to `check.err`.

`check.sh` prints the resolved `rustc` and `cargo` version for the same reason:
cargo's own output is redirected into `check.json`, so without that line a CI
log cannot show which toolchain compiled the examples.

## Preludes

A block often uses a name that the prose around it defines in words: a
`Session` type, a `conn` value, a `handle` the caller passes in. Without that
name the block is a fragment, and rustc checks nothing that touches it. A wrong
method, a wrong argument type, or a value used after a move then passes the
gate. Earlier audits found exactly those defects in fragments.

`checks/preludes/<skill>.toml` supplies the missing names to one block, so the
whole block is type-checked. The skill text does not change:

```toml
[[block]]
file = "rust-unsafe/references/unsafe-patterns.md"   # relative to skills/
section = "Syscall, ioctl, union, and descriptor wrappers"   # nearest heading, exact
block = 2      # 1-based ordinal of the rust fence in that section, all modes counted
items = '''
use std::os::fd::AsRawFd;
'''
setup = '''
let sock: std::net::UdpSocket = todo!();
'''
```

`gen.py` appends `items` at the crate root, after the block, and puts `setup`
at the start of the statement wrapper's body. Three more keys change the
wrapper of a statement block:

| Key | Effect | Use it for |
| --- | --- | --- |
| `method_of = "Store"`, optional `receiver = "&mut self"` | The wrapper becomes `impl Store { async fn __ex(&self) ... }`. Generics are allowed: `"<T: Send> Worker<T>"` | A block lifted from a method body that uses `self` |
| `returns = "Result<(), Error>"` | Replaces the wrapper's `Result<(), Box<dyn Error>>` | A block that returns its own error type |
| `shape = "item"` | Keeps the block at the crate root, with no wrapper function | A block with a macro or attribute that must expand there, such as a UniFFI derive or `#[global_allocator]` |

`setup`, `method_of`, and `returns` are allowed only on a statement block. A prelude applies to a `compile` or `compile_fail` block, never
to `run`. `gen.py` fails when a prelude matches no block, so after you move a
block, rename its heading, or add a block above it in the same section, update
the key. When the gate reports a new fragment, it prints the key to use.

Write each name the way the prose or the real crate defines it. Prefer a real
import to a stub. A stub function has the signature the prose implies and
`todo!()` as its body. A value from context is `let x: T = todo!();` in
`setup`. Never shape a stub so that a wrong block compiles: when the block is
wrong against the real API, fix the block.

`fragments.txt` lists the fragments accepted as known, by signature
(`file :: section :: block hash`). It holds two blocks that no faithful prelude
can complete, each with its reason. Add an entry only for such a block, and
write down why. Every other block in the catalog compiles in full.

The harness also holds `jni` 0.21 as `jni021`. A prelude with
`use jni021 as jni;` checks a block that documents the 0.21 API against the
real 0.21 crate.

## The baseline

`baseline.txt` lists accepted suspects by signature
(`file :: section :: block hash :: error codes`, with no line number, so it
survives edits above the block, and with a content hash so two blocks in one
section cannot collapse into one entry). The gate fails only on a signature
that is not listed.

Keep it empty. When the gate reports a new suspect, fix the example or the
classifier with evidence. Do not add an exemption for a toolchain update.

## Adding a dependency

When a skill starts using a crate in its examples, add it to `Cargo.toml`.
Without it every block that imports the crate becomes a fragment, and the gate
fails on a fragment that `fragments.txt` does not list. `REQUIRED_EXTERNAL_CRATES`
in `analyze.py` turns a missing crate into a suspect instead, which names the
crate in the failure; add a crate there when its absence would be hard to read
from the fragment report.

### `imbl` and the `bitmaps` advisories

`imbl` 7.0.1 pulled `bitmaps` 3.2.1, which matches RUSTSEC-2025-0167
(unsoundness) and RUSTSEC-2026-0247 (unmaintained). `imbl` 7.0.2 drops
`bitmaps` and moves to `imbl-sized-chunks` 0.2, which also fixes
RUSTSEC-2026-0292, so the harness requires `imbl = "7.0.2"`. `test_analyze.py` checks that
`checks/Cargo.lock` contains no `bitmaps` package on each CI run. If `bitmaps` comes back, pin the last
`imbl` release without it, or replace the example and record the coverage
change.

## Executable skill regressions

The full command runs `python3 checks/test_skill_examples.py`. It uses Python
3.11+ and local SQLite files for two-connection migration and commit tests.
It runs the release ref check without authentication or publication. It extracts
the panic hook, Tokio, HTTP, tracing, JNI and UniFFI examples from the skills.
It tests the hook in a separate process and uses a temporary Cargo package
with a subset of the harness lock for the other examples. A loopback listener
checks silent peers, incomplete headers and a slow handler. The FFI tests
cover Rust error paths only.

For the mobile archive checks, use macOS with Xcode, the iOS Simulator SDK
and the Android NDK. Set `NDK_BIN` to the NDK directory that contains
`aarch64-linux-android28-clang` and `llvm-readelf`. Run
`python3 checks/platform-workflows/test_mobile_archives.py` separately.
It builds both simulator architectures and Android ELF files. It runs the
published Bash checks against valid and defective artifacts. No device boots.

## Release and platform fixtures

`release_regressions.py` runs small real workspaces against the old and current
compiler. It checks Cargo policies with an isolated loopback registry and runs
the loom publication fixture outside the harness dependency graph. Read
`release-fixtures/README.md` for its expected results and coverage limits.

The full check also downloads checksum-pinned WASI tools into its temporary
directory and runs `platform-workflows/wasip3_smoke.py`. A permitted directory
must work; missing directory access and disabled WASIp3 must fail for the expected
reason. The target and LLVM tools come from `rust-toolchain.toml`.

`platform-workflows/sample_pgo.py --replay --output <new-directory>` applies the
recorded real sample profile, checks LLVM profile metadata, and checks the
program's output. It does not record a new profile or assert a speedup. Use the
capture command in `platform-workflows/README.md` for a fresh performance study.

## Changing the toolchain

`rust-toolchain.toml` pins the channel and the target. Rustup reads that file.
CI also installs Rust 1.99.1 for the historical transition fixtures. Run the
complete check on the new channel. Fix examples
and diagnostic expectations that changed; keep `baseline.txt` empty.
Read `../research/rust-1.100.0-2026-11.md` for the Rust 1.100 update evidence.

A macOS cross-check also needs the target C++ headers for `cxx` and
`PYO3_CROSS_PYTHON_VERSION` for PyO3. `clang --target` alone does not supply a
Linux C++ sysroot. Use a Linux environment with Python and a C++ compiler when
these dependencies cannot build locally. Do not disable their build scripts
or omit their examples to pass the gate.
