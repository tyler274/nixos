#!/usr/bin/env python3
"""Differential Userspace ABI Oracle (`.#curie-abi-oracle`, M7.1 / P-TYL-15).

Runs the exact same static POSIX/Linux ABI conformance battery (`abi_oracle_guest`)
against the pinned Linux Firecracker oracle (`--linux-oracle`) and/or a Moss
kernel ELF (`--kernel <moss.elf>`), diffs per-case pass/fail status, and
enforces a monotonic pass ratchet against `oracle-ratchet.json` (hard-failing
on any regression of a previously passing test).
"""

from __future__ import annotations

import argparse
import errno
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Sequence

JSON_PREFIX = "CURIE_ABI_ORACLE_JSON="


def parse_abi_oracle_json(serial_text: str) -> dict | None:
    """Extract the last `CURIE_ABI_ORACLE_JSON={...}` payload from serial output."""
    cleaned = serial_text.replace("\r", "")
    matches = re.findall(r"^" + re.escape(JSON_PREFIX) + r"(\{.*\})$", cleaned, re.MULTILINE)
    if not matches:
        return None
    return json.loads(matches[-1])


def index_cases(report: dict) -> dict[str, dict]:
    return {c["name"]: c for c in (report.get("cases") or []) if isinstance(c, dict) and "name" in c}


def capability_cases(report: dict) -> dict[str, dict]:
    cases = report.get("cases")
    if not isinstance(cases, list) or not all(isinstance(c, dict) and isinstance(c.get("name"), str) for c in cases):
        return {}
    return index_cases(report)


def load_capability_ratchet(path: Path) -> dict:
    ratchet = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(ratchet, dict) or ratchet.get("suite") != "capability-sandbox":
        raise ValueError("Expected a capability sandbox baseline")
    cases = ratchet.get("cases")
    required = {"cap_fd_close_range_cloexec_hygiene", "cap_seccomp_strict_allowlist_containment", "vmm_dev_kvm_readiness"}
    if not isinstance(cases, dict) or set(cases) != required | {"cap_landlock_monotonic_drop"}:
        raise ValueError("Invalid capability inventory")
    if any(cases[name] != "pass" for name in required) or cases["cap_landlock_monotonic_drop"] not in ("pass", "skip"):
        raise ValueError("Invalid capability requirements")
    if ratchet.get("total") != len(cases) or ratchet.get("passed") != sum(v == "pass" for v in cases.values()):
        raise ValueError("Inconsistent capability baseline counts")
    return ratchet


def capability_errors(report: dict, ratchet: dict, *, linux: bool) -> list[str]:
    cases = report.get("cases")
    expected = set(ratchet["cases"])
    if not isinstance(cases, list) or len(cases) != len(expected) or set(capability_cases(report)) != expected:
        return ["Expected each of the four capability cases exactly once"]
    errors = []
    if report.get("total") != len(cases) or report.get("passed") != sum(c.get("status") == "pass" for c in cases):
        errors.append("Inconsistent capability counts")
    for c in cases:
        name = c["name"]
        if c.get("signal") != 0:
            errors.append(f"{name}: unexpected signal {c.get('signal')}")
        elif c.get("status") == "pass":
            if c.get("errno") != 0:
                errors.append(f"{name}: inconsistent pass errno={c.get('errno')}")
        elif linux:
            if not (name == "vmm_dev_kvm_readiness" and c.get("status") == "skip" and c.get("errno") == errno.ENOENT):
                errors.append(f"{name}: expected pass or absent KVM device, got {c.get('status')} errno={c.get('errno')}")
    return errors


