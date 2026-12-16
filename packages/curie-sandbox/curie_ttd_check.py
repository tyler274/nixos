#!/usr/bin/env python3
"""Fail-closed validator for MOSSTRC1 traces and Chrome/Perfetto JSON exports."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
import struct
import sys
import tempfile
from typing import Any, Sequence

MOSSTRACE_MAGIC = b"MOSSTRC1"
TRACE_RECORD_SIZE = 40
MAX_TRACE_BYTES = 32 * 1024 * 1024
MAX_PERFETTO_BYTES = 32 * 1024 * 1024

KIND_NAMES = {
    1: "SchedSwitch",
    2: "DeadlineAdmit",
    3: "PiBoost",
    4: "FaultRecover",
    5: "IrqEnterExit",
    6: "ZioStage",
    7: "BranchCheckpoint",
}

ALLOWED_PHASES = {"M", "i", "X", "B", "E", "C", "I"}


class TtdCheckError(ValueError):
    """Raised when a MOSSTRC1 trace or Perfetto JSON fails validation."""


def validate_mosstrace_bytes(data: bytes, *, allow_empty: bool = False) -> dict[str, Any]:
    if len(data) > MAX_TRACE_BYTES:
        raise TtdCheckError(f"trace exceeds {MAX_TRACE_BYTES} bytes")
    if not data.startswith(MOSSTRACE_MAGIC):
        raise TtdCheckError("missing MOSSTRC1 magic header")
    payload = data[len(MOSSTRACE_MAGIC) :]
    if len(payload) % TRACE_RECORD_SIZE != 0:
        raise TtdCheckError(
            f"unaligned payload: {len(payload)} bytes is not a multiple of {TRACE_RECORD_SIZE}"
        )
    rec_count = len(payload) // TRACE_RECORD_SIZE
    if rec_count == 0 and not allow_empty:
        raise TtdCheckError("empty MOSSTRC1 trace (0 records)")

    event_kinds: dict[str, int] = {}
    prev_seq: int | None = None
    for idx in range(rec_count):
        off = idx * TRACE_RECORD_SIZE
        seq, _ts_ns, _cpu, kind_b, _flags, _pid, _arg0, _arg1 = struct.unpack_from(
            "<QQHBBIQQ", payload, off
        )
        kname = KIND_NAMES.get(kind_b)
        if kname is None:
            raise TtdCheckError(f"record {idx}: unknown TraceEventKind {kind_b}")
        if prev_seq is not None and seq < prev_seq:
            raise TtdCheckError(f"record {idx}: non-monotonic seq {seq} < {prev_seq}")
        prev_seq = seq
        event_kinds[kname] = event_kinds.get(kname, 0) + 1

    return {
        "valid": True,
        "size_bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "record_count": rec_count,
        "event_kinds": event_kinds,
    }


def validate_perfetto_json(data: Any, *, allow_empty: bool = False) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise TtdCheckError("Perfetto JSON root must be an object")
    events = data.get("traceEvents")
    if not isinstance(events, list):
        raise TtdCheckError("Perfetto JSON missing 'traceEvents' array")
    if len(events) == 0 and not allow_empty:
        raise TtdCheckError("Perfetto JSON 'traceEvents' array is empty")

    phases: dict[str, int] = {}
    for idx, ev in enumerate(events):
        if not isinstance(ev, dict):
            raise TtdCheckError(f"traceEvents[{idx}] must be an object")
        name = ev.get("name")
        ph = ev.get("ph")
        pid = ev.get("pid")
        if not isinstance(name, str) or not name:
            raise TtdCheckError(f"traceEvents[{idx}] missing non-empty string 'name'")
        if not isinstance(ph, str) or ph not in ALLOWED_PHASES:
            raise TtdCheckError(f"traceEvents[{idx}] invalid phase {ph!r}")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid < 0:
            raise TtdCheckError(f"traceEvents[{idx}] invalid pid {pid!r}")
        if ph != "M":
            ts = ev.get("ts")
            tid = ev.get("tid")
            if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts) or ts < 0:
                raise TtdCheckError(f"traceEvents[{idx}] invalid timestamp {ts!r}")
            if isinstance(tid, bool) or not isinstance(tid, int) or tid < 0:
                raise TtdCheckError(f"traceEvents[{idx}] invalid tid {tid!r}")
        phases[ph] = phases.get(ph, 0) + 1

    return {
        "valid": True,
        "event_count": len(events),
        "phases": phases,
    }


def build_sample_mosstrace() -> bytes:
    records = [
        struct.pack("<QQHBBIQQ", 1, 1_000, 0, 1, 0, 0, 0, 1),
        struct.pack("<QQHBBIQQ", 2, 2_500, 0, 6, 0, 1, 42, 0),
        struct.pack("<QQHBBIQQ", 3, 4_000, 1, 7, 0, 1, 0xCAFE, 0),
    ]
    return MOSSTRACE_MAGIC + b"".join(records)


def build_sample_perfetto() -> dict[str, Any]:
    return {
        "traceEvents": [
            {"name": "process_name", "ph": "M", "pid": 0, "args": {"name": "moss-kernel"}},
            {"name": "thread_name", "ph": "M", "pid": 0, "tid": 0, "args": {"name": "cpu-0"}},
            {"name": "sched_switch", "cat": "sched", "ph": "i", "s": "t", "ts": 1.0, "pid": 0, "tid": 0, "args": {"seq": 1}},
            {"name": "zio_stage", "cat": "zfs", "ph": "i", "s": "t", "ts": 2.5, "pid": 1, "tid": 0, "args": {"seq": 2}},
        ]
    }


def run_self_test() -> dict[str, Any]:
    trace_res = validate_mosstrace_bytes(build_sample_mosstrace())
    perfetto_res = validate_perfetto_json(build_sample_perfetto())

    negative_cases: list[str] = []
    for label, fn in (
        ("bad_magic", lambda: validate_mosstrace_bytes(b"BADMAGIC" + b"\x00" * 40)),
        ("unaligned_payload", lambda: validate_mosstrace_bytes(MOSSTRACE_MAGIC + b"\x00" * 41)),
        ("unknown_kind", lambda: validate_mosstrace_bytes(MOSSTRACE_MAGIC + struct.pack("<QQHBBIQQ", 1, 100, 0, 99, 0, 0, 0, 0))),
        ("non_monotonic_seq", lambda: validate_mosstrace_bytes(MOSSTRACE_MAGIC + struct.pack("<QQHBBIQQ", 2, 1_000, 0, 1, 0, 0, 0, 0) + struct.pack("<QQHBBIQQ", 1, 2_000, 0, 1, 0, 0, 0, 0))),
        ("missing_trace_events", lambda: validate_perfetto_json({})),
        ("non_finite_ts", lambda: validate_perfetto_json({"traceEvents": [{"name": "x", "ph": "i", "pid": 0, "tid": 0, "ts": float("nan")}]})),
    ):
        try:
            fn()
        except TtdCheckError:
            negative_cases.append(label)
        else:
            raise TtdCheckError(f"negative self-test {label} unexpectedly passed")

    with tempfile.TemporaryDirectory() as td:
        tp = Path(td) / "sample.mosstrace"
        pp = Path(td) / "sample.perfetto.json"
        tp.write_bytes(build_sample_mosstrace())
        pp.write_text(json.dumps(build_sample_perfetto()), encoding="utf-8")
        assert validate_mosstrace_bytes(tp.read_bytes())["record_count"] == 3
        assert validate_perfetto_json(json.loads(pp.read_text(encoding="utf-8")))["event_count"] == 4

    return {
        "passed": True,
        "mode": "self-test",
        "trace": trace_res,
        "perfetto": perfetto_res,
        "negative_checks_rejected": negative_cases,
    }


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="curie-ttd-check", description="Fail-closed MOSSTRC1 + Perfetto JSON validator")
    ap.add_argument("--trace", default=None, help="Path to .mosstrace (MOSSTRC1) file")
    ap.add_argument("--perfetto", default=None, help="Path to Chrome/Perfetto JSON file")
    ap.add_argument("--allow-empty", action="store_true", help="Allow 0-record trace / 0-event Perfetto array")
    ap.add_argument("--self-test", action="store_true", help="Run built-in positive and negative validation checks")
    ap.add_argument("--out", default=None, help="Optional JSON report path")
    ap.add_argument("--quiet", action="store_true")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if not args.self_test and not args.trace and not args.perfetto:
        ap.error("provide --trace <path>, --perfetto <path>, or --self-test")

    report: dict[str, Any] = {"passed": True}
    try:
        if args.self_test:
            report["self_test"] = run_self_test()
        if args.trace:
            tp = Path(args.trace)
            if not tp.is_file():
                raise TtdCheckError(f"trace file not found: {tp}")
            if tp.stat().st_size > MAX_TRACE_BYTES:
                raise TtdCheckError(f"trace exceeds {MAX_TRACE_BYTES} bytes")
            report["trace"] = validate_mosstrace_bytes(tp.read_bytes(), allow_empty=args.allow_empty)
        if args.perfetto:
            pp = Path(args.perfetto)
            if not pp.is_file():
                raise TtdCheckError(f"perfetto file not found: {pp}")
            if pp.stat().st_size > MAX_PERFETTO_BYTES:
                raise TtdCheckError(f"perfetto file exceeds {MAX_PERFETTO_BYTES} bytes")
            parsed = json.loads(pp.read_text(encoding="utf-8"))
            report["perfetto"] = validate_perfetto_json(parsed, allow_empty=args.allow_empty)
    except (TtdCheckError, json.JSONDecodeError, OSError) as exc:
        err_report = {"passed": False, "error": str(exc)}
        rendered = json.dumps(err_report, indent=2)
        if args.out:
            Path(args.out).write_text(rendered + "\n", encoding="utf-8")
        if not args.quiet:
            print(rendered, file=sys.stderr)
        return 1

    rendered = json.dumps(report, indent=2)
    if args.out:
        Path(args.out).write_text(rendered + "\n", encoding="utf-8")
    if not args.quiet:
        print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
