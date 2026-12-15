---
name: rust-linux-kernel-dev
description: Modern Rust 2024+ idioms, safety invariants, and bare-metal workflows for Linux-compatible Rust kernels (such as moss-kernel), custom x86_64/aarch64 linkers (ElyLD), and MI_SECURE no_std allocators (ElyMalloc).
---

# Rust 2024+ Linux Kernel Development

Use this skill when writing, refactoring, or reviewing `#![no_std]` kernel code, architecture HALs (`x86_64`, `aarch64`), paging/MMU subsystems, async kernel executors, custom linker scripts, or hardened kernel allocators targeting Rust 2024 edition (rustc 1.85+).

## 1. Rust 2024 Safety and Provenance Discipline

### Raw pointer creation without intermediate references
Never form `&T` or `&mut T` to unaligned, uninitialized, MMIO, DMA, or concurrently mutated memory just to cast to a pointer. Always use Rust 2024 `&raw const` / `&raw mut`:

```rust
use core::ptr;

#[repr(C, packed)]
pub struct IdtDescriptor {
    pub limit: u16,
    pub base: u64,
}

pub unsafe fn read_base_unaligned(desc: *const IdtDescriptor) -> u64 {
    // No intermediate &u64 reference is created.
    unsafe { ptr::read_unaligned(&raw const (*desc).base) }
}
```

### Strict provenance for physical/virtual addresses and MMIO
Avoid round-tripping provenance-bearing pointers through `usize` casts when pointer provenance matters:
- Use `ptr::without_provenance::<T>(addr)` / `ptr::without_provenance_mut::<T>(addr)` for hardware-defined integer addresses (e.g., MMIO registers or direct-map base offsets) when you intentionally construct a pointer from an address, or `ptr::with_exposed_provenance_mut` when re-hydrating an exposed address.
- Use `ptr.addr()`, `ptr.with_addr(new_addr)`, and `ptr.map_addr(|a| ...)` for pointer arithmetic and alignment masking so provenance is preserved (for example, tagging low bits of page-table entries or pointer-aligned headers).
- Perform MMIO reads/writes exclusively via `ptr::read_volatile` / `ptr::write_volatile` (never dereference an `&mut` to device registers).

### Mandatory explicit `unsafe` blocks and Rust 2024 attributes
- Keep `#![deny(unsafe_op_in_unsafe_fn)]` enabled (default in Rust 2024) and write a `// SAFETY:` comment above every `unsafe { ... }` block explaining which caller or invariant precondition discharges the proof obligation.
- Use Rust 2024 unsafe attribute syntax:
  - `#[unsafe(no_mangle)]`
  - `#[unsafe(link_section = ".text.boot")]`
  - `#[unsafe(export_name = "_start")]`

### Eliminate `static mut` with `SyncUnsafeCell` and Per-CPU Statics
Rust 2024 warns on references to `static mut` (`static_mut_refs`). Replace `static mut` with explicit synchronization or CPU-local ownership:
- For single-core boot globals or externally serialized statics (such as early boot page tables or boot-info handoff), wrap in `core::cell::SyncUnsafeCell<T>` (nightly) or an explicit `UnsafeCell<T>` inside a `#[repr(transparent)]` newtype with `unsafe impl Sync` and documented serialization invariants.
- For SMP per-CPU state (`x86_64` `GS_BASE` / `aarch64` `TPIDR_EL1`), bind access to a preemption/IRQ-disabled guard token (`IrqGuard<'_>`) so a `&mut T` or `Cell<T>` cannot migrate across CPUs while borrowed:

```rust
use core::cell::UnsafeCell;

#[repr(align(64))]
pub struct PerCpuSlot<T>(UnsafeCell<T>);

// SAFETY: Access is gated on a CPU-pinned IRQ/preemption-disabled guard that
// guarantees only the owning CPU reads or mutates its slot.
unsafe impl<T: Send> Sync for PerCpuSlot<T> {}

impl<T> PerCpuSlot<T> {
    pub const fn new(value: T) -> Self {
        Self(UnsafeCell::new(value))
    }

    pub fn as_ptr(&self) -> *mut T {
        self.0.get()
    }
}
```

## 2. Type-Level Hardware Invariants (GATs, Const Generics, Inline `const`)

### Generic Associated Types (GATs) for `Arch` and `VirtualMemory`
Model architecture-specific page-table guards, address spaces, and trap frames with GATs rather than boxing or raw pointer erasure:

