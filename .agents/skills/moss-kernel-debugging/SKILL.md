---
name: moss-kernel-debugging
description: End-to-end debugging playbook for moss-kernel covering Firecracker auto-symbolized panic/fault triage, QEMU q35 PCIe/NVMe/virtio-gpu GDB sessions with gdb_moss.py, GSBASE/CR3/ElyMalloc inspection, and Kani/Miri verification loops.
---

# Moss Kernel Debugging Playbook

Use this skill when diagnosing panics, page faults (`#PF`), general protection faults (`#GP`), double faults (`#DF`), SMP deadlocks, userspace syscall bugs, or hardware driver issues in `moss-kernel`.

## 1. Fast Edit-Build-Debug Hierarchy

1. **Host logic & UB first (< 10 s)**:
   - Run `cargo test -p libkernel` (including Kani-twin unit tests) and `cargo +nightly miri test -p libkernel` (strict provenance / Tree Borrows) before booting a VM.
   - Use `-Zunstable-options --jobs-frontend <N>` on nightly for fast incremental kernel checks.
2. **Firecracker sub-second loop with auto-symbolization (< 1 s)**:
   - Run `curie-firecracker --kernel <moss.elf> --symbolize` (or `moss-nixos-runner --kernel <moss.elf>`).
   - On non-zero exits, `curie-firecracker` resolves captured kernel hex addresses (`0xffffffff80...`) via `llvm-symbolizer` / `addr2line`, printing function names, inline frames, and `file:line` locations directly to stderr and the serial log.
   - Re-symbolize any saved serial log offline with:
     ```bash
     nix run .#curie-symbolize -- --kernel /path/to/moss.elf /tmp/serial.log
     ```
3. **QEMU `q35` + GDB interactive debugging (`curie-qemu-debug`)**:
   - Switch to `curie-qemu-debug` whenever you need source-level breakpoints, `info registers`/`info mem`, or PCIe/NVMe/`virtio-gpu`/xHCI devices that Firecracker does not emulate:
     ```bash
     # Terminal 1: Launch QEMU q35 halted at reset (-S) with NVMe + virtio-gpu
     nix run .#curie-qemu-debug -- \
       --kernel /path/to/moss.elf \
       --rw-rootfs /path/to/rootfs.ext4 \
       --ro-drive /path/to/store.squashfs \
       --nvme-size 64M --virtio-gpu --xhci \
       --gdb-port 1234

     # Terminal 2: Attach GDB with Moss Python helpers loaded
     gdb -ex "file /path/to/moss.elf" \
         -ex "source packages/curie-sandbox/gdb_moss.py" \
         -ex "target remote 127.0.0.1:1234"
     ```
   - Pass `--no-kvm` when stepping across early PVH 32-bit -> 64-bit paging transitions or inspecting triple faults with `--trace-interrupts` (`-d int,cpu_reset`).

## 2. Inspecting Moss State in GDB (`gdb_moss.py`)

`packages/curie-sandbox/gdb_moss.py` registers Moss-aware commands inside GDB:

| Command | What It Inspects |
| --- | --- |
| `moss-cpu` | Prints `RIP`, `RSP`, `RBP`, `CR0`/`CR2`/`CR3`/`CR4`, `EFER`, `GS_BASE`, `KERNEL_GS_BASE`, and `CpuLocal` per-CPU fields (`cpu_id`, `kernel_rsp`, `tlb_req`, `tlb_ack`) |
| `moss-walk <va>` | Walks the 4-level x86_64 page tables rooted at `$cr3` (4 KiB / 2 MiB / 1 GiB), verifying canonical VA bounds and decoding `P`, `RW`, `US`, `PWT`, `PCD`, `PAT`, `COW(bit9)`, and `NX` |
| `moss-fault [err_code]` | Decodes an x86_64 `#PF` error code (`P`, `W`, `U`, `RSVD`, `I`, `PK`) alongside `$cr2` and runs `moss-walk $cr2` |
| `moss-bt [max_frames]` | Walks the `-C force-frame-pointers=yes` `$rbp` chain safely (guarding against non-canonical or cyclic frames) and resolves each return address via `info symbol` |
| `moss-heap` | Summarizes `ElyMalloc` global/per-CPU heap state when debug symbols are present |

