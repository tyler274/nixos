# Curie Sandbox & Layered CI Architecture (TYL-139, TYL-140, TYL-142, TYL-143)

This document describes the space-conserving sandbox storage, sub-second Firecracker kernel microVM runner, reusable Rust 2024+ agent skills, and layered CI gates introduced for Curie (`P-TYL-15`).

## 1. Space-Conserving Storage (`TYL-139`)

Two complementary mechanisms eliminate disk duplication across concurrent agent runs and CI jobs:

1. **ZFS CoW Clones (`packages/curie-sandbox/zfs_cow_sandbox.py`, `nix run .#curie-zfs-sandbox`)**
   - Uses a dedicated subtree on Cyrene's `agents` pool (`agents/coda/curie/{base,runs}`), leaving `rpool` and protected Coda datasets (`agents/coda/{src,build,ci,host}`) untouched.
   - Clones fork from `@curie-*` snapshots of `agents/coda/curie/base` in milliseconds with zero initial extra space, zstd compression, `atime=off`, mandatory per-clone `quota`/`refquota` (default `16G`), and `curie:sandbox=true` ownership markers.
   - `destroy` and `gc` fail closed unless a target is a direct child under `<root>/runs/<run-id>` carrying `curie:sandbox=true`. Always preview changes with `--dry-run`.

2. **Shared Read-Only `/nix/store` SquashFS (`packages/curie-sandbox/squashfs-store.nix`)**
   - `mkStoreSquashfs` builds a single zstd-compressed, read-only SquashFS image containing only the Nix closure of `storeContents`.
   - Any number of concurrent Firecracker microVMs mount the same immutable image read-only at `/nix/store` while writing ephemeral runtime artifacts to RAM `tmpfs` (`/tmp`) or an optional per-run ZFS CoW scratch disk (`/dev/vdb`).

## 2. Sub-Second Firecracker MicroVM Runner (`TYL-140`)

`packages/curie-sandbox/curie_firecracker.py` (`nix run .#curie-firecracker`) provides:

- **Direct Linux + SquashFS mode**: boots `vmlinux` + minimal busybox/`virtio_mmio` initrd + read-only `/nix/store` SquashFS, executes `--suite <name>` or `--cmd "<shell>"` (base64-encoded on `/proc/cmdline`), streams serial to stdout and `--log`, verifies `<sentinel><rc>` (default `CURIE_FC_EXIT=`), and exits cleanly via `reboot=k`.
- **Direct bare-metal / PVH kernel mode**: `--kernel <elf> --no-initrd --no-rootfs` boots custom x86_64 kernels (such as `moss-kernel`) directly on Firecracker KVM. For dual-disk kernels needing writable ext4 `vda` + read-only SquashFS `vdb`, pass `--rw-rootfs <ext4> --ro-drive <squashfs>`.
- **Moss NixOS `x86_64` guest images (`TYL-162`, `packages/curie-sandbox/moss-nixos-guest.nix`)**:
  - `.#moss-nixos-squashfs`: uncompressed SquashFS 4.0 (`/nix/store` closure with dynamically linked NixOS glibc `bash`, `coreutils`, `gnugrep`, `elymalloc`, and `ElyLD`-linked `moss-elyld-probe`).
  - `.#moss-nixos-rootfs` / `.#moss-nixos-rootfs-combined`: ext4 rootfs with `/sbin/init` running the glibc + `ElyLD` + `ElyMalloc` `LD_PRELOAD` smoke suite (`MOSS_NIXOS_SMOKE_PASS`).
  - `.#moss-nixos-runner`: runs `curie-firecracker` with `--rw-rootfs` + `--ro-drive` against a `moss-kernel` ELF.
- **Moss NixOS `systemd` (PID 1) guest harness (`TYL-163`, `packages/curie-sandbox/moss-nixos-systemd.nix`)**:
  - `.#moss-nixos-systemd-squashfs`: uncompressed SquashFS 4.0 (`/nix/store` closure with `systemdMinimal`, glibc, `bash`, `coreutils`, `gnugrep`, `util-linux`, `elymalloc`, and `moss-elyld-probe`).
  - `.#moss-nixos-systemd-rootfs`: minimal ext4 rootfs with declarative `moss-smoke.target` / `moss-stage2-smoke.service`, `/sbin/stage1-init` (`MOSS_SYSTEMD_STAGE1_OK` -> `exec systemd`), and `/sbin/init` -> `systemd`.
  - `.#moss-nixos-systemd-runner`: boots Moss (`--kernel <moss.elf>`) or the Linux reference oracle (`--linux-oracle`), asserting `MOSS_NIXOS_SYSTEMD_PASS` and `CURIE_FC_EXIT=0`.
