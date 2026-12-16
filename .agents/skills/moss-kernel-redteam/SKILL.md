---
name: moss-kernel-redteam
description: Authorized purple-team exploit-mitigation verification and regression workflow for Moss inside local Firecracker/QEMU/OVMF sandboxes.
---

# Moss Kernel Red-Team & Purple-Team Playbook (`M7.8`)

Scope: **authorized local Cyrene sandboxes only** (`curie-redteam`, `curie-firecracker`, `curie-qemu-debug`, `sprout` OVMF+`swtpm`). Never run against external targets.

## 1. TCB & Boundary Audit

1. Run `./scripts/tcb-unsafe-audit.sh` in `moss-kernel` to verify pure-safe crates (`#![forbid(unsafe_code)]`) and inspect `unsafe` TCB boundaries (`copy_from_user`, `copy_to_user`, `TUA`, `UserCopyable`, ioctl decoders).
2. Check user-pointer validation, integer overflow in length/offset arithmetic, TOCTOU double-fetch patterns, and capability/namespace boundaries.

## 2. Run `.#curie-redteam` Differential Oracle

```sh
nix run .#curie-redteam -- --diff \
  --kernel /path/to/moss \
  --repro-bundle /tmp/redteam-repro \
  --archive-always
```

Checks enforced against pinned Linux `6.18.67` and `security-ratchet.json`:
- `uaccess_noncanonical_and_kernel_ptr_efault` (non-canonical & higher-half `EFAULT`)
- `nx_and_guard_page_fault_isolation` (W^X / NX execute & `PROT_NONE` guard `SIGSEGV`)
- `pr_set_dumpable_ptrace_vm_readv_isolation` (`PR_SET_DUMPABLE=0` anti-dump)
- `proc_kallsyms_and_kptr_scrubbing` (no unprivileged `0xffffffff...` kptr leaks)
- `unprivileged_setuid_cap_seccomp_containment` (`setuid(0)` `EPERM` + `seccomp` BPF)
- `concurrent_double_fetch_toctou_stress` (concurrent user-buffer mutation race)

## 3. Triage & Time-Travel Diagnosis

- Inspect `/tmp/redteam-repro/{manifest.json,report.json,replay.sh}` via `curie-moss-dev-mcp` (`inspect_repro_bundle`).
- Capture `.mosstrace` / `moss-wire` telemetry and inspect with `moss-ttd` (`export-perfetto`, `reverse-watch`) or `curie-qemu-debug --gdb` (`gdb_moss.py`).

## 4. Regression Lock-In

- Add a Verus proof, Kani harness, Loom DPOR test, or `proptest` property covering the fixed invariant.
- Update `packages/curie-sandbox/security-ratchet.json` monotonically with `--update-ratchet` once verified on Moss.
