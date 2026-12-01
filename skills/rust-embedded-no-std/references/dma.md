# DMA ownership, ordering, and cancellation

Use these rules when firmware starts, completes, or cancels a DMA transfer, and
when you review a DMA driver.

## Ownership

Treat DMA as concurrent access by hardware. Keep its buffer alive and at a
stable address until completion. Transfer ownership to the driver when its API
supports that model. Apply the chip's cache clean and invalidate rules. The
`rust-unsafe` skill, when it is installed, has the raw-pointer and
SAFETY-comment rules for a raw DMA buffer API. Without it, put a `// SAFETY:`
comment above every `unsafe` block that names the invariant the transfer needs.

## Ordering

Use the DMA and MMIO barriers that the chip or HAL specifies. Before a start
register write, publish the buffer and descriptor writes. After the completion
register read, order the first CPU buffer read after the device input. Check
the chip's DMA contract for cache clean and invalidate operations at each
ownership change. A barrier alone does not make dirty cache lines visible.

On RISC-V with registers mapped as device I/O, RAM writes followed by a start
register write need `fence w,o` or a barrier that includes those sets. A status
register read followed by RAM reads needs `fence i,r` or a stronger barrier.
Rust atomic release and acquire fences can order only R/W in the emitted
instructions. Use a HAL barrier that also prevents compiler reordering. Check
the emitted assembly for the target and test buffer transfers on the board.
See the [RISC-V ISA memory ordering rules](https://docs.riscv.org/reference/isa/v20240411/_attachments/riscv-unprivileged.pdf#page=615)
and the [Embedonomicon DMA guide](https://docs.rust-embedded.org/embedonomicon/dma.html).

## Cancellation

Treat DMA cancellation as a separate state transition. A timeout, a `select`
branch, or a dropped future does not prove that the transfer stopped. Do not
reuse or drop the buffer until the driver confirms that DMA stopped, clears the
pending interrupt, and completes the required cache maintenance. If the driver
cannot prove that state, keep ownership quarantined and reset the peripheral
through its documented recovery path.
