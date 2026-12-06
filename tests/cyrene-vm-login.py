"""Boot a built Cyrene VM, require Wayland SDDM greeter, zero failed units, active ElyMalloc preload, and optional ElyLD audit."""

import argparse
import base64
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("vm", type=Path, help="Built NixOS VM derivation output path")
parser.add_argument("out", type=Path, help="Evidence output directory (must not exist)")
parser.add_argument("--kernel-dev", type=Path, help="Optional kernel .dev store path to audit vmlinux/vdso")
parser.add_argument(
    "--require-elyld",
    action="store_true",
    default=os.environ.get("CYRENE_REQUIRE_ELYLD", "") == "1",
    help="Fail unless glibc, systemd, bash, elymalloc, initrd, kernel, and modules carry 'Linker: ElyLD ' in .comment",
)
parser.add_argument(
    "--require-elyld-kernel",
    action="store_true",
    default=os.environ.get("CYRENE_REQUIRE_ELYLD_KERNEL", "") == "1",
    help="Fail unless elymalloc, kernel (--kernel-dev), and kernel modules (including zfs/spl) carry 'Linker: ElyLD ' in .comment",
)
args = parser.parse_args()

vm = args.vm.resolve()
out = args.out.resolve()
require_elyld = args.require_elyld
require_elyld_kernel = args.require_elyld_kernel
out.mkdir(parents=True, exist_ok=False)
(out / "shared").mkdir()
env = os.environ | {
    "NIX_DISK_IMAGE": str(out / "disk.qcow2"),
    "SHARED_DIR": str(out / "shared"),
    "QEMU_OPTS": f"-display none -qmp unix:{out}/qmp.sock,server,nowait "
    f"-serial file:{out}/serial.log -chardev socket,path={out}/ga.sock,server=on,wait=off,id=ga0 "
    "-device virtio-serial -device virtserialport,chardev=ga0,name=org.qemu.guest_agent.0",
}


class Channel:
    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(15)
        self.sock.connect(str(path))
        self.file = self.sock.makefile("rw")

    def command(self, name, **args):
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


def guest(command):
    channel = Channel(out / "ga.sock")
    try:
        channel.command("guest-sync", id=42)
        pid = channel.command("guest-exec", path="/run/current-system/sw/bin/bash",
                              arg=["-c", "export PATH=/run/current-system/sw/bin:$PATH; " + command],
                              **{"capture-output": True})["pid"]
        end = time.monotonic() + 60
        while time.monotonic() < end:
            result = channel.command("guest-exec-status", pid=pid)
            if result["exited"]:
                text = "".join(base64.b64decode(result.get(k, "")).decode(errors="replace")
                               for k in ("out-data", "err-data"))
                return result.get("exitcode", -1), text
            time.sleep(1)
        raise TimeoutError("Guest command exceeded 60s")
    finally:
        channel.close()


with (out / "qemu.log").open("w") as log:
    process = subprocess.Popen([str(vm / "bin/run-Cyrene-vm")], env=env, stdout=log, stderr=log,
                               start_new_session=True)
    qmp = None
    try:
        deadline = time.monotonic() + 600
        check = """
set -eu
systemctl is-active --quiet graphical.target
systemctl is-active --quiet display-manager.service
pgrep -u sddm -f sddm-greeter >/dev/null
pgrep -u sddm -f kwin_wayland >/dev/null
found=0
for session in $(loginctl list-sessions --no-legend | awk '{print $1}'); do
  if [ "$(loginctl show-session "$session" -p Class --value)" = greeter ]; then
    loginctl show-session "$session" -p Class -p Type -p State -p Name
    test "$(loginctl show-session "$session" -p Type --value)" = wayland
    test "$(loginctl show-session "$session" -p State --value)" = active
    found=1
  fi
done
test "$found" = 1
stat -c '%U %G %a' /home/luluco/.cache | grep -x 'luluco users 700'
! journalctl -b -k --no-pager | grep -q 'Out of memory: Killed process'
"""
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"QEMU exited: {process.returncode}")
            try:
                code, text = guest(check)
                if code == 0:
                    # Require a second successful sample, not a briefly live greeter.
                    time.sleep(10)
                    code, text = guest(check)
                    if code == 0:
                        (out / "login-check.txt").write_text(text)
                        break
            except (OSError, ValueError, RuntimeError, TimeoutError):
                pass
            time.sleep(5)
        else:
            raise TimeoutError("No active Wayland SDDM greeter within 10 minutes")

        # Strict post-boot checks: zero failed units, ZFS module runtime load, no kernel panic/oops, active ElyMalloc preload.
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

        # Host-side .comment audit against the exact /nix/store paths active in the guest.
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
        if require_elyld and audit_proc.returncode != 0:
            raise RuntimeError(
                f"ElyLD .comment audit failed (exit {audit_proc.returncode}):\n"
                + audit_proc.stdout
                + audit_proc.stderr
            )
        if require_elyld_kernel:
            kern_cmd = [sys.executable, "-B", str(audit_script)]
            if args.kernel_dev:
                kern_cmd += ["--kernel-dev", str(args.kernel_dev.resolve())]
            if runtime_paths.get("ELYMALLOC"):
                kern_cmd += ["--elf", runtime_paths["ELYMALLOC"]]
            if runtime_paths.get("KMOD_DIR"):
                kern_cmd += ["--modules", runtime_paths["KMOD_DIR"], "--module-limit", "50"]
            kern_proc = subprocess.run(kern_cmd, capture_output=True, text=True, check=False)
            (out / "elyld-kernel-audit.txt").write_text(kern_proc.stdout + kern_proc.stderr)
            if kern_proc.returncode != 0:
                raise RuntimeError(
                    f"ElyLD kernel/module/elymalloc .comment audit failed (exit {kern_proc.returncode}):\n"
                    + kern_proc.stdout
                    + kern_proc.stderr
                )

        qmp = Channel(out / "qmp.sock")
        json.loads(qmp.file.readline())
        qmp.command("qmp_capabilities")
        qmp.command("screendump", filename=str(out / "greeter.png"), format="png")
        print(f"PASS: active Wayland KDE login greeter, 0 failed units, ElyMalloc active; evidence: {out}")
    finally:
        try:
            code, text = guest("journalctl -b --no-pager; systemctl --failed --no-pager")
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
            import signal
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=20)
