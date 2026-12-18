# Cancellation and Shutdown

Reference material for `SKILL.md`. Read the section that matches the code you write or review.

## Contents

- [Cancel safety is an untyped invariant](#cancel-safety-is-an-untyped-invariant)
- [Library method cancel-safety table](#library-method-cancel-safety-table)
- [Task ownership and durable effects](#task-ownership-and-durable-effects)
- [Disabled select! branches](#disabled-select-branches)
- [CancellationToken idioms](#cancellationtoken-idioms)
- [Task sets and supervision](#task-sets-and-supervision)
- [Cooperative cancellation of CPU work](#cooperative-cancellation-of-cpu-work)
- [block_in_place starves join! branches](#block_in_place-starves-join-branches)
- [broadcast receivers and Lagged](#broadcast-receivers-and-lagged)
- [Async-Drop contracts of pooled resource libraries](#async-drop-contracts-of-pooled-resource-libraries)
- [Completion checklist](#completion-checklist)

## Cancel safety is an untyped invariant

Use `tokio::join!` when every branch must return a result, including an error. Inspect the
results after the join. [`try_join!`](https://docs.rs/tokio/1.54.1/tokio/macro.try_join.html)
returns on the first `Err` and drops unfinished branch futures. Check cancellation safety
before using that behavior. If a branch owns a `JoinHandle`, dropping it detaches the spawned
task; an owner still needs an explicit abort/join policy to stop that task.

A future is **cancel safe** in a retry loop if dropping a pending attempt and starting a
new one preserves progress. Check what each completed operation consumed before the next
suspension. Even two cancel-safe calls can lose the first result when the future keeps it
in a local variable.

Document where partial progress lives. This receiver treats a zero byte as the end of a
request. On channel close it returns any final, unterminated request.

```rust
use tokio::sync::mpsc::Receiver;

struct Connection {
    bytes: Receiver<u8>,
    partial: Vec<u8>,
}

impl Connection {
    /// cancel-safe: each received byte stays in the connection across retries.
    async fn read_request(&mut self) -> Option<Vec<u8>> {
        loop {
            match self.bytes.recv().await {
                Some(0) => return Some(std::mem::take(&mut self.partial)),
                Some(byte) => self.partial.push(byte),
                None if self.partial.is_empty() => return None,
                None => return Some(std::mem::take(&mut self.partial)),
            }
        }
    }
}
```

Test the boundary: send one data byte, poll the request until it waits for the next byte,
then drop the future. Send the delimiter. The next call must return the original byte.
For a database write followed by an acknowledgement, document the committed write that
can survive cancellation before the acknowledgement.

## Library method cancel-safety table

For Tokio, consult [select! cancellation safety](https://docs.rs/tokio/1.54.1/tokio/macro.select.html#cancellation-safety)
and the [AsyncReadExt methods](https://docs.rs/tokio/1.54.1/tokio/io/trait.AsyncReadExt.html).

| Method | Cancel safe? | Why |
|---|---|---|
| `AsyncReadExt::read`, `read_buf` | Yes | On cancellation, no bytes are consumed. |
| `AsyncReadExt::read_exact` | **No** | The slice can contain a partial read with no count. For resumable fixed-size input, loop on `read` and store the offset in the caller. |
| `AsyncReadExt::read_to_end` | Partial progress in the caller’s buffer | Tokio 1.54.1 appends bytes to the supplied `Vec<u8>` as it reads. Keep the same reader and vector to resume. A new call counts only the bytes it appends. |
| `AsyncReadExt::read_to_string` | **No** | In Tokio 1.54.1 the future owns the bytes until it finishes. Dropping it can lose both the original string contents and the new bytes. For resumable UTF-8 input, keep a byte buffer and decode after EOF. |
| `AsyncWriteExt::write`, `write_buf` | Yes | A single write. |
| `AsyncWriteExt::write_all` | **No** | Same partial-write hazard. |
| `mpsc::Receiver::recv`, `broadcast::Receiver::recv`, `watch::Receiver::changed` | Yes | Documented cancel safe. |
| `TcpListener::accept`, `UnixListener::accept` | Yes | Documented cancel safe. |
| `StreamExt::next` (tokio-stream, futures) | Yes | Documented cancel safe. |
| awaiting `&mut oneshot::Receiver` | Yes | Await `&mut rx` in a loop; `rx` by value moves the receiver into the first iteration. |
| `tokio::time::sleep` | Yes | Cancellation drops the timer. |
| `Mutex::lock`, `RwLock::read`, `RwLock::write`, `Semaphore::acquire` | **No (queue position)** | They queue for fairness. Cancellation removes the waiter, so a retry loses its place. No lock or permit leaks. |
| `Notify::notified` | **No (queue position)** | Same queue rule. To avoid a missed `notify_one`, create the future before you check the condition, pin it, call `Notified::enable()`, check, then await. |
| `sqlx::Transaction::commit` | **No** | After sending COMMIT, a lost reply leaves the result unknown. Reconcile by request ID before retry. |
| `sqlx` query futures (`fetch_one` and similar) | **No** for the server statement | Dropping the future does not cancel the statement on the server. In sqlx 0.9.0 the drop of a `PoolConnection` spawns a release task that pings the connection. On Postgres the ping waits until the abandoned statement finishes, and only then does the connection, with its pool slot, return to the pool. Abandoned long queries can exhaust the pool. On a connection you own, the next query waits instead. MySQL and SQLite were not checked. |
| `reqwest::RequestBuilder::send` | **No** (outcome unknown) | After the request starts, the server may have acted. reqwest documents no cancel-safety guarantee. Retry it only with an idempotency key the server stores; the `rust-networking` skill, when it is installed, owns cancellation at the network boundary (`RequestBuilder::timeout` per attempt). |

## Task ownership and durable effects

Dropping a `JoinHandle` detaches the task. Runtime shutdown, task abort, an inner
timeout or a failed acknowledgement can still interrupt it after a write.
Give a supervisor outside the request a `JoinSet`. Stop intake and drain
`join_next()` before runtime shutdown. Check every join and application result.
After a shutdown deadline, reconcile unfinished requests from durable state.

Store a unique request ID, the request contents and the result in the same
transaction as the effect. On retry return the recorded result for identical
input. Reject reuse with different input. If delivery must survive a crash,
commit an outbox record too. Retry delivery and deduplicate at the receiver.

This in-memory ledger uses one row per credit. Drop the first future after the
credit and before the acknowledgement. Check the total after retry. This
exercises the retry rule only. Test the real transaction under concurrent
duplicates and restart the process after commit to check durability.

```rust,run
use std::collections::HashMap;
use std::future::{Future, pending, ready};
use std::task::{Context, Poll, Waker};

async fn credit(
    ledger: &mut HashMap<u64, u32>, id: u64, amount: u32, ack: impl Future<Output = ()>,
) -> Result<u32, &'static str> {
    let recorded = *ledger.entry(id).or_insert(amount);
    if recorded != amount {
        return Err("conflicting request");
    }
    ack.await;
    Ok(recorded)
}

fn main() {
    let mut ledger = HashMap::new();
    let mut cx = Context::from_waker(Waker::noop());
    let mut first = Box::pin(credit(&mut ledger, 7, 20, pending()));
    assert!(first.as_mut().poll(&mut cx).is_pending());
    drop(first);
    assert_eq!(ledger.get(&7), Some(&20));
    let retry = credit(&mut ledger, 7, 20, ready(()));
    assert_eq!(Box::pin(retry).as_mut().poll(&mut cx), Poll::Ready(Ok(20)));
    let conflict = credit(&mut ledger, 7, 30, ready(()));
    assert_eq!(Box::pin(conflict).as_mut().poll(&mut cx), Poll::Ready(Err("conflicting request")));
    assert_eq!(ledger.values().sum::<u32>(), 20);
}
```

Check all three results when a worker returns `Result`. A timely panic passes
`timeout(...).await.is_ok()`. It fails the join and skips explicit cleanup.
Run `cargo test --locked shutdown_result` with Tokio features `rt`, `macros`,
`sync` and `time`. Keep the handle on timeout so the supervisor can stop and
join the worker.

```rust
#[cfg(test)]
mod tests {
    use tokio::{sync::oneshot, time::{timeout, Duration}};

    #[tokio::test]
    async fn shutdown_result() {
        for fail in [false, true] {
            let (stop, wait) = oneshot::channel();
            let (release, mut released) = oneshot::channel();
            let mut task = tokio::spawn(async move {
                wait.await.map_err(|_| "lost shutdown signal")?;
                assert!(!fail, "panic before cleanup");
                release.send(()).map_err(|_| "release failed")
            });
            stop.send(()).unwrap();
            let joined = timeout(Duration::from_secs(1), &mut task).await.expect("deadline");
            if fail {
                assert!(joined.unwrap_err().is_panic());
                assert_eq!(released.try_recv(), Err(oneshot::error::TryRecvError::Closed));
            } else {
                joined.expect("join").expect("worker");
                assert_eq!(released.try_recv(), Ok(()));
            }
        }
    }
}
```

## Disabled select! branches

Tokio evaluates every branch precondition first. It then evaluates every async expression,
including the expressions of disabled branches. It does not poll a disabled future. This matters
when the construction of the future does synchronous work:

```rust
let branch = false;
tokio::select! {
    _ = async {
        // Put side effects here. This body runs only when the future is polled.
        prepare_then_wait().await;
    }, if branch => {}
    _ = ready() => {}
}
```

Do not write `make_future_with_side_effect()` as the disabled branch expression. Its call runs
before Tokio decides which futures to poll.

## CancellationToken idioms

`tokio_util::sync::CancellationToken` has three idioms beyond `.cancelled().await`.

**CancellationToken drop guard: request cancellation on an RAII boundary.**

```rust
use tokio_util::sync::CancellationToken;

let token = CancellationToken::new();
let _guard = token.clone().drop_guard();
// ... do work, possibly with early returns / ? ...
// When _guard drops (early return, panic, end of scope), the token is
// cancelled automatically. Spawned tasks that hold `token.clone()` observe it.
```

Use it for a bounded async operation where cancellation must fire on any early exit. It replaces
hand-written cleanup at each `?`. `drop_guard_ref()` (tokio-util 0.7.16+) borrows the token
instead of consuming it. This guard signals cancellation; it does not join tasks or
complete their cleanup. For synchronous state rollback with `core::mem::DropGuard`,
read [the future-drop probe](drop-guard-rollback.md).

**`run_until_cancelled`: race a future against cancellation and keep its value.**

```rust
use tokio_util::sync::CancellationToken;

let token = parent.child_token();
match token.run_until_cancelled(do_work()).await {
    Some(value) => process(value),              // do_work completed
    None => tracing::info!("cancelled"),        // cancellation fired first
}
```

`run_until_cancelled(fut)` returns `None` and never polls `fut` when the token is already
cancelled (tokio-util 0.7.16+). After that it polls `fut` first on each wake. The losing `fut`
is still dropped, so it must be cancel safe.

**The token tree: a master token, one child per task, and a tracker.**

```rust
use tokio_util::sync::CancellationToken;
use tokio_util::task::TaskTracker;

async fn run_job(_job: u32, _cancel: CancellationToken) {}

async fn run_all(jobs: Vec<u32>) {
    let master = CancellationToken::new();
    let tracker = TaskTracker::new();
    for job in jobs {
        tracker.spawn(run_job(job, master.child_token()));
    }
    // On shutdown: a child's cancel() stops only that child; master.cancel() stops all.
    master.cancel();
    tracker.close();
    tracker.wait().await;
}
```

A child's `cancel()` stops only that child; `master.cancel()` stops all of them. `TaskTracker`
does not abort a task on drop, so the token is the only stop signal.

## Task sets and supervision

tokio has no scoped-task API. Build structured shutdown from a `CancellationToken` plus a
`JoinSet` or a `TaskTracker`:

- `JoinSet` owns a set of spawned tasks. `join_next().await` yields the next completed result.
  Dropping the `JoinSet` aborts the tasks but does not wait for them. It keeps each result until
  you call `join_next`, so an undrained `JoinSet` in an accept loop grows without limit.
- `TaskTracker` counts tasks and keeps no results. Call `close()`, then `wait().await`, on
  shutdown. Dropping it does not abort the tasks, so pair it with a `CancellationToken`.
- `FuturesUnordered` polls a set of futures in place, without spawning, and drops a future that
  you remove from it.
- `buffer_unordered(K)` bounds concurrency to K. Its in-flight futures make progress only while
  the stream is polled. A slow `.await` in the consuming loop body stalls them and can fire
  their timeouts. Keep the loop body short, or spawn the work.

This accept loop is the extended `TaskTracker` example:

```rust
use std::time::Duration;
use tokio_util::sync::CancellationToken;
use tokio_util::task::TaskTracker;

async fn serve(listener: tokio::net::TcpListener, cancel: CancellationToken) {
    let tracker = TaskTracker::new();
    loop {
        tokio::select! {
            biased;
            _ = cancel.cancelled() => break,
            accepted = listener.accept() => {
                let socket = match accepted {
                    Ok((socket, _peer)) => socket,
                    Err(e) => {
                        // EMFILE and similar errors return at once: back off, do not spin.
                        tracing::warn!(%e, "accept failed");
                        tokio::time::sleep(Duration::from_millis(100)).await;
                        continue;
                    }
                };
                let child = cancel.child_token();
                tracker.spawn(async move {
                    let _ = child.run_until_cancelled(handle(socket)).await;
                });
            }
        }
    }
    tracker.close();
    tracker.wait().await; // every connection task has exited
}

async fn handle(_socket: tokio::net::TcpStream) {}
```

Supervision (restart on failure): no tokio-maintained supervisor exists. Write an explicit
restart loop with a bounded backoff and a `CancellationToken` check, and document the restart
policy next to it.

## Cooperative cancellation of CPU work

`timeout` around `spawn_blocking` bounds only the caller's wait. A started blocking closure runs
to its end unless it checks a token:

```rust
use std::time::Duration;
use tokio::{task::JoinError, time::error::Elapsed};
use tokio_util::sync::CancellationToken;

async fn run_cpu(
    budget: Duration,
    mut do_one_unit: impl FnMut() -> bool + Send + 'static,
) -> Result<Result<(), JoinError>, Elapsed> {
    let stop = CancellationToken::new();
    let worker_stop = stop.clone();
    let _cancel_on_exit = stop.drop_guard();
    let worker = tokio::task::spawn_blocking(move || {
        while !worker_stop.is_cancelled() {
            if do_one_unit() { break; }
        }
    });
    tokio::time::timeout(budget, worker).await
}
```

The owner keeps the guard across the wait. If the timer expires or the owner future drops
during shutdown, the guard signals the worker. A plain token clone dropped by the owner
does not send this signal. The worker exits at its next check. Bound the duration of one
work unit to meet the shutdown budget. To observe the worker's exit after the deadline,
keep its handle in a supervisor and wait for it there.

## block_in_place starves join! branches

`tokio::task::block_in_place` moves the current worker thread to the blocking pool and gives
its other tasks to the remaining workers. Inside a `join!`, the other branches run on the same
task, so `block_in_place` suspends them for the whole blocking call. Branch A completes, and
branch B runs only afterwards. Use `spawn_blocking` instead. It works on every runtime flavor and
does not affect co-located futures.

## broadcast receivers and Lagged

`tokio::sync::broadcast` has a fixed ring-buffer capacity. A slow receiver that falls behind has
its oldest messages overwritten, and its next `recv()` returns `Err(RecvError::Lagged(n))`.

```rust
use tokio::sync::broadcast::{self, error::RecvError};

fn process(_msg: u32) {}

// BUG: the first Lagged ends the loop. The consumer stops for good and logs nothing.
async fn consume_until_first_error(mut rx: broadcast::Receiver<u32>) {
    while let Ok(msg) = rx.recv().await {
        process(msg);
    }
}
```

```rust
use tokio::sync::broadcast::{self, error::RecvError};

fn process(_msg: u32) {}

async fn consume(mut rx: broadcast::Receiver<u32>) {
    loop {
        match rx.recv().await {
            Ok(msg) => process(msg),
            Err(RecvError::Lagged(n)) => {
                tracing::warn!(dropped = n, "broadcast receiver lagged");
                // Decide: continue, alert, or resynchronize from a snapshot.
            }
            Err(RecvError::Closed) => break,
        }
    }
}
```

For audit logs, metrics, or state-machine transition messages, a `Lagged` drop is data loss.
Use `mpsc` with explicit backpressure for lossless delivery.

## Async-Drop contracts of pooled resource libraries

Async types whose `Drop` performs cleanup (transactions, connections, file handles) have
library-specific behavior that their signatures do not show. Read the `Drop` impl before you
rely on it.

### sqlx transactions

Read against sqlx 0.7.4, 0.8.6, and 0.9.0. The `Drop` body is the same in all three. The
`rust-database` skill, when it is installed, owns the minimum sqlx version, commit, rollback, and
unknown-commit-outcome handling. Require sqlx 0.9.0 or later when a timeout or `select!` can
cancel `begin()`.

```rust
let tx = conn.begin().await?;
// ... operations ...
tx.commit().await?;  // Consumes `tx`; an error can leave the durable outcome unknown.
```

`Transaction::drop` calls `TransactionManager::start_rollback`, a non-async function that queues
a ROLLBACK on the connection. Nothing blocks in `drop`. The rollback runs on the next async use
of that connection, which includes the moment the pool recycles it. This cleans up a transaction
that the driver still considers open. It does not prove that a failed `commit` was absent from
the database. For example, the database can commit and the connection can fail before the
acknowledgement reaches the client.

### deadpool connections

Read against deadpool 0.13.0 and 0.13.1. `Object::drop` pushes the connection back into the pool
slot list and adds a permit. It is fully synchronous and runs no health check.
`Manager::recycle`, the `pre_recycle` hook, and the `post_recycle` hook all run inside the next
`Pool::get().await`, not at drop time.

Consequence: a connection returned by `Drop` during shutdown keeps whatever state the last query
left on it. Nothing validates it, and if the process exits before another `get()`, `recycle`
never runs at all.

In shutdown paths, take the object out of the pool with `Object::take(obj)`, which detaches it,
and close it yourself. Do not expect `Drop` to run any hook.

### tokio::fs::File

Read against tokio 1.54.1. `File` has no `Drop` impl at all. It holds `Arc<std::fs::File>`, so
the fd closes when the last handle to that `Arc` drops. A write started by `poll_write` runs on
the blocking pool and holds a clone until it ends, so the close waits for it. With no operation
in flight, the close syscall runs inline, on the thread that drops the file.

The data is not lost, but the write error is. A failed background write lands in
`last_write_err`. Only the next `write`, `write_vectored`, `flush`, or `shutdown` reports it.
`seek`, `sync_all`, `sync_data`, and `set_len` wait for the background write, keep the error
stored, and return only their own result. A drop makes the reporting call never happen.

Call `file.flush().await?` before you drop a file you wrote to. Add `file.sync_all().await?` after
the flush when the bytes must reach the disk. A `sync_all` without the flush can return `Ok` after
a failed write.

### General audit

For every `Drop` on an async resource type:

1. Read the library source for `impl Drop`. Does it block, spawn, queue the work for a later
   call, or do nothing? A missing `Drop` impl is also an answer.
2. If it blocks, run cleanup through an explicit `.commit()`, `.rollback()`, or `.close()` before
   the drop.
3. If it spawns or queues, cleanup is fire-and-forget and reports no error. Verify the behavior
   under runtime shutdown.
4. Document the choice in a comment on the variable binding, for example
   `// drop here: deferred rollback acceptable in error path`.

## Completion checklist

Check these before you call async work done, and when you review async code or approve a merge.

- [ ] By default, every future in a `select!`, `timeout`, or `FuturesUnordered` arm is
      annotated `cancel-safe:` or `NOT cancel-safe:` with a reason.
- [ ] Every long-lived `select!` loop has a `cancelled()` arm, and uses `biased;` when shutdown
      must win.
- [ ] A disabled `select!` branch has no synchronous side effect in its async expression.
- [ ] Every spawned task has an owner that cancels or aborts it and then joins it.
- [ ] No blocking syscall or CPU-heavy loop runs on a runtime worker thread.
- [ ] `spawn_blocking` holds only bounded work; indefinite work uses `std::thread::spawn`.
- [ ] Every `broadcast` receive loop handles `RecvError::Lagged`.
- [ ] Every received file descriptor is an `OwnedFd`, and every received socket is nonblocking.
- [ ] No `for .. { tokio::spawn(..) }` loop lacks a `JoinSet`, a `TaskTracker`, or a concurrency
      bound.
- [ ] No async wrapper exists around a no-op-waker poll helper.
