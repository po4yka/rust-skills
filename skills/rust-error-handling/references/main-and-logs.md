# Print the chain, return a status from main, and log an error

- [Print the chain](#print-the-chain)
- [Return a status from main](#return-a-status-from-main)
- [Log an error](#log-an-error)
- [Test the panic strategy](#test-the-panic-strategy)

Facts are for anyhow 1.0.104 on Rust 1.99.1.

## Print the chain

| Form | `anyhow::Error` prints | Use it for |
| --- | --- | --- |
| `{err}` | The outer message only: `load settings.toml` | A safe outer message |
| `{err:#}` | The full chain: `load settings.toml: no such file` | Only when each layer is safe for this reader |
| `{err:?}` | The outer message, a `Caused by:` list, and a backtrace when one was captured | Local debugging with safe inputs |

anyhow captures a backtrace when `RUST_LIB_BACKTRACE=1` is set, or when `RUST_BACKTRACE=1` is
set and `RUST_LIB_BACKTRACE` is not `0`. Do not show a backtrace to a user by default.

Any other error has no `{:#}` chain. Walk `source()` yourself. `std::error::Report` does this,
but it is unstable as of Rust 1.99.1.

```rust,run
use std::error::Error;
use std::fmt;
use std::fmt::Write as _;

fn chain(err: &(dyn Error + 'static)) -> String {
    let mut out = err.to_string();
    let mut next = err.source();
    while let Some(cause) = next {
        let _ = write!(out, ": {cause}");
        next = cause.source();
    }
    out
}

#[derive(Debug)]
struct LoadError {
    source: std::io::Error,
}

impl fmt::Display for LoadError {
    // The cause stays out of the message: `chain` prints it.
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("cannot load settings")
    }
}

impl Error for LoadError {
    fn source(&self) -> Option<&(dyn Error + 'static)> {
        Some(&self.source)
    }
}

fn main() {
    let err = LoadError { source: std::io::Error::other("disk offline") };
    assert_eq!(chain(&err), "cannot load settings: disk offline");
}
```

Pass an `anyhow::Error` to this function as `err.as_ref()`. A generic `E: Error` parameter
rejects it with E0277, because `anyhow::Error` does not implement `Error`.

## Return a status from `main`

`fn main() -> Result<(), E>` prints `Error: ` and the `Debug` form to stderr, then exits with
status 1. Measured with anyhow:

```text
Error: cannot load settings

Caused by:
    No such file or directory (os error 2)
```

That output fits a developer tool. For a user-facing program, return
`std::process::ExitCode`, print a safe message to stderr, and select the status from the error. The
`rust-cli` skill owns the status table and the stderr rules.

Search the chain when you pick the status. `anyhow::Error::downcast_ref` sees through
`.context()` layers, but not through a thiserror `#[source]` field; `chain()` sees both.

```rust
use std::process::ExitCode;

#[derive(Debug, thiserror::Error)]
#[error("invalid configuration")]
pub struct ConfigError;

fn run() -> anyhow::Result<()> {
    use anyhow::Context as _;
    let port = std::env::var("PORT").context(ConfigError)?;
    port.parse::<u16>().context(ConfigError)?;
    Ok(())
}

fn status(err: &anyhow::Error) -> ExitCode {
    if err.is::<ConfigError>() || err.chain().any(|cause| cause.is::<ConfigError>()) {
        ExitCode::from(2)
    } else {
        ExitCode::FAILURE
    }
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(err) => {
            eprintln!("error: invalid configuration");
            status(&err)
        }
    }
}
```

To keep this logic out of `main`, implement `std::process::Termination` on a report type and
return it from `main`:

```rust
use std::process::{ExitCode, Termination};

pub struct Report(pub anyhow::Result<()>);

impl Termination for Report {
    fn report(self) -> ExitCode {
        match self.0 {
            Ok(()) => ExitCode::SUCCESS,
            Err(_) => {
                eprintln!("error: operation failed");
                ExitCode::FAILURE
            }
        }
    }
}

fn main() -> Report {
    Report(Ok(()))
}
```

Do not call `std::process::exit` from a nested function. It runs no destructors, so buffered
output and temporary files stay behind.

## Log an error

- Log each failure once, at the layer that handles it. A layer that logs and then returns the
  error makes one failure appear once per layer. This is a catalog default.
- Keep the cause for local inspection. Log an approved error code and field name.
  Even a safe outer message can wrap a source that exposes input or credentials.
- Keep secrets out of messages and context strings. A context string such as
  `format!("cannot connect to {url}")` copies a token in the URL into every log line.
- The `rust-observability` skill owns log fields and subscribers. Without it, use
  a closed set of values for `error_kind`.

Test a configuration error with a marker in a file. Inspect the error, each
source, the CLI diagnostic and the log record. Use the real sinks in a process
test when the application adds formatting or context.

```rust,run
use std::{error::Error, fmt, fs::{self, File}, io::{self, Write}};
use std::process::{Command, ExitCode};

#[derive(Debug)]
struct PortError(std::num::ParseIntError);
impl fmt::Display for PortError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("invalid port")
    }
}
impl Error for PortError {
    fn source(&self) -> Option<&(dyn Error + 'static)> { Some(&self.0) }
}

fn main() -> io::Result<ExitCode> {
    const MARKER: &str = "private-input-314";
    if let Some(path) = std::env::args_os().nth(1) {
        let input = fs::read_to_string(&path)?;
        let err = input.trim().parse::<u16>().map_err(PortError)
            .expect_err("invalid test input");
        let source = err.source().expect("parse error");
        assert!(source.is::<std::num::ParseIntError>());
        assert!(!source.to_string().contains(MARKER));
        assert!(!err.to_string().contains(MARKER));
        eprintln!("{err}");
        let mut log = File::create_new(std::path::Path::new(&path).with_extension("log"))?;
        writeln!(log, "field=port error_kind=invalid_port")?;
        return Ok(ExitCode::from(2));
    }

    let path = std::env::temp_dir().join(format!("port-probe-{}", std::process::id()));
    let mut file = File::create_new(&path)?;
    writeln!(file, "{MARKER}")?;
    drop(file);
    let child = Command::new(std::env::current_exe()?).arg(&path).output()?;
    fs::remove_file(&path)?;
    assert_eq!(child.status.code(), Some(2));
    assert!(child.stdout.is_empty());
    assert_eq!(child.stderr, b"invalid port\n");
    let log = path.with_extension("log");
    let record = fs::read_to_string(&log)?;
    fs::remove_file(log)?;
    assert_eq!(record, "field=port error_kind=invalid_port\n");
    Ok(ExitCode::SUCCESS)
}
```

## Test the panic strategy

Only an unwinding panic can return a status. A caught payload can panic again
when it drops. Drop it inside a second guard. Retain the second payload in
`ManuallyDrop` to avoid another panic during cleanup. This leaks that payload.
Use a child process to test both strategies. Copy the probe to `probe.rs` and
run `rustc --edition 2024 -C panic=unwind probe.rs && ./probe`. Repeat with
`-C panic=abort`. Test the actual shipped library through its host as well.

```rust,run
use std::mem::ManuallyDrop;
use std::panic::{AssertUnwindSafe, catch_unwind, panic_any};
use std::process::{Command, ExitCode};

struct Payload;
impl Drop for Payload {
    fn drop(&mut self) { panic!("payload drop"); }
}

extern "C" fn boundary() -> u8 {
    match catch_unwind(|| panic_any(Payload)) {
        Ok(()) => 0,
        Err(first) => {
            if let Err(second) = catch_unwind(AssertUnwindSafe(|| drop(first))) {
                let _second = ManuallyDrop::new(second);
            }
            7
        }
    }
}

fn main() -> ExitCode {
    if std::env::args_os().nth(1).is_some() {
        eprintln!("entered child");
        return ExitCode::from(boundary());
    }
    let child = Command::new(std::env::current_exe().expect("executable"))
        .arg("child").output().expect("start child");
    let stderr = String::from_utf8_lossy(&child.stderr);
    assert!(stderr.contains("entered child"));
    if cfg!(panic = "unwind") {
        assert_eq!(child.status.code(), Some(7));
        assert!(stderr.contains("payload drop"));
    } else {
        assert!(!child.status.success());
        assert_ne!(child.status.code(), Some(7));
        assert!(!stderr.contains("payload drop"));
    }
    ExitCode::SUCCESS
}
```
