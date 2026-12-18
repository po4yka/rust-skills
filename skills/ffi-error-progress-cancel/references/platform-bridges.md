# Platform bridges: deep reference

Companion to `SKILL.md`. This file holds the parts of the Kotlin and Swift
bridges that do not fit in the main flow.

Contents:

- Pipeline
1. Rust side: job registry (runnable model), checkpoint helper, partial output
   cleanup, panic and listener-failure policy, async exports
2. Kotlin bridge: the `callbackFlow` bridge, backpressure, error translation,
   threading
3. Swift bridge: full shape, consumer lifetime, listener, error
   translation, actor isolation
4. Test matrix
5. Canonical sources

Terminology is the same as in `SKILL.md`:

- `CoreErrorKind`: the core crate's stable category enum.
- `EngineError`: the flat UniFFI boundary error.
- `ProgressListener` / `ProgressEvent` / `ProgressStage`: the progress foreign
  trait and its payload.
- `reserve_job(job_id)` and the returned handle's `cancel_job()`: the bounded reservation and
  the idempotent, non-blocking cancel entry point.

## Pipeline

```text
core error crate  ──>  FFI crate (UniFFI)                ──>  Kotlin engine wrapper  ──> Flow
  CoreError              EngineError (flat_error)              (callbackFlow)
  CoreErrorKind          ProgressEvent / ProgressStage
                         ProgressListener (foreign trait)  ──>  Swift engine client    ──> AsyncThrowingStream
                         Engine::reserve_job / JobCancellation::cancel_job       (actor, worker Thread)
```

---

## 1. Rust side

### Job registry

Cancellation needs somewhere to put the flag before the worker starts. Reserve
the caller-supplied `job_id` synchronously before the host can cancel it. Bound
the reservation count so abandoned or hostile ids cannot grow the map without
limit.

The block is a runnable model. Its `main` proves pre-cancel under a held lock, stale-handle isolation,
duplicate rejection, launch-failure release, and poison recovery on the
non-throwing paths.

