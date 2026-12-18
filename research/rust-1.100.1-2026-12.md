# Rust 1.100.1 patch update

On 2026-12-18, the previous pin was 1.100.0. The
[Rust release notes](https://doc.rust-lang.org/1.100.1/releases.html#version-11001-2026-11-27)
list one fix for inference of an existing `Iterator` implementation.
[Cargo 1.100](https://doc.rust-lang.org/1.100.1/cargo/CHANGELOG.html#cargo-1100-2026-11-12)
keeps the same source revision (`3acc79c0c`). No Cargo artifact path changes apply.

On aarch64 macOS, `rustc +1.100.1 --edition=2024 --print cfg` succeeds.
With `--edition=future`, the same command reports 2024 as the latest supported
edition. This covers both edition claims in cargo-workflows. The drift check now
counts the line break before the version in the migration reference.

Run `bash checks/check.sh` for the catalog. The compiler transition fixtures
still start at 1.99.1. Keep the recorded sample profile, allocation measurements,
and earlier release examples at their measured versions. This check does not
repeat mobile device or Windows host tests.
