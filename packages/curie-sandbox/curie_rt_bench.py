#!/usr/bin/env python3
"""Firecracker Real-Time Benchmark Harness (`.#curie-rt-bench`, P-TYL-17).

Runs the `curie-rt-bench-guest` workload inside Firecracker KVM (either against
the pinned Linux `--linux-oracle` baseline or a Moss kernel `--kernel`) to
measure:
  1. `cyclictest`-style CLOCK_MONOTONIC TIMER_ABSTIME wakeup jitter.
  2. Priority-Inheritance (`PTHREAD_PRIO_INHERIT`) mutex bounded inversion.
  3. `SCHED_DEADLINE` (`SYS_sched_setattr`) periodic EDF admission & jitter.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Sequence

JSON_PREFIX = "CURIE_RT_BENCH_JSON="


def parse_rt_bench_json(serial_text: str) -> dict | None:
    """Extract the last `CURIE_RT_BENCH_JSON={...}` payload from serial output."""
    cleaned = serial_text.replace("\r", "")
    matches = re.findall(r"^" + re.escape(JSON_PREFIX) + r"(\{.*\})$", cleaned, re.MULTILINE)
    if not matches:
        return None
    return json.loads(matches[-1])


def evaluate_thresholds(
    report: dict,
    max_p99_us: float | None = None,
    max_jitter_us: float | None = None,
    require_pi: bool = False,
    require_deadline: bool = False,
) -> list[str]:
    """Return list of human-readable threshold/capability violations (empty = pass)."""
    failures: list[str] = []
    cyc = report.get("cyclictest") or {}
    p99_us = float(cyc.get("p99_ns", 0)) / 1000.0
    max_us = float(cyc.get("max_ns", 0)) / 1000.0

    if max_p99_us is not None and p99_us > max_p99_us:
        failures.append(f"cyclictest p99 jitter {p99_us:.1f}us exceeds limit {max_p99_us:.1f}us")
    if max_jitter_us is not None and max_us > max_jitter_us:
        failures.append(f"cyclictest max jitter {max_us:.1f}us exceeds limit {max_jitter_us:.1f}us")

    pi = report.get("pi_mutex") or {}
    if pi.get("status") == "fail":
        failures.append(f"pi_mutex failed (errno={pi.get('errno')})")
    elif require_pi and pi.get("status") != "pass":
        failures.append(f"pi_mutex required but status={pi.get('status')!r} (errno={pi.get('errno')})")

    dl = report.get("sched_deadline") or {}
    if dl.get("status") == "fail":
        failures.append(f"sched_deadline failed (errno={dl.get('errno')})")
    elif require_deadline and dl.get("status") != "pass":
        failures.append(f"sched_deadline required but status={dl.get('status')!r} (errno={dl.get('errno')})")

    return failures


def build_firecracker_cmd(args: argparse.Namespace, log_path: Path) -> list[str]:
    extra = (
        f"curie_rt_loops={args.loops} "
        f"curie_rt_interval_us={args.interval_us} "
        f"curie_rt_pi_iters={args.pi_iters} "
        f"curie_rt_dl_loops={args.dl_loops}"
    )
    if args.extra_boot_args:
        extra = f"{extra} {args.extra_boot_args}"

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
        "--extra-boot-args",
        extra,
    ]
    if args.quiet:
        cmd.append("--quiet")

    if args.linux_oracle or not args.kernel:
        if not args.guest_dir:
            raise ValueError("--guest-dir (or CURIE_RT_BENCH_GUEST) is required for --linux-oracle")
        guest = Path(args.guest_dir)
        cmd.extend(
            [
                "--kernel",
                str((guest / "vmlinux").resolve()),
                "--initrd",
                str((guest / "initrd").resolve()),
                "--rootfs",
                str((guest / "rootfs.squashfs").resolve()),
                "--no-symbolize",
            ]
        )
    else:
        cmd.extend(["--kernel", str(Path(args.kernel).resolve())])
        if args.initrd:
            cmd.extend(["--initrd", str(Path(args.initrd).resolve())])
        if args.rw_rootfs:
            cmd.extend(["--rw-rootfs", str(Path(args.rw_rootfs).resolve())])
        for ro in args.ro_drive:
            cmd.extend(["--ro-drive", str(Path(ro).resolve())])
        if args.rootfs:
            cmd.extend(["--rootfs", str(Path(args.rootfs).resolve())])

    return cmd


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--linux-oracle",
        action="store_true",
        help="Run against pinned Linux 6.18.67 Firecracker oracle guest (default if --kernel is omitted)",
    )
    ap.add_argument("--kernel", default=None, help="Optional Moss kernel ELF to benchmark instead of Linux oracle")
    ap.add_argument("--initrd", default=None, help="Optional initrd when --kernel is passed")
    ap.add_argument("--rw-rootfs", default=None, help="Optional writable ext4 rootfs when --kernel is passed")
    ap.add_argument("--ro-drive", action="append", default=[], help="Optional read-only SquashFS drive (repeatable)")
    ap.add_argument("--rootfs", default=None, help="Optional single read-only SquashFS rootfs")
    ap.add_argument("--guest-dir", default=os.environ.get("CURIE_RT_BENCH_GUEST"))
    ap.add_argument("--firecracker-runner", default=os.environ.get("CURIE_FC_RUNNER", "curie-firecracker"))
    ap.add_argument("--loops", type=int, default=300, help="cyclictest iterations (default: 300)")
    ap.add_argument("--interval-us", type=int, default=1000, help="cyclictest period in microseconds (default: 1000)")
    ap.add_argument("--pi-iters", type=int, default=60, help="PI mutex iterations (default: 60)")
    ap.add_argument("--dl-loops", type=int, default=40, help="SCHED_DEADLINE iterations (default: 40)")
    ap.add_argument("--max-p99-us", type=float, default=None, help="Fail if cyclictest p99 jitter exceeds this (us)")
    ap.add_argument("--max-jitter-us", type=float, default=None, help="Fail if cyclictest max jitter exceeds this (us)")
    ap.add_argument("--require-pi", action="store_true", help="Fail unless pi_mutex reports status=pass")
    ap.add_argument("--require-deadline", action="store_true", help="Fail unless sched_deadline reports status=pass")
    ap.add_argument("--extra-boot-args", default=None)
    ap.add_argument("--vcpus", type=int, default=2)
    ap.add_argument("--mem-mib", type=int, default=512)
    ap.add_argument("--timeout", type=float, default=60.0)
    ap.add_argument("--out", default=None, help="Optional path to write parsed JSON report")
    ap.add_argument("--log", default=None, help="Optional path to preserve Firecracker serial log")
    ap.add_argument("--quiet", action="store_true", help="Suppress live serial stdout")
    ap.add_argument("--dry-run", action="store_true", help="Print Firecracker command plan JSON and exit 0")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    with tempfile.TemporaryDirectory(prefix="curie-rt-bench.") as td:
        log_path = Path(args.log).resolve() if args.log else (Path(td) / "serial.log")
        try:
            cmd = build_firecracker_cmd(args, log_path)
        except ValueError as err:
            sys.stderr.write(f"curie-rt-bench: {err}\n")
            return 2

        if args.dry_run:
            print(
                json.dumps(
                    {
                        "dry_run": True,
                        "mode": "linux-oracle" if (args.linux_oracle or not args.kernel) else "custom-kernel",
                        "command": cmd,
                        "thresholds": {
                            "max_p99_us": args.max_p99_us,
                            "max_jitter_us": args.max_jitter_us,
                            "require_pi": args.require_pi,
                            "require_deadline": args.require_deadline,
                        },
                    },
                    indent=2,
                )
            )
            return 0

        rc = subprocess.call(cmd)
        if rc != 0:
            return rc

        serial_text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
        report = parse_rt_bench_json(serial_text)
        if report is None:
            sys.stderr.write("curie-rt-bench: guest exited 0 but CURIE_RT_BENCH_JSON line is missing\n")
            return 1

        violations = evaluate_thresholds(
            report,
            max_p99_us=args.max_p99_us,
            max_jitter_us=args.max_jitter_us,
            require_pi=args.require_pi,
            require_deadline=args.require_deadline,
        )
        envelope = {
            "mode": "linux-oracle" if (args.linux_oracle or not args.kernel) else "custom-kernel",
            "passed": len(violations) == 0,
            "violations": violations,
            "results": report,
        }
        rendered = json.dumps(envelope, indent=2) + "\n"
        if args.out:
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(rendered, encoding="utf-8")
        print(rendered, end="")
        return 0 if not violations else 1


if __name__ == "__main__":
    raise SystemExit(main())
