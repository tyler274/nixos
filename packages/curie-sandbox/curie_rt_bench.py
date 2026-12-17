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
import shutil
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


def evaluate_cpu_load(report: dict, args: argparse.Namespace) -> list[str]:
    failures = []
    progress = report.get("peer_batches")
    if type(progress) is not int or progress <= 0:
        failures.append("no CPU peer progress during sampling")
    for phase in ("idle", "loaded"):
        cyc = report.get(phase)
        fields = ("loops", "interval_ns", "min_ns", "p99_ns", "max_ns", "overruns")
        if not isinstance(cyc, dict) or any(type(cyc.get(k)) is not int for k in fields):
            failures.append(f"missing or malformed {phase} samples")
            continue
        if not (
            cyc["loops"] == args.loops and cyc["interval_ns"] == args.interval_us * 1000
            and 0 <= cyc["overruns"] <= args.loops
            and 0 <= cyc["min_ns"] <= cyc["p99_ns"] <= cyc["max_ns"]
        ):
            failures.append(f"invalid {phase} sampling results")
        for violation in evaluate_thresholds({"cyclictest": cyc}, args.max_p99_us, args.max_jitter_us):
            failures.append(f"{phase}: {violation}")
    return failures


def evaluate_segv_recovery(
    report: dict,
    require_uffd: bool = False,
) -> list[str]:
    """Validate all 4 RT-M6 segv-recovery cases (empty list = pass)."""
    failures: list[str] = []
    sr = report.get("segv_recovery")
    if not isinstance(sr, dict):
        return ["missing segv_recovery payload in CURIE_RT_BENCH_JSON"]

    fc = sr.get("fail_closed_default") or {}
    if fc.get("status") != "pass":
        failures.append(f"fail_closed_default did not pass (status={fc.get('status')!r}, signal={fc.get('signal')})")

    seh = sr.get("sigsegv_seh_guard_page") or {}
    if seh.get("status") != "pass":
        failures.append(
            "sigsegv_seh_guard_page did not pass "
            f"(guard={seh.get('guard_page_mprotect_retry')}, rip={seh.get('ucontext_rip_mutation')}, "
            f"altstack={seh.get('altstack_stack_overflow')}, sp_verified={seh.get('altstack_sp_verified')})"
        )

    uffd = sr.get("userfaultfd_user_mode") or {}
    if uffd.get("status") == "fail":
        failures.append(
            f"userfaultfd_user_mode failed (errno={uffd.get('errno')}, "
            f"copy_ok={uffd.get('copy_ok')}, zeropage_ok={uffd.get('zeropage_ok')})"
        )
    elif require_uffd and uffd.get("status") != "pass":
        failures.append(
            f"userfaultfd_user_mode required but status={uffd.get('status')!r} (errno={uffd.get('errno')})"
        )

    ll = sr.get("anti_livelock_budget") or {}
    if ll.get("status") != "pass":
        failures.append(
            f"anti_livelock_budget did not pass (budget={ll.get('budget')}, "
            f"faults_seen={ll.get('faults_seen')}, signal={ll.get('signal')})"
        )

    return failures


def evaluate_cpu_features(
    report: dict,
    require_avx512: bool = False,
    require_xsave: bool = False,
    require_arat: bool = False,
    require_clzero: bool = False,
) -> list[str]:
    """Validate M6.5 CPU features & SIMD/XSAVE/CLZERO/TSC parity results."""
    failures: list[str] = []
    cf = report.get("cpu_features")
    if not isinstance(cf, dict):
        return ["missing cpu_features payload in CURIE_RT_BENCH_JSON"]

    timers = cf.get("timers") or {}
    xsave = cf.get("xsave") or {}
    mem = cf.get("memory_security") or {}
    parity = cf.get("parity_checks") or {}

    if not timers.get("tsc_monotonic_ok"):
        failures.append("timers.tsc_monotonic_ok is false")
    if timers.get("rdtscp") and not timers.get("rdtscp_ok"):
        failures.append("timers.rdtscp advertised but rdtscp_ok is false")

    for key in ("avx2_status", "avx512f_status", "clzero_status", "erms_status", "rdrand_status", "rdseed_status"):
        if parity.get(key) == "fail":
            failures.append(f"parity_checks.{key} failed")

    if require_avx512 and parity.get("avx512f_status") != "pass":
        failures.append(
            f"AVX-512F parity required but status={parity.get('avx512f_status')!r} (os_avx512={xsave.get('os_avx512')})"
        )
    if require_xsave and not (xsave.get("xsave") and xsave.get("osxsave")):
        failures.append(f"XSAVE/OSXSAVE required but xsave={xsave.get('xsave')} osxsave={xsave.get('osxsave')}")
    if require_arat and not (timers.get("arat") or timers.get("tsc_deadline")):
        failures.append("ARAT or TSC-Deadline one-shot timer required but neither advertised")
    if require_clzero and parity.get("clzero_status") != "pass":
        failures.append(
            f"CLZERO parity required but status={parity.get('clzero_status')!r} (clzero={mem.get('clzero')})"
        )

    return failures


