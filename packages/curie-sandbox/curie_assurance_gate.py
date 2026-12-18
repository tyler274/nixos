#!/usr/bin/env python3
"""Unified Curie assurance gate (`.#curie-assurance-gate`, TYL-356).

Runs every Curie domain oracle the flake defines against its Linux reference
mode and prints one JSON document: a verdict per oracle plus an overall
verdict.

Per-oracle verdicts:
  pass               the oracle exited 0
  fail               any other exit, a timeout, or a missing binary
  scaffold           a harness whose live run is not wired yet (exit 2, BLOCKED)
  skipped:<reason>   not run: `no-kvm`, `no-x86-64-v4` or `excluded`

Overall verdict and exit status:
  fail (1)        at least one oracle failed
  incomplete (2)  nothing failed, but something was skipped or is a scaffold
  pass (0)        every oracle ran and passed

A scaffold or skipped oracle never counts as passing.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Callable, Sequence

SCHEMA = "curie-assurance-gate/v1"
EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCOMPLETE = 2
SCAFFOLD_EXIT = 2

X86_64_V4_FLAGS = ("avx512f", "avx512bw", "avx512cd", "avx512dq", "avx512vl")

# Oracles named by TYL-356 that the flake does not define yet.
ABSENT = ("curie-compat-matrix",)


@dataclass(frozen=True)
class Oracle:
    name: str
    app: str
    args: tuple[str, ...]
    kvm: bool = True
    x86_64_v4: bool = False
    scaffold: bool = False

    @property
    def env(self) -> str:
        return "CURIE_ASSURANCE_" + self.app.removeprefix("curie-").upper().replace("-", "_") + "_BIN"


# Host-only oracles first so a missing KVM still yields their verdicts quickly.
ORACLES: tuple[Oracle, ...] = (
    Oracle("curie-ttd-check", "curie-ttd-check", ("--self-test", "--quiet"), kvm=False),
    Oracle("curie-tmr-chaos-conform", "curie-tmr-chaos", ("conform",), kvm=False),
    Oracle("curie-tmr-chaos", "curie-tmr-chaos", ("run", "--json"), kvm=False, scaffold=True),
    Oracle("curie-rdma-oracle", "curie-rdma-oracle", ("run", "--json"), kvm=False, scaffold=True),
    Oracle("curie-abi-oracle", "curie-abi-oracle", ("--linux-oracle", "--quiet")),
    Oracle("curie-abi-oracle-capability", "curie-abi-oracle", ("--capability-sandbox", "--linux-oracle", "--quiet")),
    Oracle("curie-abi-oracle-desktop", "curie-abi-oracle", ("--desktop-runtime-test", "--linux-oracle", "--quiet")),
    Oracle("curie-distro-matrix", "curie-distro-oracle", ("--distro-matrix", "all", "--linux-oracle", "--quiet"), x86_64_v4=True),
    Oracle("curie-rt-bench", "curie-rt-bench", ("--linux-oracle", "--quiet")),
    Oracle("curie-perf-bench", "curie-perf-bench", ("--linux-oracle", "--quiet")),
    Oracle("curie-redteam", "curie-redteam", ("--linux-oracle", "--quiet")),
    Oracle("curie-redteam-race-torture", "curie-redteam", ("--linux-oracle", "--race-torture", "--quiet")),
    Oracle("curie-diff-fuzz", "curie-diff-fuzz", ("--linux-oracle", "--quiet")),
    Oracle("curie-zfs-oracle", "curie-zfs-oracle", ("generate", "--suite", "m1", "--out", "{tmp}")),
    Oracle("curie-chaos-monkey", "curie-chaos-monkey", ("--mode", "storage", "--quiet")),
    Oracle("curie-cyrene-readiness", "curie-cyrene-readiness", ("--quiet",), x86_64_v4=True),
)


KVM_GET_API_VERSION = 0xAE00
KVM_API_VERSION = 12


def kvm_available(path: str = "/dev/kvm") -> bool:
    """True only if `path` opens read-write and answers as a KVM device."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        return fcntl.ioctl(fd, KVM_GET_API_VERSION) == KVM_API_VERSION
    except OSError:
        return False
    finally:
        os.close(fd)


def x86_64_v4_available(cpuinfo: str = "/proc/cpuinfo") -> bool:
    try:
        text = Path(cpuinfo).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    for line in text.splitlines():
        if line.startswith("flags"):
            flags = set(line.split(":", 1)[-1].split())
            return all(f in flags for f in X86_64_V4_FLAGS)
    return False


def skip_reason(oracle: Oracle, *, excluded: bool, has_kvm: bool, has_v4: bool) -> str | None:
    if excluded:
        return "excluded"
    if oracle.kvm and not has_kvm:
        return "no-kvm"
    if oracle.x86_64_v4 and not has_v4:
        return "no-x86-64-v4"
    return None