```rust,run
use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};
use std::time::{Duration, Instant};

const MAX_ACTIVE_JOBS: usize = 64;
const MAX_JOB_ID_BYTES: usize = 128;
const RESERVATION_TTL: Duration = Duration::from_secs(30);

// Export this object with UniFFI. The worker shares the same allocation.
#[derive(Default)]
pub struct JobCancellation {
    flag: AtomicBool,
}

impl JobCancellation {
    pub fn cancel_job(&self) {
        self.flag.store(true, Ordering::Release);
    }
}

struct JobEntry {
    cancellation: Arc<JobCancellation>,
    reserved_at: Instant,
    running: bool,
}

#[derive(Default)]
pub struct JobRegistry {
    entries: Mutex<HashMap<String, JobEntry>>,
}

impl JobRegistry {
    /// Throwing path. Runs before the worker launches and before cancel is visible.
    pub fn reserve(&self, job_id: &str) -> Result<Arc<JobCancellation>, &'static str> {
        if job_id.is_empty() || job_id.len() > MAX_JOB_ID_BYTES {
            return Err("invalid job id size");
        }
        let mut entries = self.entries.lock().map_err(|_| "job registry poisoned")?;
        Self::reap_expired(&mut entries);
        if entries.contains_key(job_id) {
            return Err("duplicate job id");
        }
        if entries.len() >= MAX_ACTIVE_JOBS {
            return Err("too many active jobs");
        }
        let cancellation = Arc::new(JobCancellation::default());
        entries.insert(job_id.to_owned(), JobEntry {
            cancellation: Arc::clone(&cancellation),
            reserved_at: Instant::now(),
            running: false,
        });
        Ok(cancellation)
    }

    /// Bind this worker to the original reservation, even if the id is reused.
    fn register<'a>(&'a self, job_id: &'a str, token: &Arc<JobCancellation>)
        -> Result<Worker<'a>, &'static str>
    {
        let mut entries = self.entries.lock().map_err(|_| "job registry poisoned")?;
        Self::reap_expired(&mut entries);
        let entry = entries.get_mut(job_id).ok_or("job id not reserved")?;
        if !Arc::ptr_eq(&entry.cancellation, token) {
            return Err("stale reservation");
        }
        if entry.running {
            return Err("job already running");
        }
        entry.running = true;
        Ok(Worker { registry: self, job_id, cancellation: Arc::clone(token) })
    }

    fn release(&self, job_id: &str, token: &Arc<JobCancellation>, running: bool) {
        let mut entries = self.lock_recovered();
        if entries.get(job_id).is_some_and(|entry| {
            entry.running == running && Arc::ptr_eq(&entry.cancellation, token)
        }) {
            entries.remove(job_id);
        }
    }

    // Entries are independent and no critical section runs foreign code, so a
    // poisoned map is still consistent. A panic here is fatal in a
    // non-throwing Swift call, and a second panic inside `Drop` aborts.
    fn lock_recovered(&self) -> MutexGuard<'_, HashMap<String, JobEntry>> {
        self.entries.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn reap_expired(entries: &mut HashMap<String, JobEntry>) {
        entries.retain(|_, entry| entry.running || entry.reserved_at.elapsed() < RESERVATION_TTL);
    }
}

struct Worker<'a> {
    registry: &'a JobRegistry,
    job_id: &'a str,
    cancellation: Arc<JobCancellation>,
}

impl Drop for Worker<'_> {
    fn drop(&mut self) {
        self.registry.release(self.job_id, &self.cancellation, true);
    }
}

pub struct LaunchReservation<'a> {
    registry: &'a JobRegistry,
    job_id: String,
    cancellation: Arc<JobCancellation>,
    committed: bool,
}

impl<'a> LaunchReservation<'a> {
    pub fn new(registry: &'a JobRegistry, job_id: &str) -> Result<Self, &'static str> {
        let cancellation = registry.reserve(job_id)?;
        Ok(Self { registry, job_id: job_id.to_owned(), cancellation, committed: false })
    }

    pub fn token(&self) -> Arc<JobCancellation> {
        Arc::clone(&self.cancellation)
    }

    /// Call only after the worker launch succeeds.
    pub fn commit(mut self) {
        self.committed = true;
    }
}

impl Drop for LaunchReservation<'_> {
    fn drop(&mut self) {
        if !self.committed {
            self.registry.release(&self.job_id, &self.cancellation, false);
        }
    }
}

fn main() {
    let registry = JobRegistry::default();

    // Pre-cancel: a cancel between reserve and register reaches the worker.
    let handle = registry.reserve("job-1").unwrap();
    {
        let _held = registry.entries.lock().unwrap();
        handle.cancel_job();
    }
    let worker = registry.register("job-1", &handle).unwrap();
    assert!(worker.cancellation.flag.load(Ordering::Acquire));

    let active = registry.reserve("active").unwrap();
    let first = registry.register("active", &active).unwrap();
    assert!(matches!(registry.register("active", &active), Err("job already running")));
    active.cancel_job();
    assert!(first.cancellation.flag.load(Ordering::Acquire));
    drop(first);

    // An expired launch cannot claim or delete its replacement, even before start.
    let old = LaunchReservation::new(&registry, "active").unwrap();
    registry.lock_recovered().get_mut("active").unwrap().reserved_at -= RESERVATION_TTL;
    let replacement = registry.reserve("active").unwrap();
    active.cancel_job();
    old.token().cancel_job();
    assert!(matches!(registry.register("active", &old.token()), Err("stale reservation")));
    drop(old);
    let current = registry.register("active", &replacement).unwrap();
    assert!(!current.cancellation.flag.load(Ordering::Acquire));
    replacement.cancel_job();
    assert!(current.cancellation.flag.load(Ordering::Acquire));
    drop(current);
    assert!(registry.register("never-reserved", &handle).is_err());
    assert_eq!(registry.lock_recovered().len(), 1);
    assert!(matches!(registry.reserve("job-1"), Err("duplicate job id")));
    assert!(registry.reserve(&"x".repeat(MAX_JOB_ID_BYTES + 1)).is_err());

    // A failed launch drops the guard. A successful launch transfers cleanup.
    drop(LaunchReservation::new(&registry, "job-2").unwrap());
    assert!(!registry.lock_recovered().contains_key("job-2"));
    let launch = LaunchReservation::new(&registry, "job-3").unwrap();
    let token = launch.token();
    launch.commit();
    let running = registry.register("job-3", &token).unwrap();
    registry.lock_recovered().get_mut("job-3").unwrap().reserved_at -= RESERVATION_TTL;
    assert!(matches!(registry.reserve("job-3"), Err("duplicate job id")));
    drop(running);

    // Poison the lock. Non-throwing paths still work; throwing paths report it.
    let _ = std::thread::scope(|s| {
        s.spawn(|| {
            let _held = registry.entries.lock();
            panic!("simulated panic while the registry lock is held");
        })
        .join()
    });
    assert!(registry.entries.is_poisoned());
    handle.cancel_job();
    drop(worker);
    assert!(registry.lock_recovered().is_empty());
    assert!(matches!(registry.reserve("job-4"), Err("job registry poisoned")));
}
```

Points that matter:

