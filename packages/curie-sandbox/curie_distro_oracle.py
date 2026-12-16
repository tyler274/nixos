#!/usr/bin/env python3
"""Multi-Distro Firecracker Boot & Runtime Oracle (`.#curie-distro-oracle`, M7.3).

Unprivileged Firecracker KVM harness that boots arbitrary unpacked OCI/rootfs
directories or tarballs (Debian, Ubuntu, Fedora, Bazzite, CachyOS, NixOS, or
the built-in zero-network `--sample` glibc rootfs) on either the pinned Linux
6.18.67 `--linux-oracle` or a Moss kernel ELF (`--kernel <moss.elf>`), emitting
structured JSON reporting distro metadata, dynamic linker/glibc health,
coreutils & writable `/tmp`, detected package managers, and optional `--cmd`.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from typing import Sequence

JSON_PREFIX = "CURIE_DISTRO_ORACLE_JSON="
PROFILE_JSON_PREFIX = "CURIE_DISTRO_PROFILE_JSON="

KNOWN_PACKAGE_MANAGERS = ("apt-get", "dpkg", "dnf", "rpm", "pacman", "apk", "nix", "rpm-ostree")

DISTRO_PROFILE_ORDER = ("debian", "fedora", "bazzite", "cachyos")

DISTRO_PROFILES: dict[str, dict[str, object]] = {
    "debian": {
        "os_release": (
            'NAME="Debian GNU/Linux"\n'
            "ID=debian\n"
            'VERSION_ID="13"\n'
            'PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\n'
        ),
        "dirs": ("var/lib/dpkg",),
    },
    "fedora": {
        "os_release": (
            'NAME="Fedora Linux"\n'
            "ID=fedora\n"
            'VERSION_ID="42"\n'
            'PRETTY_NAME="Fedora Linux 42 (Workstation Edition)"\n'
        ),
        "dirs": ("var/lib/rpm",),
    },
    "bazzite": {
        "os_release": (
            'NAME="Bazzite"\n'
            "ID=bazzite\n"
            'VERSION_ID="42"\n'
            "VARIANT_ID=desktop\n"
            'PRETTY_NAME="Bazzite 42 (Fedora Atomic)"\n'
        ),
        "dirs": ("ostree/deploy/bazzite",),
    },
    "cachyos": {
        "os_release": (
            'NAME="CachyOS Linux"\n'
            "ID=cachyos\n"
            'PRETTY_NAME="CachyOS Linux (x86-64-v4)"\n'
        ),
        "dirs": ("etc/pacman.d",),
    },
}

PROBE_SCRIPT_TEMPLATE = r"""#!/bin/sh
PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
export PATH

if [ "$$" -eq 1 ]; then
  mkdir -p /proc /sys /dev /tmp 2>/dev/null || true
  mount -t proc proc /proc 2>/dev/null || true
fi

json_escape() {
  printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g' | tr '\n\r' '  '
}

os_id="unknown"
os_name="unknown"
os_ver=""
if [ -r /etc/os-release ]; then
  while IFS='=' read -r k v; do
    v=$(printf '%s' "$v" | sed 's/^"//; s/"$//')
    case "$k" in
      ID) os_id="$v" ;;
      PRETTY_NAME) os_name="$v" ;;
      VERSION_ID) os_ver="$v" ;;
    esac
  done < /etc/os-release
fi

sys_s="$(uname -s 2>/dev/null || echo unknown)"
sys_r="$(uname -r 2>/dev/null || echo unknown)"
sys_m="$(uname -m 2>/dev/null || echo unknown)"

tmp_rw_ok="false"
mkdir -p /tmp 2>/dev/null || true
if printf 'curie-distro-rw\n' > /tmp/.curie-probe 2>/dev/null && grep -q 'curie-distro-rw' /tmp/.curie-probe 2>/dev/null; then
  tmp_rw_ok="true"
  rm -f /tmp/.curie-probe 2>/dev/null || true
fi

ld_path=""
for cand in /lib64/ld-linux-x86-64.so.2 /lib/x86_64-linux-gnu/ld-linux-x86-64.so.2 /lib/ld-musl-x86_64.so.1; do
  if [ -e "$cand" ]; then
    ld_path="$cand"
    break
  fi
done

pkg_json=""
for pm in apt-get dpkg dnf rpm pacman apk nix rpm-ostree; do
  if command -v "$pm" >/dev/null 2>&1; then
    if [ -n "$pkg_json" ]; then
      pkg_json="${pkg_json},\"${pm}\""
    else
      pkg_json="\"${pm}\""
    fi
  fi
done

