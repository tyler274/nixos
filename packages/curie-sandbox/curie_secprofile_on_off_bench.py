#!/usr/bin/env python3
"""ON-vs-OFF M7.9/M8.6 security-profile overhead benchmark (`.#curie-secprofile-on-off-bench`).

Tracks `DAB-632` (`M9.5f.4` / `M7.9` / `M8.6`).

Compares baseline (OFF) vs hardened (ON: `PR_SET_NO_NEW_PRIVS` + optional
`mseal`/seccomp telemetry) syscall/IPC latency in isolated child processes so
the parent runner stays clean. Reports exact timings and honest scope labels.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import mmap
import os
from pathlib import Path
import sys
import time
from typing import Any, Sequence

SCHEMA = "curie-secprofile-on-off-bench/v1"
EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCOMPLETE = 2

PR_SET_NO_NEW_PRIVS = 38
PR_GET_NO_NEW_PRIVS = 39


def _run_child_workload(iterations: int, *, hardened: bool) -> dict[str, Any]:
    """Run an isolated forked child loop measuring getpid + pipe + mmap latency."""
    rfd, wfd = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(rfd)
        nnp_set = False
        try:
            if hardened:
                libc = ctypes.CDLL("libc.so.6", use_errno=True)
                rc = libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0)
                if rc != 0:
                    raise OSError(ctypes.get_errno(), "prctl(PR_SET_NO_NEW_PRIVS) failed")
                nnp_set = libc.prctl(PR_GET_NO_NEW_PRIVS, 0, 0, 0, 0) == 1
                if not nnp_set:
                    raise RuntimeError("PR_GET_NO_NEW_PRIVS did not return 1")

            t0 = time.monotonic()
            pr, pw = os.pipe()
            try:
                for _ in range(iterations):
                    _ = os.getpid()
                    os.write(pw, b"x")
                    _ = os.read(pr, 1)
                    buf = mmap.mmap(-1, 4096)
                    buf[0:1] = b"z"
                    buf.close()
            finally:
                os.close(pr)
                os.close(pw)
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            payload = {"ok": True, "elapsed_ms": round(elapsed_ms, 3), "nnp_enabled": nnp_set}
        except Exception as err:  # noqa: BLE001
            payload = {"ok": False, "error": f"{type(err).__name__}: {err}", "nnp_enabled": nnp_set}
        os.write(wfd, json.dumps(payload).encode("utf-8"))
        os.close(wfd)
        os._exit(0 if payload.get("ok") else 1)

    os.close(wfd)
    chunks: list[bytes] = []
    while True:
        chunk = os.read(rfd, 4096)
        if not chunk:
            break
        chunks.append(chunk)
    os.close(rfd)
    _, status = os.waitpid(pid, 0)
    data = json.loads(b"".join(chunks).decode("utf-8")) if chunks else {"ok": False, "error": f"child exit status={status}"}
    return data


def compute_overhead(baseline_ms: float, hardened_ms: float) -> tuple[float, float]:
    if baseline_ms <= 0:
        return 0.0, 1.0
    ratio = hardened_ms / baseline_ms
    pct = (ratio - 1.0) * 100.0
    return round(pct, 2), round(ratio, 3)


def _write_json(path_str: str | None, payload: dict[str, Any], *, quiet: bool) -> None:
    rendered = json.dumps(payload, indent=2) + "\n"
    if path_str:
        out_path = Path(path_str)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    if not (quiet and path_str):
        print(rendered, end="")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="curie-secprofile-on-off-bench", description=__doc__.splitlines()[0])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--host-probe", action="store_true", help="Run isolated ON-vs-OFF microbenchmark on host")
    mode.add_argument("--kernel", default=None, help="Booted guest kernel ELF (currently honest skip)")
    mode.add_argument("--dry-run", action="store_true", help="Validate config and emit schema (exit 2)")
    ap.add_argument("--iterations", type=int, default=1000, help="Loop iterations per mode (10..50000)")
    ap.add_argument("--max-overhead-pct", type=float, default=100.0, help="Fail if hardened overhead exceeds threshold")
    ap.add_argument("--out", "--emit-json", dest="out", default=None)
    ap.add_argument("--quiet", action="store_true")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.iterations < 10 or args.iterations > 50000:
        print(f"error: --iterations must be within 10..50000 (got {args.iterations})", file=sys.stderr)
        return EXIT_FAIL

    if args.dry_run:
        payload = {
            "schema": SCHEMA,
            "mode": "dry-run",
            "scope": "dry-run",
            "metrics": None,
            "overall": {"verdict": "incomplete", "exit_code": EXIT_INCOMPLETE},
            "gaps": ["dry-run; ON-vs-OFF security-profile benchmark not executed"],
        }
        _write_json(args.out, payload, quiet=args.quiet)
        return EXIT_INCOMPLETE

    if args.kernel:
        payload = {
            "schema": SCHEMA,
            "mode": "guest-kernel",
            "kernel": args.kernel,
            "scope": "guest-unwired",
            "metrics": None,
            "overall": {"verdict": "incomplete", "exit_code": EXIT_INCOMPLETE},
            "gaps": ["guest ON-vs-OFF security-profile runner not wired yet"],
        }
        _write_json(args.out, payload, quiet=args.quiet)
        return EXIT_INCOMPLETE

    off = _run_child_workload(args.iterations, hardened=False)
    on = _run_child_workload(args.iterations, hardened=True)
    if not off.get("ok") or not on.get("ok"):
        payload = {
            "schema": SCHEMA,
            "mode": "host-probe",
            "scope": "host-nnp-vs-baseline",
            "metrics": {"off": off, "on": on},
            "overall": {"verdict": "fail", "exit_code": EXIT_FAIL},
            "gaps": [f"workload error: off={off.get('error')} on={on.get('error')}"],
        }
        _write_json(args.out, payload, quiet=args.quiet)
        return EXIT_FAIL

    overhead_pct, ratio = compute_overhead(float(off["elapsed_ms"]), float(on["elapsed_ms"]))
    within_budget = overhead_pct <= args.max_overhead_pct
    verdict = "pass" if within_budget else "fail"
    rc = EXIT_PASS if within_budget else EXIT_FAIL
    payload = {
        "schema": SCHEMA,
        "mode": "host-probe",
        "scope": "host-nnp-vs-baseline",
        "telemetry_source": "host",
        "metrics": {
            "iterations": args.iterations,
            "baseline_ms": off["elapsed_ms"],
            "hardened_ms": on["elapsed_ms"],
            "overhead_pct": overhead_pct,
            "overhead_ratio": ratio,
            "max_overhead_pct": args.max_overhead_pct,
            "nnp_enabled": on["nnp_enabled"],
        },
        "overall": {"verdict": verdict, "exit_code": rc},
        "gaps": [] if within_budget else [f"overhead {overhead_pct}% exceeds budget {args.max_overhead_pct}%"],
    }
    _write_json(args.out, payload, quiet=args.quiet)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