def build_firecracker_cmd(
    args: argparse.Namespace,
    log_path: Path,
    staged_moss_rootfs: Path | None = None,
) -> list[str]:
    if args.cpu_load:
        extra = f"curie_rt_mode=cpu-load curie_rt_loops={args.loops} curie_rt_interval_us={args.interval_us}"
    elif args.segv_recovery:
        extra = "curie_rt_mode=segv-recovery"
    elif args.cpu_features:
        extra = "curie_rt_mode=cpu-features"
    elif args.fault_policy:
        extra = "curie_rt_mode=fault-policy"
    elif args.pku_probe:
        extra = "curie_rt_mode=pku-probe"
    else:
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
        elif staged_moss_rootfs is not None:
            cmd.extend(
                [
                    "--no-initrd",
                    "--no-rootfs",
                    "--rw-rootfs",
                    str(staged_moss_rootfs.resolve()),
                    "--boot-args",
                    "console=ttyS0 init=/sbin/init",
                ]
            )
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
    ap.add_argument("--moss-rootfs", default=os.environ.get("CURIE_RT_BENCH_MOSS_ROOTFS"))
    ap.add_argument("--firecracker-runner", default=os.environ.get("CURIE_FC_RUNNER", "curie-firecracker"))
    ap.add_argument(
        "--segv-recovery",
        action="store_true",
        help="Run RT-M6 4-case opt-in SIGSEGV/SEH/sigaltstack/userfaultfd/anti-livelock oracle suite",
    )
    ap.add_argument(
        "--require-uffd",
        action="store_true",
        help="In --segv-recovery mode, fail unless userfaultfd_user_mode reports status=pass",
    )
    ap.add_argument(
        "--fault-policy",
        action="store_true",
        help="RT-M6.4 mode: probe PR_MOSS_SET_FAULT_POLICY opt-in fault recovery (graceful skip on Linux)",
    )
    ap.add_argument(
        "--pku-probe",
        action="store_true",
        help="RT-M6.3 PKU mode: probe x86_64 PKU/OSPKE + pkey_alloc + RDPKRU/WRPKRU (graceful skip if disabled)",
    )
    ap.add_argument(
        "--cpu-features",
        action="store_true",
        help="Run M6.5 Zen 5 / x86_64 CPUID, XSAVE, AVX2/AVX-512F signal-preserve, CLZERO, ERMS, RDRAND/RDSEED, TSC/ARAT parity suite",
    )
    ap.add_argument("--require-avx512", action="store_true", help="In --cpu-features mode, require live AVX-512F parity + ZMM signal preservation")
    ap.add_argument("--require-xsave", action="store_true", help="In --cpu-features mode, require XSAVE + OSXSAVE")
    ap.add_argument("--require-arat", action="store_true", help="In --cpu-features mode, require ARAT or TSC-Deadline one-shot timer")
    ap.add_argument("--require-clzero", action="store_true", help="In --cpu-features mode, require live CLZERO 64-byte zeroing parity")
    ap.add_argument("--cpu-load", action="store_true", help="Compare idle then one busy guest peer (10 s nominal maximum per phase; thresholds apply to both)")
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

    mode_flags = sum(bool(x) for x in (args.segv_recovery, args.cpu_features, args.fault_policy, args.pku_probe))
    if mode_flags + args.cpu_load > 1:
        ap.error("--cpu-load, --segv-recovery, --cpu-features, --fault-policy, and --pku-probe are mutually exclusive")
    if args.cpu_load:
        if args.require_pi or args.require_deadline:
            ap.error("--cpu-load does not run PI or deadline probes")
        if args.loops < 10 or args.interval_us < 100 or args.loops * args.interval_us > 10_000_000:
            ap.error("--cpu-load requires >=10 loops, >=100 us interval and <=10 s per phase")

    with tempfile.TemporaryDirectory(prefix="curie-rt-bench.") as td:
        work = Path(td)
        log_path = Path(args.log).resolve() if args.log else (work / "serial.log")
        staged_moss: Path | None = None
        if (
            args.kernel
            and not args.linux_oracle
            and not args.initrd
            and not args.rw_rootfs
            and not args.rootfs
            and args.moss_rootfs
        ):
            staged_moss = work / "rt-bench-moss-rootfs.ext4"
            if not args.dry_run:
                shutil.copyfile(Path(args.moss_rootfs), staged_moss)
                os.chmod(staged_moss, 0o600)
        try:
            cmd = build_firecracker_cmd(args, log_path, staged_moss_rootfs=staged_moss)
        except ValueError as err:
            sys.stderr.write(f"curie-rt-bench: {err}\n")
            return 2

        base_mode = "linux-oracle" if (args.linux_oracle or not args.kernel) else "custom-kernel"
        if args.cpu_load:
            mode_label = f"{base_mode}:cpu-load"
        elif args.segv_recovery:
            mode_label = f"{base_mode}:segv-recovery"
        elif args.cpu_features:
            mode_label = f"{base_mode}:cpu-features"
        elif args.fault_policy:
            mode_label = f"{base_mode}:fault-policy"
        elif args.pku_probe:
            mode_label = f"{base_mode}:pku-probe"
        else:
            mode_label = base_mode

        if args.dry_run:
            if args.segv_recovery:
                thresholds = {"require_uffd": args.require_uffd}
            elif args.fault_policy or args.pku_probe:
                thresholds = {}
            elif args.cpu_features:
                thresholds = {
                    "require_avx512": args.require_avx512,
                    "require_xsave": args.require_xsave,
                    "require_arat": args.require_arat,
                    "require_clzero": args.require_clzero,
                }
            else:
                thresholds = {
                    "max_p99_us": args.max_p99_us,
                    "max_jitter_us": args.max_jitter_us,
                    "require_pi": args.require_pi,
                    "require_deadline": args.require_deadline,
                }
            print(
                json.dumps(
                    {
                        "dry_run": True,
                        "mode": mode_label,
                        "segv_recovery": args.segv_recovery,
                        "cpu_features": args.cpu_features,
                        "command": cmd,
                        "thresholds": thresholds,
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

        if args.cpu_load:
            violations = evaluate_cpu_load(report, args)
        elif args.segv_recovery:
            violations = evaluate_segv_recovery(report, require_uffd=args.require_uffd)
        elif args.fault_policy:
            fp = report.get("fault_policy") or {}
            violations = [] if fp.get("status") in ("pass", "skip") else [f"fault_policy failed: {fp.get('detail', 'unknown')}"]
        elif args.pku_probe:
            pk = report.get("pku_probe") or {}
            violations = [] if pk.get("status") in ("pass", "skip") else [f"pku_probe failed: {pk.get('detail', 'unknown')}"]
        elif args.cpu_features:
            violations = evaluate_cpu_features(
                report,
                require_avx512=args.require_avx512,
                require_xsave=args.require_xsave,
                require_arat=args.require_arat,
                require_clzero=args.require_clzero,
            )
        else:
            violations = evaluate_thresholds(
                report,
                max_p99_us=args.max_p99_us,
                max_jitter_us=args.max_jitter_us,
                require_pi=args.require_pi,
                require_deadline=args.require_deadline,
            )
        envelope = {
            "mode": mode_label,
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