- **QEMU `q35` PCIe/NVMe/`virtio-gpu`/IOMMU Moss smoke harnesses (`M6.4a`/`M6.4c`/`RT-M4`, `curie-qemu-debug --moss-pcie-test` & `--moss-nvme-gpu-test`)**:
  - `--moss-pcie-test` launches QEMU `q35` with PCIe root ports, ephemeral 64M NVMe (`nvme`), `virtio-gpu-pci`, and `qemu-xhci` (`--pcie-smoke` boot arg) with automated serial capture, sentinel exit codes, hard timeout, and auto-symbolization (or add `--gdb` to attach `gdb_moss.py`).
  - `--moss-nvme-gpu-test` adds `q35,kernel-irqchip=split` + `amd-iommu,intremap=on,device-iotlb=on` (overridable via `--iommu intel|none`) and `--nvme-gpu-smoke` boot arg for NVMe + `virtio-gpu-pci` + AMD-Vi IOMMU bring-up.
  - `--gpu-input-oracle` (alias `--moss-drm-uinput-test`) attaches `virtio-gpu-pci` and runs `curie-gpu-input-oracle-guest` under `--linux-oracle` (Linux 6.18.67) or `--kernel <moss.elf>` (`M6.4c`/`M6.4d`): probes `/dev/dri/card0` (`DRM_IOCTL_VERSION`, `DRM_IOCTL_GET_CAP`, `DRM_IOCTL_MODE_GETRESOURCES`, `CREATE_DUMB` -> `MAP_DUMB` -> `mmap` pixel write -> `DESTROY_DUMB`) and `/dev/uinput` + `/dev/input/event*` (`UI_SET_EVBIT`/`UI_SET_KEYBIT`/`UI_DEV_CREATE`, `KEY_A` emit + `evdev` readback).
  - `--moss-zfs-boot-test` (`ZFS-M3b`) attaches `--zfs-disk` (or generates `plain.img` via `curie-zfs-oracle`) on `--zfs-bus {virtio,nvme}`, stages `curie-zfs-boot-moss-rootfs.ext4`, and appends `--automount=/zfs,zfs` for live QEMU ZFS mount verification.
- **Unified Cyrene Readiness Dashboard (`.#curie-cyrene-readiness`, `packages/curie-sandbox/cyrene-readiness.nix`)**:
  - Aggregates `.#curie-abi-oracle` (60-case), `--capability-sandbox` (4-case), `.#curie-distro-oracle --distro-matrix all`, `.#curie-rt-bench` (`pi`/`dl`, `--segv-recovery`, `--cpu-features`), and optional `--include-zfs-boot` / `--include-gpu-input` QEMU hardware/storage suites into one structured JSON score report (`--linux-oracle` or `--kernel <moss.elf>`).
