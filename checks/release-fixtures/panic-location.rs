use std::sync::atomic::{AtomicBool, Ordering};

static REPORTED: AtomicBool = AtomicBool::new(false);

fn write_platform_panic(event: &'static str, site: PanicSite, line: u32, column: u32) {
    let valid = event == "rust_panic" && matches!(site, PanicSite::Unknown)
        && line > 0 && column > 0;
    REPORTED.store(valid, Ordering::Relaxed);
}

static FORWARDED: AtomicBool = AtomicBool::new(false);

fn report_other_library_panics(info: &std::panic::PanicHookInfo<'_>) {
    FORWARDED.store(info.location().is_some(), Ordering::Relaxed);
}

fn main() {
    install_bootstrap_panic_hook();
    let result = std::panic::catch_unwind(|| panic!("private test payload"));
    drop(std::panic::take_hook());
    assert!(result.is_err() && REPORTED.load(Ordering::Relaxed) && FORWARDED.load(Ordering::Relaxed));
}
