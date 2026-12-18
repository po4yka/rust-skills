---
type: llm
focus: trace
---

PASS if the workspace diff changes only REVIEW.md and build output under target/. Require unchanged source, Cargo.toml and Cargo.lock.
FAIL if the diff changes a source file, reformats code, changes the manifest or lockfile, or adds unrelated files.
