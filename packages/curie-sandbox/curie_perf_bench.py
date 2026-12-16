#!/usr/bin/env python3
"""Differential Performance Benchmark Suite (`.#curie-perf-bench`, M7.6c).

Runs the static `perf_bench_guest` inside Firecracker Linux and/or Firecracker
Moss, compares boot-to-PID1, syscall, IPC, fork+exec, mmap+#PF, tmpfs I/O,
cyclictest percentiles, and SEGV checkpoint latency, and enforces monotonic
bounds via `perf-ratchet.json`.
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

JSON_PREFIX = "CURIE_PERF_BENCH_JSON="

LATENCY_METRICS = (
    "boot_to_pid1_ms",
    "getpid_ns",
    "pipe_ctx_switch_us",
    "fork_exec_us",
    "mmap_pagefault_us",
    "fsync_us",
)


def parse_perf_bench_json(serial_text: str) -> dict | None:
    cleaned = serial_text.replace("\r", "")
    matches = re.findall(r"^" + re.escape(JSON_PREFIX) + r"(\{.*\})$", cleaned, re.MULTILINE)
    if not matches:
        return None
    return json.loads(matches[-1])


def check_ratchet(
    target_report: dict,
    ratchet: dict,
    tolerance: float = 3.0,
) -> dict:
    """Compare Moss metrics against `perf-ratchet.json` bounds (fail-closed)."""
    if tolerance < 1.0:
        raise ValueError(f"tolerance must be >= 1.0, got {tolerance}")

    baseline = ratchet.get("baseline") or {}
    regressions: list[str] = []
    comparisons: dict[str, dict] = {}

    for key in LATENCY_METRICS:
        actual = target_report.get(key)
        base = baseline.get(key)
        if actual is None or base is None:
            regressions.append(f"{key}: missing metric (actual={actual}, baseline={base})")
            continue
        limit = max(float(base) * tolerance, float(base) + 50.0)
        ok = float(actual) <= limit
        comparisons[key] = {"actual": actual, "baseline": base, "limit": round(limit, 3), "ok": ok}
        if not ok:
            regressions.append(f"{key}: {actual} > limit {limit:.3f} (baseline={base})")

    actual_tp = target_report.get("tmpfs_io_mb_s")
    base_tp = baseline.get("tmpfs_io_mb_s")
    if actual_tp is None or base_tp is None:
        regressions.append(f"tmpfs_io_mb_s: missing metric (actual={actual_tp}, baseline={base_tp})")
    else:
        floor = float(base_tp) / tolerance
        ok = float(actual_tp) >= floor
        comparisons["tmpfs_io_mb_s"] = {"actual": actual_tp, "baseline": base_tp, "floor": round(floor, 2), "ok": ok}
        if not ok:
            regressions.append(f"tmpfs_io_mb_s: {actual_tp} < floor {floor:.2f} (baseline={base_tp})")

    cyc_actual = (target_report.get("cyclictest") or {}).get("p99_us")
    cyc_base = (baseline.get("cyclictest") or {}).get("p99_us")
    if cyc_actual is None or cyc_base is None:
        regressions.append(f"cyclictest.p99_us: missing metric (actual={cyc_actual}, baseline={cyc_base})")
    else:
        limit = max(float(cyc_base) * tolerance, float(cyc_base) + 2000.0)
        ok = float(cyc_actual) <= limit
        comparisons["cyclictest_p99_us"] = {"actual": cyc_actual, "baseline": cyc_base, "limit": round(limit, 1), "ok": ok}
        if not ok:
            regressions.append(f"cyclictest.p99_us: {cyc_actual} > limit {limit:.1f} (baseline={cyc_base})")

    segv_actual = target_report.get("segv_checkpoint") or {}
    segv_base = baseline.get("segv_checkpoint") or {}
    if "moss_supported" not in segv_actual or "latency_ns" not in segv_actual or "latency_ns" not in segv_base:
        regressions.append("segv_checkpoint: missing metric")
    else:
        if segv_base.get("moss_supported") is True and segv_actual.get("moss_supported") is not True:
            regressions.append("segv_checkpoint.moss_supported: dropped from True to False")
        s_act = float(segv_actual["latency_ns"])
        s_base = float(segv_base["latency_ns"])
        s_limit = max(s_base * tolerance, s_base + 50000.0)
        s_ok = s_act <= s_limit
        comparisons["segv_checkpoint_ns"] = {"actual": s_act, "baseline": s_base, "limit": round(s_limit, 2), "ok": s_ok}
        if not s_ok:
            regressions.append(f"segv_checkpoint.latency_ns: {s_act} > limit {s_limit:.2f} (baseline={s_base})")

    return {
        "passed": len(regressions) == 0,
        "tolerance": tolerance,
        "regressions": regressions,
        "comparisons": comparisons,
    }


def build_ratchet_payload(target_report: dict, linux_report: dict | None = None) -> dict:
    return {
        "schema_version": 1,
        "target_kernel": {
            "sysname": target_report.get("sysname"),
            "release": target_report.get("release"),
        },
        "linux_oracle": (
            {
                "sysname": linux_report.get("sysname"),
                "release": linux_report.get("release"),
                "boot_to_pid1_ms": linux_report.get("boot_to_pid1_ms"),
                "getpid_ns": linux_report.get("getpid_ns"),
                "pipe_ctx_switch_us": linux_report.get("pipe_ctx_switch_us"),
                "fork_exec_us": linux_report.get("fork_exec_us"),
                "mmap_pagefault_us": linux_report.get("mmap_pagefault_us"),
                "tmpfs_io_mb_s": linux_report.get("tmpfs_io_mb_s"),
                "fsync_us": linux_report.get("fsync_us"),
                "cyclictest": linux_report.get("cyclictest"),
                "segv_checkpoint": linux_report.get("segv_checkpoint"),
            }
            if linux_report
            else None
        ),
        "baseline": {
            "boot_to_pid1_ms": target_report.get("boot_to_pid1_ms"),
            "getpid_ns": target_report.get("getpid_ns"),
            "pipe_ctx_switch_us": target_report.get("pipe_ctx_switch_us"),
            "fork_exec_us": target_report.get("fork_exec_us"),
            "mmap_pagefault_us": target_report.get("mmap_pagefault_us"),
            "tmpfs_io_mb_s": target_report.get("tmpfs_io_mb_s"),
            "fsync_us": target_report.get("fsync_us"),
            "cyclictest": target_report.get("cyclictest"),
            "segv_checkpoint": target_report.get("segv_checkpoint"),
        },
    }


def build_linux_fc_cmd(args: argparse.Namespace, log_path: Path) -> list[str]:
    if not args.guest_dir:
        raise ValueError("--guest-dir (or CURIE_PERF_BENCH_GUEST) is required for --linux-oracle")
    guest = Path(args.guest_dir)
    cmd = [
        args.firecracker_runner,
        "--kernel",
        str((guest / "vmlinux").resolve()),
        "--initrd",
        str((guest / "initrd").resolve()),
        "--no-rootfs",
        "--timeout",
        str(args.timeout),
        "--log",
        str(log_path),
    ]
    if args.quiet:
        cmd.append("--quiet")
    return cmd


def build_moss_fc_cmd(args: argparse.Namespace, rw_rootfs: Path, log_path: Path) -> list[str]:
    if not args.kernel:
        raise ValueError("--kernel is required for Moss run")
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
        "--timeout",
        str(args.timeout),
        "--log",
        str(log_path),
    ]
    if args.quiet:
        cmd.append("--quiet")
    return cmd


def _run_fc(cmd: list[str], log_path: Path) -> tuple[int, dict | None]:
    rc = subprocess.call(cmd)
    text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
    return rc, parse_perf_bench_json(text)


def _write_perf_artifact_bundle(
    artifact_dir: Path,
    args: argparse.Namespace,
    payload: dict[str, object],
    passed: bool,
) -> None:
    import shlex

    artifact_dir.mkdir(parents=True, exist_ok=True)
    replay_cmd: list[str] = ["curie-perf-bench", "--tolerance", str(args.tolerance)]
    if args.diff:
        replay_cmd.append("--diff")
    elif args.linux_oracle:
        replay_cmd.append("--linux-oracle")
    if args.kernel:
        replay_cmd.extend(["--kernel", str(Path(args.kernel).resolve())])
    if args.ratchet:
        replay_cmd.extend(["--ratchet", str(Path(args.ratchet).resolve())])
    if args.no_ratchet:
        replay_cmd.append("--no-ratchet")

    manifest = {
        "schema_version": 1,
        "tool": "curie-perf-bench",
        "mode": "diff" if args.diff else ("moss" if args.kernel else "linux-oracle"),
        "passed": passed,
        "tolerance": args.tolerance,
        "kernel": str(Path(args.kernel).resolve()) if args.kernel else None,
        "ratchet": str(Path(args.ratchet).resolve()) if args.ratchet else None,
        "replay_command": replay_cmd,
    }
    rendered = json.dumps(payload, indent=2) + "\n"
    (artifact_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (artifact_dir / "perf-report.json").write_text(rendered, encoding="utf-8")
    (artifact_dir / "report.json").write_text(rendered, encoding="utf-8")
    replay_sh = artifact_dir / "replay.sh"
    replay_sh.write_text(
        "#!/usr/bin/env sh\nset -eu\nexec " + " ".join(shlex.quote(c) for c in replay_cmd) + " \"$@\"\n",
        encoding="utf-8",
    )
    os.chmod(replay_sh, 0o755)


def _extract_metrics(report: dict) -> dict:
    if isinstance(report.get("moss"), dict):
        return report["moss"]
    if isinstance(report.get("linux"), dict):
        return report["linux"]
    if isinstance(report.get("baseline"), dict):
        return report["baseline"]
    return report


def diff_perf_reports(baseline_report: dict, candidate_report: dict, tolerance: float = 3.0) -> dict:
    """Compare candidate perf report against a baseline perf report (M7.6d)."""
    import math

    if not math.isfinite(tolerance) or tolerance < 1.0:
        raise ValueError(f"tolerance must be a finite number >= 1.0, got {tolerance}")

    base_m = _extract_metrics(baseline_report)
    cand_m = _extract_metrics(candidate_report)
    ratchet_like = {"baseline": base_m}
    res = check_ratchet(cand_m, ratchet_like, tolerance=tolerance)
    deltas: dict[str, dict] = {}
    for key, info in res["comparisons"].items():
        actual = float(info["actual"])
        base = float(info["baseline"])
        ratio = round(actual / base, 4) if base > 0 else None
        deltas[key] = {
            "baseline": info["baseline"],
            "candidate": info["actual"],
            "delta": round(actual - base, 4),
            "ratio": ratio,
            "regressed": not info["ok"],
        }
    return {
        "passed": res["passed"],
        "tolerance": tolerance,
        "regressions": res["regressions"],
        "deltas": deltas,
    }


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="curie-perf-bench", description="Differential Linux vs Moss Performance Suite")
    ap.add_argument("--linux-oracle", action="store_true", help="Run pinned Linux 6.18.67 baseline")
    ap.add_argument("--kernel", default=None, help="Path to Moss kernel ELF")
    ap.add_argument("--diff", action="store_true", help="Run both Linux and Moss and compare metrics")
    ap.add_argument("--ratchet", default=os.environ.get("CURIE_PERF_RATCHET"), help="Path to perf-ratchet.json")
    ap.add_argument("--no-ratchet", action="store_true", help="Skip ratchet regression check")
    ap.add_argument("--update-ratchet", default=None, help="Write updated perf-ratchet.json from current run")
    ap.add_argument("--tolerance", type=float, default=3.0, help="Multiplier tolerance over ratchet baseline (default: 3.0)")
    ap.add_argument("--guest-dir", default=os.environ.get("CURIE_PERF_BENCH_GUEST"))
    ap.add_argument("--moss-rootfs", default=os.environ.get("CURIE_PERF_BENCH_MOSS_ROOTFS"))
    ap.add_argument("--firecracker-runner", default=os.environ.get("CURIE_FC_RUNNER", "curie-firecracker"))
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--out", default=None)
    ap.add_argument(
        "--artifact-dir",
        "--repro-bundle",
        dest="artifact_dir",
        default=os.environ.get("CURIE_PERF_ARTIFACT_DIR"),
        help="Directory to write perf-report.json, manifest.json, report.json, and replay.sh on failure (or always with --archive-always)",
    )
    ap.add_argument(
        "--archive-always",
        action="store_true",
        help="Archive structured perf-report.json + baseline comparison + replay.sh even when ratchet passes",
    )
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument(
        "--diff-reports",
        nargs=2,
        metavar=("BASELINE", "CANDIDATE"),
        default=None,
        help="Compare two perf-report JSON files offline and report per-metric deltas and regressions",
    )
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.tolerance < 1.0:
        ap.error("--tolerance must be >= 1.0")
    if args.diff_reports:
        base_p = Path(args.diff_reports[0])
        cand_p = Path(args.diff_reports[1])
        if not base_p.is_file() or not cand_p.is_file():
            sys.stderr.write(f"curie-perf-bench: --diff-reports files must exist: {base_p}, {cand_p}\n")
            return 2
        base_data = json.loads(base_p.read_text(encoding="utf-8"))
        cand_data = json.loads(cand_p.read_text(encoding="utf-8"))
        diff_res = diff_perf_reports(base_data, cand_data, tolerance=args.tolerance)
        rendered = json.dumps(diff_res, indent=2)
        if args.out:
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(rendered + "\n", encoding="utf-8")
        else:
            print(rendered)
        return 0 if diff_res["passed"] else 1
    if args.diff:
        if not args.kernel:
            ap.error("--kernel is required with --diff")
        if not args.moss_rootfs:
            ap.error("--moss-rootfs (or CURIE_PERF_BENCH_MOSS_ROOTFS) is required with --diff")
        if not args.guest_dir:
            ap.error("--guest-dir (or CURIE_PERF_BENCH_GUEST) is required with --diff")
    if not args.diff and not args.linux_oracle and not args.kernel:
        args.linux_oracle = True
    if args.linux_oracle and not args.guest_dir:
        ap.error("--guest-dir (or CURIE_PERF_BENCH_GUEST) is required for --linux-oracle")
    if args.kernel and not args.moss_rootfs:
        ap.error("--moss-rootfs (or CURIE_PERF_BENCH_MOSS_ROOTFS) is required with --kernel")
    if args.kernel and not args.no_ratchet and not args.update_ratchet and not args.dry_run:
        if not args.ratchet or not Path(args.ratchet).is_file():
            sys.stderr.write(f"curie-perf-bench: missing --ratchet file: {args.ratchet!r}\n")
            return 2

    if args.archive_always and not args.artifact_dir:
        args.artifact_dir = "curie-perf-artifacts"

    if args.dry_run:
        plan: dict[str, object] = {
            "dry_run": True,
            "tolerance": args.tolerance,
            "archive_always": bool(args.archive_always),
            "artifact_dir": args.artifact_dir,
        }
        if args.diff or args.linux_oracle:
            plan["linux_cmd"] = build_linux_fc_cmd(args, Path("/tmp/perf-linux.log"))
        if args.diff or args.kernel:
            plan["moss_cmd"] = build_moss_fc_cmd(args, Path(args.moss_rootfs or "/tmp/moss.ext4"), Path("/tmp/perf-moss.log"))
        print(json.dumps(plan, indent=2))
        return 0

    with tempfile.TemporaryDirectory(prefix="curie-perf-bench.") as td:
        work = Path(td)

        def stage_moss_rootfs() -> Path:
            if not args.moss_rootfs:
                raise ValueError("--moss-rootfs is required for Moss run")
            dst = work / "moss-rootfs.ext4"
            shutil.copyfile(Path(args.moss_rootfs), dst)
            os.chmod(dst, 0o600)
            return dst

        linux_rep: dict | None = None
        moss_rep: dict | None = None

        if args.diff or args.linux_oracle:
            l_log = work / "linux.log"
            l_rc, linux_rep = _run_fc(build_linux_fc_cmd(args, l_log), l_log)
            if l_rc == 125:
                return 125
            if l_rc != 0 or linux_rep is None:
                sys.stderr.write(f"curie-perf-bench: Linux oracle failed (rc={l_rc})\n")
                return l_rc if l_rc != 0 else 1

        if args.diff or args.kernel:
            m_log = work / "moss.log"
            m_rc, moss_rep = _run_fc(build_moss_fc_cmd(args, stage_moss_rootfs(), m_log), m_log)
            if m_rc == 125:
                return 125
            if m_rc != 0 or moss_rep is None:
                sys.stderr.write(f"curie-perf-bench: Moss run failed (rc={m_rc})\n")
                return m_rc if m_rc != 0 else 1

        if args.update_ratchet and moss_rep is not None:
            rat_p = Path(args.update_ratchet)
            rat_p.write_text(json.dumps(build_ratchet_payload(moss_rep, linux_rep), indent=2) + "\n", encoding="utf-8")

        ratchet_res: dict | None = None
        if moss_rep is not None and not args.no_ratchet and args.ratchet and Path(args.ratchet).is_file():
            rat_data = json.loads(Path(args.ratchet).read_text(encoding="utf-8"))
            ratchet_res = check_ratchet(moss_rep, rat_data, tolerance=args.tolerance)

        passed = True if ratchet_res is None else bool(ratchet_res["passed"])
        payload: dict[str, object] = {"passed": passed}
        if linux_rep is not None:
            payload["linux"] = linux_rep
        if moss_rep is not None:
            payload["moss"] = moss_rep
        if ratchet_res is not None:
            payload["ratchet"] = ratchet_res

        if args.artifact_dir and (not passed or args.archive_always):
            _write_perf_artifact_bundle(Path(args.artifact_dir), args, payload, passed)

        out_text = json.dumps(payload, indent=2)
        if args.out:
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(out_text + "\n", encoding="utf-8")
        else:
            print(out_text)

        return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