- `reserve` runs before the worker is launched. A later `cancel` sets the
  reserved flag. Pass the returned handle with the request to the worker.
  Compare it with the entry under the registry lock in both `register` and
  `release`. Reuse of an id does not grant access to a new reservation.
- Export the returned `Arc<JobCancellation>` as a UniFFI object. Its `cancel_job()`
  method only stores to the atomic. A stale handle cannot reach a different job.
- Limit the encoded id size as well as the entry count. The two limits bound
  both key bytes and per-entry overhead.
- Use `LaunchReservation` when Rust launches the worker. A failed launch drops
  the guard and releases the entry. After a successful launch, call `commit`.
  The registry exports no reservation release to the host. When the host
  launches the engine call and that call never starts, the TTL reaps the
  reservation. This is not the callback registration release in
  [mobile-lifecycle.md](mobile-lifecycle.md), which the host does call.
- Arm the worker release guard only after `register` succeeds. A rejected duplicate must not
  release the first worker's reservation. Use `Drop` so a
  `?` early return cannot skip it.
- Reap reservations that never reach `register` after a short startup TTL.
  Reap on reserve and register so abandoned reservations cannot exhaust
  availability. Never expire a running job.
- Hold the mutex only for the map operation. Never hold it across engine work
  or a foreign callback.
- Throwing paths map poison to a typed error. `release` recovers the guard with
  `PoisonError::into_inner`. Cancellation does not access the registry.
  Poison is sticky: every later `reserve` and `register` fails until the process
  restarts. That is the intended fail-closed behavior.

### Checkpoint helper

Put the check in one place so every loop uses the same shape and the same error.

```rust
use std::sync::atomic::{AtomicBool, Ordering};

fn check_cancelled(flag: &AtomicBool) -> Result<(), CoreError> {
    if flag.load(Ordering::Acquire) {
        return Err(CoreError::cancelled());
    }
    Ok(())
}
```

Call it:

- once at every `ProgressStage` transition, before the stage does work;
- inside inner loops at a bounded interval (per chunk, per block, per batch),
  not per cheap item.

### Partial output cleanup

The worker owns cleanup. Use two private sibling directories on one volume.
Only the engine can change their entries. Create both before accepting jobs.
Reject device names, streams and other reserved names for the target OS.
Do not accept a caller-supplied root or links between the directories.
Keep the stage outside the set of permitted output paths. Accept a single
file name under the output directory. An output can then have the same name as
a live staging file, even on a case-insensitive filesystem.
Create each staging file with `create_new(true)`.
Keep that file open and write through its handle. Give `render_into` a
`&mut File` or `&mut impl Write`, not a path that it reopens. This preserves
exclusive creation. Use a destination directory whose entries untrusted code
cannot replace.

The runnable model uses only the standard library. It keeps the old output on
cancel, isolates overlapping file names, and removes its temporary file
when either rendering or the final rename fails:

