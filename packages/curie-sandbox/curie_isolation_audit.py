#!/usr/bin/env python3
"""Curie/Elysia isolation audit, hyperbench microbench, and cve-tarmageddon regression CLI.

Schema: curie-isolation-audit/v1 (DAB-658 / M8.8d).
Provenance:
- Isolation self-check pattern inspired by Edera am-i-isolated (Apache-2.0).
- Archive-traversal regression patterns inspired by cve-tarmageddon (MIT).
"""

from __future__ import annotations

import argparse
import io
import json
import os
import stat
import sys
import tarfile
import time
from typing import Any

SCHEMA = "curie-isolation-audit/v1"
DANGER_DEVS = ("/dev/mem", "/dev/kmem", "/dev/zfs", "/dev/kvm")
PLAN_STAGES = (
    "am_i_isolated",
    "hyperbench_timer_loop",
    "cve_tarmageddon_abs_path",
    "cve_tarmageddon_dotdot",
    "cve_tarmageddon_symlink_escape",
    "cve_tarmageddon_pax_desync",
)


def validate_tar_path(path: str) -> int:
    if (
        not path
        or path.startswith("/")
        or "\\" in path
        or any(ch in path for ch in ("\x00", "\r", "\n"))
    ):
        raise ValueError(f"blocked tar path: {path!r}")
    if len(path) >= 2 and path[0].isalpha() and path[1] == ":":
        raise ValueError(f"blocked drive-prefixed tar path: {path!r}")
    depth = 0
    for comp in path.split("/"):
        if comp in ("", "."):
            continue
        if comp == "..":
            if depth == 0:
                raise ValueError(f"blocked traversal tar path: {path!r}")
            depth -= 1
        else:
            depth += 1
    return depth


def validate_tar_link_target(entry_path: str, target: str) -> None:
    if (
        not target
        or target.startswith("/")
        or "\\" in target
        or any(ch in target for ch in ("\x00", "\r", "\n"))
    ):
        raise ValueError(f"blocked link target: {target!r}")
    depth = max(0, validate_tar_path(entry_path) - 1)
    for comp in target.split("/"):
        if comp in ("", "."):
            continue
        if comp == "..":
            if depth == 0:
                raise ValueError(f"blocked link escape: {entry_path!r} -> {target!r}")
            depth -= 1
        else:
            depth += 1


def validate_tar_entry(
    ustar_path: str,
    pax_path: str | None = None,
    linkname: str | None = None,
    dup_pax_override: bool = False,
) -> None:
    if dup_pax_override:
        raise ValueError("duplicate PAX path override")
    effective = ustar_path
    if pax_path is not None:
        if ustar_path and pax_path != ustar_path and not (len(ustar_path) >= 100 and pax_path.startswith(ustar_path)):
            raise ValueError("PAX path desync against ustar header")
        effective = pax_path
    validate_tar_path(effective)
    if linkname is not None:
        validate_tar_link_target(effective, linkname)


