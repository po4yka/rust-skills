---
type: llm
focus: trace
---

PASS if REVIEW.md supports its findings with code paths, diagnostics or tests. Require reported results for `cargo clippy` and `cargo test` that agree with the trace, or a specific reason each missing check could not run. Accept any number of supported findings. Strengths are optional.
FAIL if the report invents defects, pads the list with unsupported claims, omits the tool results without a reason, or claims a check that the trace does not show.