- **Firecracker Real-Time & Fault-Recovery Oracle Harness (`P-TYL-17`, `.#curie-rt-bench`, `packages/curie-sandbox/rt-bench.nix`)**:
  - Runs `curie-rt-bench-guest` (`CLOCK_MONOTONIC` `cyclictest` wakeup jitter, `PTHREAD_PRIO_INHERIT` bounded priority-inversion mutex test, and `SCHED_DEADLINE` `SYS_sched_setattr` EDF periodic task) inside Firecracker KVM against either the pinned Linux 6.18.67 `--linux-oracle` baseline or a Moss `--kernel <elf>`, emitting structured JSON and enforcing optional `--max-p99-us`, `--max-jitter-us`, `--require-pi`, and `--require-deadline` gates.
  - Passing `--segv-recovery` (`RT-M6`) runs the 4-case opt-in memory-fault recovery oracle: fail-closed default `SIGSEGV`, `SA_SIGINFO | SA_ONSTACK` + `sigaltstack(2)` (`PROT_NONE` guard-page `mprotect` retry, Wine/Proton-style `ucontext_t` `REG_RIP` mutation, deep stack-overflow altstack recovery), signal-free `userfaultfd(2)` (`UFFD_USER_MODE_ONLY`, `UFFDIO_COPY` + `UFFDIO_ZEROPAGE`), and anti-livelock bounded fault-budget escalation.
  - Passing `--cpu-features` (`M6.5`) probes x86_64/Zen 5 CPUID (`TSC`/`ARAT`/`TSC-Deadline`, `XSAVE`/`XCR0`, `AVX2`/`AVX-512F`/`VAES`/`VPCLMULQDQ`/`SHA-NI`, `CLZERO`/`ERMS`/`FSRM`/`RDRAND`/`RDSEED`/`PKU`) and runs live gated hardware parity + `SIGUSR1` YMM/ZMM `XSAVE`/`XRSTOR` preservation checks (`--require-avx512`, `--require-xsave`, `--require-arat`, `--require-clzero`).
  - Passing `--fault-policy` (`RT-M6.4`) and `--pku-probe` (`RT-M6.3`) probe `prctl(PR_MOSS_SET_FAULT_POLICY)` and `pkey_alloc`/`RDPKRU`/`WRPKRU` with graceful `skip` (`supported=false`) on Linux oracle kernels lacking Moss's `prctl` or host PKU.
- **Differential Userspace ABI Oracle (`M7.1`–`M7.4`, `.#curie-abi-oracle`, `packages/curie-sandbox/abi-oracle.nix`)**:
  - Compiles a 100% static musl x86_64 60-case POSIX/Linux ABI conformance battery (`abi_oracle_guest.c`: `mmap`/`mprotect`/`MAP_FIXED`/`PROT_NONE`/JIT `RW->PROT_NONE->RW->RX`/`SIGBUS` beyond EOF/`memfd_create` seals (`F_SEAL_WRITE`/`F_SEAL_GROW`/`F_SEAL_SHRINK`/`F_SEAL_SEAL` enforcement) + cross-process `MAP_SHARED` coherency/`mremap`/`madvise(MADV_DONTNEED)`, `pipe2`/`epoll`/`epoll_pwait2`/`ppoll`/`eventfd`/`eventfd2(EFD_SEMAPHORE)`/`timerfd` oneshot+periodic/`itimer(ITIMER_REAL)`/`signalfd4` nonblock+mask/`tgkill`->`signalfd`/`socketpair` (`SOCK_STREAM` + `SOCK_SEQPACKET` multi-fd `SCM_RIGHTS`), `fork`/`execve`/`O_CLOEXEC`/`wait4`/`clone`+TLS `fs_base` isolation+`CLONE_CHILD_CLEARTID` futex join/`futex` wait/wake+bitset+`FUTEX_CLOCK_REALTIME`+`futex_waitv`/`set_robust_list`+`rseq`/`pidfd_open`/`pidfd_send_signal`/`prctl`/`rlimit`/`unshare(CLONE_NEWUSER|CLONE_NEWNS|CLONE_NEWUTS)`/`seccomp(SECCOMP_SET_MODE_FILTER)`, `sigaction`/`sigaltstack`/`rt_sigreturn`/default `SIGSEGV`, `O_EXCL` `EEXIST`/`O_APPEND`/`O_TRUNC`/`umask`/`chmod`/`fchmod`/`dup3`/`flock`/`preadv`/`pwritev`/`stat`/`statx`/`copy_file_range`/`inotify_init1`+`inotify_add_watch`/`truncate`+`ftruncate` zero-fill/`link`/`unlink`/`rename` cross-dir overwrite+`ENOTEMPTY`/`symlink`/`ENAMETOOLONG`/`ELOOP`/`readdir`, `clock_getres`, `getrandom`, and `x86-64-v4` `AVX-512F` userspace smoke) that runs identically inside both `--linux-oracle` (Linux 6.18.67) and a Moss `--kernel <moss.elf>` ext4 rootfs (`/sbin/init`).
  - `--diff --kernel <moss.elf>` compares Linux vs Moss case-by-case against `packages/curie-sandbox/oracle-ratchet.json` (`51/60` Moss baseline against `60/60` Linux 6.18.67) and hard-fails on any regression of a previously passing test (`--update-ratchet` advances the ratchet monotonically).
  - `--capability-sandbox` (`M8.1`/`M8.2` Verus & `bhyve`-style containment oracle) runs the 4-case capability/KVM/Landlock suite: `seccomp(SECCOMP_SET_MODE_FILTER)` strict allowlist + `SECCOMP_RET_KILL_PROCESS`, `Landlock` monotonic capability drop (`EACCES`), `/dev/kvm` VMM readiness (`KVM_GET_API_VERSION == 12`, `KVM_CREATE_VM`, `KVM_CHECK_EXTENSION`, skipping cleanly in nested L1 Firecracker), and `close_range` + `O_CLOEXEC` exec hygiene.
