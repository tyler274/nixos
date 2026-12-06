#!/usr/bin/env python3
"""Boot a built tests/cyrene-elyld-guest-vm.nix VM in QEMU/KVM and strictly verify boot + full ElyLD closure."""

import argparse
import os
from pathlib import Path
import re
import signal
import subprocess
import sys


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("vm", type=Path, help="Built NixOS VM derivation output path")
    ap.add_argument("out", type=Path, help="Evidence output directory (must not exist)")
    ap.add_argument(
        "--kernel-dev",
        type=Path,
        required=True,
        help="Built linux-*-dev store path (for vmlinux/vdso/.config audit)",
    )
    ap.add_argument("--timeout", type=int, default=300, help="QEMU boot timeout in seconds")
    args = ap.parse_args()

    vm = args.vm.resolve()
    out = args.out.resolve()
    kernel_dev = args.kernel_dev.resolve()
    out.mkdir(parents=True, exist_ok=False)
    (out / "shared").mkdir()

    serial_log = out / "serial.log"
    qemu_log = out / "qemu.log"

    env = os.environ | {
        "NIX_DISK_IMAGE": str(out / "disk.qcow2"),
        "SHARED_DIR": str(out / "shared"),
        "QEMU_OPTS": f"-display none -serial file:{serial_log}",
    }

    with qemu_log.open("w") as log:
        proc = subprocess.Popen(
            [str(vm / "bin/run-Cyrene-vm")],
            env=env,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
        try:
            rc = proc.wait(timeout=args.timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=5)
            raise RuntimeError(f"VM did not power off within {args.timeout}s; see {serial_log}")

    if rc != 0:
        raise RuntimeError(f"QEMU exited with code {rc}; see {serial_log} and {qemu_log}")

    serial_text = serial_log.read_text(errors="replace")
    if "=== CYRENE_FULL_ELYLD_VERIFY_PASS ===" not in serial_text:
        raise RuntimeError(f"Missing CYRENE_FULL_ELYLD_VERIFY_PASS marker in {serial_log}")

    if "GNU ld (ElyLD)" not in serial_text:
        raise RuntimeError(f"Kernel banner does not identify GNU ld (ElyLD) in {serial_log}")

    bad_re = re.compile(r"Out of memory: Killed process|Kernel panic|Oops:|BUG: |Unknown symbol")
    bad_hits = [ln for ln in serial_text.splitlines() if bad_re.search(ln)]
    if bad_hits:
        raise RuntimeError("Forbidden kernel errors in serial.log:\n" + "\n".join(bad_hits[:20]))

    # Extract exact live guest /nix/store paths printed by cyrene-strict-verify.
    runtime_paths: dict[str, str] = {}
    in_block = False
    for line in serial_text.splitlines():
        if "=== CYRENE_FULL_ELYLD_VERIFY_START ===" in line:
            in_block = True
            continue
        if "=== CYRENE_FULL_ELYLD_VERIFY_PASS ===" in line:
            in_block = False
            continue
        if not in_block:
            continue
        m = re.match(r"^([A-Z_]+)=(.+)$", line.strip())
        if m:
            runtime_paths[m.group(1)] = m.group(2).strip()

    required_keys = ("LIBC", "LDSO", "SYSTEMD", "BASH", "DD", "ZPOOL", "ELYMALLOC", "INITRD", "KMOD_DIR")
    missing = [k for k in required_keys if not runtime_paths.get(k)]
    if missing:
        raise RuntimeError(f"Missing runtime path keys in serial.log: {missing}")

    audit_script = Path(__file__).resolve().with_name("audit-elyld-closure.py")
    audit_cmd = [
        sys.executable,
        "-B",
        str(audit_script),
        "--glibc",
        str(Path(runtime_paths["LIBC"]).resolve().parent.parent),
        "--kernel-dev",
        str(kernel_dev),
        "--initrd",
        runtime_paths["INITRD"],
        "--modules",
        runtime_paths["KMOD_DIR"],
        "--module-limit",
        "50",
    ]
    for key in ("SYSTEMD", "BASH", "DD", "ZPOOL", "ELYMALLOC"):
        audit_cmd += ["--elf", runtime_paths[key]]

    audit_proc = subprocess.run(audit_cmd, capture_output=True, text=True, check=False)
    (out / "elyld-audit.txt").write_text(audit_proc.stdout + audit_proc.stderr)
    if audit_proc.returncode != 0:
        raise RuntimeError(
            f"Strict ElyLD closure audit FAILED (exit {audit_proc.returncode}):\n"
            + audit_proc.stdout
            + audit_proc.stderr
        )

    summary_line = next(
        (ln for ln in audit_proc.stdout.splitlines() if ln.startswith("ElyLD .comment audit:")),
        "audit passed",
    )
    print(f"PASS: 100% ElyLD Cyrene guest OS booted cleanly, ZFS + ElyMalloc active, {summary_line}; evidence: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
