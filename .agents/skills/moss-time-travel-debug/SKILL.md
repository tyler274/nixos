---
name: moss-time-travel-debug
description: Reproducible failure bundle export (`--repro-bundle`), differential syscall fuzzing (`curie-diff-fuzz`), storage/RT chaos (`curie-chaos-monkey`), and `.mosstrace` / `libkernel-ttd` time-travel debugging workflows for Moss.
---

# Moss Time-Travel & Reproducible Failure Debugging

## 1. Reproducible Failure Bundles (`--repro-bundle`)

Export self-contained `manifest.json`, `report.json`, and executable `replay.sh`:

```sh
nix run .#curie-diff-fuzz -- --diff --shrink --seed 1 --ops 32 \
  --kernel /path/to/moss --repro-bundle /tmp/repro-df

nix run .#curie-chaos-monkey -- --mode storage --target raidz1 --seed 1 \
  --repro-bundle /tmp/repro-cm
```

Pass `--archive-always` to export bundles even on passing runs, and `--only-indices 0,2` to replay shrunk syscall subsets (supported for both Firecracker and `--zfs` QEMU modes).

## 2. Differential ZFS RW VFS Fuzzing (`curie-diff-fuzz --zfs`)

```sh
nix run .#curie-diff-fuzz -- --zfs --diff --seed 1 --ops 24 \
  --kernel /path/to/moss
```

Runs identical seeded VFS/fsync/dir sequences on `/zfs` inside OpenZFS `2.4.5` (`zfs.ko`) and `Moss-ZFS`, diffs `(ret, errno)`, `read_hash`, and `workspace_hash`, and runs `curie-zfs-oracle verify-image` on Moss's mutated `plain.img`.

## 3. `.mosstrace` & `libkernel-ttd` Inspection

- `moss-wire` frames multiplex `Console`, `Telemetry`, `GdbRsp` (reverse `bc`/`bs`/`Z2..Z4`), and `McpRpc` over COBS+CRC32.
- `.mosstrace` records 40-byte `TraceRecord` events (`SchedSwitch`, `DeadlineAdmit`, `PiBoost`, `FaultRecover`, `IrqEnterExit`, `ZioStage`, `BranchCheckpoint`) indexed by `WriteIndex` (`last_mem_write` / `last_reg_write`).
- Inspect bundles or `.mosstrace` headers via `curie-moss-dev-mcp` (`inspect_repro_bundle`, `inspect_mosstrace`) and symbolize panic addresses with `curie-symbolize --kernel <elf> <serial.log>`.