def classify(oracle: Oracle, rc: int, stdout: str) -> tuple[str, str | None]:
    """Maps an oracle exit to a verdict. Only an explicit BLOCKED report is a scaffold."""
    if rc == 0:
        return "pass", None
    if oracle.scaffold and rc == SCAFFOLD_EXIT:
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict) and payload.get("status") == "BLOCKED":
            return "scaffold", str(payload.get("blocker") or "BLOCKED")
        return "fail", "exit 2 without a BLOCKED report"
    return "fail", f"exit {rc}"


def run_oracle(oracle: Oracle, binary: str, timeout: float) -> dict:
    with tempfile.TemporaryDirectory(prefix="curie-assurance-gate.") as td:
        cmd = [binary, *(a.replace("{tmp}", str(Path(td) / "out")) for a in oracle.args)]
        start = time.monotonic()
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return _result(oracle, "fail", None, start, f"timed out after {timeout:g}s", cmd)
        except OSError as err:
            return _result(oracle, "fail", None, start, f"cannot execute: {err}", cmd)
        verdict, detail = classify(oracle, proc.returncode, proc.stdout)
        res = _result(oracle, verdict, proc.returncode, start, detail, cmd)
        if verdict == "fail":
            res["stderr_tail"] = proc.stderr.splitlines()[-5:]
        return res


def _result(oracle: Oracle, verdict: str, rc: int | None, start: float, detail: str | None, cmd: list[str]) -> dict:
    res: dict = {
        "oracle": oracle.name,
        "verdict": verdict,
        "rc": rc,
        "duration_s": round(time.monotonic() - start, 2),
        "command": cmd,
    }
    if detail:
        res["detail"] = detail
    return res


def overall(results: Sequence[dict]) -> dict:
    counts: dict[str, int] = {"pass": 0, "fail": 0, "scaffold": 0, "skipped": 0}
    for r in results:
        counts[r["verdict"].split(":", 1)[0]] += 1
    if counts["fail"]:
        verdict = "fail"
    elif counts["pass"] == len(results) and results:
        verdict = "pass"
    else:
        verdict = "incomplete"
    return {"verdict": verdict, "counts": counts, "total": len(results)}


def exit_code(verdict: str) -> int:
    return {"pass": EXIT_PASS, "fail": EXIT_FAIL}.get(verdict, EXIT_INCOMPLETE)


def run_gate(
    oracles: Sequence[Oracle],
    *,
    only: set[str],
    skip: set[str],
    timeout: float,
    has_kvm: bool,
    has_v4: bool,
    resolve: Callable[[Oracle], str],
    progress: Callable[[str], None] = lambda _msg: None,
) -> dict:
    results = []
    for oracle in oracles:
        excluded = oracle.name in skip or bool(only and oracle.name not in only)
        reason = skip_reason(oracle, excluded=excluded, has_kvm=has_kvm, has_v4=has_v4)
        if reason:
            results.append({"oracle": oracle.name, "verdict": f"skipped:{reason}", "rc": None})
            continue
        progress(f"curie-assurance-gate: running {oracle.name}")
        res = run_oracle(oracle, resolve(oracle), timeout)
        progress(f"curie-assurance-gate: {oracle.name}: {res['verdict']} ({res['duration_s']}s)")
        results.append(res)
    return {
        "schema": SCHEMA,
        "host": {"kvm": has_kvm, "x86_64_v4": has_v4},
        "oracles": results,
        "absent": list(ABSENT),
        "overall": overall(results),
    }


def build_parser() -> argparse.ArgumentParser:
    names = [o.name for o in ORACLES]
    ap = argparse.ArgumentParser(prog="curie-assurance-gate", description=__doc__.splitlines()[0])
    ap.add_argument("--only", action="append", default=[], choices=names, help="Run only this oracle (repeatable)")
    ap.add_argument("--skip", action="append", default=[], choices=names, help="Report this oracle as skipped:excluded")
    ap.add_argument("--timeout", type=float, default=1800.0, help="Per-oracle timeout in seconds (default: 1800)")
    ap.add_argument("--out", default=None, help="Also write the JSON verdict to this path")
    ap.add_argument("--list", action="store_true", help="Print the oracle inventory as JSON and exit 0")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.list:
        inventory = [
            {"oracle": o.name, "app": o.app, "args": list(o.args), "kvm": o.kvm, "x86_64_v4": o.x86_64_v4, "scaffold": o.scaffold, "env": o.env}
            for o in ORACLES
        ]
        print(json.dumps({"schema": SCHEMA, "oracles": inventory, "absent": list(ABSENT)}, indent=2))
        return EXIT_PASS

    report = run_gate(
        ORACLES,
        only=set(args.only),
        skip=set(args.skip),
        timeout=args.timeout,
        has_kvm=kvm_available(),
        has_v4=x86_64_v4_available(),
        resolve=lambda o: os.environ.get(o.env, o.app),
        progress=lambda msg: print(msg, file=sys.stderr, flush=True),
    )
    rendered = json.dumps(report, indent=2) + "\n"
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return exit_code(report["overall"]["verdict"])


if __name__ == "__main__":
    raise SystemExit(main())
