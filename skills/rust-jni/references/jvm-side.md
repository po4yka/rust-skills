# The JVM half of the boundary

Contents: [Owner](#owner), [Session lifetime](#session-handle-lifecycle),
[Native method changes](#add-or-rename-a-native-method).

## Owner

The Kotlin class that declares the `external fun` is part of the same contract
as the Rust side. This file holds the worked class and the session-handle
contract behind the hard rules in [../SKILL.md](../SKILL.md).

```kotlin
private interface Bindings {
    fun start(): Int
    fun destroy()
}

private class NativeBindings(configJson: String) : Bindings {
    companion object {
        init {
            System.loadLibrary("example_native")
        }
    }

    private val handle = nativeCreate(configJson).also { check(it != 0L) }
    private val lock = Any()
    private var running = false
    private var closed = false

    override fun start(): Int {
        synchronized(lock) {
            check(!closed && !running)
            running = true
        }
        return try {
            nativeStart(handle)
        } finally {
            val release = synchronized(lock) {
                running = false
                closed
            }
            if (release) nativeDestroy(handle)
        }
    }

    override fun destroy() {
        val release = synchronized(lock) {
            if (closed) return
            closed = true
            !running
        }
        if (release) nativeDestroy(handle)
    }

    private external fun nativeCreate(configJson: String): Long
    private external fun nativeStart(handle: Long): Int
    private external fun nativeDestroy(handle: Long)
}
```

The class name, the package, and each method's parameter and return types form
the name and descriptor that the Rust side registers or exports. Change them in
the same patch as the Rust side.

- Load the library once, from a `companion object` initializer, or from one
  shared loader object when several binding classes share one `.so`.
- Keep `external fun` declarations `private` behind a plain interface
  (`Bindings` above). Tests fake the interface; they cannot fake an
  `external fun`.
- Give each session one owner. Keep the handle private. Reject a concurrent
  or reentrant start. Mark the owner closed on the first destroy request.
  If a call is active, defer release until it returns. Do not hold a JVM
  monitor across a native call. For a blocking operation, use a separate
  non-blocking cancellation signal before release.
- Test two owners with different sessions. Hold the first call in a callback.
  Request destruction twice from that callback. Check that the second owner
  still works, the first rejects new calls and its release runs once after
  the callback returns. Also submit one key concurrently to the Rust registry
  through two callers. Require a safe rejection or a live lease.

## Session-handle lifecycle

The common raw-JNI surface is a handle-based session. Write the contract down.
The blocking behaviour of each call and every structured (JSON) payload are
compatibility contracts: change both sides in one patch, with contract tests on
both sides.

| Function | Parameters | Returns | Contract |
|----------|------------|---------|----------|
| `nativeCreate` | config `String` (often JSON) | `jlong` handle, `0` on failure | Allocates native state. |
| `nativeStart` | handle, optional `jint` fd | `jint` status or void | State whether it blocks. Blocking versus non-blocking is a compatibility contract. |
| `nativeStop` | handle | void | Graceful shutdown. Safe to call twice. |
| `nativePoll*` | handle | `String?` or array | Returns `null` when nothing is pending. Never blocks. |
| `nativeDestroy` | handle | void | Retires the key. The last active reference releases the state. |

Registry rules:

- Never expose a `Box::into_raw` pointer as the handle. A caller can forge any
  integer, and Rust cannot check that an address is live.
- Encode a non-zero slot index and a generation in the `jlong` key. On each
  call, check the slot bounds and the generation under the registry lock before
  you access the session. Return a Java exception or the documented
  invalid-handle status when either check fails. Clone an `Arc<Session>`
  under that lock and keep it for the entire operation. Release the registry
  lock before any callback. Guard exclusive operations in the session itself.
  An `Arc` controls lifetime only.
- On `nativeDestroy`, remove the session and increment the slot generation
  before you reuse that slot. This rejects a stale handle even when a later
  session occupies the same slot. Drop the removed `Arc` outside the lock.
  Retire the slot before the generation wraps. Reserve `0` for failure.
- Surface setup failures as Java exceptions, not as magic return values, unless
  the return value is already documented as a status code.

## Add or rename a native method

The library file name and every registered or exported method are compatibility
boundaries. Change them only together with the JVM call sites, and do all steps
in one patch: a half-applied patch is a run-time linkage error.

1. Inventory the current surface from the source tree:

   ```bash
   rg -n 'native_method!|jni_mangle|fn Java_|JNI_OnLoad' --type rust
   rg -n 'external fun|\bnative\b[^;]*\(|System\.loadLibrary' --type kotlin --type java
   ```

2. Declare the `private external fun` on the binding class. Add a
   `native_method!` entry to the registration list (default), or a
   `#[jni_mangle]` export whose body is the guard expression.
3. Keep the blocking behaviour, the error surface (Java exceptions), and the
   synchronization model of the class on both sides.
4. Run the checks in [Verify](../SKILL.md#verify).