```rust,run
use std::fs::{self, File, OpenOptions};
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

static NEXT_TEMP: AtomicU64 = AtomicU64::new(0);

fn candidate(parent: &Path) -> PathBuf {
    let serial = NEXT_TEMP.fetch_add(1, Ordering::Relaxed);
    parent.join(format!(".render-{}-{serial}.part", std::process::id()))
}

struct PartialOutput {
    path: PathBuf,
    file: Option<File>,
    committed: bool,
}

impl PartialOutput {
    fn create(stage: &Path) -> io::Result<Self> {
        for _ in 0..128 {
            let path = candidate(stage);
            match OpenOptions::new().write(true).create_new(true).open(&path) {
                Ok(file) => return Ok(Self { path, file: Some(file), committed: false }),
                Err(e) if e.kind() == io::ErrorKind::AlreadyExists => continue,
                Err(e) => return Err(e),
            }
        }
        Err(io::Error::new(io::ErrorKind::AlreadyExists, "temporary names exhausted"))
    }
}

impl Drop for PartialOutput {
    fn drop(&mut self) {
        drop(self.file.take()); // close before removal, including on Windows
        if !self.committed {
            let _ = fs::remove_file(&self.path); // keep the original operation error
        }
    }
}

fn render_to<E>(
    root: &Path,
    name: &Path,
    render: impl FnOnce(&mut File) -> Result<(), E>,
) -> Result<(), E>
where
    E: From<io::Error>,
{
    if name.file_name() != Some(name.as_os_str()) {
        return Err(io::Error::new(io::ErrorKind::InvalidInput, "expected a file name").into());
    }
    let target = root.join("output").join(name);
    let mut partial = PartialOutput::create(&root.join("stage"))?;
    render(partial.file.as_mut().expect("new temporary file is open"))?;
    drop(partial.file.take());
    fs::rename(&partial.path, target)?;
    partial.committed = true;
    Ok(())
}

fn main() -> io::Result<()> {
    // Create a private test directory with no overwrite of a previous run.
    let root = (0..128).find_map(|_| {
        let path = candidate(&std::env::temp_dir());
        fs::create_dir(&path).ok().map(|()| path)
    }).expect("create test directory");
    let stage = root.join("stage");
    let output = root.join("output");
    fs::create_dir(&stage)?;
    fs::create_dir(&output)?;
    let target = output.join("report.part");
    fs::write(&target, b"previous output")?;

    let result: io::Result<()> = render_to(&root, Path::new("report.part"), |file| {
        file.write_all(b"partial")?;
        Err(io::Error::new(io::ErrorKind::Interrupted, "cancelled"))
    });
    assert_eq!(result.unwrap_err().kind(), io::ErrorKind::Interrupted);
    assert_eq!(fs::read(&target)?, b"previous output");
    assert_eq!(fs::read_dir(&output)?.count(), 1);
    assert_eq!(fs::read_dir(&stage)?.count(), 0); // cancellation removed its temp

    // A stale candidate is never truncated; creation retries a new name.
    let collision = stage.join(format!(".render-{}-{}.part", std::process::id(),
        NEXT_TEMP.load(Ordering::Relaxed)));
    fs::write(&collision, b"another operation")?;
    let retried = PartialOutput::create(&stage)?;
    assert_ne!(retried.path, collision);
    assert_eq!(fs::read(&collision)?, b"another operation");
    drop(retried);
    fs::remove_file(collision)?;

    // Two live operations own different files, and exclusive creation still holds.
    let first = PartialOutput::create(&stage)?;
    let second = PartialOutput::create(&stage)?;
    assert_ne!(first.path, second.path);
    assert_eq!(OpenOptions::new().write(true).create_new(true).open(&first.path)
        .unwrap_err().kind(), io::ErrorKind::AlreadyExists);
    drop((first, second));
    assert_eq!(fs::read_dir(&stage)?.count(), 0);

    // Interleave two jobs. B targets the exact name of A's live staging file
    // or a case alias. Cancel each job separately as well as committing both.
    for upper in [false, true] {
        for (cancel_a, cancel_b) in [(false, false), (true, false), (false, true)] {
            let serial = NEXT_TEMP.load(Ordering::Relaxed);
            let mut name = format!(".render-{}-{serial}.part", std::process::id());
            if upper { name.make_ascii_uppercase(); }
            let b = output.join(&name);
            let a = Path::new("image.png");
            let result: io::Result<()> = render_to(&root, a, |file| {
                file.write_all(b"A")?;
                assert!(!b.exists());
                let second: io::Result<()> = render_to(&root, Path::new(&name), |other| {
                    other.write_all(b"B")?;
                    if cancel_b { return Err(io::ErrorKind::Interrupted.into()); }
                    Ok(())
                });
                assert_eq!(second.err().map(|e| e.kind()), cancel_b.then_some(io::ErrorKind::Interrupted));
                if cancel_a { return Err(io::ErrorKind::Interrupted.into()); }
                Ok(())
            });
            assert_eq!(result.err().map(|e| e.kind()), cancel_a.then_some(io::ErrorKind::Interrupted));
            assert_eq!(output.join(a).exists(), !cancel_a);
            assert_eq!(b.exists(), !cancel_b);
            if !cancel_a {
                assert_eq!(fs::read(output.join(a))?, b"A");
                fs::remove_file(output.join(a))?;
            }
            if !cancel_b {
                assert_eq!(fs::read(&b)?, b"B");
                fs::remove_file(b)?;
            }
            assert_eq!(fs::read_dir(&stage)?.count(), 0);
        }
    }
    for bad in ["", "..", "../stage/name", "sub/file"] {
        let result: io::Result<()> = render_to(&root, Path::new(bad), |_| panic!("invalid name"));
        assert_eq!(result.unwrap_err().kind(), io::ErrorKind::InvalidInput);
    }

    for (name, data) in [("image.png", b"png"), ("image.jpg", b"jpg")] {
        render_to(&root, Path::new(name), |file| file.write_all(data))?;
        assert_eq!(fs::read(output.join(name))?, data);
    }

    // A failed commit also drops the temporary file and preserves the target.
    let directory = output.join("existing-directory");
    fs::create_dir(&directory)?;
    assert!(render_to(&root, Path::new("existing-directory"), |file| file.write_all(b"cannot replace directory")).is_err());
    assert!(directory.is_dir());
    assert_eq!(fs::read_dir(&output)?.count(), 4);
    assert_eq!(fs::read_dir(&stage)?.count(), 0);
    fs::remove_dir_all(root)?;
    Ok(())
}
```