custom_ran="false"
custom_rc=0
if [ -n "__CUSTOM_CMD_B64__" ]; then
  custom_ran="true"
  cmd_str="$(printf '%s' "__CUSTOM_CMD_B64__" | base64 -d 2>/dev/null || true)"
  if [ -n "$cmd_str" ]; then
    /bin/sh -c "$cmd_str"
    custom_rc="$?"
  else
    custom_rc=126
  fi
fi

printf '\nCURIE_DISTRO_ORACLE_JSON={"boot_ok":true,"shell_ok":true,"tmp_rw_ok":%s,"os_id":"%s","os_name":"%s","os_version":"%s","kernel":{"sysname":"%s","release":"%s","machine":"%s"},"dynamic_linker":"%s","package_managers":[%s],"custom_cmd_ran":%s,"custom_cmd_rc":%s}\n' \
  "$tmp_rw_ok" \
  "$(json_escape "$os_id")" \
  "$(json_escape "$os_name")" \
  "$(json_escape "$os_ver")" \
  "$(json_escape "$sys_s")" \
  "$(json_escape "$sys_r")" \
  "$(json_escape "$sys_m")" \
  "$(json_escape "$ld_path")" \
  "$pkg_json" \
  "$custom_ran" \
  "$custom_rc"

rc=0
if [ "$tmp_rw_ok" != "true" ]; then
  rc=10
elif [ "$custom_rc" -ne 0 ]; then
  rc="$custom_rc"
fi

if [ "$$" -eq 1 ]; then
  printf 'CURIE_FC_EXIT=%s\n' "$rc"