def compare_with_ratchet(
    target_report: dict,
    ratchet: dict,
    linux_report: dict | None = None,
) -> dict:
    """Compare target (Moss) results against Linux oracle and monotonic ratchet."""
    capability = ratchet.get("suite") == "capability-sandbox"
    index = capability_cases if capability else index_cases
    target_cases = index(target_report)
    linux_cases = index(linux_report) if linux_report is not None else None
    ratchet_cases: dict[str, str] = dict(ratchet.get("cases") or {})

    linux_failures: list[str] = []
    if capability and linux_report is not None:
        linux_failures = capability_errors(linux_report, ratchet, linux=True)
    elif linux_cases is not None:
        for name, c in sorted(linux_cases.items()):
            if c.get("status") not in ("pass", "skip"):
                linux_failures.append(f"{name}: {c.get('detail', 'failed')} (errno={c.get('errno')}, sig={c.get('signal')})")

    regressions: list[str] = []
    improvements: list[str] = []
    known_gaps: list[str] = []
    passing: list[str] = []

    all_names = sorted(set(target_cases.keys()) | set(ratchet_cases.keys()))
    for name in all_names:
        expected = ratchet_cases.get(name)
        actual_obj = target_cases.get(name)
        actual = actual_obj.get("status") if actual_obj else "missing"

        if actual == "pass":
            passing.append(name)
            if expected != "pass":
                improvements.append(name)
        elif capability and name == "cap_landlock_monotonic_drop" and expected == "skip":
            if actual == "skip" and actual_obj.get("errno") == errno.ENOSYS and actual_obj.get("signal") == 0:
                known_gaps.append(f"{name}: skip (ENOSYS)")
            else:
                regressions.append(f"{name}: expected pass or ENOSYS skip, got {actual} errno={(actual_obj or {}).get('errno')}")
        elif actual == "skip" and expected == "skip" and not capability:
            pass
        else:
            if expected in ("pass", "skip"):
                detail = actual_obj.get("detail", "missing") if actual_obj else "missing from run"
                regressions.append(f"{name}: expected {expected} (ratchet), got {actual} ({detail})")
            else:
                detail = actual_obj.get("detail", actual) if actual_obj else "missing"
                known_gaps.append(f"{name}: {actual} ({detail})")

    suite_mismatch = capability_errors(target_report, ratchet, linux=False) if capability else []
    if linux_cases is not None and set(target_cases.keys()) != set(linux_cases.keys()):
        missing_in_target = sorted(set(linux_cases.keys()) - set(target_cases.keys()))
        extra_in_target = sorted(set(target_cases.keys()) - set(linux_cases.keys()))
        suite_mismatch.append(
            f"case set mismatch (missing_in_target={len(missing_in_target)}, extra_in_target={len(extra_in_target)})"
        )

    passed = (len(linux_failures) == 0) and (len(regressions) == 0) and (len(suite_mismatch) == 0)
    return {
        "passed": passed,
        "summary": {
            "target_passed": len(passing),
            "target_total": len(target_cases),
            "linux_passed": sum(1 for c in linux_cases.values() if c.get("status") == "pass") if linux_cases else None,
            "linux_total": len(linux_cases) if linux_cases else None,
            "ratchet_required": sum(1 for v in ratchet_cases.values() if v == "pass"),
            "regressions": len(regressions),
            "improvements": len(improvements),
            "known_gaps": len(known_gaps),
        },
        "linux_failures": linux_failures,
        "suite_mismatch": suite_mismatch,
        "regressions": regressions,
        "improvements": improvements,
        "known_gaps": known_gaps,
    }


def build_ratchet_payload(target_report: dict, linux_report: dict | None = None) -> dict:
    cases = {c["name"]: c["status"] for c in sorted(target_report.get("cases") or [], key=lambda x: x["name"])}
    return {
        "schema_version": 1,
        "target_kernel": {
            "sysname": target_report.get("sysname"),
            "release": target_report.get("release"),
            "machine": target_report.get("machine"),
        },
        "linux_oracle": (
            {
                "sysname": linux_report.get("sysname"),
                "release": linux_report.get("release"),
                "passed": linux_report.get("passed"),
                "total": linux_report.get("total"),
            }
            if linux_report
            else None
        ),
        "passed": sum(1 for v in cases.values() if v == "pass"),
        "total": len(cases),
        "cases": cases,
    }


def build_linux_fc_cmd(args: argparse.Namespace, log_path: Path) -> list[str]:
    if not args.guest_dir:
        raise ValueError("--guest-dir (or CURIE_ABI_ORACLE_GUEST) is required for --linux-oracle")
    guest = Path(args.guest_dir)
    cmd = [
        args.firecracker_runner,
        "--kernel",
        str((guest / "vmlinux").resolve()),
        "--initrd",
        str((guest / "initrd").resolve()),
        "--no-rootfs",
        "--vcpus",
        str(args.vcpus),
        "--mem-mib",
        str(args.mem_mib),
        "--timeout",
        str(args.timeout),
        "--log",
        str(log_path),
        "--no-symbolize",
    ]
    if args.quiet:
        cmd.append("--quiet")
    if getattr(args, "desktop_runtime_test", False):
        cmd.extend(["--extra-boot-args", "curie_desktop_runtime=1"])
    elif getattr(args, "capability_sandbox", False):
        cmd.extend(["--extra-boot-args", "curie_cap_sandbox=1"])
    return cmd


