---
name: firecracker-kernel-debug
description: Sub-second Firecracker x86_64 kernel microVM edit-build-boot-assert loops, space-conserving ZFS CoW + read-only SquashFS workflows, QEMU --gdb fallback debugging, and OVMF + swtpm UEFI serial/GDB triage.
---

# Firecracker and OVMF Kernel Debug Loops

Use this skill to run sub-second `x86_64` kernel or Nix-closure test loops in Firecracker, manage space-conserving ZFS CoW workspaces and read-only `/nix/store` SquashFS images, fall back cleanly to QEMU `--gdb` when source-level stepping is needed, and triage boot failures.

## 1. Two-Tier Execution Model

Choose the fastest tier that answers your question:

| Tier | Runtime | Typical Latency | Best For |
| --- | --- | --- | --- |
| **Tier 0** | Host `cargo test` / Python unit tests / `nix-instantiate --parse` | 0.5–10 s | Pure logic, page-table math, parsers, ZFS plan safety, config generation |
| **Tier 1a** | **Firecracker** (`curie-firecracker`) | **< 1–3 s** | Direct PVH `vmlinux` kernel boot, serial assertions, `no_std`/allocator integration tests, Nix-closure smoke tests |
| **Tier 1b** | **QEMU `--gdb`** (`curie-firecracker --gdb`) | 2–5 s | Interactive GDB/LLDB stepping, hardware breakpoints, page-table inspection (`info mem`, `info tlb`), early-boot triple-fault diagnosis |
| **Tier 1c** | **QEMU + OVMF + `swtpm`** | 3–10 s | UEFI bootloader (`sprout`), Secure Boot PK/KEK/db enforcement, UKI tamper rejection, TPM2 PCR verification |
| **Tier 2** | Full NixOS QEMU VM | 60–300 s | Systemd multi-user boot, ZFS module loading, desktop/Wayland login (run only after Tier 0 & Tier 1 pass) |

## 2. Sub-Second Firecracker Loop

Firecracker boots an uncompressed `vmlinux` ELF (or a bare-metal PVH ELF with `XEN_ELFNOTE_PHYS32_ENTRY`) directly on `/dev/kvm` with no BIOS/UEFI overhead.

### Core runner contract (`curie-firecracker`)
- **Serial capture**: Always enable `console=ttyS0 reboot=k panic=1 pci=off` on the kernel command line and tee serial output to a log file (`--log <file>`) so panics, register dumps, and test output survive exits.
- **Deterministic exit sentinel**: Guest init emits `<SENTINEL><exit_code>` (default `CURIE_FC_EXIT=0`) and triggers `reboot -f` (or keyboard controller reset `0xFE` to port `0x64` / triple fault under `reboot=k`), causing Firecracker to exit cleanly.
- **Exit code semantics**:
  - `0..123`: Parsed guest sentinel exit code.
  - `124`: Timeout or missing sentinel (kernel hang, panic, or triple fault before sentinel).
  - `125`: Host preflight error (for example, `/dev/kvm` missing or not read/writable).
- **Hard timeout**: Always pass `--timeout <seconds>` (for example, `30` for bare-metal kernel boot tests) so a hung kernel is terminated cleanly by process group (`SIGTERM` followed by `SIGKILL`).

### Example invocations

```bash
# 1. Boot the default Nix-closure SquashFS smoke microVM (< 2s)
nix run .#curie-firecracker -- --timeout 30 --log /tmp/fc-smoke.log

# 2. Boot a custom bare-metal x86_64 PVH kernel ELF (e.g. moss-kernel)
nix run .#curie-firecracker -- \
  --kernel /path/to/moss-kernel.elf \
  --no-initrd \
  --no-rootfs \
  --boot-args "console=ttyS0 reboot=k panic=1" \
  --sentinel "MOSS_EXIT=" \
  --timeout 15 \
  --log /tmp/moss-fc.log
```

## 3. Space-Conserving Storage: ZFS CoW + Read-Only `/nix/store` SquashFS

Avoid duplicating multi-gigabyte Nix stores or Rust build trees across agent sandboxes or CI runs:
- **Read-only `/nix/store` SquashFS**: Build one zstd-compressed SquashFS image containing only the exact Nix closure of the test suite (`mkStoreSquashfs`). Attach it to every concurrent Firecracker microVM with `is_read_only: true`. Inside the guest, busybox init loads `virtio_ring`, `virtio`, `virtio_mmio` (forwarding `virtio_mmio.device=...` from `/proc/cmdline`), `virtio_blk`, and `squashfs`, mounts `/dev/vda` read-only at `/nix/store`, and mounts a RAM `tmpfs` at `/tmp`.
- **ZFS CoW clones for writable workspaces (`curie-zfs-sandbox`)**:
  - Maintain one base dataset under `agents/coda/curie/base` (`compression=zstd`, `atime=off`).
  - Fork per-run workspaces in milliseconds with zero initial disk copy via `curie-zfs-sandbox clone --run-id <id> --quota 16G`.
  - Destroy finished runs with `curie-zfs-sandbox destroy --run-id <id>` or prune stale runs with `curie-zfs-sandbox gc --max-age-hours 24`.
  - Always test mutations first with `--dry-run` and never target datasets outside the dedicated sandbox root.