In the engine, implement `From<std::io::Error>` for the core error, then call
`render_to(root, name, |file| render_into(file, flag, listener))`. The callback
checks cancellation and returns the core error. Flush any `BufWriter` before
it returns success; a flush error must prevent the rename. `Drop` also cleans
up after an unwinding panic. Removal is best effort if the filesystem fails.

The rename commits a complete file and can replace an existing destination.
Use a platform-specific atomic no-replace operation when replacement is not
allowed. This model does not promise crash durability: that also needs file
and directory sync operations. A process crash can leave its separate `.part`
file; it does not make that partial file the final output.

### Panic policy at the boundary

UniFFI's generated scaffolding catches a panic in an exported function and
reports it as an internal error outside `EngineError`. Kotlin receives the
generated `InternalException` with the panic message as its text. Swift
receives a private error type in a throwing call, and a fatal error that it
cannot catch in a non-throwing call. So:

- Convert every expected failure into an `EngineError` variant before it
  leaves Rust. Treat the scaffolding guard as a last resort, not a channel.
- Keep the non-throwing `cancel_job` export and the registry `release` (it runs
  in `Drop`) panic-free.
- Never put secrets or user data in a panic message; the message reaches the
  host. The `rust-panic-safety` skill owns the catch shape and the
  `UnwindSafe` requirements.

The listener call is the highest-risk site, because the foreign implementation
runs host code on the engine worker thread. A host listener that throws must
not take the engine down and must not abort the job silently. The default
policy is in `SKILL.md`, section 2: the job ends with `Unexpected`. If you
choose another policy, for example "stop calling the listener and continue",
write it down and test it.

### Async exports do not cancel

Keep `cancel_job` when an operation is a UniFFI `async fn` export. UniFFI does
not forward platform cancellation to Rust as a cancel signal (UniFFI futures
guide, "Cancelling async code"). As of UniFFI 0.32:

- Kotlin throws the coroutine's own `CancellationException` at the call and
  frees the Rust future. The free drops the future at its current `.await`.
- Swift keeps awaiting until Rust returns. `Task` cancellation does not end the
  call.

A drop is not a cooperative cancel. It skips the `Cancelled` path and its
partial-output cleanup, and work that the future handed to another thread or
task keeps running. Neither platform maps a Rust `Cancelled` result to a
platform cancellation error, so map `EngineError::Cancelled` yourself.

---

## 2. Kotlin bridge

### Bridge

```kotlin
// Keep this function in the module that owns the generated bindings.
private inline fun <T> engineCall(call: () -> T): T = try {
    call()
} catch (e: CancellationException) {
    throw e
} catch (e: EngineException) {
    throw e.toDomain()
} catch (e: LinkageError) {
    throw DomainError.EngineBug("incompatible_bindings")
} catch (e: Exception) {
    throw DomainError.EngineBug("internal")
}

fun export(request: ExportRequest): Flow<ExportProgress> = callbackFlow {
    val cancellation = engineCall { engine.reserveJob(request.jobId) }
    val listener = object : ProgressListener {
        override fun onProgress(event: ProgressEvent) { trySend(event.toDomain()) }
    }
    launch(Dispatchers.Default) {
        try {
            engineCall { engine.export(request.toFfi(), listener, cancellation) }
            close()
        } catch (e: Exception) {
            close(e) // The mapper returns a domain exception or CancellationException.
        }
    }
    awaitClose { engineCall { cancellation.cancelJob() } }
}.buffer(Channel.CONFLATED)
```

Run binding initialization and engine construction inside `engineCall` too.
A checksum failure can raise `ExceptionInInitializerError` on the first access
and `NoClassDefFoundError` on later calls. A missing native symbol can raise
`UnsatisfiedLinkError`. These are all `LinkageError`. Stop using an incompatible
library. Keep other JVM errors, such as `OutOfMemoryError`, outside this handler.

Inject the engine and dispatcher into the client. Launch the engine call on
that dispatcher and append `.flowOn(dispatcher)` after `.buffer(Channel.CONFLATED)`.

If the collector cancels before the launched body runs, the body never starts
(`CoroutineStart.DEFAULT`). `awaitClose` still sets the reserved flag, and the
registry TTL reaps the reservation. Do not add a host-side reservation release
call.

### Backpressure

Use `callbackFlow`, not `flow {}`: the engine pushes events from its own worker
thread, and `flow {}` cannot emit from another thread. Without
`Channel.CONFLATED`, a full buffer rejects the current event and keeps stale
progress. `callbackFlow` throws `IllegalStateException` if the block returns
while the channel is still open, so `awaitClose` must end it. Treat a failed `trySend` as a closed-consumer signal, not as normal
overflow. Never block the engine worker to deliver a progress tick.

