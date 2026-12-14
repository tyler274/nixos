#!/usr/bin/env python3
"""Boot a built CyreneMinimal VM, assert multi-user.target, 0 failed units, active ElyMalloc preload, and strict ElyLD .comment audit."""

import argparse
import base64
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time


class Channel:
    def __init__(self, path: Path):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(15)
        self.sock.connect(str(path))
        self.file = self.sock.makefile("rw")

    def command(self, name: str, **args):
        self.file.write(json.dumps({"execute": name, "arguments": args}) + "\n")
        self.file.flush()
        while True:
            reply = json.loads(self.file.readline())
            if "error" in reply:
                raise RuntimeError(reply)
            if "return" in reply:
                return reply["return"]

    def close(self):
        self.file.close()
        self.sock.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("vm", type=Path, help="Built NixOS VM derivation output path")
    ap.add_argument("out", type=Path, help="Evidence output directory (must not exist)")
    ap.add_argument("--kernel-dev", type=Path, help="Optional kernel .dev store path to audit vmlinux/vdso")
    ap.add_argument(
        "--require-elyld",
        action="store_true",
        default=os.environ.get("CYRENE_REQUIRE_ELYLD", "") == "1",
        help="Fail unless glibc, systemd, bash, elymalloc, kernel, and modules carry 'Linker: ElyLD ' in .comment",
    )
    args = ap.parse_args()

    vm = args.vm.resolve()
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    (out / "shared").mkdir()

    env = os.environ | {
        "NIX_DISK_IMAGE": str(out / "disk.qcow2"),
        "SHARED_DIR": str(out / "shared"),
        "QEMU_OPTS": f"-display none -qmp unix:{out}/qmp.sock,server,nowait "
        f"-serial file:{out}/serial.log -chardev socket,path={out}/ga.sock,server=on,wait=off,id=ga0 "
        "-device virtio-serial -device virtserialport,chardev=ga0,name=org.qemu.guest_agent.0",
    }

    def guest(command: str):
        channel = Channel(out / "ga.sock")
        try:
            channel.command("guest-sync", id=42)
            pid = channel.command(
                "guest-exec",
                path="/run/current-system/sw/bin/bash",
                arg=["-c", "export PATH=/run/current-system/sw/bin:$PATH; " + command],
                **{"capture-output": True},
            )["pid"]
            end = time.monotonic() + 60
            while time.monotonic() < end:
                result = channel.command("guest-exec-status", pid=pid)
                if result["exited"]:
                    text = "".join(
                        base64.b64decode(result.get(k, "")).decode(errors="replace")
                        for k in ("out-data", "err-data")
                    )
                    return result.get("exitcode", -1), text
                time.sleep(1)
            raise TimeoutError("Guest command exceeded 60s")
        finally:
            channel.close()

    with (out / "qemu.log").open("w") as log:
        process = subprocess.Popen(
            [str(vm / "bin/run-Cyrene-vm")],
            env=env,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
        qmp = None
        try:
            deadline = time.monotonic() + 300
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError(f"QEMU exited early: {process.returncode}")
                try:
                    code, text = guest("systemctl is-active multi-user.target")
                    if code == 0:
                        break
                except (OSError, ValueError, RuntimeError, TimeoutError):
                    pass
                time.sleep(3)
            else:
                raise TimeoutError("multi-user.target did not become active within 5 minutes")

            strict_check = r"""
set -eu
echo "=== UNAME ==="
uname -a

echo "=== FAILED UNITS ==="
failed=$(systemctl --failed --no-legend --no-pager || true)
printf '%s\n' "$failed"
test -z "$failed"

echo "=== ZFS MODULE LOAD CHECK ==="
modprobe zfs
lsmod | grep -w zfs
lsmod | grep -w spl
zpool --version

echo "=== KERNEL LOG CHECK ==="
! journalctl -b -k --no-pager | grep -E 'Out of memory: Killed process|Kernel panic|Oops:|BUG: '

echo "=== ELYMALLOC PRELOAD CHECK ==="
test -s /etc/ld-nix.so.preload
cat /etc/ld-nix.so.preload
grep -q 'malloc-provider-elymalloc' /etc/ld-nix.so.preload
grep -q 'libmimalloc.so' /etc/ld-nix.so.preload
grep -q 'libmimalloc-secure.so.3' /etc/ld-nix.so.preload
cat /proc/self/maps | grep -q 'malloc-provider-elymalloc/lib/libmimalloc.so'
j_pid=$(systemctl show -p MainPID --value systemd-journald)
test -n "$j_pid" && [ "$j_pid" -gt 1 ]
grep -q 'malloc-provider-elymalloc/lib/libmimalloc.so' "/proc/${j_pid}/maps"
test "$(dd if=/dev/zero bs=24 count=1 2>/dev/null | wc -c)" = 24

echo "=== RUNTIME ELF PATHS ==="
echo "BOOTED_SYSTEM=$(readlink -f /run/booted-system)"
echo "SYSTEMD=$(readlink -f /run/booted-system/systemd/lib/systemd/systemd)"
echo "BASH=$(readlink -f /run/current-system/sw/bin/bash)"
echo "LIBC=$(awk '/libc\.so\.6/{print $NF; exit}' /proc/self/maps)"
echo "LDSO=$(awk '/ld-linux-x86-64\.so\.2/{print $NF; exit}' /proc/self/maps)"
echo "ELYMALLOC=$(awk '/libmimalloc\.so/{print $NF; exit}' /proc/self/maps)"
echo "KMOD_DIR=$(readlink -f /run/booted-system/kernel-modules)"
echo "INITRD=$(readlink -f /run/booted-system/initrd)"
"""
            code, strict_out = guest(strict_check)
            (out / "strict-check.txt").write_text(strict_out)
            if code != 0:
                raise RuntimeError(f"Strict post-boot check failed (exit {code}):\n{strict_out}")

            runtime_paths = {}
            for line in strict_out.splitlines():
                if "=" in line and line.split("=", 1)[0].isupper():
                    k, v = line.split("=", 1)
                    runtime_paths[k.strip()] = v.strip()

            audit_script = Path(__file__).resolve().with_name("audit-elyld-closure.py")
            audit_cmd = [sys.executable, "-B", str(audit_script)]
            if runtime_paths.get("LIBC"):
                audit_cmd += ["--glibc", str(Path(runtime_paths["LIBC"]).resolve().parent.parent)]
            if args.kernel_dev:
                audit_cmd += ["--kernel-dev", str(args.kernel_dev.resolve())]
            for key in ("SYSTEMD", "BASH", "ELYMALLOC"):
                if runtime_paths.get(key):
                    audit_cmd += ["--elf", runtime_paths[key]]
            if runtime_paths.get("INITRD"):
                audit_cmd += ["--initrd", runtime_paths["INITRD"]]
            if runtime_paths.get("KMOD_DIR"):
                audit_cmd += ["--modules", runtime_paths["KMOD_DIR"], "--module-limit", "50"]
            audit_proc = subprocess.run(audit_cmd, capture_output=True, text=True, check=False)
            (out / "elyld-audit.txt").write_text(audit_proc.stdout + audit_proc.stderr)
            if args.require_elyld and audit_proc.returncode != 0:
                raise RuntimeError(
                    f"ElyLD .comment audit failed (exit {audit_proc.returncode}):\n"
                    + audit_proc.stdout
                    + audit_proc.stderr
                )

            qmp = Channel(out / "qmp.sock")
            json.loads(qmp.file.readline())
            qmp.command("qmp_capabilities")
            print(f"PASS: CyreneMinimal booted cleanly, 0 failed units, ElyMalloc active; evidence: {out}")
            return 0
        finally:
            try:
                _, text = guest("journalctl -b --no-pager; systemctl --failed --no-pager")
                (out / "journal.txt").write_text(text)
            except Exception as error:
                (out / "diagnostic-error.txt").write_text(str(error))
            if qmp is not None:
                try:
                    qmp.command("quit")
                finally:
                    qmp.close()
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=20)


if __name__ == "__main__":
    raise SystemExit(main())
