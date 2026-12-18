# Counting allocator

The allocator behind every allocation count in [SKILL.md](../SKILL.md) and its references. Put it
in a bench binary, not in a library: a `#[global_allocator]` in a library replaces the allocator
of every binary that links it. Read the two counters before and after the code under test, and
run the binary in release.

```rust,run
use std::alloc::{GlobalAlloc, Layout, System};
use std::sync::atomic::{AtomicUsize, Ordering};

pub static ALLOCS: AtomicUsize = AtomicUsize::new(0);
pub static BYTES: AtomicUsize = AtomicUsize::new(0);

pub struct Counting;

// SAFETY: delegate all operations to System with the caller's layout and pointer.
// Atomic counter updates do not allocate or unwind.
unsafe impl GlobalAlloc for Counting {
    unsafe fn alloc(&self, layout: Layout) -> *mut u8 {
        ALLOCS.fetch_add(1, Ordering::Relaxed);
        BYTES.fetch_add(layout.size(), Ordering::Relaxed);
        // SAFETY: the caller supplies a valid nonzero layout.
        unsafe { System.alloc(layout) }
    }
    unsafe fn alloc_zeroed(&self, layout: Layout) -> *mut u8 {
        ALLOCS.fetch_add(1, Ordering::Relaxed);
        BYTES.fetch_add(layout.size(), Ordering::Relaxed);
        // SAFETY: the caller supplies a valid nonzero layout.
        unsafe { System.alloc_zeroed(layout) }
    }
    unsafe fn dealloc(&self, ptr: *mut u8, layout: Layout) {
        // SAFETY: the caller returns the live allocation with its original layout.
        unsafe { System.dealloc(ptr, layout) }
    }
    unsafe fn realloc(&self, ptr: *mut u8, layout: Layout, new_size: usize) -> *mut u8 {
        ALLOCS.fetch_add(1, Ordering::Relaxed);
        BYTES.fetch_add(new_size, Ordering::Relaxed);
        // SAFETY: the caller supplies the original allocation, layout, and valid new size.
        unsafe { System.realloc(ptr, layout, new_size) }
    }
}

#[global_allocator]
static A: Counting = Counting;

fn main() {
    let (a0, b0) = (ALLOCS.load(Ordering::Relaxed), BYTES.load(Ordering::Relaxed));
    let empty = std::borrow::Cow::Borrowed("").into_owned();
    let zst = Vec::<()>::with_capacity(1000);
    assert!(empty.is_empty());
    assert_eq!(zst.capacity(), usize::MAX);
    let a1 = ALLOCS.load(Ordering::Relaxed);
    let mut values = std::hint::black_box(Vec::<u32>::with_capacity(1000));
    let cap = values.capacity();
    let a2 = ALLOCS.load(Ordering::Relaxed);
    let b2 = BYTES.load(Ordering::Relaxed);
    for i in 0..cap {
        values.push(i as u32);
    }
    assert_eq!(values.len(), cap);
    assert_eq!(ALLOCS.load(Ordering::Relaxed), a2);
    values.push(7);
    assert!(values.capacity() > cap);
    assert_eq!(values.last(), Some(&7));
    let a3 = ALLOCS.load(Ordering::Relaxed);
    println!("empty and ZST={} reserve={} bytes={} grow={}", a1-a0, a2-a1, b2-b0, a3-a2);
}
```

Measure the empty string and zero-sized elements separately from the reserve
and growth. Compare the counts for the same build and allocator. An optimizer
can eliminate allocations. Do not infer a portable call count from the result.

`realloc` counts as one allocation and adds the new size, so a growth step shows up in both
counters. `dealloc` counts nothing.