```rust
pub trait VirtualMemory {
    type PageTableGuard<'a>: core::ops::DerefMut<Target = Self::PageTable>
    where
        Self: 'a;
    type PageTable;
    type Error;

    fn lock_page_table(&self) -> Self::PageTableGuard<'_>;
}
```

### Const generics and inline `const { ... }` assertions
Move page-table geometry, canonical address width, and ABI struct checks to compile time using Rust 2024 inline `const` blocks and `core::mem::offset_of!`:

```rust
use core::mem::{align_of, offset_of, size_of};

pub const fn align_up<const ALIGN: usize>(value: usize) -> usize {
    const {
        assert!(ALIGN.is_power_of_two(), "alignment must be a power of two");
    }
    (value + (ALIGN - 1)) & !(ALIGN - 1)
}

pub const fn is_canonical_x86_64<const VA_BITS: u32>(addr: u64) -> bool {
    const {
        assert!(VA_BITS == 48 || VA_BITS == 57, "x86_64 supports 48-bit or 57-bit VA");
    }
    let shift = 64 - VA_BITS;
    (((addr as i64) << shift) >> shift) as u64 == addr
}

#[repr(C)]
pub struct TrapFrame {
    pub r15: u64,
    pub rip: u64,
}

const _: () = {
    assert!(size_of::<TrapFrame>() == 16);
    assert!(align_of::<TrapFrame>() == 8);
    assert!(offset_of!(TrapFrame, rip) == 8);
};
```

## 3. Async Kernel Core: AFIT, Precise Capturing, and `Pin` / `pin-init`

- **AFIT & RPITIT**: Use native `async fn` in internal kernel traits where `Send` bounds are not required across dynamic dispatch, or desugar to `impl Future<Output = T> + Send` with Rust 2024 `use<...>` precise capturing (in a fenced Rust block when specifying explicit lifetime parameters) so return futures do not over-capture unrelated lifetimes or type parameters.
- **No locks held across `.await`**: Never hold a spinlock guard, IRQ-disable guard, or per-CPU borrow across an `.await` point. Extract data or copy descriptors into a local, drop the guard explicitly (`drop(guard)`), and then `.await`. Make spinlock guards `!Send` so the compiler rejects accidental cross-executor awaits when futures require `Send`.
- **`Pin` and in-place initialization (`pin-init`)**:
  - Kernel wait-queue nodes, intrusive list links, timers, and DMA ring descriptors are address-sensitive and must never move once registered.
  - Use `core::pin::pin!` for stack-pinned futures and waiter nodes.
  - Initialize address-sensitive structs in place via `Pin<&mut MaybeUninit<T>>` (or a `pin-init` style constructor that writes fields directly through `&raw mut (*slot).field` before constructing `Pin<&mut T>`).
  - Never implement `Unpin` for structs containing self-referential intrusive list pointers; attach `PhantomPinned`.

## 4. Hardened `no_std` Kernel Allocators (`MI_SECURE` / ElyMalloc)

When adapting a hardened allocator (such as ElyMalloc) to `*-unknown-none`:
1. **Zero `std`/`libc` leakage**: Abstract OS memory acquisition behind a zero-overhead `Platform` / `BackingMemory` trait (with associated error/segment types and `const` page-size/alignment invariants) so `core`-only targets compile cleanly with `--no-default-features`.
2. **Preserve all `MI_SECURE` mitigations**:
   - Encoded free-list pointers (XOR with per-page random/boot-entropy cookie; seed from `RDRAND`/`RDSEED`, hardware RNG, or bootloader KASLR seed — never leave the cookie permanently zero once entropy is available).
   - 8-byte `{canary, delta}` block trailers checked on free/realloc to catch linear overflows and metadata corruption.
   - `0xDE` slack fill / poisoning on free to catch use-after-free deterministically.
   - Guard pages at segment/arena boundaries (mapped non-present via kernel VMM).
   - Quarantine rings where configured to delay slot reuse.
3. **Bootstrap discipline**: Support a small early bump/static arena before the kernel VMM/PMM is initialized, or initialize the `BackingMemory` page provider before enabling the `#[global_allocator]` path. Never allocate from inside an interrupt handler while holding an allocator lock without IRQ-safe locking.

## 5. Rust 1.100+, Nightly Parallel Frontend, and Rust-for-Linux Idioms

