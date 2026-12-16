---
name: moss-perf-profiling
description: Differential Linux-vs-Moss performance benchmarking (curie-perf-bench), RT latency & fault-policy profiling (curie-rt-bench), and AMD Zen 5 PMU/IBS/PerfRingBuf workflows (libkernel-perf).
---

# Moss Performance Profiling & Regression Ratchet

## 1. Differential Benchmark Suite (`.#curie-perf-bench`)

Compare Firecracker Linux `6.18.67` vs Moss on `boot_to_pid1_ms`, `getpid_ns`, `pipe_ctx_switch_us`, `fork_exec_us`, `mmap_pagefault_us`, `tmpfs_io_mb_s`, `fsync_us`, `cyclictest` (`p50`/`p99`/`p999`), `segv_checkpoint`, and live `telemetry` (`/proc/moss_trace` `MOSSTRC1`, `/proc/moss_wire`, `SYS_perf_event_open`):

```sh
nix run .#curie-perf-bench -- --diff --kernel /path/to/moss --archive-always
nix run .#curie-perf-bench -- --diff-reports /tmp/base/perf-report.json /tmp/cand/perf-report.json
```

- Fails closed on any guest syscall error (`CURIE_FC_EXIT=1`), missing metric, or regression beyond `--tolerance` (default `3.0`) against `packages/curie-sandbox/perf-ratchet.json`.
- Advance the baseline intentionally with `--update-ratchet packages/curie-sandbox/perf-ratchet.json`.

## 2. RT Jitter & Fault-Policy Probes (`.#curie-rt-bench`)

```sh
nix run .#curie-rt-bench -- --kernel /path/to/moss --require-pi --require-deadline
nix run .#curie-rt-bench -- --kernel /path/to/moss --segv-recovery --cpu-features --fault-policy
```

## 3. Unified Dashboard (`.#curie-cyrene-readiness`) & `curie-moss-dev-mcp`

```sh
nix run .#curie-cyrene-readiness -- --cyrene-m10-gate --kernel /path/to/moss --markdown-summary /tmp/readiness.md
```

- Query/compare performance and readiness via `curie-moss-dev-mcp` (`run_perf_bench`, `inspect_perf_report`, `diff_perf_reports`, `run_cyrene_readiness`, `inspect_mosstrace`, `run_abi_oracle`, `run_distro_matrix`, `run_qemu_debug_probe`, `verify_zfs_image`, `run_zfs_redteam_audit`, `inspect_repro_bundle`, `run_redteam_suite`, `triage_security_repro`, `audit_unsafe_tcb`, `diff_repro_bundles`).

## 4. `libkernel-perf` Hardware PMU / IBS & `/proc/moss_perf`

- AMD Zen 5 `PerfMonV2` global MSRs: `0xC000_0300` (`Status`) and `0xC000_0301` (`Ctl`); `CPUID.8000_0022H` `EBX` (`[3:0]` core PMC, `[9:4]` LBR, `[15:10]` DF, `[21:16]` UMC).
- Lock-free SPSC `PerfRingBuf<N>` (`PERF_ATTR_SIZE_VER5 = 112`) and `O(1)` log2-bucket `LatencyHist` (`p50`/`p95`/`p99`/`p99.9`/`max`) exposed via `/proc/moss_perf`, `/proc/moss_trace`, and `/proc/moss_wire` (`moss-ttd export-perfetto`).