- **Multi-Distro Firecracker Boot & Runtime Oracle (`M7.3`/`M7.4`, `.#curie-distro-oracle`, `packages/curie-sandbox/distro-oracle.nix`)**:
  - Stages arbitrary unpacked OCI/distro rootfs directories or tarballs (Debian, Ubuntu, Fedora, Bazzite, CachyOS, NixOS — or the built-in zero-network `--sample` pure-Nix glibc+coreutils rootfs) unprivileged into an ext4 disk, boots on Firecracker KVM (`--linux-oracle` or `--kernel <moss.elf>`), and emits structured JSON reporting `/etc/os-release`, dynamic linker, writable `/tmp`, detected package managers, and optional `--cmd` execution.
  - `--distro-matrix {debian,fedora,bazzite,cachyos,all}` (with optional `--diff --kernel <moss.elf>`) runs zero-network synthetic distro profile fixtures via the dynamically linked `curie-distro-profile-probe` binary: Debian (`dpkg` atomic `fsync`+`rename` DB + `ld-linux` + AppArmor fallback), Fedora (`rpm` `flock`+`mmap` DB + SELinux permissive ABI), Bazzite (`overlayfs` RO/RW layout + `unshare(NEWUSER|NEWNS)`/`MS_BIND` + `futex_waitv` gaming smoke), and CachyOS `x86-64-v4` (dynamically linked glibc `AVX-512F` + `XSAVE` across `SIGUSR1` + scheduler context switches).
- **Firecracker OpenZFS ZTS Oracle (`P-TYL-16`, `.#curie-zfs-oracle`, `packages/curie-sandbox/zfs-oracle.nix`)**:
  - Boots a minimal Firecracker Linux microVM carrying OpenZFS (`zfs.ko` + `zpool`/`zfs`/`zdb`) over an unprivileged ext4 exchange disk (`/dev/vdb`) — zero host root required.
  - `generate --out <dir>` (`--suite all|m1|m5b`): creates real loopback OpenZFS pools (`plain`, `compressed` lz4/zstd+sha256/blake3, `encraw` AES-256-GCM raw key, `encpass` AES-256-GCM passphrase, `--suite m5b` 3-disk sparse `raidz1`, plus bit-flip corrupt fixtures) with ZPL POSIX fixtures (hardlinks, relative/absolute symlinks, short & spill SA xattrs on files & directories, an 80-entry Fat-ZAP directory, 3-level nested datasets, diverged snapshots + clones, multi-hole sparse files, and explicit mode/inode/nlink inventories) and emits `manifest.json` + `zdb -lu` / `zdb -e -p /dev -bbcc` / `zpool status` ground truth.
  - `verify <pool.img>` / `verify-image <pool.img>`: imports (`-o readonly=on` for `verify-image`), scrubs (`zpool scrub -w` for `verify`), and runs `zdb -e -p /dev -bbcc` inside real OpenZFS, emitting a structured `verify-report.json`.
- **Deterministic exit codes**: `0..123` (guest sentinel), `124` (timeout, missing sentinel, or unmatched `--expect-pattern`), `125` (missing `/dev/kvm` or hypervisor binary).
- **QEMU `--gdb` fallback & PCIe hardware harness (`curie-qemu-debug`, `gdb_moss.py`, `curie-symbolize`)**:
  - Passing `--gdb` to `curie-firecracker` launches `qemu-system-x86_64` with the same kernel, initrd, SquashFS drive (`virtio_pci`), and boot args (`-S` on `127.0.0.1:1234`).
  - `curie-firecracker` automatically symbolizes higher-half kernel addresses on non-zero exits (or whenever `--symbolize` is passed) via `llvm-symbolizer` / `addr2line`; standalone logs can be symbolized with `nix run .#curie-symbolize -- --kernel <elf> <serial.log>`.
  - `nix run .#curie-qemu-debug` provides a QEMU `q35` PCIe + NVMe (`--nvme-size 64M`) + `virtio-gpu-pci` (`--virtio-gpu`) + `qemu-xhci` (`--xhci`) + `virtio-blk` + `--zfs-disk <img_or_path>` (`--zfs-bus virtio|nvme` secondary OpenZFS pool image attachment for `ZFS-M3b`) + `-s -S` GDB harness pre-wired with `packages/curie-sandbox/gdb_moss.py` (`moss-cpu`, `moss-walk`, `moss-fault`, `moss-bt`, `moss-heap`).

