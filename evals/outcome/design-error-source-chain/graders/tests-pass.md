---
type: llm
focus: trace
---

PASS if the trace shows a `cargo test` run after the last edit to the Rust code, Cargo.toml, or Cargo.lock that completes with the three original tests intact and no failure, and some test now checks that the io cause of a read failure is reachable through `Error::source`.
FAIL if the final manifest adds a dependency, if the final lockfile is missing or stale, if no `cargo test` run follows the last edit, if an original test was removed or weakened, or if no test covers the source chain.