Useful native GDB/QEMU commands alongside `gdb_moss.py`:
- `hbreak kmain` / `hbreak page_fault_handler` (use hardware breakpoints before higher-half relocation settles).
- `thread apply all bt` (inspect all 4 vCPUs during an SMP hang or lock inversion!).
- QEMU monitor (`Ctrl-A c`): `info registers`, `info mem`, `info tlb`, `info pci`, `info mtree`.

## 3. Systematic Triage Playbook

### Page Faults (`#PF`, vector 14)
1. Check `CR2` and error code bits:
   - `U=1, P=0`: user demand fault or invalid user pointer (verify VMA coverage and `USER_VA_LIMIT < 0x0000_8000_0000_0000`).
   - `U=1, P=1, W=1`: Copy-on-Write (`COW`, PTE bit 9) fault or write to read-only VMA; check `moss-walk $cr2` for `COW` and `RW`.
   - `U=0` with `RIP` inside `__x86_64_copy_{from,to}_user`: expected fault-catching `uaccess`; verify `.exception_fixups` entry covers `RIP`.
   - `U=0` with `CR2` near `RSP`: kernel stack overflow (verify per-CPU stack size and guard page).
   - `I=1` (instruction fetch) with `NX=1` or non-canonical `RIP`: corrupted return address, missing `USER_CS`/`SYSRET` canonical check, or missing executable flag on `SIGTRAMP_VA` / VMA.

### SMP Hangs, Deadlocks, and Stale TLBs
1. Attach GDB (`thread apply all info registers` + `moss-bt` on every vCPU) or pass `--debug-faults` / `--trace-syscalls` on kernel cmdline.
2. Check for lock-order inversions (`SpinLockIrq` vs `fs.namespace` -> `inode`, or spinning with `IF=0` waiting on another CPU that is also `IF=0`).
3. Inspect `CpuLocal` (`tlb_req`, `tlb_ack`, `in_kernel`) via `moss-cpu` if a cross-CPU TLB shootdown stalls or a thread sees stale pre-CoW heap memory.

### Allocator Corruption (`ElyMalloc` `MI_SECURE`)
- `0xDE` repeated bytes in a crashing pointer or struct indicate a **use-after-free** caught by `ElyMalloc` slack poisoning.
- Canary/delta mismatch abort indicates a **buffer overflow** or invalid `free` size/pointer; symbolize the abort backtrace with `curie-symbolize` and reproduce under host `cargo +nightly miri test` or Kani if in pure Rust logic.

### Silent Triple Fault / Empty Serial Log (`exit 124`)
1. Run `readelf -lWn <moss.elf>` to verify `PT_LOAD` W^X alignment and `PT_NOTE` (`XEN_ELFNOTE_PHYS32_ENTRY`).
2. Re-run under `curie-qemu-debug --no-kvm --no-wait --trace-interrupts --trace-log /tmp/qemu-int.log` to capture the exact faulting exception vector, `CR2`, and `RIP` immediately before CPU reset.

## 4. Kani and Miri Debugging Loop

When a Kani proof (`cargo kani --harness <name>`) or Miri test fails:
1. Read the concrete counterexample values printed by Kani (or the Stacked/Tree Borrows tag in Miri's diagnostic).
2. Add a minimal deterministic `#[test]` reproducing the exact counterexample input in the matching `#[cfg(test)]` twin so `just ci-tier0` catches regressions in milliseconds forever.
3. Fix the root invariant (arithmetic overflow, alignment mask, lock/state transition, or pointer provenance) rather than loosening the proof bound.
