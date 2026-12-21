#!/usr/bin/env python3
"""Elysia zswap and anonymous-page reclaim benchmark (`.#curie-zswap-bench`).

Tracks `DAB-632` (`M9.5f.4` / `M6.7`).

Modes:
  --host-probe          Measure bounded anonymous mmap/touch/MADV_DONTNEED/refault
                        cycles on the host kernel and report host zswap sysfs.
  --kernel <guest.elf>  Booted guest mode (honestly skipped until guest bench
                        initrd is wired; never reports unexecuted runs as pass).
  --dry-run             Validate parameters and emit schema JSON (exit 2).
"""

from __future__ import annotations

import argparse
import json
import mmap
import os
from pathlib import Path
import sys
import time
from typing import Any, Sequence

SCHEMA = "curie-zswap-bench/v1"
EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCOMPLETE = 2


def _read_first(path: str) -> str | None:
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace").strip()
        return text.splitlines()[0] if text else None
    except OSError:
        return None


def _read_mem_available_kb() -> int | None:
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("MemAvailable:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    return int(parts[1])
    except OSError:
        pass
    return None


def probe_zswap_telemetry() -> dict[str, Any]:
    return {
        "telemetry_source": "host",
        "enabled": _read_first("/sys/module/zswap/parameters/enabled"),
        "compressor": _read_first("/sys/module/zswap/parameters/compressor"),
        "zpool": _read_first("/sys/module/zswap/parameters/zpool"),
        "max_pool_percent": _read_first("/sys/module/zswap/parameters/max_pool_percent"),
        "mem_available_kb": _read_mem_available_kb(),
    }


def run_reclaim_cycle(pressure_mb: int, iterations: int) -> dict[str, Any]:
    """Execute bounded anonymous mmap write/MADV_DONTNEED/zero-refault cycles."""
    size = pressure_mb * 1024 * 1024
    page = mmap.PAGESIZE
    pattern = b"\xa5"
    zero_byte = b"\x00"
    mem_before = _read_mem_available_kb()
    samples_ms: list[float] = []
    corrupt_pages = 0

    for _ in range(iterations):
        t0 = time.monotonic()
        buf = mmap.mmap(-1, size, flags=mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS, prot=mmap.PROT_READ | mmap.PROT_WRITE)
        try:
            for off in range(0, size, page):
                buf[off : off + 1] = pattern
            buf.madvise(mmap.MADV_DONTNEED)
            for off in range(0, size, page):
                if buf[off : off + 1] != zero_byte:
                    corrupt_pages += 1
        finally:
            buf.close()
        samples_ms.append(round((time.monotonic() - t0) * 1000.0, 3))

    mem_after = _read_mem_available_kb()
    total_ms = sum(samples_ms)
    total_mib = float(pressure_mb * iterations)
    throughput_mib_s = round((total_mib / (total_ms / 1000.0)), 2) if total_ms > 0 else 0.0
    return {
        "pressure_mb": pressure_mb,
        "iterations": iterations,
        "page_size": page,
        "samples_ms": samples_ms,
        "median_ms": sorted(samples_ms)[len(samples_ms) // 2],
        "total_ms": round(total_ms, 3),
        "throughput_mib_s": throughput_mib_s,
        "corrupt_pages": corrupt_pages,
        "mem_available_before_kb": mem_before,
        "mem_available_after_kb": mem_after,
    }


def _write_json(path_str: str | None, payload: dict[str, Any], *, quiet: bool) -> None:
    rendered = json.dumps(payload, indent=2) + "\n"
    if path_str:
        out_path = Path(path_str)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    if not (quiet and path_str):
        print(rendered, end="")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="curie-zswap-bench", description=__doc__.splitlines()[0])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--host-probe", action="store_true", help="Run reclaim microbenchmark on host")
    mode.add_argument("--kernel", default=None, help="Booted guest kernel ELF (currently honest skip)")
    mode.add_argument("--dry-run", action="store_true", help="Validate config and emit schema (exit 2)")
    ap.add_argument("--pressure-mb", type=int, default=16, help="Anonymous buffer size in MiB (1..256)")
    ap.add_argument("--iterations", type=int, default=3, help="Number of reclaim cycles (1..10)")
    ap.add_argument("--out", "--emit-json", dest="out", default=None)
    ap.add_argument("--quiet", action="store_true")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.pressure_mb < 1 or args.pressure_mb > 256:
        print(f"error: --pressure-mb must be within 1..256 (got {args.pressure_mb})", file=sys.stderr)
        return EXIT_FAIL
    if args.iterations < 1 or args.iterations > 10:
        print(f"error: --iterations must be within 1..10 (got {args.iterations})", file=sys.stderr)
        return EXIT_FAIL

    telemetry = probe_zswap_telemetry()
    if args.dry_run:
        payload = {
            "schema": SCHEMA,
            "mode": "dry-run",
            "telemetry": telemetry,
            "metrics": None,
            "overall": {"verdict": "incomplete", "exit_code": EXIT_INCOMPLETE},
            "gaps": ["dry-run; reclaim benchmark not executed"],
        }
        _write_json(args.out, payload, quiet=args.quiet)
        return EXIT_INCOMPLETE

    if args.kernel:
        payload = {
            "schema": SCHEMA,
            "mode": "guest-kernel",
            "kernel": args.kernel,
            "telemetry": telemetry,
            "metrics": None,
            "overall": {"verdict": "incomplete", "exit_code": EXIT_INCOMPLETE},
            "gaps": ["guest zswap benchmark initrd not wired yet"],
        }
        _write_json(args.out, payload, quiet=args.quiet)
        return EXIT_INCOMPLETE

    metrics = run_reclaim_cycle(args.pressure_mb, args.iterations)
    ok = metrics["corrupt_pages"] == 0
    verdict = "pass" if ok else "fail"
    rc = EXIT_PASS if ok else EXIT_FAIL
    payload = {
        "schema": SCHEMA,
        "mode": "host-probe",
        "telemetry": telemetry,
        "metrics": metrics,
        "overall": {"verdict": verdict, "exit_code": rc},
        "gaps": [] if ok else [f"MADV_DONTNEED refault corruption: {metrics['corrupt_pages']} page(s)"],
    }
    _write_json(args.out, payload, quiet=args.quiet)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