If you need every event delivered, the event carries data it should not. Move
that data out of the progress channel.

### Error translation

```kotlin
private fun EngineException.toDomain(): Exception = when (this) {
    is EngineException.Cancelled -> CancellationException(message)
    is EngineException.InvalidRequest -> DomainError.RecoverableUser("invalid_request", message)
    is EngineException.NotFound -> DomainError.RecoverableData("not_found", message)
    // ... one arm per boundary variant; no `else`, so a new variant fails the build
}
```

- The `when` matches on the generated subtype. A flat error carries only its
  message, so there is no `code` field to read; the arm supplies the stable
  code string that matches the Rust `code()` value.
- `Cancelled` becomes `CancellationException`. Never wrap it in a domain error;
  a wrapped `CancellationException` stops propagating and the coroutine tree
  stays alive.
- An `else` arm is dead code. The generated reader throws
  `RuntimeException("invalid error enum value, something is very wrong!!")`
  for an unknown variant index before any `EngineException` exists.
- `engineCall` maps an `InternalException` (panic or argument conversion) and a reader's
  `RuntimeException` to the engine-bug bucket. It preserves `CancellationException`
  during a suspend call, such as `engineCall { engine.exportAsync(request.toFfi()) }`.
- The mapper lives in the engine wrapper module. Nothing above it imports a
  generated type.

### Threading

Engine calls block. Run them on a dispatcher with threads to spare:
`Dispatchers.Default` for compute-bound engine work, `Dispatchers.IO` when the
job is dominated by file or network waiting. Never run them on
`Dispatchers.Main`.

`flowOn(dispatcher)` only affects the upstream part of the chain. The
collector's context does not change, which is correct: the UI collects on the
main dispatcher.

When Rust-owned worker threads call the listener often, attach each worker to
the JVM once, at thread start. Otherwise JNA attaches and detaches the native
thread on every callback (UniFFI Kotlin Gradle guide). With `jni` 0.22,
obtain the VM with `JavaVM::singleton()?` and call `vm.attach_current_thread(closure)`
on that instance for a permanent attachment. The lookup returns
`Error::UninitializedJavaVM` until something seeds it. The generated bindings load the library with JNA
`Native.register`, a `dlopen` that does not run `JNI_OnLoad`. UniFFI does not
generate a `JNI_OnLoad`, so seed the singleton yourself:

1. Export a `JNI_OnLoad` that calls `JavaVM::from_raw` and returns
   `JNI_VERSION_1_6`. Take the template from the `rust-jni` skill. Remove its
   `RegisterNatives` part: a UniFFI crate has no native methods to register,
   and a lookup of a class that does not exist returns `JNI_ERR` and fails the
   load.
2. Call `System.loadLibrary("<cdylib_name>")` once before the first binding
   call.

---

## 3. Swift bridge

### Full shape

```swift
actor EngineClient {
    private let ffi: Engine                          // generated UniFFI object
    init(ffi: Engine) { self.ffi = ffi }

    nonisolated func export(
        request: ExportRequest                       // must be Sendable
    ) throws -> (events: AsyncThrowingStream<ExportProgress, Error>, cancel: @Sendable () -> Void) {
        let ffi = self.ffi
        let cancellation: JobCancellation
        do {
            cancellation = try ffi.reserveJob(jobId: request.jobId)
        } catch {
            throw EngineClient.map(error)
        }
        let cancel: @Sendable () -> Void = { cancellation.cancelJob() }
        let (events, continuation) = AsyncThrowingStream<ExportProgress, Error>.makeStream(
            bufferingPolicy: .bufferingNewest(1))
        continuation.onTermination = { _ in cancel() }
        let listener = ProgressListenerImpl { event in
            continuation.yield(event.toDomain())
        }
        Thread {
            do {
                _ = try ffi.export(request: request.toFfi(), listener: listener, cancellation: cancellation)
                continuation.finish()
            } catch {
                continuation.finish(throwing: EngineClient.map(error))
            }
        }.start()
        return (events, cancel)
    }
}

nonisolated final class ProgressListenerImpl: ProgressListener {
    private let onEvent: @Sendable (ProgressEvent) -> Void

    init(_ onEvent: @escaping @Sendable (ProgressEvent) -> Void) {
        self.onEvent = onEvent
    }

    func onProgress(event: ProgressEvent) throws {   // Rust calls this on its worker thread
        onEvent(event)
    }
}
```

### Consumer lifetime