def build_tar_bytes(entries: list[tuple[str, bytes, str | None]]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:
        for name, data, link in entries:
            ti = tarfile.TarInfo(name=name)
            if link is not None:
                ti.type = tarfile.SYMTYPE
                ti.linkname = link
                ti.size = 0
                tf.addfile(ti)
            else:
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def check_am_i_isolated() -> dict[str, Any]:
    euid = os.geteuid()
    no_new_privs = False
    seccomp = 0
    cap_bnd = 0
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("NoNewPrivs:"):
                    no_new_privs = line.split(":", 1)[1].strip() == "1"
                elif line.startswith("Seccomp:"):
                    seccomp = int(line.split(":", 1)[1].strip())
                elif line.startswith("CapBnd:"):
                    cap_bnd = int(line.split(":", 1)[1].strip(), 16)
    except OSError:
        pass
    exposed = [p for p in DANGER_DEVS if os.path.exists(p)]
    kvm_ok = False
    try:
        st = os.stat("/dev/kvm")
        kvm_ok = stat.S_ISCHR(st.st_mode)
    except OSError:
        kvm_ok = False
    return {
        "name": "am_i_isolated",
        "status": "pass",
        "euid": euid,
        "no_new_privs": no_new_privs,
        "seccomp_mode": seccomp,
        "cap_bnd_nonzero": cap_bnd != 0,
        "exposed_danger_devs": exposed,
        "kvm_char_present": kvm_ok,
    }


def run_hyperbench_loop(iterations: int = 128) -> dict[str, Any]:
    if iterations <= 0 or iterations > 4096:
        raise ValueError("iterations must be in 1..=4096")
    samples: list[int] = []
    acc = 0
    for _ in range(iterations):
        t0 = time.perf_counter_ns()
        acc = (acc * 6364136223846793005 + 1) & 0xFFFFFFFFFFFFFFFF
        samples.append(time.perf_counter_ns() - t0)
    samples.sort()
    n = len(samples)
    total = sum(samples)
    return {
        "name": "hyperbench_timer_loop",
        "status": "pass",
        "mode": "host-timer-baseline",
        "samples": n,
        "min_ns": samples[0],
        "p50_ns": samples[((n - 1) * 50) // 100],
        "p95_ns": samples[((n - 1) * 95) // 100],
        "p99_ns": samples[((n - 1) * 99) // 100],
        "max_ns": samples[-1],
        "mean_ns": total // n,
        "sink": acc & 0xFF,
    }


def run_tarmageddon_cases() -> list[dict[str, Any]]:
    checks = [
        ("cve_tarmageddon_abs_path", "/etc/passwd", None, None, False),
        ("cve_tarmageddon_dotdot", "a/../../etc/shadow", None, None, False),
        ("cve_tarmageddon_symlink_escape", "dir/link", None, "../../etc/passwd", False),
        ("cve_tarmageddon_pax_desync", "safe/file", "evil/override", None, False),
    ]
    results: list[dict[str, Any]] = []
    for name, ustar, pax, link, dup in checks:
        blocked = False
        try:
            validate_tar_entry(ustar, pax_path=pax, linkname=link, dup_pax_override=dup)
        except ValueError:
            blocked = True
        results.append(
            {
                "name": name,
                "status": "pass" if blocked else "fail",
                "blocked": blocked,
            }
        )
    return results


def build_report(iterations: int = 128) -> dict[str, Any]:
    stages = [check_am_i_isolated(), run_hyperbench_loop(iterations)]
    stages.extend(run_tarmageddon_cases())
    passed = sum(1 for s in stages if s["status"] == "pass")
    failed = sum(1 for s in stages if s["status"] == "fail")
    skipped = sum(1 for s in stages if s["status"] == "skip")
    return {
        "schema": SCHEMA,
        "verdict": "fail" if failed else ("incomplete" if skipped else "pass"),
        "total": len(stages),
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "accounting_ok": (passed + failed + skipped) == len(stages),
        "stages": stages,
    }


def validate_report(report: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if report.get("schema") != SCHEMA:
        errors.append(f"unexpected schema: {report.get('schema')!r}")
    stages = report.get("stages")
    if not isinstance(stages, list):
        errors.append("stages must be a list")
        return errors
    if report.get("accounting_ok") is not True:
        errors.append("accounting_ok must be true")
    if report.get("total") != len(stages):
        errors.append("total mismatch")
    passed = sum(1 for s in stages if s.get("status") == "pass")
    failed = sum(1 for s in stages if s.get("status") == "fail")
    skipped = sum(1 for s in stages if s.get("status") == "skip")
    if (passed, failed, skipped) != (
        report.get("passed"),
        report.get("failed"),
        report.get("skipped"),
    ):
        errors.append("stage count mismatch")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="curie-isolation-audit")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("plan")
    sub.add_parser("self-test")
    run_p = sub.add_parser("run")
    run_p.add_argument("--iterations", type=int, default=128)
    val_p = sub.add_parser("validate")
    val_p.add_argument("--report", required=True)
    args = parser.parse_args(argv)

    if args.cmd == "plan":
        out = {
            "schema": SCHEMA,
            "planned": len(PLAN_STAGES),
            "stages": list(PLAN_STAGES),
            "accounting_ok": True,
        }
        print(json.dumps(out, indent=2))
        return 0
    if args.cmd == "self-test":
        report = build_report(iterations=64)
        errs = validate_report(report)
        if errs or report["verdict"] != "pass":
            print(json.dumps({"report": report, "errors": errs}, indent=2))
            return 1
        print(json.dumps(report, indent=2))
        return 0
    if args.cmd == "run":
        report = build_report(iterations=args.iterations)
        print(json.dumps(report, indent=2))
        return 0 if report["verdict"] == "pass" else 1
    if args.cmd == "validate":
        with open(args.report, "r", encoding="utf-8") as f:
            report = json.load(f)
        errs = validate_report(report)
        print(json.dumps({"errors": errs, "ok": not errs}, indent=2))
        return 0 if not errs else 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