def build_moss_fc_cmd(args: argparse.Namespace, rw_rootfs: Path, log_path: Path) -> list[str]:
    if not args.kernel:
        raise ValueError("--kernel is required for Moss ABI oracle runs")
    boot_args = "console=ttyS0 init=/sbin/init"
    if getattr(args, "desktop_runtime_test", False):
        boot_args = "console=ttyS0 init=/sbin/init curie_desktop_runtime=1"
    elif getattr(args, "capability_sandbox", False):
        boot_args = "console=ttyS0 init=/sbin/init curie_cap_sandbox=1"
    cmd = [
        args.firecracker_runner,
        "--kernel",
        str(Path(args.kernel).resolve()),
        "--no-initrd",
        "--no-rootfs",
        "--rw-rootfs",
        str(rw_rootfs.resolve()),
        "--boot-args",
        boot_args,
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
    if getattr(args, "desktop_runtime_test", False):
        cmd.extend(["--extra-boot-args", "curie_desktop_runtime=1"])
    elif getattr(args, "capability_sandbox", False):
        cmd.extend(["--extra-boot-args", "curie_cap_sandbox=1"])
    return cmd


def run_firecracker_and_parse(cmd: Sequence[str], log_path: Path) -> tuple[int, dict | None]:
    rc = subprocess.call(list(cmd))
    serial_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
    return rc, parse_abi_oracle_json(serial_text)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--linux-oracle", action="store_true", help="Run battery on pinned Linux Firecracker oracle")
    ap.add_argument("--kernel", default=None, help="Run battery on a Moss kernel ELF")
    ap.add_argument(
        "--diff",
        action="store_true",
        help="Run BOTH --linux-oracle and --kernel and enforce monotonic oracle-ratchet.json",
    )
    ap.add_argument(
        "--capability-sandbox",
        action="store_true",
        help="Run M8.1/M8.2 capability/KVM/Landlock sandbox conformance suite instead of the 60-case ABI battery",
    )
    ap.add_argument(
        "--desktop-runtime-test",
        action="store_true",
        help="Run M7.3/M7.4 Wayland IPC, Pressure Vessel container, ntsync, DRM/uinput desktop runtime probe",
    )
    ap.add_argument("--guest-dir", default=os.environ.get("CURIE_ABI_ORACLE_GUEST"))
    ap.add_argument("--moss-rootfs", default=os.environ.get("CURIE_ABI_ORACLE_MOSS_ROOTFS"))
    ap.add_argument("--ratchet", default=os.environ.get("CURIE_ABI_ORACLE_RATCHET"))
    ap.add_argument("--desktop-ratchet", default=os.environ.get("CURIE_ABI_ORACLE_DESKTOP_RATCHET"))
    ap.add_argument("--update-ratchet", default=None, help="Write updated oracle-ratchet.json if no regressions")
    ap.add_argument("--firecracker-runner", default=os.environ.get("CURIE_FC_RUNNER", "curie-firecracker"))
    ap.add_argument("--vcpus", type=int, default=2)
    ap.add_argument("--mem-mib", type=int, default=512)
    ap.add_argument("--timeout", type=float, default=90.0)
    ap.add_argument("--out", default=None, help="Optional path to write full JSON report")
    ap.add_argument("--quiet", action="store_true", help="Suppress live serial stdout")
    ap.add_argument("--dry-run", action="store_true", help="Print invocation plan JSON and exit 0")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    if args.capability_sandbox and args.desktop_runtime_test:
        ap.error("--capability-sandbox and --desktop-runtime-test are mutually exclusive")
    run_linux = args.linux_oracle or args.diff or (not args.kernel)
    run_moss = bool(args.kernel) or args.diff
    if args.diff and not args.kernel:
        ap.error("--diff requires --kernel <moss.elf>")

    ratchet_data: dict = {"cases": {}}
    if args.capability_sandbox:
        args.ratchet = os.environ.get(
            "CURIE_ABI_ORACLE_CAPABILITY_RATCHET", str(Path(__file__).with_name("oracle-ratchet-capability.json"))
        )
        try:
            ratchet_data = load_capability_ratchet(Path(args.ratchet))
        except (OSError, ValueError) as err:
            ap.error(f"Cannot load capability ratchet: {err}")

    with tempfile.TemporaryDirectory(prefix="curie-abi-oracle.") as td:
        work = Path(td)
        linux_log = work / "linux-serial.log"
        moss_log = work / "moss-serial.log"
        moss_rw = work / "moss-rootfs.ext4"

        try:
            linux_cmd = build_linux_fc_cmd(args, linux_log) if run_linux else None
            if run_moss:
                if not args.moss_rootfs:
                    raise ValueError("--moss-rootfs (or CURIE_ABI_ORACLE_MOSS_ROOTFS) is required for --kernel runs")
                moss_cmd = build_moss_fc_cmd(args, moss_rw, moss_log)
            else:
                moss_cmd = None
        except ValueError as err:
            sys.stderr.write(f"curie-abi-oracle: {err}\n")
            return 2

        if args.dry_run:
            print(
                json.dumps(
                    {
                        "dry_run": True,
                        "run_linux": run_linux,
                        "run_moss": run_moss,
                        "linux_command": linux_cmd,
                        "moss_command": moss_cmd,
                        "ratchet": args.ratchet,
                    },
                    indent=2,
                )
            )
            return 0

        linux_report: dict | None = None
        moss_report: dict | None = None

        if linux_cmd is not None:
            rc, linux_report = run_firecracker_and_parse(linux_cmd, linux_log)
            if rc != 0 or linux_report is None:
                sys.stderr.write(f"curie-abi-oracle: Linux oracle failed (rc={rc})\n")
                return 1

        if moss_cmd is not None:
            shutil.copyfile(Path(args.moss_rootfs), moss_rw)
            rc, moss_report = run_firecracker_and_parse(moss_cmd, moss_log)
            if rc != 0 or moss_report is None:
                sys.stderr.write(f"curie-abi-oracle: Moss run failed (rc={rc})\n")
                return 1

        if moss_report is not None:
            if args.desktop_runtime_test and args.desktop_ratchet and Path(args.desktop_ratchet).is_file():
                ratchet_data = json.loads(Path(args.desktop_ratchet).read_text(encoding="utf-8"))
            elif not args.capability_sandbox and not args.desktop_runtime_test and args.ratchet and Path(args.ratchet).is_file():
                ratchet_data = json.loads(Path(args.ratchet).read_text(encoding="utf-8"))
            diff = compare_with_ratchet(moss_report, ratchet_data, linux_report=linux_report)
            if args.desktop_runtime_test:
                mode_str = "desktop-runtime-diff" if linux_report is not None else "desktop-runtime"
            elif args.capability_sandbox:
                mode_str = "capability-sandbox-diff"
            else:
                mode_str = "diff" if linux_report is not None else "moss"
            envelope = {
                "mode": mode_str,
                "passed": diff["passed"],
                "diff": diff,
                "linux": linux_report,
                "moss": moss_report,
            }
            if args.update_ratchet and not args.capability_sandbox and diff["passed"]:
                out_r = Path(args.update_ratchet)
                out_r.parent.mkdir(parents=True, exist_ok=True)
                out_r.write_text(
                    json.dumps(build_ratchet_payload(moss_report, linux_report), indent=2) + "\n",
                    encoding="utf-8",
                )
        else:
            assert linux_report is not None
            if args.capability_sandbox:
                linux_failures = capability_errors(linux_report, ratchet_data, linux=True)
            else:
                linux_failures = [
                    f"{n}: {c.get('detail', 'failed')}"
                    for n, c in sorted(index_cases(linux_report).items())
                    if c.get("status") not in ("pass", "skip")
                ]
            envelope = {
                "mode": "desktop-runtime" if args.desktop_runtime_test else ("capability-sandbox" if args.capability_sandbox else "linux-oracle"),
                "passed": len(linux_failures) == 0,
                "linux_failures": linux_failures,
                "linux": linux_report,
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
        return 0 if envelope["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