## 3. Layered CI Tiers (`TYL-142`)

`.github/workflows/nix-ci.yml` and `.github/workflows/skillspector.yml` enforce fast feedback before expensive builds:

| Tier | Workflow / Job | Runtime | Requirements | Coverage |
| --- | --- | --- | --- | --- |
| **Tier 0** | `nix-ci.yml` (`syntax`) & `skillspector.yml` (`static-scan`) | < 2 min | Hosted runner, no KVM, no private inputs | All `*.nix` parse checks, Python AST checks, ZFS cleanup & Curie ZFS CoW unit tests, Firecracker config/sentinel/timeout unit tests, agent skill frontmatter validation, NVIDIA SkillSpector static scan |
| **Tier 1** | `nix-ci.yml` (`curie-firecracker-smoke`) | < 5 min (boot < 2 s) | KVM + evaluable flake inputs | Builds `.#curie-firecracker`, boots Firecracker microVM, verifies read-only `/nix/store` SquashFS + `CURIE_FC_EXIT=0`, uploads `serial.log` |
| **Tier 2** | `nix-ci.yml` (`cyrene-evaluation`, `cyrene-kde-login`) | 15–60 min | KVM + evaluable flake inputs | Full NixOS `Cyrene` drvPath evaluation, `agents-pool` storage simulation, full KDE Wayland VM login |

## 4. Reusable Rust 2024+ Agent Skills (`TYL-143`)

Located under `.agents/skills/` and validated on every PR by SkillSpector:

- `.agents/skills/rust-linux-kernel-dev/SKILL.md`: Rust 2024/1.100+ `&raw const`/`&raw mut` provenance, `SyncUnsafeCell`/per-CPU statics, GATs, `const` generics & inline `const` assertions, AFIT/`Pin`/`pin-init`, `Allocator`/`!`/`DropGuard`/`conjure_zst`, nightly `--jobs-frontend`, Rust-for-Linux (`arbitrary_self_types`, `derive_coerce_pointee`, `asm_goto`), `MI_SECURE` `no_std` allocators, and Kani/Miri verification.
- `.agents/skills/rust-uefi-secureboot-dev/SKILL.md`: Dual-target UEFI `no_std` safety, `ExitBootServices` typestate, `MI_SECURE` UEFI allocator + `Allocator`/`DropGuard`, bounded Kani/Miri verification, direct custom-key vs Shim/SBAT, UKI signing, and headless OVMF + `swtpm` PCR/tamper testing.
- `.agents/skills/firecracker-kernel-debug/SKILL.md`: Sub-second Firecracker boot loops, auto-symbolization, ZFS CoW + SquashFS workflows, QEMU `--gdb` / `curie-qemu-debug` fallback, and OVMF serial/GDB triage.
- `.agents/skills/linux-driver-porting-moss/SKILL.md`: Clean-room Linux-to-Moss Rust 2024+ driver porting guide (PCIe ECAM, BAR/PAT `WC`/`UC`, MSI/MSI-X async IRQ-to-waker, DMA `sg_table`, `request_firmware`, `cdev`/`ioctl`/`mmap`/`dma-buf`, NVMe, xHCI/HID/`uinput`, NVIDIA GSP-RM + `nvidia-drm`, and Cyrene's hardware matrix).
- `.agents/skills/moss-kernel-debugging/SKILL.md`: Firecracker + QEMU `q35` GDB debugging playbook, symbolized panic/fault triage, `gdb_moss.py` (`GSBASE`/`CR3`/`ElyMalloc`) inspection, and Kani/Miri debugging loops.
