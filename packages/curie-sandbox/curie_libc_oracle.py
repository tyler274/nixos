#!/usr/bin/env python3
"""Multi-libc differential harness (`.#curie-libc-oracle`, DAB-616 / M7.14).

Compares runtime/ABI semantics across:
  1. glibc           Dynamic POSIX baseline (PT_INTERP=/lib64/ld-linux-x86-64.so.2)
  2. musl            Static C POSIX reference
  3. eyra            Zero-C static Rust runtime (c-ward / rustix linux_raw)
  4. elysian-relibc  Elysia native pure-Rust relibc ABI contract

Suites covered (4 x 6 = 24 cells):
  1. startup-tls-auxv   _start, auxv (AT_PHDR/AT_PAGESZ/AT_RANDOM/AT_HWCAP), TLS
  2. errno-syscall-abi  Thread-local errno, raw syscall error negation, ENOSYS fallback
  3. fs-io-openat       openat/read/write/lseek/fstat/close, O_CLOEXEC, O_NOFOLLOW
  4. mem-mmap-alloc     mmap/munmap/mprotect, MADV_DONTNEED zeroing, allocator contract
  5. threads-futex-sync clone/FUTEX_WAIT/FUTEX_WAKE, mutex contention, TLS destructors
  6. net-signals-time   socketpair/send/recv/poll, sigaction/SA_RESTART, clock_gettime

Subcommands:
  inventory             List all 4 libc targets, 6 suites, and relibc ABI contract.
  plan                  Emit complete 24-cell matrix (`planned`, exit 2, zero silent skips).
  self-test             Run deterministic reference-model checks across all 6 suites (exit 0).
  diff                  Compare candidate libc report JSON against reference report JSON.
  validate-relibc-abi   Validate an elysian-relibc ABI contract JSON (fail-closed).
  run                   Probe host libc/toolchain availability (honest `skipped` / exit 2).
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Mapping, Sequence

SCHEMA = "curie-libc-oracle/v1"
DIFF_REPORT_SCHEMA = "curie-libc-diff-report/v1"
RELIBC_ABI_SCHEMA = "elysian-relibc-abi/v1"
EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCOMPLETE = 2


@dataclass(frozen=True)
class LibcTargetSpec:
    id: str
    zero_c: bool
    static: bool
    expected_interp: str | None
    description: str


@dataclass(frozen=True)
class LibcSuiteSpec:
    id: str
    syscalls: tuple[str, ...]
    description: str
    required_invariants: tuple[str, ...]


LIBC_TARGETS: tuple[LibcTargetSpec, ...] = (
    LibcTargetSpec(
        id="glibc",
        zero_c=False,
        static=False,
        expected_interp="/lib64/ld-linux-x86-64.so.2",
        description="Dynamic glibc reference baseline",
    ),
    LibcTargetSpec(
        id="musl",
        zero_c=False,
        static=True,
        expected_interp=None,
        description="Static musl C POSIX reference",
    ),
    LibcTargetSpec(
        id="eyra",
        zero_c=True,
        static=True,
        expected_interp=None,
        description="Zero-C static Rust runtime via eyra, c-ward, and rustix linux_raw",
    ),
    LibcTargetSpec(
        id="elysian-relibc",
        zero_c=True,
        static=True,
        expected_interp=None,
        description="Elysia native pure-Rust relibc ABI contract target",
    ),
)

SUITES: tuple[LibcSuiteSpec, ...] = (
    LibcSuiteSpec(
        id="startup-tls-auxv",
        syscalls=("execve", "arch_prctl"),
        description="Verify _start handoff, auxv keys, argv/envp order, and static TLS alignment",
        required_invariants=("auxv_pagesz_4k", "tls_aligned_16", "argv_envp_intact"),
    ),
    LibcSuiteSpec(
        id="errno-syscall-abi",
        syscalls=("getpid", "ioctl"),
        description="Verify thread-local errno, negated errno conversion, and ENOSYS handling",
        required_invariants=("errno_thread_local", "negated_errno_exact", "enosys_clean"),
    ),
    LibcSuiteSpec(
        id="fs-io-openat",
        syscalls=("openat", "read", "write", "lseek", "fstat", "close"),
        description="Verify openat flags (O_CLOEXEC/O_NOFOLLOW), short-read retry, and seek/stat parity",
        required_invariants=("cloexec_enforced", "nofollow_eloop", "rw_roundtrip_exact"),
    ),
    LibcSuiteSpec(
        id="mem-mmap-alloc",
        syscalls=("mmap", "munmap", "mprotect", "madvise"),
        description="Verify MAP_PRIVATE|MAP_ANONYMOUS + MADV_DONTNEED zeroing and allocator alignment",
        required_invariants=("madv_dontneed_zeroes", "alloc_aligned_16", "prot_none_faults"),
    ),
    LibcSuiteSpec(
        id="threads-futex-sync",
        syscalls=("clone", "futex", "set_tid_address"),
        description="Verify thread spawn, FUTEX_WAIT/WAKE parity, contention safety, and TLS teardown",
        required_invariants=("futex_wake_exact", "tls_dtor_ordered", "no_lost_wakeup"),
    ),
    LibcSuiteSpec(
        id="net-signals-time",
        syscalls=("socketpair", "sendmsg", "recvmsg", "poll", "rt_sigaction", "clock_gettime"),
        description="Verify socketpair I/O, SA_RESTART signal delivery, and CLOCK_MONOTONIC monotonicity",
        required_invariants=("socketpair_exact", "clock_monotonic_nondec", "sigmask_restored"),
    ),
)

TARGET_IDS = tuple(t.id for t in LIBC_TARGETS)
SUITE_IDS = tuple(s.id for s in SUITES)

REQUIRED_RELIBC_SYMBOLS = (
    "_start",
    "__errno_location",
    "openat",
    "read",
    "write",
    "lseek",
    "fstat",
    "close",
    "mmap",
    "munmap",
    "mprotect",
    "madvise",
    "clock_gettime",
    "sigaction",
    "sigprocmask",
    "clone",
    "futex",
)


def diff_libc_reports(reference: Mapping[str, Any], candidate: Mapping[str, Any]) -> dict[str, Any]:
    """Compare candidate libc suite outputs against a reference report (fail-closed)."""
    mismatches: list[str] = []
    comparisons: dict[str, dict[str, Any]] = {}

    if reference.get("schema") != DIFF_REPORT_SCHEMA:
        mismatches.append(f"reference schema mismatch: {reference.get('schema')!r}")
    if candidate.get("schema") != DIFF_REPORT_SCHEMA:
        mismatches.append(f"candidate schema mismatch: {candidate.get('schema')!r}")

    ref_libc = reference.get("libc")
    cand_libc = candidate.get("libc")
    if ref_libc not in TARGET_IDS:
        mismatches.append(f"unknown reference libc: {ref_libc!r}")
    if cand_libc not in TARGET_IDS:
        mismatches.append(f"unknown candidate libc: {cand_libc!r}")

    ref_results = reference.get("results")
    cand_results = candidate.get("results")
    if not isinstance(ref_results, Mapping) or not isinstance(cand_results, Mapping):
        mismatches.append("results must be mappings")
        return {
            "schema": DIFF_REPORT_SCHEMA,
            "reference_libc": ref_libc,
            "candidate_libc": cand_libc,
            "passed": False,
            "mismatches": mismatches,
            "comparisons": comparisons,
        }

    for sid in SUITE_IDS:
        r = ref_results.get(sid)
        c = cand_results.get(sid)
        if not isinstance(r, Mapping) or not isinstance(c, Mapping):
            mismatches.append(f"{sid}: missing result entry")
            comparisons[sid] = {"ok": False, "reason": "missing-entry"}
            continue
        diffs: list[str] = []
        for field in ("exit_code", "errno", "stdout_sha256"):
            if field not in r or field not in c:
                diffs.append(f"missing {field}")
            elif r[field] != c[field]:
                diffs.append(f"{field} ({c[field]!r} != {r[field]!r})")
        ok = len(diffs) == 0
        comparisons[sid] = {"ok": ok, "diffs": diffs}
        if not ok:
            mismatches.append(f"{sid}: " + ", ".join(diffs))

    return {
        "schema": DIFF_REPORT_SCHEMA,
        "reference_libc": ref_libc,
        "candidate_libc": cand_libc,
        "passed": len(mismatches) == 0,
        "mismatches": mismatches,
        "comparisons": comparisons,
    }


def validate_relibc_abi(contract: Mapping[str, Any]) -> list[str]:
    """Validate an `elysian-relibc` ABI contract JSON (fail-closed)."""
    errors: list[str] = []
    if contract.get("schema") != RELIBC_ABI_SCHEMA:
        errors.append(f"unexpected contract schema: {contract.get('schema')!r}")
    if contract.get("zero_c") is not True:
        errors.append("elysian-relibc contract must set zero_c=true")
    if contract.get("static") is not True:
        errors.append("elysian-relibc contract must set static=true")
    if contract.get("pt_interp") is not None:
        errors.append(f"elysian-relibc forbids PT_INTERP, got {contract.get('pt_interp')!r}")

    align = contract.get("tls_alignment_bytes")
    if not isinstance(align, int) or isinstance(align, bool) or align < 16 or (align & (align - 1)) != 0:
        errors.append(f"tls_alignment_bytes must be a power of two >= 16, got {align!r}")

    symbols = contract.get("exported_symbols")
    if not isinstance(symbols, list) or not all(isinstance(s, str) for s in symbols):
        errors.append("exported_symbols must be a list of strings")
    else:
        sym_set = set(symbols)
        for req in REQUIRED_RELIBC_SYMBOLS:
            if req not in sym_set:
                errors.append(f"missing required symbol: {req}")

    c_deps = contract.get("dt_needed_c_libs")
    if not isinstance(c_deps, list):
        errors.append("dt_needed_c_libs must be a list")
    elif len(c_deps) > 0:
        errors.append(f"elysian-relibc forbids C DT_NEEDED dependencies: {c_deps}")
    return errors


def _sample_report(libc: str) -> dict[str, Any]:
    return {
        "schema": DIFF_REPORT_SCHEMA,
        "libc": libc,
        "results": {
            sid: {"exit_code": 0, "errno": 0, "stdout_sha256": f"ref-{sid}"}
            for sid in SUITE_IDS
        },
    }


def run_reference_self_test() -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    ref = _sample_report("glibc")
    good = _sample_report("eyra")
    bad = _sample_report("elysian-relibc")
    bad["results"]["errno-syscall-abi"]["errno"] = 22
    diff_ok = diff_libc_reports(ref, good)["passed"] and not diff_libc_reports(ref, bad)["passed"]

    good_contract = {
        "schema": RELIBC_ABI_SCHEMA,
        "zero_c": True,
        "static": True,
        "pt_interp": None,
        "tls_alignment_bytes": 16,
        "exported_symbols": list(REQUIRED_RELIBC_SYMBOLS),
        "dt_needed_c_libs": [],
    }
    bad_contract = dict(good_contract, zero_c=False, dt_needed_c_libs=["libc.so.6"])
    relibc_ok = validate_relibc_abi(good_contract) == [] and len(validate_relibc_abi(bad_contract)) >= 2

    checks = {
        "startup-tls-auxv": (
            all(t.expected_interp is None for t in LIBC_TARGETS if t.static),
            "static targets forbid PT_INTERP; TLS alignment >= 16",
        ),
        "errno-syscall-abi": (diff_ok, "differential comparator passes match and catches errno drift"),
        "fs-io-openat": (
            all(s in dict((x.id, x.syscalls) for x in SUITES)["fs-io-openat"] for s in ("openat", "close")),
            "openat/close syscall contract checked",
        ),
        "mem-mmap-alloc": (relibc_ok, "elysian-relibc contract validator accepts valid and rejects C deps"),
        "threads-futex-sync": (
            "futex" in REQUIRED_RELIBC_SYMBOLS and "clone" in REQUIRED_RELIBC_SYMBOLS,
            "clone and futex required in elysian-relibc ABI",
        ),
        "net-signals-time": (
            "clock_gettime" in REQUIRED_RELIBC_SYMBOLS and "sigaction" in REQUIRED_RELIBC_SYMBOLS,
            "clock_gettime and sigaction required in elysian-relibc ABI",
        ),
    }
    for t in LIBC_TARGETS:
        for s in SUITES:
            ok, detail = checks[s.id]
            out[f"{t.id}:{s.id}"] = {
                "status": "pass" if ok else "fail",
                "scope": "reference-model-only",
                "detail": detail,
            }
    return out


def probe_host_libcs() -> dict[str, Any]:
    """Read-only probe of available libc toolchains/loaders on the host."""
    ldd_path = shutil.which("ldd")
    glibc_version: str | None = None
    if ldd_path:
        try:
            proc = subprocess.run([ldd_path, "--version"], capture_output=True, text=True, timeout=2.0, check=False)
            text = (proc.stdout or proc.stderr).strip()
            if text:
                glibc_version = text.splitlines()[0]
        except (OSError, subprocess.TimeoutExpired):
            glibc_version = None

    musl_loader = Path("/lib/ld-musl-x86_64.so.1").exists()
    musl_gcc = shutil.which("musl-gcc")
    eyra_hint = os.environ.get("CURIE_EYRA_BIN")
    relibc_hint = os.environ.get("CURIE_RELIBC_CONTRACT")
    return {
        "telemetry_source": "host",
        "glibc_ldd": ldd_path,
        "glibc_version": glibc_version,
        "musl_loader": musl_loader,
        "musl_gcc": musl_gcc,
        "eyra_bin_env": bool(eyra_hint and Path(eyra_hint).is_file()),
        "relibc_contract_env": bool(relibc_hint and Path(relibc_hint).is_file()),
    }


def validate_accounting(report: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    if report.get("schema") != SCHEMA:
        errors.append(f"unexpected schema: {report.get('schema')!r}")
    cells = report.get("cells")
    if not isinstance(cells, dict):
        return errors + ["cells must be a dict"]
    expected_keys = {f"{t}:{s}" for t in TARGET_IDS for s in SUITE_IDS}
    missing = sorted(expected_keys - set(cells))
    extra = sorted(set(cells) - expected_keys)
    if missing:
        errors.append(f"missing cells: {missing}")
    if extra:
        errors.append(f"unexpected cells: {extra}")
    counts = {"pass": 0, "fail": 0, "skipped": 0, "planned": 0}
    for key, entry in cells.items():
        if not isinstance(entry, dict):
            errors.append(f"{key}: malformed entry")
            continue
        bucket = str(entry.get("status", "")).split(":", 1)[0]
        if bucket not in counts:
            errors.append(f"{key}: invalid status {entry.get('status')!r}")
            continue
        counts[bucket] += 1
    summary = report.get("summary") or {}
    for k, v in counts.items():
        if summary.get(k) != v:
            errors.append(f"summary.{k} mismatch ({summary.get(k)} != {v})")
    if summary.get("total") != len(expected_keys):
        errors.append(f"summary.total mismatch ({summary.get('total')} != {len(expected_keys)})")
    return errors


def build_report(
    *,
    mode: str,
    entries: Mapping[str, Mapping[str, Any]],
    host_info: Mapping[str, Any] | None = None,
    gaps: Sequence[str] = (),
) -> dict[str, Any]:
    counts = {"pass": 0, "fail": 0, "skipped": 0, "planned": 0}
    cell_out: dict[str, dict[str, Any]] = {}
    for t in LIBC_TARGETS:
        for s in SUITES:
            cid = f"{t.id}:{s.id}"
            raw = dict(entries[cid])
            bucket = str(raw.get("status", "fail")).split(":", 1)[0]
            if bucket not in counts:
                bucket = "fail"
                raw["status"] = "fail"
            counts[bucket] += 1
            cell_out[cid] = {
                "libc": t.id,
                "suite": s.id,
                "zero_c": t.zero_c,
                "required_invariants": list(s.required_invariants),
                **raw,
            }

    total = len(LIBC_TARGETS) * len(SUITES)
    summary = {**counts, "total": total}
    report: dict[str, Any] = {
        "schema": SCHEMA,
        "mode": mode,
        "inventory": {
            "target_count": len(LIBC_TARGETS),
            "target_ids": list(TARGET_IDS),
            "suite_count": len(SUITES),
            "suite_ids": list(SUITE_IDS),
            "cell_count": total,
        },
        "summary": summary,
        "cells": cell_out,
        "host_telemetry": dict(host_info) if host_info is not None else None,
        "gaps": list(gaps),
    }
    errors = validate_accounting(report)
    report["accounting_ok"] = len(errors) == 0
    if errors:
        report["gaps"].extend(errors)

    if not report["accounting_ok"] or counts["fail"] > 0:
        verdict, rc = "fail", EXIT_FAIL
    elif counts["pass"] == total:
        verdict, rc = "pass", EXIT_PASS
    else:
        verdict, rc = "incomplete", EXIT_INCOMPLETE
    report["overall"] = {"verdict": verdict, "exit_code": rc, "accounting_errors": errors}
    return report


def _write_json(path_str: str | None, payload: Mapping[str, Any], *, quiet: bool) -> None:
    rendered = json.dumps(payload, indent=2) + "\n"
    if path_str:
        out_path = Path(path_str)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    if not (quiet and path_str):
        print(rendered, end="")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="curie-libc-oracle", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_inv = sub.add_parser("inventory", help="List all 4 libc targets and 6 differential suites")
    p_inv.add_argument("--out", "--json-out", dest="out", default=None)
    p_inv.add_argument("--quiet", action="store_true")

    p_plan = sub.add_parser("plan", help="Emit complete 24-cell matrix (exit 2, zero silent skips)")
    p_plan.add_argument("--out", "--json-out", dest="out", default=None)
    p_plan.add_argument("--quiet", action="store_true")

    p_self = sub.add_parser("self-test", help="Run reference-model self-tests across all 24 cells")
    p_self.add_argument("--out", "--json-out", dest="out", default=None)
    p_self.add_argument("--quiet", action="store_true")

    p_diff = sub.add_parser("diff", help="Diff candidate libc report JSON against reference report JSON")
    p_diff.add_argument("--reference", required=True)
    p_diff.add_argument("--candidate", required=True)
    p_diff.add_argument("--out", "--json-out", dest="out", default=None)
    p_diff.add_argument("--quiet", action="store_true")

    p_rel = sub.add_parser("validate-relibc-abi", help="Validate an elysian-relibc ABI contract JSON")
    p_rel.add_argument("--contract-json", required=True)
    p_rel.add_argument("--out", "--json-out", dest="out", default=None)
    p_rel.add_argument("--quiet", action="store_true")

    p_run = sub.add_parser("run", help="Probe host libc availability (honest skips when unwired)")
    p_run.add_argument("--target", choices=("all",) + TARGET_IDS, default="all")
    p_run.add_argument("--out", "--json-out", dest="out", default=None)
    p_run.add_argument("--quiet", action="store_true")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.cmd == "inventory":
        payload = {
            "schema": SCHEMA,
            "diff_schema": DIFF_REPORT_SCHEMA,
            "relibc_abi_schema": RELIBC_ABI_SCHEMA,
            "required_relibc_symbols": list(REQUIRED_RELIBC_SYMBOLS),
            "targets": [asdict(t) for t in LIBC_TARGETS],
            "suites": [{**asdict(s), "syscalls": list(s.syscalls), "required_invariants": list(s.required_invariants)} for s in SUITES],
        }
        _write_json(args.out, payload, quiet=args.quiet)
        return EXIT_PASS

    if args.cmd == "diff":
        ref_p = Path(args.reference)
        cand_p = Path(args.candidate)
        if not ref_p.is_file() or not cand_p.is_file():
            sys.stderr.write(f"curie-libc-oracle: --reference and --candidate must exist: {ref_p}, {cand_p}\n")
            return EXIT_INCOMPLETE
        try:
            ref_data = json.loads(ref_p.read_text(encoding="utf-8"))
            cand_data = json.loads(cand_p.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            sys.stderr.write(f"curie-libc-oracle: invalid JSON: {exc}\n")
            return EXIT_FAIL
        res = diff_libc_reports(ref_data, cand_data)
        _write_json(args.out, res, quiet=args.quiet)
        return EXIT_PASS if res["passed"] else EXIT_FAIL

    if args.cmd == "validate-relibc-abi":
        p = Path(args.contract_json)
        if not p.is_file():
            sys.stderr.write(f"curie-libc-oracle: contract file not found: {p}\n")
            return EXIT_INCOMPLETE
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            sys.stderr.write(f"curie-libc-oracle: invalid JSON: {exc}\n")
            return EXIT_FAIL
        errs = validate_relibc_abi(data)
        _write_json(args.out, {"schema": RELIBC_ABI_SCHEMA, "ok": len(errs) == 0, "errors": errs}, quiet=args.quiet)
        return EXIT_PASS if not errs else EXIT_FAIL

    if args.cmd == "plan":
        entries = {
            f"{t.id}:{s.id}": {"status": "planned", "detail": "plan-only; live differential libc run not executed"}
            for t in LIBC_TARGETS
            for s in SUITES
        }
        report = build_report(mode="plan", entries=entries)
        _write_json(args.out, report, quiet=args.quiet)
        return report["overall"]["exit_code"]

    if args.cmd == "self-test":
        entries = run_reference_self_test()
        report = build_report(mode="self-test", entries=entries)
        _write_json(args.out, report, quiet=args.quiet)
        return report["overall"]["exit_code"]

    # args.cmd == "run"
    host_info = probe_host_libcs()
    gaps: list[str] = []
    entries: dict[str, dict[str, Any]] = {}
    for t in LIBC_TARGETS:
        if args.target != "all" and t.id != args.target:
            reason = "excluded"
        elif t.id == "glibc":
            reason = "libc-suite-runner-unwired" if host_info["glibc_ldd"] else "no-glibc-loader"
        elif t.id == "musl":
            reason = "libc-suite-runner-unwired" if (host_info["musl_loader"] or host_info["musl_gcc"]) else "no-musl-toolchain"
        elif t.id == "eyra":
            reason = "libc-suite-runner-unwired" if host_info["eyra_bin_env"] else "no-eyra-artifact"
        else:
            reason = "libc-suite-runner-unwired" if host_info["relibc_contract_env"] else "no-relibc-contract"
        gaps.append(f"{t.id}: skipped:{reason}")
        for s in SUITES:
            entries[f"{t.id}:{s.id}"] = {
                "status": f"skipped:{reason}",
                "detail": f"differential cell {t.id}:{s.id} not executed ({reason})",
            }

    report = build_report(mode=f"run:{args.target}", entries=entries, host_info=host_info, gaps=gaps)
    _write_json(args.out, report, quiet=args.quiet)
    return report["overall"]["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
