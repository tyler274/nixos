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
import shutil
import subprocess
import sys
import tempfile
from typing import Sequence

DEFAULT_BOOT_ARGS = "console=ttyS0 reboot=k panic=1"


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
    gdb_port: int = 1234,
    wait_for_gdb: bool = True,
    use_kvm: bool = True,
    initrd: Path | None = None,
    rw_rootfs: Path | None = None,
    ro_drives: Sequence[Path] = (),
    nvme_disk: Path | None = None,
    nvme_serial: str = "CURIE0001",
    virtio_gpu: bool = False,
    xhci: bool = False,
    display: str = "none",
    trace_interrupts: bool = False,
    trace_log: Path | None = None,
) -> list[str]:
    cmd = [
        qemu_bin,
        "-machine",
        "q35",
        "-smp",
        str(vcpus),
        "-m",
        str(mem_mib),
        "-no-reboot",
        "-serial",
        "mon:stdio",
        "-display",
        display,
        "-kernel",
        str(kernel.resolve()),
        "-append",
        boot_args,
        "-gdb",
        f"tcp:127.0.0.1:{gdb_port}",
    ]
    if use_kvm:
        cmd.extend(["-enable-kvm", "-cpu", "host"])
    else:
        cmd.extend(["-accel", "tcg", "-cpu", "max"])
    if wait_for_gdb:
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


def build_gdb_attach_hint(kernel: Path, gdb_script: Path, gdb_port: int) -> str:
    return (
        f"gdb -ex 'file {kernel.resolve()}' "
        f"-ex 'source {gdb_script.resolve()}' "
        f"-ex 'target remote 127.0.0.1:{gdb_port}'"
    )


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--kernel", required=True, help="Path to kernel ELF (e.g. moss x86_64 ELF)")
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
    ap.add_argument("--virtio-gpu", action="store_true", help="Attach a PCIe virtio-gpu-pci device")
    ap.add_argument("--xhci", action="store_true", help="Attach a PCIe qemu-xhci controller + USB kbd/tablet")
    ap.add_argument("--display", default="none", help="QEMU display backend (default: none)")
    ap.add_argument("--boot-args", default=DEFAULT_BOOT_ARGS, help="Base kernel command line")
    ap.add_argument("--extra-boot-args", help="Additional kernel command-line tokens")
    ap.add_argument("--vcpus", type=int, default=4)
    ap.add_argument("--mem-mib", type=int, default=512)
    ap.add_argument("--gdb-port", type=int, default=1234)
    ap.add_argument("--no-wait", action="store_true", help="Start guest immediately without QEMU -S freeze")
    ap.add_argument("--no-kvm", action="store_true", help="Use TCG software emulation instead of KVM")
    ap.add_argument("--trace-interrupts", action="store_true", help="Enable QEMU -d int,cpu_reset tracing")
    ap.add_argument("--trace-log", help="File path for QEMU -D trace log")
    ap.add_argument("--qemu-bin", default=os.environ.get("CURIE_QEMU_BIN", "qemu-system-x86_64"))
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

    boot_args = args.boot_args
    if args.extra_boot_args:
        boot_args = f"{boot_args} {args.extra_boot_args}".strip()

    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    try:
        nvme_path = Path(args.nvme) if args.nvme else None
        if args.nvme_size:
            if nvme_path is not None:
                ap.error("--nvme and --nvme-size are mutually exclusive")
            size_bytes = parse_size_bytes(args.nvme_size)
            temp_dir = tempfile.TemporaryDirectory(prefix="curie-qemu-debug.")
            nvme_path = Path(temp_dir.name) / "nvme0.img"
            if not args.dry_run:
                with nvme_path.open("wb") as fh:
                    fh.truncate(size_bytes)

        kernel = Path(args.kernel)
        gdb_script = Path(args.gdb_script)
        cmd = build_qemu_debug_command(
            qemu_bin=args.qemu_bin,
            kernel=kernel,
            boot_args=boot_args,
            vcpus=args.vcpus,
            mem_mib=args.mem_mib,
            gdb_port=args.gdb_port,
            wait_for_gdb=not args.no_wait,
            use_kvm=not args.no_kvm,
            initrd=Path(args.initrd) if args.initrd else None,
            rw_rootfs=Path(args.rw_rootfs) if args.rw_rootfs else None,
            ro_drives=[Path(p) for p in args.ro_drive],
            nvme_disk=nvme_path,
            virtio_gpu=args.virtio_gpu,
            xhci=args.xhci,
            display=args.display,
            trace_interrupts=args.trace_interrupts,
            trace_log=Path(args.trace_log) if args.trace_log else None,
        )
        gdb_hint = build_gdb_attach_hint(kernel, gdb_script, args.gdb_port)

        if args.dry_run:
            print(
                json.dumps(
                    {
                        "mode": "curie-qemu-debug",
                        "command": cmd,
                        "gdb_attach": gdb_hint,
                    },
                    indent=2,
                )
            )
            return 0

        if not args.no_kvm and not os.access("/dev/kvm", os.R_OK | os.W_OK):
            sys.stderr.write("curie-qemu-debug: /dev/kvm is not read/writable (pass --no-kvm for TCG)\n")
            return 125
        if shutil.which(args.qemu_bin) is None and not Path(args.qemu_bin).is_file():
            sys.stderr.write(f"curie-qemu-debug: QEMU binary not found: {args.qemu_bin}\n")
            return 125

        sys.stderr.write(f"==> curie-qemu-debug listening on 127.0.0.1:{args.gdb_port}\n")
        sys.stderr.write(f"    Attach with: {gdb_hint}\n")
        return subprocess.call(cmd)
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
