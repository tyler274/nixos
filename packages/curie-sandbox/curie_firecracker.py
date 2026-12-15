#!/usr/bin/env python3
"""Sub-second Firecracker x86_64 kernel microVM runner with QEMU --gdb fallback (TYL-140).

Supports two modes:
1. Linux + read-only /nix/store SquashFS microVM mode (via --guest-dir or explicit
   --kernel/--initrd/--rootfs), executing a suite or base64-encoded command inside
   the guest with zero per-run rootfs duplication.
2. Direct bare-metal / PVH x86_64 kernel ELF mode (--kernel <elf> --no-initrd --no-rootfs)
   for sub-second edit-build-boot-assert loops (e.g. moss-kernel).

Exit codes:
- 0..123 : Guest sentinel exit code parsed from serial console.
- 124    : Timeout expired, missing exit sentinel, or --expect-pattern unmatched.
- 125    : Host preflight error (/dev/kvm missing/unwritable or missing hypervisor binary).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from typing import Sequence

import symbolize as sym_mod

DEFAULT_SENTINEL = "CURIE_FC_EXIT="
DEFAULT_BOOT_ARGS = "console=ttyS0 reboot=k panic=1 pci=off i8042.noaux i8042.nomux i8042.dumbkbd"


def encode_guest_cmd(cmd: str) -> str:
    return base64.b64encode(cmd.encode("utf-8")).decode("ascii")


def build_boot_args(
    base_args: str,
    suite: str | None = None,
    cmd: str | None = None,
    extra_args: str | None = None,
    for_qemu: bool = False,
) -> str:
    tokens = base_args.split()
    if for_qemu:
        # QEMU virtio-pci block devices require PCI enumeration.
        tokens = [t for t in tokens if t != "pci=off"]
    if suite:
        tokens.append(f"curie_suite={suite}")
    if cmd:
        tokens.append(f"curie_cmd_b64={encode_guest_cmd(cmd)}")
    if extra_args:
        tokens.extend(extra_args.split())
    return " ".join(tokens)


def build_firecracker_config(
    kernel: Path,
    boot_args: str,
    vcpus: int,
    mem_mib: int,
    initrd: Path | None = None,
    rootfs: Path | None = None,
    rw_rootfs: Path | None = None,
    ro_drives: Sequence[Path] = (),
    scratch_disk: Path | None = None,
) -> dict:
    boot_source: dict[str, object] = {
        "kernel_image_path": str(kernel.resolve()),
        "boot_args": boot_args,
    }
    if initrd is not None:
        boot_source["initrd_path"] = str(initrd.resolve())

    drives: list[dict[str, object]] = []
    if rw_rootfs is not None:
        drives.append(
            {
                "drive_id": "rootfs",
                "path_on_host": str(rw_rootfs.resolve()),
                "is_root_device": False,
                "is_read_only": False,
            }
        )
    if rootfs is not None:
        drives.append(
            {
                "drive_id": "store",
                "path_on_host": str(rootfs.resolve()),
                "is_root_device": False,
                "is_read_only": True,
            }
        )
    for idx, extra_ro in enumerate(ro_drives):
        drives.append(
            {
                "drive_id": f"ro{idx}" if rootfs is not None else ("store" if idx == 0 else f"ro{idx}"),
                "path_on_host": str(extra_ro.resolve()),
                "is_root_device": False,
                "is_read_only": True,
            }
        )
    if scratch_disk is not None:
        drives.append(
            {
                "drive_id": "scratch",
                "path_on_host": str(scratch_disk.resolve()),
                "is_root_device": False,
                "is_read_only": False,
            }
        )

    return {
        "boot-source": boot_source,
        "drives": drives,
        "machine-config": {
            "vcpu_count": vcpus,
            "mem_size_mib": mem_mib,
            "smt": False,
        },
    }


def build_qemu_gdb_command(
    qemu_bin: str,
    kernel: Path,
    boot_args: str,
    vcpus: int,
    mem_mib: int,
    gdb_port: int = 1234,
    wait_for_gdb: bool = True,
    use_kvm: bool = True,
    initrd: Path | None = None,
    rootfs: Path | None = None,
    rw_rootfs: Path | None = None,
    ro_drives: Sequence[Path] = (),
    scratch_disk: Path | None = None,
) -> list[str]:
    cmd = [
        qemu_bin,
        "-machine",
        "q35",
        "-smp",
        str(vcpus),
        "-m",
        str(mem_mib),
        "-nographic",
        "-no-reboot",
        "-serial",
        "mon:stdio",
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
        cmd.extend(["-cpu", "max"])
    if wait_for_gdb:
        cmd.append("-S")
    if initrd is not None:
        cmd.extend(["-initrd", str(initrd.resolve())])
    if rw_rootfs is not None:
        cmd.extend(
            [
                "-drive",
                f"file={rw_rootfs.resolve()},format=raw,if=virtio",
            ]
        )
    if rootfs is not None:
        cmd.extend(
            [
                "-drive",
                f"file={rootfs.resolve()},format=raw,readonly=on,if=virtio",
            ]
        )
    for extra_ro in ro_drives:
        cmd.extend(
            [
                "-drive",
                f"file={extra_ro.resolve()},format=raw,readonly=on,if=virtio",
            ]
        )
    if scratch_disk is not None:
        cmd.extend(
            [
                "-drive",
                f"file={scratch_disk.resolve()},format=raw,if=virtio",
            ]
        )
    return cmd


def parse_sentinel(serial_text: str, sentinel: str) -> int | None:
    cleaned = serial_text.replace("\r", "")
    pattern = re.compile(re.escape(sentinel) + r"([0-9]+)")
    matches = pattern.findall(cleaned)
    if not matches:
        return None
    return int(matches[-1])


def check_kvm_accessible(kvm_path: Path = Path("/dev/kvm")) -> bool:
    return os.access(kvm_path, os.R_OK | os.W_OK)


def resolve_guest_artifacts(args: argparse.Namespace) -> tuple[Path, Path | None, Path | None, str, str | None]:
    guest_dir = Path(args.guest_dir) if args.guest_dir else None

    if args.kernel:
        kernel = Path(args.kernel)
    elif guest_dir:
        kernel = guest_dir / "vmlinux"
    else:
        raise ValueError("Either --kernel or --guest-dir (or CURIE_FC_GUEST) must be provided")

    if args.no_initrd:
        initrd = None
    elif args.initrd:
        initrd = Path(args.initrd)
    elif guest_dir and (guest_dir / "initrd").exists():
        initrd = guest_dir / "initrd"
    else:
        initrd = None

    if args.no_rootfs:
        rootfs = None
    elif args.rootfs:
        rootfs = Path(args.rootfs)
    elif guest_dir and (guest_dir / "rootfs.squashfs").exists():
        rootfs = guest_dir / "rootfs.squashfs"
    else:
        rootfs = None

    sentinel = args.sentinel
    if sentinel is None:
        if guest_dir and (guest_dir / "sentinel").exists():
            sentinel = (guest_dir / "sentinel").read_text(encoding="utf-8").strip()
        else:
            sentinel = DEFAULT_SENTINEL

    suite = args.suite
    if suite is None and args.cmd is None and guest_dir and (guest_dir / "default-suite").exists():
        suite = (guest_dir / "default-suite").read_text(encoding="utf-8").strip()

    return kernel, initrd, rootfs, sentinel, suite


def run_firecracker(
    fc_bin: str,
    config: dict,
    timeout_s: float,
    log_path: Path,
    sentinel: str,
    expect_pattern: str | None = None,
    quiet: bool = False,
) -> tuple[int, float]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="curie-fc.") as work:
        cfg_path = Path(work) / "config.json"
        cfg_path.write_text(json.dumps(config, indent=2), encoding="utf-8")

        start = time.monotonic()
        timed_out = False
        with log_path.open("wb") as log_file:
            proc = subprocess.Popen(
                [fc_bin, "--no-api", "--config-file", str(cfg_path), "--level", "Warning"],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            assert proc.stdout is not None
            deadline = start + timeout_s
            chunks: list[bytes] = []

            # Stream output with non-blocking select so timeout kills immediately
            # even if the guest hangs mid-line without closing stdout.
            import selectors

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
                        # Drain any remaining buffered bytes after exit.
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
                if proc.stdout is not None:
                    proc.stdout.close()

        elapsed = time.monotonic() - start
        serial_text = b"".join(chunks).decode("utf-8", errors="replace")

    if timed_out:
        sys.stderr.write(
            f"curie-firecracker: timed out after {timeout_s:.1f}s (log: {log_path})\n"
        )
        return 124, elapsed

    if expect_pattern and not re.search(expect_pattern, serial_text, re.MULTILINE):
        sys.stderr.write(
            f"curie-firecracker: expected pattern {expect_pattern!r} not found in serial log ({log_path})\n"
        )
        return 124, elapsed

    rc = parse_sentinel(serial_text, sentinel)
    if rc is None:
        sys.stderr.write(
            f"curie-firecracker: missing sentinel {sentinel!r} in serial log (firecracker rc={proc.returncode}, log={log_path})\n"
        )
        return 124, elapsed

    return rc, elapsed


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--guest-dir",
        default=os.environ.get("CURIE_FC_GUEST"),
        help="Directory containing vmlinux, optional initrd and rootfs.squashfs",
    )
    ap.add_argument("--kernel", help="Override path to uncompressed vmlinux / PVH kernel ELF")
    ap.add_argument("--initrd", help="Override path to initramfs image")
    ap.add_argument("--no-initrd", action="store_true", help="Boot kernel directly without an initrd")
    ap.add_argument("--rootfs", help="Override path to read-only /nix/store SquashFS image")
    ap.add_argument("--no-rootfs", action="store_true", help="Do not attach a rootfs SquashFS drive")
    ap.add_argument(
        "--rw-rootfs",
        help="Attach a writable rootfs image first as /dev/vda (e.g. Moss ext4 rootfs before --ro-drive SquashFS)",
    )
    ap.add_argument(
        "--ro-drive",
        action="append",
        default=[],
        help="Attach an additional read-only virtio-blk image (repeatable; e.g. /nix/store SquashFS as /dev/vdb)",
    )
    ap.add_argument("--scratch-disk", help="Optional writable raw disk or ZFS zvol attached as /dev/vdb")
    ap.add_argument("--suite", help="Named guest suite passed via curie_suite=...")
    ap.add_argument("--cmd", help="Shell command passed to guest init via curie_cmd_b64=...")
    ap.add_argument("--boot-args", default=DEFAULT_BOOT_ARGS, help="Base kernel command line")
    ap.add_argument("--extra-boot-args", help="Additional kernel command-line parameters")
    ap.add_argument("--vcpus", type=int, default=int(os.environ.get("CURIE_FC_VCPUS", "2")))
    ap.add_argument("--mem-mib", type=int, default=int(os.environ.get("CURIE_FC_MEM_MIB", "512")))
    ap.add_argument("--timeout", type=float, default=float(os.environ.get("CURIE_FC_TIMEOUT", "60")))
    ap.add_argument("--sentinel", default=None, help=f"Guest exit sentinel prefix (default: {DEFAULT_SENTINEL})")
    ap.add_argument("--expect-pattern", default=None, help="Optional regex required in serial output")
    ap.add_argument("--log", default=os.environ.get("CURIE_FC_LOG"), help="Path to write captured serial log")
    ap.add_argument("--quiet", action="store_true", help="Do not stream serial console to stdout")
    ap.add_argument("--dry-run", action="store_true", help="Print Firecracker config or QEMU command and exit 0")
    ap.add_argument("--firecracker-bin", default=os.environ.get("CURIE_FC_BIN", "firecracker"))
    ap.add_argument("--qemu-bin", default=os.environ.get("CURIE_QEMU_BIN", "qemu-system-x86_64"))
    ap.add_argument(
        "--symbolize",
        action="store_true",
        help="Always symbolize kernel hex addresses in serial output via llvm-symbolizer/addr2line",
    )
    ap.add_argument(
        "--no-symbolize",
        action="store_true",
        help="Disable automatic kernel address symbolization on non-zero exit",
    )
    ap.add_argument("--symbolizer-bin", default=os.environ.get("CURIE_SYMBOLIZER_BIN"))
    ap.add_argument("--kvm-device", default="/dev/kvm", help=argparse.SUPPRESS)

    gdb_group = ap.add_argument_group("QEMU --gdb fallback")
    gdb_group.add_argument(
        "--gdb",
        action="store_true",
        help="Launch QEMU with a GDB server instead of Firecracker (Firecracker has no GDB stub)",
    )
    gdb_group.add_argument("--gdb-port", type=int, default=1234, help="TCP port for QEMU GDB server (default: 1234)")
    gdb_group.add_argument("--no-wait", action="store_true", help="Start guest immediately without QEMU -S freeze")
    gdb_group.add_argument(
        "--no-kvm",
        action="store_true",
        help="Use TCG software emulation in --gdb mode (useful for early real/PVH mode stepping)",
    )
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    try:
        kernel, initrd, rootfs, sentinel, suite = resolve_guest_artifacts(args)
    except ValueError as err:
        sys.stderr.write(f"curie-firecracker: {err}\n")
        return 2

    rw_rootfs = Path(args.rw_rootfs) if args.rw_rootfs else None
    ro_drives = [Path(p) for p in args.ro_drive]
    scratch = Path(args.scratch_disk) if args.scratch_disk else None

    if args.gdb:
        boot_args = build_boot_args(
            args.boot_args,
            suite=suite,
            cmd=args.cmd,
            extra_args=args.extra_boot_args,
            for_qemu=True,
        )
        use_kvm = not args.no_kvm
        qemu_cmd = build_qemu_gdb_command(
            qemu_bin=args.qemu_bin,
            kernel=kernel,
            boot_args=boot_args,
            vcpus=args.vcpus,
            mem_mib=args.mem_mib,
            gdb_port=args.gdb_port,
            wait_for_gdb=not args.no_wait,
            use_kvm=use_kvm,
            initrd=initrd,
            rootfs=rootfs,
            rw_rootfs=rw_rootfs,
            ro_drives=ro_drives,
            scratch_disk=scratch,
        )
        if args.dry_run:
            print(json.dumps({"mode": "qemu-gdb", "command": qemu_cmd}, indent=2))
            return 0
        if use_kvm and not check_kvm_accessible(Path(args.kvm_device)):
            sys.stderr.write(
                f"curie-firecracker: {args.kvm_device} is not read/writable (pass --no-kvm for TCG)\n"
            )
            return 125
        if shutil.which(args.qemu_bin) is None and not Path(args.qemu_bin).is_file():
            sys.stderr.write(f"curie-firecracker: QEMU binary not found: {args.qemu_bin}\n")
            return 125
        sys.stderr.write(
            f"==> QEMU --gdb fallback listening on 127.0.0.1:{args.gdb_port}\n"
            f"    Attach with: gdb -ex 'file {kernel.resolve()}' -ex 'target remote 127.0.0.1:{args.gdb_port}'\n"
        )
        return subprocess.call(qemu_cmd)

    boot_args = build_boot_args(
        args.boot_args,
        suite=suite,
        cmd=args.cmd,
        extra_args=args.extra_boot_args,
        for_qemu=False,
    )
    config = build_firecracker_config(
        kernel=kernel,
        boot_args=boot_args,
        vcpus=args.vcpus,
        mem_mib=args.mem_mib,
        initrd=initrd,
        rootfs=rootfs,
        rw_rootfs=rw_rootfs,
        ro_drives=ro_drives,
        scratch_disk=scratch,
    )
    if args.dry_run:
        print(json.dumps({"mode": "firecracker", "sentinel": sentinel, "config": config}, indent=2))
        return 0

    if not check_kvm_accessible(Path(args.kvm_device)):
        sys.stderr.write(f"curie-firecracker: {args.kvm_device} is not read/writable\n")
        return 125
    if shutil.which(args.firecracker_bin) is None and not Path(args.firecracker_bin).is_file():
        sys.stderr.write(f"curie-firecracker: firecracker binary not found: {args.firecracker_bin}\n")
        return 125

    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    if args.log:
        log_path = Path(args.log)
    else:
        temp_dir = tempfile.TemporaryDirectory(prefix="curie-fc-log.")
        log_path = Path(temp_dir.name) / "serial.log"

    try:
        rc, elapsed = run_firecracker(
            fc_bin=args.firecracker_bin,
            config=config,
            timeout_s=args.timeout,
            log_path=log_path,
            sentinel=sentinel,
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
        sys.stderr.write(f"==> curie-firecracker exit={rc} elapsed={elapsed:.3f}s\n")
        return rc
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
