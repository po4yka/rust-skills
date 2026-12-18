# RegisterNatives from JNI_OnLoad: the template

Deep material for `rust-jni`, "Bind a native method". This is the one `JNI_OnLoad` template, for
`jni` 0.22. SKILL.md holds its rules; this file holds the code and the detail behind them.

```rust
use std::ffi::c_void;
use std::panic::{AssertUnwindSafe, catch_unwind};

use jni::objects::{JObject, JString};
use jni::sys::{JNI_ERR, JNI_VERSION_1_6, jint, jlong};
use jni::{Env, JavaVM, NativeMethod, jni_str, native_method};

// Kotlin: `private external fun nativeCreate(configJson: String): Long`.
const NATIVE_CREATE: NativeMethod = native_method! {
    fn native_create(config_json: JString) -> jlong,
};

// The macro wraps this in `with_env(..).resolve::<ThrowRuntimeExAndDefault>()`.
fn native_create<'local>(
    env: &mut Env<'local>,
    _this: JObject<'local>,
    config_json: JString<'local>,
) -> jni::errors::Result<jlong> {
    let config: String = config_json.mutf8_chars(env)?.to_str().into_owned();
    Ok(create_session(&config))
}

fn create_session(_config: &str) -> jlong {
    todo!()
}

fn load_succeeded<E>(init: impl FnOnce() -> Result<(), E>, report: impl FnOnce(&E)) -> bool {
    let result = catch_unwind(AssertUnwindSafe(|| match init() {
        Ok(()) => true,
        Err(error) => {
            // Keep the logger, formatting and error destructor inside this guard.
            report(&error);
            false
        }
    }));
    match result {
        Ok(ok) => ok,
        Err(payload) => {
            // The payload destructor can panic again. Fail this load without a second log.
            let _leaked = std::mem::ManuallyDrop::new(payload);
            false
        }
    }
}

/// # Safety
/// Only the JVM calls this, with a valid `JavaVM` pointer.
#[unsafe(no_mangle)]
pub unsafe extern "system" fn JNI_OnLoad(raw_vm: *mut jni::sys::JavaVM, _reserved: *mut c_void) -> jint {
    let ok = load_succeeded(|| {
        // SAFETY: the JVM passes a valid JavaVM pointer that stays valid for the process.
        let vm = unsafe { JavaVM::from_raw(raw_vm) };
        vm.with_local_frame(16, |env| -> jni::errors::Result<()> {
            let class = env.find_class(jni_str!("com/example/app/NativeBindings"))?;
            // SAFETY: `native_method!` built each entry from a Rust function whose
            // types match its descriptor, and each is an instance method of `class`.
            unsafe { env.register_native_methods(&class, &[NATIVE_CREATE])? };
            Ok(())
        })
    }, |_| log::error!("JNI_OnLoad registration failed"));
    if ok { JNI_VERSION_1_6 } else { JNI_ERR }
}

#[test]
fn guarded_load_failure() {
    assert!(load_succeeded(|| Ok::<(), ()>(()), |_| panic!("unexpected log")));
    assert!(!load_succeeded(|| Err(()), |_| {}));
    assert!(!load_succeeded(|| Err(()), |_| panic!("logger failed")));
}
```

`JavaVM::from_raw` also seeds `JavaVM::singleton()`, so call it once, here.
Use a native log sink that does not invoke JNI while an exception is pending.
Run `cargo test --locked guarded_load_failure` with unwinding enabled.
Also load a library with an invalid descriptor and a panicking test logger
in a separate JVM process. Expect a load failure and a live process.
A Rust unit test cannot prove the JVM result. With `panic = "abort"` a panic
terminates the process before the guard can return `JNI_ERR`.