### Rust 1.100.0 & Cargo hygiene
- **`core::alloc::Allocator`**: Prefer fallible, scoped allocations (`Box::try_new_in`, `Vec::try_with_capacity_in`) backed by subsystem or DMA `ElyMalloc` arenas (`Heap`/`Arena` handles implementing `Allocator`) over infallible global allocations on untrusted or high-churn kernel paths. Gate behind a crate feature when supporting toolchains older than 1.100.0.
- **Stabilized `!` (never type)**: Return `Result<T, !>` or `-> !` cleanly in infallible HAL traits, syscall dispatch loops, and `cpu_halt_loop() -> !` without dummy `Infallible` boilerplate.
- **`core::mem::DropGuard`**: Replace ad-hoc defer structs with `core::mem::DropGuard::new(state, |s| ...)` for deterministic rollback of partial page-table mappings, IRQ masks, or DMA buffer setups; disarm on the success path with `DropGuard::dismiss`.
- **`conjure_zst`**: Where zero-sized hardware/capability tokens must be reconstructed inside generic `unsafe` abstractions after verifying invariants, prefer explicit `conjure_zst` helpers over casting arbitrary dangling pointers.
- **Cargo dependency hygiene**: Audit unused dependencies regularly (Cargo unused-deps warnings) and configure registry `min-publish-age` policies on workspace crates to reduce supply-chain risk for host tools and proc-macros.

### Nightly parallel frontend & Rust-for-Linux (RfL) features
- **Fast parallel frontend**: Enable `-Zunstable-options --jobs-frontend <N>` (or `-Z threads=<N>` on nightlies that use that spelling; verify against the pinned nightly before committing) in `Justfile` / local `.cargo/config.toml` to accelerate edit-check-boot cycles.
- **`arbitrary_self_types` & `derive_coerce_pointee`**: Use smart-pointer receivers (`self: Arc<Self>`, `self: Pin<&mut Self>`) and `#[derive(CoercePointee)]` on kernel refcounted/pinned device & VFS handles so trait objects (`Arc<dyn BlockDevice>`, `Arc<dyn Inode>`) coerce cleanly without boilerplate.
- **`asm_goto`**: Prefer `asm!` with `label { ... }` jumps over manual sentinel flags when implementing `.exception_fixups` user-access stubs or static-key jump labels.

## 6. Prudent Formal Verification (Kani + Miri)

Reserve formal verification for high-consequence, bounded unsafe invariants rather than whole-kernel proofs:
- **Kani (`#[kani::proof]`) + matching `#[cfg(test)]` host twins**: Write bounded proofs alongside deterministic unit-test twins for:
  - 4-level canonical VA bounds, non-canonical hole-crossing rejection, CoW PTE bit round-trips, and `PAT` `WC`/`UC` PTE encoding.
  - Physical buddy allocator split/coalesce alignment and reservation non-overlap.
  - Untrusted filesystem parsers (SquashFS/ext4 superblock & inode bounds, overflow panic-freedom on arbitrary byte slices).
  - Lock-free SMP synchronization models (for example, Dekker TLB shootdown no-missed-flush / no-ABBA-deadlock state machines).
- **Miri (`cargo +nightly miri test`)**: Run Miri on `libkernel` and `elymalloc-core` host unit tests with `-Zmiri-strict-provenance` / `-Zmiri-tree-borrows` to catch pointer provenance violations, unaligned reads, and aliasing UB before booting on hardware.

## 7. Bare-Metal `x86_64` Linking & Verification Checklist

- **Linker script hygiene** (`src/arch/x86_64/linker.ld` with `ElyLD` or `lld`):
  - Separate VMA and LMA via `AT(ADDR(.section) - KERNEL_VMA_OFFSET)` for higher-half kernels (`0xffffffff80000000` / `-C code-model=kernel`).
  - Explicit `PHDRS` separating `PT_LOAD` segments (`R`, `RX`, `RW`) at page boundaries (`4096`) to enforce W^X and avoid overlapping file/memory segments.
  - Include a `PT_NOTE` segment carrying the Xen PVH `XEN_ELFNOTE_PHYS32_ENTRY` (type `18`) note for direct Firecracker microVM boot without a BIOS/UEFI stage.
- **Verification commands**:
  - Inspect headers and segments: `readelf -lW <kernel.elf>` and `readelf -n <kernel.elf>` (confirm PVH note and W^X `PT_LOAD` flags).
  - Verify `no_std` compilation: `cargo check --no-default-features --target x86_64-unknown-none`.
  - Run host unit tests for arch-independent logic (`cargo test` / `just test-unit`), then boot-test in Firecracker (see the `firecracker-kernel-debug` skill).
