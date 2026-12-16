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
nix run .#curie-redteam -- --race-torture --diff --kernel /path/to/moss
nix run .#curie-chaos-monkey -- --mode zfs-raidz --quiet
```

22 probes enforced against pinned Linux `6.18.67` and `security-ratchet.json` (`known_gaps: []`):
- `uaccess_noncanonical_and_kernel_ptr_efault`, `iovec_count_and_size_overflow_einval`
- `nx_and_guard_page_fault_isolation`, `memfd_seal_write_shrink_enforced`, `shm_tmpfs_zero_fill_no_stale_data`
- `pr_set_dumpable_ptrace_vm_readv_isolation`, `futex_unaligned_uaddr_einval`
- `proc_kallsyms_and_kptr_scrubbing`, `kmsg_syslog_kptr_leak_blocked`, `proc_maps_stat_no_kernel_addr_leak`, `prctl_speculation_ctrl_and_vuln_hygiene`
- `unprivileged_setuid_cap_seccomp_containment`, `seccomp_x32_and_upper_nr_abi_confusion`, `seccomp_monotone_filter_stacking`
- `userns_root_uid_map_and_cross_pid_denied`, `perf_event_syswide_and_cross_pid_denied`, `mount_ns_private_isolation`, `cloexec_execve_fd_leak_prevented`
- `rlimit_nofile_enforced`, `large_fd_dos_bounds_enforced`, `concurrent_double_fetch_toctou_stress`, `kvm_invalid_memslot_and_kptr_uaccess`

## 3. Triage & Time-Travel Diagnosis

- Inspect `/tmp/redteam-repro/{manifest.json,report.json,replay.sh}` via `curie-moss-dev-mcp` (`inspect_repro_bundle`, `triage_security_repro`, `diff_repro_bundles`, `run_cyrene_readiness`).
- Capture `.mosstrace` / `moss-wire` telemetry and inspect with `moss-ttd` (`export-perfetto`, `reverse-watch`) or `curie-qemu-debug --gdb` (`gdb_moss.py`).

## 4. Regression Lock-In

- Add a Verus proof, Kani harness, Loom DPOR test, or `proptest` property covering the fixed invariant.
- Update `packages/curie-sandbox/security-ratchet.json` monotonically with `--update-ratchet` once verified on Moss.