fi
exit "$rc"
"""


def parse_os_release(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def parse_distro_oracle_json(serial_text: str) -> dict | None:
    cleaned = serial_text.replace("\r", "")
    matches = re.findall(r"^" + re.escape(JSON_PREFIX) + r"(\{.*\})$", cleaned, re.MULTILINE)
    if not matches:
        return None
    return json.loads(matches[-1])


def parse_distro_profile_json(serial_text: str) -> dict | None:
    cleaned = serial_text.replace("\r", "")
    matches = re.findall(r"^" + re.escape(PROFILE_JSON_PREFIX) + r"(\{.*\})$", cleaned, re.MULTILINE)
    if not matches:
        return None
    return json.loads(matches[-1])


def render_probe_script(custom_cmd: str | None = None) -> str:
    b64 = base64.b64encode(custom_cmd.encode("utf-8")).decode("ascii") if custom_cmd else ""
    return PROBE_SCRIPT_TEMPLATE.replace("__CUSTOM_CMD_B64__", b64)


def safe_extract_tarball(tar_path: Path, dst_dir: Path) -> None:
    """Safely unpack a distro/OCI tarball unprivileged, rejecting path traversal."""
    dst_resolved = dst_dir.resolve()
    name = tar_path.name.lower()
    if name.endswith(".zst") or name.endswith(".zstd"):
        # Use external zstd + tar for .tar.zst (Python stdlib tarfile lacks zstd <3.14).
        proc = subprocess.run(["tar", "--zstd", "-tf", str(tar_path)], check=True, text=True, capture_output=True)
        for member in proc.stdout.splitlines():
            m = member
            while m.startswith("./"):
                m = m[2:]
            if m.startswith("/") or ".." in Path(m).parts:
                raise ValueError(f"Unsafe path in tarball {tar_path}: {member!r}")
        subprocess.run(
            ["tar", "--zstd", "-xf", str(tar_path), "-C", str(dst_dir), "--no-same-owner", "--no-same-permissions"],
            check=True,
        )
        return

    with tarfile.open(tar_path, "r:*") as tf:
        safe_members = []
        for member in tf.getmembers():
            # Skip special device nodes when extracting unprivileged.
            if member.isdev():
                continue
            rel = member.name
            while rel.startswith("./"):
                rel = rel[2:]
            if rel.startswith("/") or ".." in Path(rel).parts:
                raise ValueError(f"Unsafe path in tarball {tar_path}: {member.name!r}")
            target = (dst_resolved / rel).resolve()
            if target != dst_resolved and dst_resolved not in target.parents:
                raise ValueError(f"Path escapes destination in {tar_path}: {member.name!r}")
            if member.islnk():
                link_rel = member.linkname
                while link_rel.startswith("./"):
                    link_rel = link_rel[2:]
                if link_rel.startswith("/") or ".." in Path(link_rel).parts:
                    raise ValueError(f"Unsafe hardlink target in tarball {tar_path}: {member.linkname!r}")
                link_target = (dst_resolved / link_rel).resolve()
                if link_target != dst_resolved and dst_resolved not in link_target.parents:
                    raise ValueError(f"Hardlink escapes destination in {tar_path}: {member.linkname!r}")
            safe_members.append(member)
        tf.extractall(path=dst_dir, members=safe_members, numeric_owner=False, filter="tar")


def make_tree_user_writable(root: Path) -> None:
    """Ensure copied read-only Nix store directories can be staged and cleaned up."""
    try:
        os.chmod(root, os.stat(root, follow_symlinks=False).st_mode | 0o700)
    except OSError:
        pass
    for cur, dirs, files in os.walk(root):
        cur_p = Path(cur)
        for name in dirs:
            p = cur_p / name
            if not p.is_symlink():
                try:
                    os.chmod(p, p.lstat().st_mode | 0o700)
                except OSError:
                    pass
        for name in files:
            p = cur_p / name
            if not p.is_symlink():
                try:
                    os.chmod(p, p.lstat().st_mode | 0o200)
                except OSError:
                    pass


def stage_rootfs_to_ext4(
    source: Path,
    ext4_out: Path,
    custom_cmd: str | None = None,
    size_mb: int | None = None,
    profile_name: str | None = None,
) -> int:
    """Stage a rootfs directory or tarball + probe script into a writable ext4 image."""
    with tempfile.TemporaryDirectory(prefix="curie-distro-stage.") as td:
        stage = Path(td) / "rootfs"
        stage.mkdir(parents=True)
        if source.is_dir():
            shutil.copytree(source, stage, symlinks=True, dirs_exist_ok=True)
            make_tree_user_writable(stage)
        elif source.is_file():
            safe_extract_tarball(source, stage)
            make_tree_user_writable(stage)
        else:
            raise FileNotFoundError(f"Rootfs source not found: {source}")

        if profile_name is not None:
            prof = DISTRO_PROFILES[profile_name]
            (stage / "etc").mkdir(parents=True, exist_ok=True)
            (stage / "etc" / "os-release").write_text(str(prof["os_release"]), encoding="utf-8")
            for rel_dir in prof["dirs"]:  # type: ignore[attr-defined]
                (stage / str(rel_dir)).mkdir(parents=True, exist_ok=True)

        for sub in ("proc", "sys", "dev", "tmp"):
            (stage / sub).mkdir(exist_ok=True)
        os.chmod(stage / "tmp", 0o1777)

        probe_path = stage / "curie-distro-probe.sh"
        probe_path.write_text(render_probe_script(custom_cmd), encoding="utf-8")
        os.chmod(probe_path, 0o755)

        total_bytes = 0
        for root, _dirs, files in os.walk(stage):
            for f in files:
                fp = Path(root) / f
                if not fp.is_symlink():
                    try:
                        total_bytes += fp.stat().st_size
                    except OSError:
                        pass
        auto_mb = max(64, int((total_bytes * 1.45) / (1024 * 1024)) + 48)
        final_mb = max(size_mb, auto_mb) if size_mb else auto_mb
        subprocess.run(
            ["mkfs.ext4", "-F", "-q", "-d", str(stage), str(ext4_out), f"{final_mb}M"],
            check=True,
        )
        return final_mb


def build_firecracker_cmd(
    args: argparse.Namespace,
    ext4_img: Path,
    log_path: Path,
    use_linux_oracle: bool | None = None,
) -> list[str]:
    cmd = [
        args.firecracker_runner,
        "--vcpus",
        str(args.vcpus),
        "--mem-mib",
        str(args.mem_mib),
        "--timeout",
        str(args.timeout),
        "--log",
        str(log_path),
    ]
    if args.quiet:
        cmd.append("--quiet")

    linux_mode = use_linux_oracle if use_linux_oracle is not None else (args.linux_oracle or not args.kernel)
    if linux_mode:
        if not args.guest_dir:
            raise ValueError("--guest-dir (or CURIE_DISTRO_ORACLE_GUEST) is required for --linux-oracle")
        guest = Path(args.guest_dir)
        cmd.extend(
            [
                "--kernel",
                str((guest / "vmlinux").resolve()),
                "--initrd",
                str((guest / "initrd").resolve()),
                "--no-rootfs",
                "--rw-rootfs",
                str(ext4_img.resolve()),
                "--no-symbolize",
            ]
        )
    else:
        cmd.extend(
            [
                "--kernel",
                str(Path(args.kernel).resolve()),
                "--no-initrd",
                "--no-rootfs",
                "--rw-rootfs",
                str(ext4_img.resolve()),
                "--boot-args",
                "console=ttyS0 init=/curie-distro-probe.sh",
            ]
        )
    return cmd


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--rootfs", default=None, help="Unpacked distro rootfs directory or .tar/.tar.gz/.tar.xz/.tar.zst")
    ap.add_argument(
        "--sample",
        action="store_true",
        help="Use the built-in zero-network Nix-built glibc+coreutils sample rootfs",
    )
    ap.add_argument(
        "--distro-matrix",
        choices=(*DISTRO_PROFILE_ORDER, "all"),
        default=None,
        help="Run zero-network synthetic distro profile matrix (debian, fedora, bazzite, cachyos, or all)",
    )
    ap.add_argument("--linux-oracle", action="store_true", help="Boot rootfs on pinned Linux 6.18.67 Firecracker oracle")
    ap.add_argument("--kernel", default=None, help="Boot rootfs on a Moss kernel ELF instead of Linux oracle")
    ap.add_argument(
        "--diff",
        action="store_true",
        help="In --distro-matrix mode, run BOTH --linux-oracle and --kernel and report Linux pass vs Moss pass/gap",
    )
    ap.add_argument("--cmd", default=None, help="Optional shell command to run inside the distro rootfs")
    ap.add_argument("--size-mb", type=int, default=None, help="Minimum ext4 image size in MiB (auto-sized if omitted)")
    ap.add_argument("--guest-dir", default=os.environ.get("CURIE_DISTRO_ORACLE_GUEST"))
    ap.add_argument("--sample-rootfs", default=os.environ.get("CURIE_DISTRO_ORACLE_SAMPLE_ROOTFS"))
    ap.add_argument("--firecracker-runner", default=os.environ.get("CURIE_FC_RUNNER", "curie-firecracker"))
    ap.add_argument("--vcpus", type=int, default=2)
    ap.add_argument("--mem-mib", type=int, default=512)
    ap.add_argument("--timeout", type=float, default=60.0)
    ap.add_argument("--out", default=None, help="Optional path to write structured JSON report")
    ap.add_argument("--log", default=None, help="Optional path to preserve Firecracker serial log")
    ap.add_argument("--quiet", action="store_true", help="Suppress live serial stdout")
    ap.add_argument("--dry-run", action="store_true", help="Print invocation plan JSON and exit 0")
    return ap


def run_single_profile(
    args: argparse.Namespace,
    source: Path,
    profile_name: str,
    use_linux_oracle: bool,
    work_dir: Path,
) -> dict:
    ext4_img = work_dir / f"{profile_name}-{'linux' if use_linux_oracle else 'moss'}.ext4"
    log_path = work_dir / f"{profile_name}-{'linux' if use_linux_oracle else 'moss'}.log"
    cmd = build_firecracker_cmd(args, ext4_img, log_path, use_linux_oracle=use_linux_oracle)
    profile_cmd = f"/bin/curie-distro-profile-probe {profile_name}"
    ext4_mb = stage_rootfs_to_ext4(
        source,
        ext4_img,
        custom_cmd=profile_cmd,
        size_mb=args.size_mb,
        profile_name=profile_name,
    )
    rc = subprocess.call(cmd)
    serial_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
    probe = parse_distro_oracle_json(serial_text)
    prof_report = parse_distro_profile_json(serial_text)
    all_passed = bool(
        rc == 0
        and probe is not None
        and probe.get("boot_ok")
        and probe.get("tmp_rw_ok")
        and prof_report is not None
        and prof_report.get("passed")
    )
    status = "pass" if all_passed else ("fail" if use_linux_oracle else "gap")
    return {
        "profile": profile_name,
        "status": status,
        "passed": all_passed,
        "fc_rc": rc,
        "ext4_size_mb": ext4_mb,
        "probe": probe,
        "profile_checks": prof_report,
    }


def main(argv: Sequence[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    if args.diff and not args.kernel:
        ap.error("--diff requires --kernel <moss.elf>")

    if args.distro_matrix:
        selected = list(DISTRO_PROFILE_ORDER) if args.distro_matrix == "all" else [args.distro_matrix]
        source_str = args.rootfs or args.sample_rootfs
        if not source_str:
            ap.error("--distro-matrix requires --sample-rootfs (or CURIE_DISTRO_ORACLE_SAMPLE_ROOTFS) or --rootfs")
        source = Path(source_str)
        run_linux = args.linux_oracle or args.diff or (not args.kernel)
        run_moss = bool(args.kernel) or args.diff

        with tempfile.TemporaryDirectory(prefix="curie-distro-matrix.") as td:
            work = Path(td)
            try:
                linux_cmds = (
                    {
                        p: build_firecracker_cmd(args, work / f"{p}-linux.ext4", work / f"{p}-linux.log", use_linux_oracle=True)
                        for p in selected
                    }
                    if run_linux
                    else {}
                )
                moss_cmds = (
                    {
                        p: build_firecracker_cmd(args, work / f"{p}-moss.ext4", work / f"{p}-moss.log", use_linux_oracle=False)
                        for p in selected
                    }
                    if run_moss
                    else {}
                )
            except ValueError as err:
                sys.stderr.write(f"curie-distro-oracle: {err}\n")
                return 2

            if args.dry_run:
                print(
                    json.dumps(
                        {
                            "dry_run": True,
                            "mode": "distro-matrix-diff" if (run_linux and run_moss) else ("distro-matrix-linux" if run_linux else "distro-matrix-moss"),
                            "profiles": selected,
                            "source": str(source),
                            "linux_commands": linux_cmds,
                            "moss_commands": moss_cmds,
                        },
                        indent=2,
                    )
                )
                return 0

            if not source.exists():
                sys.stderr.write(f"curie-distro-oracle: rootfs source not found: {source}\n")
                return 2

            linux_results = (
                [run_single_profile(args, source, p, True, work) for p in selected] if run_linux else []
            )
            moss_results = (
                [run_single_profile(args, source, p, False, work) for p in selected] if run_moss else []
            )

            linux_ok = all(r["passed"] for r in linux_results) if run_linux else True
            envelope: dict[str, object] = {
                "mode": "distro-matrix-diff" if (run_linux and run_moss) else ("distro-matrix-linux" if run_linux else "distro-matrix-moss"),
                "passed": linux_ok,
                "profiles": selected,
            }
            if run_linux:
                envelope["linux"] = {
                    "passed": sum(1 for r in linux_results if r["passed"]),
                    "total": len(linux_results),
                    "results": linux_results,
                }
            if run_moss:
                envelope["moss"] = {
                    "passed": sum(1 for r in moss_results if r["passed"]),
                    "gaps": sum(1 for r in moss_results if not r["passed"]),
                    "total": len(moss_results),
                    "results": moss_results,
                }
            rendered = json.dumps(envelope, indent=2) + "\n"
            if args.out:
                out_p = Path(args.out)
                out_p.parent.mkdir(parents=True, exist_ok=True)
                out_p.write_text(rendered, encoding="utf-8")
            try:
                os.set_blocking(sys.stdout.fileno(), True)
            except OSError:
                pass
            print(rendered, end="")
            return 0 if linux_ok else 1

    source_str = args.rootfs or (args.sample_rootfs if args.sample else None)
    if not source_str:
        ap.error("pass --rootfs <dir|tarball> or --sample")
    source = Path(source_str)

    mode = "linux-oracle" if (args.linux_oracle or not args.kernel) else "custom-kernel"

    with tempfile.TemporaryDirectory(prefix="curie-distro-oracle.") as td:
        work = Path(td)
        ext4_img = work / "distro-rootfs.ext4"
        log_path = Path(args.log).resolve() if args.log else (work / "serial.log")

        try:
            cmd = build_firecracker_cmd(args, ext4_img, log_path)
        except ValueError as err:
            sys.stderr.write(f"curie-distro-oracle: {err}\n")
            return 2

        if args.dry_run:
            print(
                json.dumps(
                    {
                        "dry_run": True,
                        "mode": mode,
                        "source": str(source),
                        "custom_cmd": args.cmd,
                        "command": cmd,
                    },
                    indent=2,
                )
            )
            return 0

        if not source.exists():
            sys.stderr.write(f"curie-distro-oracle: rootfs source not found: {source}\n")
            return 2

        ext4_mb = stage_rootfs_to_ext4(source, ext4_img, custom_cmd=args.cmd, size_mb=args.size_mb)
        rc = subprocess.call(cmd)
        serial_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
        probe = parse_distro_oracle_json(serial_text)
        if probe is None:
            sys.stderr.write(f"curie-distro-oracle: missing CURIE_DISTRO_ORACLE_JSON (rc={rc})\n")
            return rc if rc != 0 else 1

        passed = (
            rc == 0
            and bool(probe.get("boot_ok"))
            and bool(probe.get("shell_ok"))
            and bool(probe.get("tmp_rw_ok"))
            and int(probe.get("custom_cmd_rc", 0)) == 0
        )
        envelope = {
            "mode": mode,
            "passed": passed,
            "source": str(source),
            "ext4_size_mb": ext4_mb,
            "probe": probe,
        }
        rendered = json.dumps(envelope, indent=2) + "\n"
        if args.out:
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(rendered, encoding="utf-8")
        try:
            os.set_blocking(sys.stdout.fileno(), True)
        except OSError:
            pass
        print(rendered, end="")
        return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
