#!/usr/bin/env python3
"""QEMU q35 PCIe + NVMe + virtio-gpu + virtio-blk + GDB debug harness for Moss.

Complements Firecracker for hardware/driver bring-up (PCIe ECAM, NVMe, virtio-gpu,
USB xHCI/HID, and interactive GDB sessions with `gdb_moss.py`).
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import Sequence

import symbolize as sym_mod

DEFAULT_BOOT_ARGS = "console=ttyS0 reboot=k panic=1"
DEFAULT_SENTINEL = "CURIE_FC_EXIT="
GPU_INPUT_JSON_PREFIX = "CURIE_GPU_INPUT_ORACLE_JSON="


def parse_size_bytes(spec: str) -> int:
    s = spec.strip().upper()
    mult = 1
    if s.endswith("K"):
        mult, s = 1024, s[:-1]
    elif s.endswith("M"):
        mult, s = 1024 * 1024, s[:-1]
    elif s.endswith("G"):
        mult, s = 1024 * 1024 * 1024, s[:-1]
    val = int(s)
    if val <= 0:
        raise ValueError(f"Size must be positive: {spec!r}")
    return val * mult


def build_qemu_debug_command(
    qemu_bin: str,
    kernel: Path,
    boot_args: str,
    vcpus: int = 4,
    mem_mib: int = 512,
    gdb_port: int | None = 1234,
    wait_for_gdb: bool = True,
    use_kvm: bool = True,
    initrd: Path | None = None,
    rw_rootfs: Path | None = None,
    ro_drives: Sequence[Path] = (),
    nvme_disk: Path | None = None,
    nvme_serial: str = "CURIE0001",
    zfs_disk: Path | None = None,
    zfs_bus: str = "virtio",
    zfs_nvme_serial: str = "CURIEZFS0",
    virtio_gpu: bool = False,
    xhci: bool = False,
    iommu: str = "none",
    display: str = "none",
    trace_interrupts: bool = False,
    trace_log: Path | None = None,
    serial_mode: str = "mon:stdio",
    cpu_features: str | None = None,
) -> list[str]:
    machine_spec = "q35,kernel-irqchip=split" if iommu in ("amd", "intel") else "q35"
    cmd = [
        qemu_bin,
        "-machine",
        machine_spec,
        "-smp",
        str(vcpus),
        "-m",
        str(mem_mib),
        "-no-reboot",
        "-serial",
        serial_mode,
        "-display",
        display,
        "-kernel",
        str(kernel.resolve()),
        "-append",
        boot_args,
    ]
    if gdb_port is not None:
        cmd.extend(["-gdb", f"tcp:127.0.0.1:{gdb_port}"])
    if use_kvm:
        cpu_spec = f"host,{cpu_features}" if cpu_features else "host"
        cmd.extend(["-enable-kvm", "-cpu", cpu_spec])
    else:
        cpu_spec = f"max,{cpu_features}" if cpu_features else "max"
        cmd.extend(["-accel", "tcg", "-cpu", cpu_spec])
    if iommu == "amd":
        cmd.extend(["-device", "amd-iommu,intremap=on,device-iotlb=on"])
    elif iommu == "intel":
        cmd.extend(["-device", "intel-iommu,intremap=on,device-iotlb=on"])
    elif iommu != "none":
        raise ValueError(f"Unsupported IOMMU mode: {iommu!r}")
    if gdb_port is not None and wait_for_gdb:
        cmd.append("-S")
    if initrd is not None:
        cmd.extend(["-initrd", str(initrd.resolve())])

    # Add PCIe root ports so PCIe endpoints (NVMe, virtio-gpu, xHCI) sit on a
    # realistic ECAM bus hierarchy.
    next_slot = 0
    if rw_rootfs is not None:
        cmd.extend(
            [
                "-drive",
                f"id=vblk0,file={rw_rootfs.resolve()},format=raw,if=none",
                "-device",
                "virtio-blk-pci,drive=vblk0",
            ]
        )
    for idx, ro_path in enumerate(ro_drives):
        drive_id = f"vro{idx}"
        cmd.extend(
            [
                "-drive",
                f"id={drive_id},file={ro_path.resolve()},format=raw,readonly=on,if=none",
                "-device",
                f"virtio-blk-pci,drive={drive_id}",
            ]
        )

    if nvme_disk is not None:
        port_id = f"rp{next_slot}"
        next_slot += 1
        cmd.extend(
            [
                "-device",
                f"pcie-root-port,id={port_id},chassis={next_slot},slot={next_slot}",
                "-drive",
                f"id=nvme0,file={nvme_disk.resolve()},format=raw,if=none",
                "-device",
                f"nvme,drive=nvme0,serial={nvme_serial},bus={port_id}",
            ]
        )

    if zfs_disk is not None:
        if zfs_bus == "virtio":
            cmd.extend(
                [
                    "-drive",
                    f"id=zfs0,file={zfs_disk.resolve()},format=raw,if=none",
                    "-device",
                    "virtio-blk-pci,drive=zfs0",
                ]
            )
        elif zfs_bus == "nvme":
            port_id = f"rp{next_slot}"
            next_slot += 1
            cmd.extend(
                [
                    "-device",
                    f"pcie-root-port,id={port_id},chassis={next_slot},slot={next_slot}",
                    "-drive",
                    f"id=zfs0,file={zfs_disk.resolve()},format=raw,if=none",
                    "-device",
                    f"nvme,drive=zfs0,serial={zfs_nvme_serial},bus={port_id}",
                ]
            )
        else:
            raise ValueError(f"Unsupported ZFS bus mode: {zfs_bus!r}")

    if virtio_gpu:
        port_id = f"rp{next_slot}"
        next_slot += 1
        cmd.extend(
            [
                "-device",
                f"pcie-root-port,id={port_id},chassis={next_slot},slot={next_slot}",
                "-device",
                f"virtio-gpu-pci,bus={port_id}",
            ]
        )

    if xhci:
        port_id = f"rp{next_slot}"
        next_slot += 1
        cmd.extend(
            [
                "-device",
                f"pcie-root-port,id={port_id},chassis={next_slot},slot={next_slot}",
                "-device",
                f"qemu-xhci,id=xhci,bus={port_id}",
                "-device",
                "usb-kbd,bus=xhci.0",
                "-device",
                "usb-tablet,bus=xhci.0",
            ]
        )

    if trace_interrupts:
        cmd.extend(["-d", "int,cpu_reset"])
        if trace_log is not None:
            cmd.extend(["-D", str(trace_log.resolve())])

    return cmd


def parse_sentinel(serial_text: str, sentinel: str) -> int | None:
    cleaned = serial_text.replace("\r", "")
    matches = re.findall(re.escape(sentinel) + r"([0-9]+)", cleaned)
    return int(matches[-1]) if matches else None


def parse_gpu_input_oracle_json(serial_text: str) -> dict | None:
    cleaned = serial_text.replace("\r", "")
    matches = re.findall(r"^" + re.escape(GPU_INPUT_JSON_PREFIX) + r"(\{.*\})$", cleaned, re.MULTILINE)
    if not matches:
        return None
    return json.loads(matches[-1])


def run_qemu_smoke(
    cmd: Sequence[str],
    timeout_s: float,
    log_path: Path,
    sentinel: str,
    expect_pattern: str | None = None,
    quiet: bool = False,
) -> tuple[int, float]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    timed_out = False
    chunks: list[bytes] = []
    with log_path.open("wb") as log_file:
        proc = subprocess.Popen(
            list(cmd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        assert proc.stdout is not None
        deadline = start + timeout_s
        sel = selectors.DefaultSelector()
        sel.register(proc.stdout, selectors.EVENT_READ)
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                events = sel.select(timeout=min(remaining, 0.2))
                if events:
                    data = os.read(proc.stdout.fileno(), 4096)
                    if not data:
                        break
                    chunks.append(data)
                    log_file.write(data)
                    log_file.flush()
                    if not quiet:
                        sys.stdout.buffer.write(data)
                        sys.stdout.buffer.flush()
                elif proc.poll() is not None:
                    while True:
                        data = os.read(proc.stdout.fileno(), 4096)
                        if not data:
                            break
                        chunks.append(data)
                        log_file.write(data)
                        if not quiet:
                            sys.stdout.buffer.write(data)
                    log_file.flush()
                    if not quiet:
                        sys.stdout.buffer.flush()
                    break
        finally:
            sel.close()
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    proc.wait(timeout=3.0)
            proc.stdout.close()

    elapsed = time.monotonic() - start
    serial_text = b"".join(chunks).decode("utf-8", errors="replace")
    if timed_out:
        sys.stderr.write(f"curie-qemu-debug: timed out after {timeout_s:.1f}s (log: {log_path})\n")
        return 124, elapsed
    if expect_pattern and not re.search(expect_pattern, serial_text, re.MULTILINE):
        sys.stderr.write(
            f"curie-qemu-debug: expected pattern {expect_pattern!r} not found in serial log ({log_path})\n"
        )
        return 124, elapsed
    rc = parse_sentinel(serial_text, sentinel)
    if rc is None:
        sys.stderr.write(
            f"curie-qemu-debug: missing sentinel {sentinel!r} in serial log (qemu rc={proc.returncode}, log={log_path})\n"
        )
        return 124, elapsed
    return rc, elapsed


def build_gdb_attach_hint(kernel: Path, gdb_script: Path, gdb_port: int) -> str:
    return (
        f"gdb -ex 'file {kernel.resolve()}' "
        f"-ex 'source {gdb_script.resolve()}' "
        f"-ex 'target remote 127.0.0.1:{gdb_port}'"
    )


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--kernel", default=None, help="Path to kernel ELF (e.g. moss x86_64 ELF)")
    ap.add_argument("--initrd", help="Optional initramfs path")
    ap.add_argument("--rw-rootfs", help="Optional writable ext4 rootfs image attached via virtio-blk-pci")
    ap.add_argument(
        "--ro-drive",
        action="append",
        default=[],
        help="Optional read-only virtio-blk-pci drive (repeatable, e.g. /nix/store SquashFS)",
    )
    ap.add_argument("--nvme", help="Attach existing raw image as a PCIe NVMe drive")
    ap.add_argument(
        "--nvme-size",
        help="Create an ephemeral zero-filled raw NVMe disk of this size (e.g. 64M)",
    )
    ap.add_argument(
        "--zfs-disk",
        help="Attach an OpenZFS pool image or block device as a secondary VirtIO/NVMe block device (ZFS-M3b)",
    )
    ap.add_argument(
        "--zfs-disk-inplace",
        action="store_true",
        help="Use --zfs-disk directly without copying to a temp file (persists mutations)",
    )
    ap.add_argument("--smoke", action="store_true", help="Run QEMU in non-interactive sentinel smoke mode")
    ap.add_argument(
        "--zfs-bus",
        choices=("virtio", "nvme"),
        default="virtio",
        help="Bus type for --zfs-disk attachment (default: virtio)",
    )
    ap.add_argument("--virtio-gpu", action="store_true", help="Attach a PCIe virtio-gpu-pci device")
    ap.add_argument("--xhci", action="store_true", help="Attach a PCIe qemu-xhci controller + USB kbd/tablet")
    ap.add_argument(
        "--iommu",
        choices=("none", "amd", "intel"),
        default=None,
        help="Attach an IOMMU device with split irqchip (amd-iommu / intel-iommu)",
    )
    ap.add_argument("--display", default="none", help="QEMU display backend (default: none)")
    ap.add_argument("--boot-args", default=DEFAULT_BOOT_ARGS, help="Base kernel command line")
    ap.add_argument("--extra-boot-args", help="Additional kernel command-line tokens")
    ap.add_argument("--vcpus", type=int, default=4)
    ap.add_argument("--mem-mib", type=int, default=512)
    ap.add_argument(
        "--moss-pcie-test",
        action="store_true",
        help=(
            "M6.4a Moss PCIe/NVMe/virtio-gpu/xHCI smoke preset: enables q35 PCIe "
            "root ports + ephemeral 64M NVMe + virtio-gpu-pci + qemu-xhci, appends "
            "--pcie-smoke to boot args, and runs automated sentinel/timeout/symbolizer "
            "capture unless --gdb is also passed"
        ),
    )
    ap.add_argument(
        "--moss-nvme-gpu-test",
        action="store_true",
        help=(
            "M6.4a/M6.4c/RT-M4 Moss NVMe + virtio-gpu + AMD-Vi IOMMU preset: enables "
            "q35 split irqchip + amd-iommu + PCIe root ports + ephemeral 64M NVMe + "
            "virtio-gpu-pci + qemu-xhci, appends --nvme-gpu-smoke to boot args, and "
            "runs automated sentinel/timeout/symbolizer capture unless --gdb is passed"
        ),
    )
    ap.add_argument(
        "--gpu-input-oracle",
        "--moss-drm-uinput-test",
        dest="gpu_input_oracle",
        action="store_true",
        help=(
            "M6.4c/M6.4d DRM/KMS + uinput/evdev live QEMU q35 + virtio-gpu-pci oracle: "
            "use with --linux-oracle (Linux 6.18.67) or --kernel <moss.elf>"
        ),
    )
    ap.add_argument(
        "--moss-zfs-boot-test",
        action="store_true",
        help=(
            "ZFS-M3b live QEMU ZFS mount/boot test: attaches --zfs-disk (or generates "
            "plain.img via curie-zfs-oracle) on --zfs-bus {virtio,nvme}, stages ZFS "
            "probe rootfs, appends --automount=/zfs,zfs, and runs sentinel capture"
        ),
    )
    ap.add_argument(
        "--zfs-rw",
        action="store_true",
        help="With --moss-zfs-boot-test, write+fsync a file at /zfs and verify the mutated image via curie-zfs-oracle verify-image",
    )
    ap.add_argument("--zfs-boot-moss-rootfs", default=os.environ.get("CURIE_ZFS_BOOT_MOSS_ROOTFS"))
    ap.add_argument(
        "--zfs-oracle-bin",
        default=os.environ.get("CURIE_ZFS_ORACLE_BIN", "curie-zfs-oracle"),
        help="Path to curie-zfs-oracle binary for --moss-zfs-boot-test (when --zfs-disk is omitted)",
    )
    ap.add_argument(
        "--linux-oracle",
        action="store_true",
        help="Use pinned Linux 6.18.67 guest with --gpu-input-oracle instead of --kernel",
    )
    ap.add_argument("--gpu-input-guest", default=os.environ.get("CURIE_GPU_INPUT_GUEST"))
    ap.add_argument("--gpu-input-moss-rootfs", default=os.environ.get("CURIE_GPU_INPUT_MOSS_ROOTFS"))
    ap.add_argument(
        "--kvm-vmm-test",
        action="store_true",
        help="M8 KVM VMM guest oracle: boots QEMU with +svm and runs static /dev/kvm VMM probe (or skips if /dev/kvm absent)",
    )
    ap.add_argument(
        "--nested-vmm-test",
        action="store_true",
        help="M8.5 Nested VMM oracle: boots L0 QEMU with +svm + nested=1, launches L2 KVM guest from L1 (Linux or --kernel <moss>)",
    )
    ap.add_argument("--kvm-vmm-guest", default=os.environ.get("CURIE_KVM_VMM_GUEST"))
    ap.add_argument("--kvm-vmm-moss-rootfs", default=os.environ.get("CURIE_KVM_VMM_MOSS_ROOTFS"))
    ap.add_argument("--gdb", action="store_true", help="Attach GDB server (-gdb/-S) even with --moss-pcie-test")
    ap.add_argument("--gdb-port", type=int, default=1234)
    ap.add_argument("--no-wait", action="store_true", help="Start guest immediately without QEMU -S freeze")
    ap.add_argument("--no-kvm", action="store_true", help="Use TCG software emulation instead of KVM")
    ap.add_argument("--timeout", type=float, default=30.0, help="Timeout in seconds for --moss-pcie-test smoke runs")
    ap.add_argument("--sentinel", default=DEFAULT_SENTINEL, help=f"Exit sentinel for smoke mode (default: {DEFAULT_SENTINEL})")
    ap.add_argument("--expect-pattern", default=None, help="Optional regex required in smoke serial output")
    ap.add_argument("--log", default=None, help="Path to write captured serial log in smoke mode")
    ap.add_argument("--quiet", action="store_true", help="Suppress live serial stdout in smoke mode")
    ap.add_argument("--symbolize", action="store_true", help="Always symbolize kernel addresses in smoke mode")
    ap.add_argument("--no-symbolize", action="store_true", help="Disable auto-symbolization on non-zero exit")
    ap.add_argument("--symbolizer-bin", default=os.environ.get("CURIE_SYMBOLIZER_BIN"))
    ap.add_argument("--trace-interrupts", action="store_true", help="Enable QEMU -d int,cpu_reset tracing")
    ap.add_argument("--trace-log", help="File path for QEMU -D trace log")
    ap.add_argument("--qemu-bin", default=os.environ.get("CURIE_QEMU_BIN", "qemu-system-x86_64"))
    ap.add_argument("--kvm-device", default="/dev/kvm", help=argparse.SUPPRESS)
    ap.add_argument(
        "--gdb-script",
        default=str(Path(__file__).resolve().with_name("gdb_moss.py")),
        help="Path to gdb_moss.py helper script",
    )
    ap.add_argument("--dry-run", action="store_true", help="Print JSON command plan and exit 0")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    virtio_gpu = args.virtio_gpu
    xhci = args.xhci
    nvme_size = args.nvme_size
    boot_args = args.boot_args
    iommu = args.iommu if args.iommu is not None else "none"

    if args.moss_pcie_test:
        virtio_gpu = True
        xhci = True
        if not args.nvme and not nvme_size:
            nvme_size = "64M"
        if "--pcie-smoke" not in boot_args:
            boot_args = f"{boot_args} --pcie-smoke".strip()

    if args.moss_nvme_gpu_test:
        virtio_gpu = True
        xhci = True
        if args.iommu is None:
            iommu = "amd"
        if not args.nvme and not nvme_size:
            nvme_size = "64M"
        if "--nvme-gpu-smoke" not in boot_args:
            boot_args = f"{boot_args} --nvme-gpu-smoke".strip()

    initrd_path = Path(args.initrd) if args.initrd else None
    rw_rootfs_path = Path(args.rw_rootfs) if args.rw_rootfs else None
    stage_ro_moss_rootfs = False
    cpu_features: str | None = None

    if args.kvm_vmm_test or args.nested_vmm_test:
        cpu_features = "+svm"
        if args.nested_vmm_test and "curie_kvm_nested=1" not in boot_args:
            boot_args = f"{boot_args} curie_kvm_nested=1".strip()
        if args.kernel:
            kernel = Path(args.kernel)
            if args.nested_vmm_test:
                if rw_rootfs_path is None and args.kvm_vmm_moss_rootfs:
                    rw_rootfs_path = Path(args.kvm_vmm_moss_rootfs)
                    stage_ro_moss_rootfs = True
                for tok in ("init=/sbin/init", "--automount=/dev,devfs", "--automount=/proc,procfs"):
                    if tok not in boot_args:
                        boot_args = f"{boot_args} {tok}".strip()
        else:
            if not args.kvm_vmm_guest:
                ap.error("--kvm-vmm-guest (or CURIE_KVM_VMM_GUEST) is required without --kernel")
            guest_dir = Path(args.kvm_vmm_guest)
            kernel = guest_dir / "vmlinux"
            if initrd_path is None:
                initrd_path = guest_dir / "initrd"
            if args.nested_vmm_test:
                boot_args = f"{boot_args} kvm_amd.nested=1 kvm_intel.nested=1".strip()
    elif args.gpu_input_oracle:
        virtio_gpu = True
        if args.linux_oracle or not args.kernel:
            if not args.gpu_input_guest:
                ap.error("--gpu-input-guest (or CURIE_GPU_INPUT_GUEST) is required for --gpu-input-oracle --linux-oracle")
            guest_dir = Path(args.gpu_input_guest)
            kernel = guest_dir / "vmlinux"
            if initrd_path is None:
                initrd_path = guest_dir / "initrd"
        else:
            kernel = Path(args.kernel)
            if rw_rootfs_path is None and args.gpu_input_moss_rootfs:
                rw_rootfs_path = Path(args.gpu_input_moss_rootfs)
                stage_ro_moss_rootfs = True
            if "--drm-uinput-smoke" not in boot_args:
                boot_args = f"{boot_args} --drm-uinput-smoke".strip()
    else:
        if not args.kernel:
            ap.error("--kernel is required unless --gpu-input-oracle --linux-oracle or --kvm-vmm-test is passed")
        kernel = Path(args.kernel)

    if args.moss_zfs_boot_test:
        for tok in ("init=/sbin/init", "--automount=/dev,devfs", "--automount=/proc,procfs", "--automount=/zfs,zfs"):
            if tok not in boot_args:
                boot_args = f"{boot_args} {tok}".strip()
        if args.zfs_rw and "curie_zfs_rw=1" not in boot_args:
            boot_args = f"{boot_args} curie_zfs_rw=1".strip()
        if rw_rootfs_path is None and args.zfs_boot_moss_rootfs:
            rw_rootfs_path = Path(args.zfs_boot_moss_rootfs)
            stage_ro_moss_rootfs = True

    if args.extra_boot_args:
        boot_args = f"{boot_args} {args.extra_boot_args}".strip()

    smoke_mode = (
        args.smoke
        or args.moss_pcie_test
        or args.moss_nvme_gpu_test
        or args.gpu_input_oracle
        or args.moss_zfs_boot_test
        or args.kvm_vmm_test
        or args.nested_vmm_test
    ) and not args.gdb

    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    try:
        nvme_path = Path(args.nvme) if args.nvme else None
        if nvme_size:
            if nvme_path is not None:
                ap.error("--nvme and --nvme-size are mutually exclusive")
            size_bytes = parse_size_bytes(nvme_size)
            temp_dir = tempfile.TemporaryDirectory(prefix="curie-qemu-debug.")
            nvme_path = Path(temp_dir.name) / "nvme0.img"
            if not args.dry_run:
                with nvme_path.open("wb") as fh:
                    fh.truncate(size_bytes)

        zfs_path = Path(args.zfs_disk) if args.zfs_disk else None
        zfs_oracle_cmd: list[str] | None = None
        if args.moss_zfs_boot_test and zfs_path is None:
            if temp_dir is None:
                temp_dir = tempfile.TemporaryDirectory(prefix="curie-qemu-debug.")
            zfs_out_dir = Path(temp_dir.name) / "zfs-fixtures"
            zfs_oracle_cmd = [args.zfs_oracle_bin, "generate", "--suite", "m1", "--out", str(zfs_out_dir)]
            if not args.dry_run:
                if shutil.which(args.zfs_oracle_bin) is None and not Path(args.zfs_oracle_bin).is_file():
                    sys.stderr.write(
                        f"curie-qemu-debug: curie-zfs-oracle binary not found: {args.zfs_oracle_bin} (or pass --zfs-disk)\n"
                    )
                    return 125
                subprocess.run(zfs_oracle_cmd, check=True)
            zfs_path = zfs_out_dir / "plain.img"
        elif zfs_path is not None:
            if not args.dry_run and not zfs_path.exists():
                sys.stderr.write(f"curie-qemu-debug: --zfs-disk path does not exist: {zfs_path}\n")
                return 2
            if not args.dry_run and zfs_path.is_file() and not args.zfs_disk_inplace:
                if temp_dir is None:
                    temp_dir = tempfile.TemporaryDirectory(prefix="curie-qemu-debug.")
                staged_zfs = Path(temp_dir.name) / "zfs0.img"
                shutil.copyfile(zfs_path, staged_zfs)
                os.chmod(staged_zfs, 0o600)
                zfs_path = staged_zfs

        if stage_ro_moss_rootfs and rw_rootfs_path is not None and not args.dry_run:
            if not rw_rootfs_path.is_file():
                sys.stderr.write(f"curie-qemu-debug: --gpu-input-moss-rootfs not found: {rw_rootfs_path}\n")
                return 2
            if temp_dir is None:
                temp_dir = tempfile.TemporaryDirectory(prefix="curie-qemu-debug.")
            staged_rootfs = Path(temp_dir.name) / "gpu-input-moss-rootfs.ext4"
            shutil.copyfile(rw_rootfs_path, staged_rootfs)
            os.chmod(staged_rootfs, 0o600)
            rw_rootfs_path = staged_rootfs

        gdb_script = Path(args.gdb_script)
        cmd = build_qemu_debug_command(
            qemu_bin=args.qemu_bin,
            kernel=kernel,
            boot_args=boot_args,
            vcpus=args.vcpus,
            mem_mib=args.mem_mib,
            gdb_port=None if smoke_mode else args.gdb_port,
            wait_for_gdb=not args.no_wait,
            use_kvm=not args.no_kvm,
            initrd=initrd_path,
            rw_rootfs=rw_rootfs_path,
            ro_drives=[Path(p) for p in args.ro_drive],
            nvme_disk=nvme_path,
            zfs_disk=zfs_path,
            zfs_bus=args.zfs_bus,
            virtio_gpu=virtio_gpu,
            xhci=xhci,
            iommu=iommu,
            display=args.display,
            trace_interrupts=args.trace_interrupts,
            trace_log=Path(args.trace_log) if args.trace_log else None,
            serial_mode="stdio" if smoke_mode else "mon:stdio",
            cpu_features=cpu_features,
        )
        gdb_hint = build_gdb_attach_hint(kernel, gdb_script, args.gdb_port)

        if args.dry_run:
            if args.nested_vmm_test and smoke_mode:
                mode_name = "nested-vmm-test"
            elif args.kvm_vmm_test and smoke_mode:
                mode_name = "kvm-vmm-test"
            elif args.gpu_input_oracle and smoke_mode:
                mode_name = "gpu-input-oracle-linux" if (args.linux_oracle or not args.kernel) else "gpu-input-oracle-moss"
            elif args.moss_zfs_boot_test and smoke_mode:
                mode_name = "moss-zfs-boot-smoke"
            elif args.moss_nvme_gpu_test and smoke_mode:
                mode_name = "moss-nvme-gpu-smoke"
            elif smoke_mode:
                mode_name = "moss-pcie-smoke"
            else:
                mode_name = "curie-qemu-debug"
            payload: dict[str, object] = {
                "mode": mode_name,
                "iommu": iommu,
                "command": cmd,
            }
            if zfs_oracle_cmd is not None:
                payload["zfs_oracle_generate"] = zfs_oracle_cmd
            if args.moss_zfs_boot_test and args.zfs_rw and zfs_path is not None:
                payload["zfs_rw"] = True
                payload["zfs_verify_image"] = [args.zfs_oracle_bin, "verify-image", str(zfs_path)]
            if zfs_path is not None:
                payload["zfs_disk"] = str(zfs_path.resolve())
                payload["zfs_bus"] = args.zfs_bus
            if not smoke_mode:
                payload["gdb_attach"] = gdb_hint
            else:
                payload["sentinel"] = args.sentinel
            print(json.dumps(payload, indent=2))
            return 0

        if not args.no_kvm and not os.access(args.kvm_device, os.R_OK | os.W_OK):
            sys.stderr.write(f"curie-qemu-debug: {args.kvm_device} is not read/writable (pass --no-kvm for TCG)\n")
            return 125
        if shutil.which(args.qemu_bin) is None and not Path(args.qemu_bin).is_file():
            sys.stderr.write(f"curie-qemu-debug: QEMU binary not found: {args.qemu_bin}\n")
            return 125

        if smoke_mode:
            if args.log:
                log_path = Path(args.log)
            else:
                if temp_dir is None:
                    temp_dir = tempfile.TemporaryDirectory(prefix="curie-qemu-debug.")
                log_path = Path(temp_dir.name) / "serial.log"
            rc, elapsed = run_qemu_smoke(
                cmd=cmd,
                timeout_s=args.timeout,
                log_path=log_path,
                sentinel=args.sentinel,
                expect_pattern=args.expect_pattern,
                quiet=args.quiet,
            )
            if not args.no_symbolize and (args.symbolize or rc != 0) and kernel.is_file():
                serial_text = log_path.read_text(encoding="utf-8", errors="replace")
                report = sym_mod.format_symbolized_report(
                    kernel,
                    serial_text,
                    symbolizer_bin=args.symbolizer_bin,
                )
                if report:
                    with log_path.open("a", encoding="utf-8") as fh:
                        fh.write("\n" + report)
                    sys.stderr.write(report)
            sys.stderr.write(f"==> curie-qemu-debug exit={rc} elapsed={elapsed:.3f}s\n")
            if rc == 0 and args.nested_vmm_test:
                serial_text = log_path.read_text(encoding="utf-8", errors="replace")
                if "KVM_NESTED_VMM_PASS" not in serial_text and "KVM_NESTED_VMM_SKIP" not in serial_text:
                    sys.stderr.write("curie-qemu-debug: --nested-vmm-test set but neither KVM_NESTED_VMM_PASS nor KVM_NESTED_VMM_SKIP observed\n")
                    return 1
            if rc == 0 and args.kvm_vmm_test:
                serial_text = log_path.read_text(encoding="utf-8", errors="replace")
                if "KVM_VMM_PASS" not in serial_text and "KVM_VMM_SKIP" not in serial_text:
                    sys.stderr.write("curie-qemu-debug: --kvm-vmm-test set but neither KVM_VMM_PASS nor KVM_VMM_SKIP observed\n")
                    return 1
            if rc == 0 and args.moss_zfs_boot_test and args.zfs_rw:
                serial_text = log_path.read_text(encoding="utf-8", errors="replace")
                if "MOSS_ZFS_RW_PASS" not in serial_text:
                    sys.stderr.write("curie-qemu-debug: --zfs-rw set but MOSS_ZFS_RW_PASS not observed in guest log\n")
                    return 1
            if rc == 0 and args.moss_zfs_boot_test and args.zfs_rw and zfs_path is not None:
                if shutil.which(args.zfs_oracle_bin) is None and not Path(args.zfs_oracle_bin).is_file():
                    sys.stderr.write(f"curie-qemu-debug: curie-zfs-oracle binary not found: {args.zfs_oracle_bin}\n")
                    return 125
                v_rc = subprocess.call([args.zfs_oracle_bin, "verify-image", str(zfs_path)])
                if v_rc != 0:
                    sys.stderr.write(f"curie-qemu-debug: verify-image failed on mutated ZFS image (rc={v_rc})\n")
                    return v_rc
            return rc

        sys.stderr.write(f"==> curie-qemu-debug listening on 127.0.0.1:{args.gdb_port}\n")
        sys.stderr.write(f"    Attach with: {gdb_hint}\n")
        return subprocess.call(cmd)
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