## 4. Automatic Symbolization & Falling Back to QEMU `--gdb` / `curie-qemu-debug`

### Automatic panic/backtrace symbolization
Pass `--symbolize` to `curie-firecracker` (also enabled automatically on non-zero exits when the kernel ELF carries debug symbols) to resolve kernel addresses (`0xffffffff80...`) via `llvm-symbolizer` / `addr2line` directly onto stderr and into the captured serial log. Standalone logs can be symbolized offline via `curie-symbolize --kernel <kernel.elf> <serial.log>`.

### QEMU `--gdb` fallback and `curie-qemu-debug` PCIe/hardware harness
Firecracker deliberately omits a GDB stub, PCIe ECAM, NVMe, USB xHCI, and `virtio-gpu`. Use:
- `curie-firecracker --gdb` for the exact same kernel/initrd/SquashFS image under QEMU `q35` with `-gdb tcp:127.0.0.1:1234 -S`.
- `curie-qemu-debug` (`nix run .#curie-qemu-debug`) when bringing up PCIe drivers (NVMe, `virtio-gpu-pci`, `qemu-xhci`, dual-disk `virtio-blk`) with the `gdb_moss.py` GDB extension pre-wired (`moss-cpu`, `moss-walk <va>`, `moss-fault`, `moss-bt`, `moss-heap`).
- Pair with fast nightly frontend builds (`-Zunstable-options --jobs-frontend <N>`) and Miri/Kani unit-test loops (`cargo +nightly miri test`, `cargo kani`) to shorten edit-check-debug cycles. See the `moss-kernel-debugging` skill for the complete triage playbook.

```bash
# Terminal 1: Start QEMU halted at reset vector, listening on 127.0.0.1:1234
nix run .#curie-firecracker -- \
  --kernel /path/to/kernel.elf \
  --no-initrd --no-rootfs \
  --gdb --gdb-port 1234

# Hardware/driver bring-up with PCIe NVMe + virtio-gpu + GDB helper instructions
nix run .#curie-qemu-debug -- \
  --kernel /path/to/moss.elf \
  --nvme-size 64M --virtio-gpu --xhci \
  --gdb-port 1234
```

```gdb
# Terminal 2: Attach GDB / rust-gdb
file /path/to/kernel.elf
set architecture i386:x86-64
target remote 127.0.0.1:1234

# Use hardware breakpoints before paging/higher-half relocations settle
hbreak _start
hbreak kmain
continue

# Inspect CPU state and stack on trap/fault
info registers
x/16gx $rsp
disassemble $rip-16,+48
```

Useful QEMU monitor commands (press `Ctrl-A c` when using `-serial mon:stdio`):
- `info registers` — full CR0/CR3/CR4/EFER, GDT/IDT bases, and segment descriptors.
- `info mem` / `info tlb` — verify active virtual-to-physical page mappings and W^X permissions.
- `info mtree` — inspect physical memory and MMIO regions.

## 5. OVMF + `swtpm` UEFI Debug Loop

When debugging UEFI bootloaders (`sprout`) under QEMU + OVMF:
- Take QEMU and firmware from `nix develop` in the `sprout` or `moss-kernel` checkout: `qemu-system-*` comes from `PATH` and Secure Boot OVMF from `OVMF_CODE_PATH`/`OVMF_VARS_PATH`. Never search `/nix/store` for them.
- Capture firmware debug messages separately from guest serial with `-debugcon file:/tmp/ovmf-debug.log -global isa-debugcon.iobase=0x402`.
- Locate the loaded image base in `ovmf-debug.log` (`Loading driver at 0x000... EntryPoint=0x000...`) and load symbols in GDB via `add-symbol-file target/x86_64-unknown-uefi/debug/boot.pdb <text_vma>` or ELF `.debug` sibling.
- Always pass `-no-reboot` in CI runs so a triple fault exits immediately instead of looping until timeout.
- Inspect `swtpm` logs alongside OVMF debugcon if `EFI_TCG2_PROTOCOL` is missing or PCR extension fails.

## 6. Rapid Failure Triage

| Symptom | Likely Cause | Action |
| --- | --- | --- |
| Exit `125` immediately | `/dev/kvm` absent or permission denied | Verify `ls -l /dev/kvm` and `kvm` group membership; use `--gdb --no-kvm` only for functional debugging |
| Exit `124` with empty serial log | Early boot crash before UART init, wrong entry ABI, or missing PVH note | Check `readelf -n <kernel>` for `XEN_ELFNOTE_PHYS32_ENTRY`; re-run with `--gdb --no-kvm` and `-d int,cpu_reset` |
| Guest prints `insmod ... failed` (`rc=120`) | Module load order or `.ko` compression mismatch | Ensure `virtio_ring` -> `virtio` -> `virtio_mmio` -> `virtio_blk` -> `squashfs` order and decompress `.ko.xz`/`.ko.zst` in initrd |
| `/dev/vda` never appears (`rc=121`) | `virtio_mmio.device=` not passed to `virtio_mmio.ko` | Confirm init parses `virtio_mmio.device=*` from `/proc/cmdline` and passes `device=...` arguments to `insmod` |
| Firecracker hangs after guest finishes | `reboot -f` did not trigger `reboot=k` | Ensure `reboot=k` is in `boot_args` and guest falls back to `poweroff -f` / i8042 reset |