The consumer owns the cancellation action. Signal it when the consumption scope
exits, including an early return, a throw, or a loop that ends with `break`.
A retained stream can accept more events after a loop exits.

```swift
func firstProgress(client: EngineClient, request: ExportRequest) async throws -> ExportProgress? {
    let job = try client.export(request: request)
    defer { job.cancel() }
    for try await event in job.events { return event }
    return nil
}
```

Use the same action in `onTermination` for task cancellation while waiting for
an event. Both paths can signal the atomic flag. A signal after completion is harmless.

Assign `onTermination` before the worker starts. The stream calls the handler
once, on the first of `finish()`, `finish(throwing:)`, consumer cancellation,
or deallocation. A handler assigned after the stream already finished runs only
when the storage deallocates, and with `.cancelled` (Swift 6.4 probe;
`AsyncStreamBuffer.swift` storage `deinit`). The handler can run during task
cancellation, so it must not block.

The handler does not stop the worker thread. Nothing in Swift interrupts a
synchronous FFI call; the Rust flag does.

### Listener

- The generated foreign-trait protocol inherits `Sendable` (UniFFI Swift
  overview). The implementation is a `final class` with only `let` properties of
  `Sendable` type, and its closure is `@Sendable`. Rust calls it on its own
  worker thread, so keep captured values such as `ExportRequest` `Sendable`.
- In a module built with `-default-isolation MainActor`, mark `nonisolated`
  any conversion helpers that would otherwise inherit main-actor isolation, such as
  a free `map` function. The static `EngineClient.map` below belongs to an actor
  type and can be called from the worker. The
  `rust-swift-ffi` skill owns the isolation settings and diagnostics.
- The listener must outlive the engine call. The worker closure captures it,
  which is enough. Do not let the listener hold a strong reference back to the
  client: the callback runs on the engine worker thread, and a retain cycle
  there is invisible in the UI.

### Error translation

```swift
static func map(_ error: Error) -> Error {
    guard let engineError = error as? EngineError else {
        return DomainError.engineBug                 // Rust panic, unknown variant, UniFFI internal error
    }
    switch engineError {
    case .Cancelled: return CancellationError()
    case .InvalidRequest(let message): return DomainError.recoverableUser(message)
    // ... one case per boundary variant; no `default`, so a new case fails the build
    }
}
```

- The guard catches binding and library skew. The generated reader throws
  `UniffiInternalError.unexpectedEnumCase`, a `fileprivate` type, for an unknown
  variant index, so the `switch` never sees one.
- `Cancelled` becomes `CancellationError`, so a caller that writes
  `try Task.checkCancellation()` and a caller that consumes the stream see the
  same type on the cancel path.
- Never pass the generated error through, and never render its
  `localizedDescription` or `String(describing:)`: both are the debug form.
  UniFFI conforms the type to `LocalizedError` with `errorDescription` set to
  `String(reflecting: self)`, which names the module, the type, and the case.
- To remove that conformance, set `omit_localized_error_conformance = true` in
  the `[bindings.swift]` table of `uniffi.toml`. That does not make
  `localizedDescription` safe to show: the `NSError` bridge text still names the
  module and the type. Map the error either way.

### Actor isolation and the worker thread

The client is an `actor`. The stream factory is `nonisolated` because it only
builds the stream. The blocking engine call runs on a dedicated `Thread`, so it
inherits no actor and holds no thread of the cooperative pool.

Do not run a long engine call in `Task.detached` or a `@concurrent` method. Both
use the cooperative pool, which does not grow when a thread blocks, so up to
`MAX_ACTIVE_JOBS` (64 in the model above) blocked jobs can stall every `await`
in the app. `MAX_ACTIVE_JOBS` also bounds the worker threads. Do not use a
`nonisolated async` helper either: under approachable concurrency it can run on
the main actor. The `rust-swift-ffi` skill owns these isolation rules.

---

## 4. Test matrix

Test the three protocols together. Each row is a real bug class that a
single-protocol test suite misses.

