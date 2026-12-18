# Rustdoc sections and doc examples

Use this complete example in `src/lib.rs` of a library named `mycrate`.
Change the import to the actual library name. The input is in memory, so the
test needs no file or working directory.

```rust,run
use std::str::{self, Utf8Error};

/// Reads configuration text from a UTF-8 buffer.
///
/// # Errors
///
/// Returns [`Utf8Error`] when the input contains invalid UTF-8.
///
/// # Panics
///
/// Never. Invalid bytes return an error.
///
/// # Examples
///
/// ```rust
/// # fn main() -> Result<(), Box<dyn std::error::Error>> {
/// let config = mycrate::read_config(b"port = 8080")?;
/// assert_eq!(config, "port = 8080");
/// assert!(mycrate::read_config(&[0xff]).is_err());
/// # Ok(())
/// # }
/// ```
pub fn read_config(bytes: &[u8]) -> Result<&str, Utf8Error> {
    str::from_utf8(bytes)
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    assert_eq!(read_config(b"port = 8080")?, "port = 8080");
    assert!(read_config(&[0xff]).is_err());
    Ok(())
}
```

Keep the final `main` for a standalone probe only. In the library, run
`cargo test --locked --doc`. This checks the external import, the conversion from
`Utf8Error` through `?`, and both input cases. Compiling the library alone skips the
example. Rustdoc compiles lines that start with `# ` but hides them in the rendered
page. Use `no_run` only when an example can compile but cannot run in a test.
