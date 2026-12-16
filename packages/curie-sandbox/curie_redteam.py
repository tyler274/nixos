#!/usr/bin/env python3
"""Sandboxed Exploit-Mitigation Red-Team Suite (`.#curie-redteam`, M7.8).

Runs `redteam_guest` inside Firecracker Linux (`--linux-oracle`) and/or Moss
(`--kernel <moss.elf>`), diffs exploit-mitigation pass/fail results against
`security-ratchet.json`, and optionally writes a `--repro-bundle` (`--archive-always`).
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Sequence

JSON_PREFIX = "CURIE_REDTEAM_JSON="


def parse_redteam_json(serial_text: str) -> dict | None:
    cleaned = serial_text.replace("\r", "")
    matches = re.findall(r"^" + re.escape(JSON_PREFIX) + r"(\{.*\})$", cleaned, re.MULTILINE)
    if not matches:
        return None
    return json.loads(matches[-1])


def index_cases(report: dict) -> dict[str, dict]:
    return {c["name"]: c for c in (report.get("cases") or []) if isinstance(c, dict) and "name" in c}


def linux_reference_error(report: dict, expected: set[str] | None = None) -> str | None:
    # The standard Firecracker initrd omits KVM. No other skip is expected.
    cases = report.get("cases")
    total = len(expected) if expected else 26
    if not isinstance(cases, list) or len(cases) != total or report.get("total") != total:
        return f"Expected {total} Linux conformance cases"
    names = {c["name"] for c in cases if isinstance(c, dict) and isinstance(c.get("name"), str)}
    if len(names) != total or (expected is not None and names != expected):
        return f"Expected {total} distinct Linux conformance cases matching the inventory"
    skipped = [c["name"] for c in cases if c.get("status") == "skip"]
    if skipped and skipped != ["kvm_invalid_memslot_and_kptr_uaccess"]:
        return "Unexpected Linux conformance skips: " + ", ".join(skipped)
    passed = sum(c.get("status") == "pass" for c in cases)
    if passed != total - len(skipped) or report.get("passed") != passed:
        return "Expected all Linux cases to pass except an optional KVM skip"
    return None


def compare_with_ratchet(
    target_report: dict,
    ratchet: dict,
    linux_report: dict | None = None,
    *,
    race_torture: bool = False,
) -> dict:
    target_cases = index_cases(target_report)
    linux_cases = index_cases(linux_report) if linux_report is not None else None
    ratchet_cases: dict[str, str] = dict(ratchet.get("cases") or {})

    linux_failures: list[str] = []
    if linux_cases is not None:
        if not race_torture:
            error = linux_reference_error(linux_report, set(ratchet_cases) or None)
            if error:
                linux_failures.append(error)
        for name, c in sorted(linux_cases.items()):
            if c.get("status") not in ("pass", "skip"):
                linux_failures.append(f"{name}: {c.get('detail', 'failed')} (errno={c.get('errno')}, sig={c.get('signal')})")

    regressions: list[str] = []
    improvements: list[str] = []
    known_gaps: list[str] = []
    passing: list[str] = []

    for name in sorted(set(target_cases.keys()) | set(ratchet_cases.keys())):
        expected = ratchet_cases.get(name)
        actual_obj = target_cases.get(name)
        actual = actual_obj.get("status") if actual_obj else "missing"

        if actual == "pass":
            passing.append(name)
            if expected != "pass":
                improvements.append(name)
        else:
            detail = actual_obj.get("detail", actual) if actual_obj else "missing"
            if expected == "pass":
                regressions.append(f"{name}: expected pass (security-ratchet), got {actual} ({detail})")
            else:
                known_gaps.append(f"{name}: {actual} ({detail})")

    suite_mismatch: list[str] = []
    if linux_cases is not None and set(target_cases.keys()) != set(linux_cases.keys()):
        suite_mismatch.append("case set mismatch between Linux and Moss red-team runs")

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


def _write_repro_bundle(
    bundle_dir: Path,
    args: argparse.Namespace,
    report: dict,
    passed: bool,
    serial_log_text: str | None = None,
) -> None:
    bundle_dir.mkdir(parents=True, exist_ok=True)
    replay_cmd: list[str] = ["curie-redteam"]
    if args.diff:
        replay_cmd.append("--diff")
    elif args.linux_oracle or not args.kernel:
        replay_cmd.append("--linux-oracle")
    if getattr(args, "race_torture", False):
        replay_cmd.append("--race-torture")
    if args.kernel:
        replay_cmd.extend(["--kernel", str(Path(args.kernel).resolve())])
    if args.ratchet:
        replay_cmd.extend(["--ratchet", str(Path(args.ratchet).resolve())])

    manifest = {
        "schema_version": 1,
        "tool": "curie-redteam",
        "mode": report.get("mode", "unknown"),
        "passed": passed,
        "kernel": str(Path(args.kernel).resolve()) if args.kernel else None,
        "replay_command": replay_cmd,
    }
    (bundle_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (bundle_dir / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if serial_log_text is not None:
        (bundle_dir / "serial.log").write_text(serial_log_text, encoding="utf-8")
    replay_sh = bundle_dir / "replay.sh"
    replay_sh.write_text("#!/usr/bin/env sh\nset -eu\nexec " + " ".join(shlex.quote(c) for c in replay_cmd) + " \"$@\"\n", encoding="utf-8")
    os.chmod(replay_sh, 0o755)


def build_linux_fc_cmd(args: argparse.Namespace, log_path: Path) -> list[str]:
    if not args.guest_dir:
        raise ValueError("--guest-dir (or CURIE_REDTEAM_GUEST) is required for --linux-oracle")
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
    if getattr(args, "race_torture", False):
        cmd.extend(["--extra-boot-args", "curie_race_torture=1"])
    return cmd


def build_moss_fc_cmd(args: argparse.Namespace, rw_rootfs: Path, log_path: Path) -> list[str]:
    if not args.kernel:
        raise ValueError("--kernel is required for Moss red-team runs")
    cmd = [
        args.firecracker_runner,
        "--kernel",
        str(Path(args.kernel).resolve()),
        "--no-initrd",
        "--no-rootfs",
        "--rw-rootfs",
        str(rw_rootfs.resolve()),
        "--boot-args",
        "console=ttyS0 init=/sbin/init",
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
    if getattr(args, "race_torture", False):
        cmd.extend(["--extra-boot-args", "curie_race_torture=1"])
    return cmd


def _run_fc(cmd: Sequence[str], log_path: Path) -> tuple[int, dict | None]:
    rc = subprocess.call(list(cmd))
    serial_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
    return rc, parse_redteam_json(serial_text)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="curie-redteam", description=__doc__)
    ap.add_argument("--linux-oracle", action="store_true", help="Run red-team suite on pinned Linux Firecracker oracle")
    ap.add_argument("--kernel", default=None, help="Run red-team suite on a Moss kernel ELF")
    ap.add_argument("--diff", action="store_true", help="Run BOTH --linux-oracle and --kernel and enforce security-ratchet.json")
    ap.add_argument("--race-torture", action="store_true", help="Run multi-threaded syscall/ioctl/VFS/mmap race torture suite")
    ap.add_argument("--guest-dir", default=os.environ.get("CURIE_REDTEAM_GUEST"))
    ap.add_argument("--moss-rootfs", default=os.environ.get("CURIE_REDTEAM_MOSS_ROOTFS"))
    ap.add_argument("--ratchet", default=os.environ.get("CURIE_REDTEAM_RATCHET"))
    ap.add_argument("--update-ratchet", default=None, help="Write updated security-ratchet.json if no regressions")
    ap.add_argument("--repro-bundle", default=None, help="Write manifest.json, report.json, and replay.sh on failure")
    ap.add_argument("--archive-always", action="store_true", help="Write --repro-bundle even when passing")
    ap.add_argument("--firecracker-runner", default=os.environ.get("CURIE_FC_RUNNER", "curie-firecracker"))
    ap.add_argument("--vcpus", type=int, default=2)
    ap.add_argument("--mem-mib", type=int, default=512)
    ap.add_argument("--timeout", type=float, default=60.0)
    ap.add_argument("--out", default=None, help="Optional path to write full JSON report")
    ap.add_argument("--quiet", action="store_true", help="Suppress live serial stdout")
    ap.add_argument("--dry-run", action="store_true", help="Print invocation plan JSON and exit 0")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.diff and not args.kernel:
        ap.error("--diff requires --kernel <moss.elf>")

    run_linux = args.linux_oracle or args.diff or (not args.kernel)
    run_moss = bool(args.kernel) or args.diff

    with tempfile.TemporaryDirectory(prefix="curie-redteam.") as td:
        work = Path(td)
        linux_log = work / "linux-serial.log"
        moss_log = work / "moss-serial.log"
        moss_rw = work / "moss-rootfs.ext4"

        try:
            linux_cmd = build_linux_fc_cmd(args, linux_log) if run_linux else None
            if run_moss:
                if not args.moss_rootfs:
                    raise ValueError("--moss-rootfs (or CURIE_REDTEAM_MOSS_ROOTFS) is required for --kernel runs")
                moss_cmd = build_moss_fc_cmd(args, moss_rw, moss_log)
            else:
                moss_cmd = None
        except ValueError as err:
            sys.stderr.write(f"curie-redteam: {err}\n")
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
            rc, linux_report = _run_fc(linux_cmd, linux_log)
            if rc != 0 or linux_report is None:
                serial_txt = linux_log.read_text(encoding="utf-8", errors="replace") if linux_log.is_file() else ""
                if args.repro_bundle:
                    _write_repro_bundle(
                        Path(args.repro_bundle),
                        args,
                        {"mode": "race-torture" if args.race_torture else "linux-oracle", "passed": False, "rc": rc, "error": f"Linux oracle failed (rc={rc})"},
                        False,
                        serial_log_text=serial_txt,
                    )
                sys.stderr.write(f"curie-redteam: Linux oracle failed (rc={rc})\n")
                return 1

        if moss_cmd is not None:
            shutil.copyfile(Path(args.moss_rootfs), moss_rw)
            rc, moss_report = _run_fc(moss_cmd, moss_log)
            if rc != 0 or moss_report is None:
                serial_txt = moss_log.read_text(encoding="utf-8", errors="replace") if moss_log.is_file() else ""
                if args.repro_bundle:
                    fail_mode = ("race-torture-diff" if linux_report is not None else "race-torture") if args.race_torture else ("diff" if linux_report is not None else "moss")
                    _write_repro_bundle(
                        Path(args.repro_bundle),
                        args,
                        {"mode": fail_mode, "passed": False, "rc": rc, "error": f"Moss run failed (rc={rc})"},
                        False,
                        serial_log_text=serial_txt,
                    )
                sys.stderr.write(f"curie-redteam: Moss run failed (rc={rc})\n")
                return 1

        if moss_report is not None:
            ratchet_data: dict = {"cases": {}}
            if args.race_torture:
                ratchet_data = {
                    "cases": {
                        c["name"]: "pass"
                        for c in (moss_report.get("cases") or [])
                        if isinstance(c, dict) and "name" in c
                    }
                }
            elif args.ratchet and Path(args.ratchet).is_file():
                ratchet_data = json.loads(Path(args.ratchet).read_text(encoding="utf-8"))
            diff = compare_with_ratchet(moss_report, ratchet_data, linux_report=linux_report, race_torture=args.race_torture)
            if args.race_torture and not ratchet_data["cases"]:
                diff["passed"] = False
            if args.race_torture:
                mode_str = "race-torture-diff" if linux_report is not None else "race-torture"
            else:
                mode_str = "diff" if linux_report is not None else "moss"
            envelope = {
                "mode": mode_str,
                "passed": diff["passed"],
                "diff": diff,
                "linux": linux_report,
                "moss": moss_report,
            }
            if args.update_ratchet and not args.race_torture and diff["passed"]:
                out_r = Path(args.update_ratchet)
                out_r.parent.mkdir(parents=True, exist_ok=True)
                out_r.write_text(json.dumps(build_ratchet_payload(moss_report, linux_report), indent=2) + "\n", encoding="utf-8")
        else:
            assert linux_report is not None
            linux_cases = index_cases(linux_report)
            linux_failures = [
                f"{n}: {c.get('detail', 'failed')}"
                for n, c in sorted(linux_cases.items())
                if c.get("status") not in ("pass", "skip")
            ]
            if not args.race_torture:
                error = linux_reference_error(linux_report)
                if error:
                    linux_failures.append(error)
            envelope = {
                "mode": "race-torture" if args.race_torture else "linux-oracle",
                "passed": len(linux_failures) == 0,
                "linux_failures": linux_failures,
                "linux": linux_report,
            }

        passed = bool(envelope["passed"])
        if args.repro_bundle and (not passed or args.archive_always):
            active_log = moss_log if moss_log.is_file() else linux_log
            serial_txt = active_log.read_text(encoding="utf-8", errors="replace") if active_log.is_file() else ""
            _write_repro_bundle(Path(args.repro_bundle), args, envelope, passed, serial_log_text=serial_txt)

        rendered = json.dumps(envelope, indent=2) + "\n"
        if args.out:
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(rendered, encoding="utf-8")
        print(rendered, end="")
        return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
