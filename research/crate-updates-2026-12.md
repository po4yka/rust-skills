# Harness dependency update, 2026-12-18

[Issue 39](https://github.com/po4yka/rust-skills/issues/39) lists 17 dependencies.
At `4c8befd`, anyhow, arrayvec, pin-project-lite, serde_json, and zerocopy
already matched the report. The targeted update covers cxx, hyper, hyper-util,
imbl, jni 0.22, rustc-hash 2, serde, tokio, tracing, and tracing-subscriber.
Keep jni 0.21 for the example that imports it explicitly.

## nix 0.32.0

The [release changes](https://github.com/nix-rust/nix/blob/v0.32.0/CHANGELOG.md)
include owned descriptors for accept and accept4. The new rust-unsafe example
checks the borrowed listener and the owned result. The rust-jni example still
uses a raw descriptor for sendmsg. No catalog example calls vmsplice.

## UniFFI 0.33.0

Compare the [release notes](https://github.com/mozilla/uniffi-rs/blob/v0.33.0/CHANGELOG.md)
and the Kotlin JNA templates for
[0.32.2](https://github.com/mozilla/uniffi-rs/blob/v0.32.2/uniffi_bindgen/src/bindings/kotlin/templates/NamespaceLibraryTemplate.kt)
and [0.33.0](https://github.com/mozilla/uniffi-rs/blob/v0.33.0/uniffi_bindgen/src/bindings/kotlin/templates/NamespaceLibraryTemplate.kt).
The latter calls `uniffiEnsureInitialized()` in the initializer of `UniffiLib`.

On aarch64 macOS, build a Rust 1.100.1 cdylib with package `boundary-package`,
library `boundary_core`, and an exported `increment(i32) -> i32` function.
Build the generator with the same locked UniFFI version and the `cli` feature.
Run `bindgen generate libboundary_core.dylib --language kotlin --language swift --no-format --out-dir out`.
The default Kotlin package was `uniffi.boundary_core`. Swift output included
`boundary_core.swift`, `boundary_coreFFI.h`, and `boundary_coreFFI.modulemap`.
With per-crate `uniffi.toml`, the Kotlin package and Swift module followed
`bindings.kotlin.package_name` and `bindings.swift.module_name`.

The generated Swift and Kotlin JNA consumers returned 42 for `increment(41)`.
The Kotlin consumer used JNA 5.17.0 and JDK 21. Change both Rust types to
`i64` and rebuild only the library. On a fresh JVM, the old binding raised
`ExceptionInInitializerError` with `UniFFI API checksum mismatch` on its first
call, before the explicit initialization call. The stack traced the check to
`UniffiLib` initialization.

These host checks do not cover Android devices, iOS, or the experimental JNI generator.