| Case | Setup | Expected |
| --- | --- | --- |
| Happy path | Run a job to completion with a recording listener. | Stages arrive in enum order, `fraction` never decreases within a stage, terminal event is `Done`, stream finishes without error. |
| No listener | Same job with a no-op listener. | Output bytes are identical to the happy path. This is the determinism guard. |
| Slow consumer | Consumer sleeps between events, on Kotlin and on Swift. | Job completes in the same wall time as the happy path within tolerance, and consumer-side memory stays flat. Dropped progress events are acceptable; a stalled engine is not. |
| Explicit cancel mid-job | Cancel during a long stage. | `Cancelled` within the stated latency budget; no partial output on disk; no error dialog path taken. |
| Pre-cancel | Reserve the id, then call `cancel_job` before the worker starts. | Job aborts at the first checkpoint and never does real work. |
| Cancel after completion | Signal the handle after its job finishes. | No-op success. Finished output still present and intact. |
| Double cancel | Signal the same handle twice. | Second call is a no-op success. |
| Stale handle | Release a job, reserve again, and cancel the old handle. | Only the old flag changes. |
| Reservation limits | Reserve an oversized id and more than the active-job limit. | Both fail and total key bytes and entry count stay bounded. |
| Launch failure | Reserve an id, then fail before the worker starts. | Rust launch: the launch guard removes the entry immediately. Host launch that never starts: the entry is reaped after the TTL. |
| Abandoned reservation | Reserve, advance past the TTL and reserve the same id. Start the old worker and drop its launch guard. | The old token fails. The new worker still starts and sees its own cancel signal. |
| Poisoned registry | Call a test-only export, behind a `cfg` or a Cargo feature, that panics while it holds the registry lock. Then call `cancel_job` and `reserve_job` from the Kotlin and Swift smoke tests. | `cancel_job` returns normally, and `reserve_job` throws a typed error in the engine-bug bucket. No `InternalException`, no Swift fatal error. The Rust registry test covers `release` after poison. |
| Swift early exit | Keep the stream alive and leave the loop after one event. | Scope cleanup signals cancel and the worker exits. |
| Cancel while waiting | Cancel the consuming task or Kotlin collection while it waits for progress. | The termination handler signals the job and its worker exits. |
| Engine error mid-job | Force a recoverable failure. | Stream throws the mapped domain error; partial output removed; `job_id` in the log lines matches the request. |
| Engine panic | Call a test-only export, behind a `cfg` or a Cargo feature, that panics inside the export. | Engine-bug bucket; the panic text is not in the UI. |
| Kotlin load failure | Use an incompatible binding or a missing native symbol in a fresh JVM. Exercise first initialization and later access. | Both report the stable incompatible-bindings error. Other JVM errors propagate. |
| Newer library, older binding | Load a library whose `EngineError` has a variant that the binding does not know, and return that variant. | Engine-bug bucket, no crash, and no raw text in the UI. |
| Redaction | Trigger an error whose internal message contains a path and a source chain. | The boundary message and the log sink contain neither. |
| Listener throws | Host listener implementation raises. | The job ends with `Unexpected` (engine-bug bucket) or the documented alternative policy; partial output removed; nothing unwinds across the boundary. |
| Swift isolation | Compile the wrapper in Swift 6 language mode with the app target's default isolation, then deliver progress from a Rust worker. | It compiles, and progress reaches the consumer without an actor-isolation failure. |

Run the cancel rows under a stress loop as well. A cancel that races the stage
transition finds missing checkpoints.

For leak detection under these tests, see the `rust-sanitizers-miri` skill. For
the observability side of the `job_id` correlation, see the
`rust-observability` skill.

---

## 5. Canonical sources

- UniFFI `#[uniffi(flat_error)]` and the `Error` derive:
  https://mozilla.github.io/uniffi-rs/latest/proc_macro/errors.html
- UniFFI foreign traits:
  https://mozilla.github.io/uniffi-rs/latest/foreign_traits.html
- UniFFI async exports and "Cancelling async code":
  https://mozilla.github.io/uniffi-rs/latest/futures.html
- UniFFI Swift panics in non-throwing calls, and `Sendable` foreign traits:
  https://mozilla.github.io/uniffi-rs/latest/swift/overview.html
- UniFFI Swift `omit_localized_error_conformance`:
  https://mozilla.github.io/uniffi-rs/latest/swift/configuration.html
- Kotlin `callbackFlow`, `awaitClose`, and buffer fusion:
  https://kotlinlang.org/api/kotlinx.coroutines/kotlinx-coroutines-core/kotlinx.coroutines.flow/callback-flow.html
- Kotlin `CoroutineStart.DEFAULT` (a job cancelled before it starts never runs):
  https://kotlinlang.org/api/kotlinx.coroutines/kotlinx-coroutines-core/kotlinx.coroutines/-coroutine-start/
- Swift `AsyncThrowingStream`, buffering policy, and `onTermination`:
  https://developer.apple.com/documentation/swift/asyncthrowingstream
- Swift SE-0466, default actor isolation:
  https://github.com/swiftlang/swift-evolution/blob/main/proposals/0466-control-default-actor-isolation.md
- Swift SE-0461, caller-isolated `nonisolated async` functions:
  https://github.com/swiftlang/swift-evolution/blob/main/proposals/0461-async-function-isolation.md
