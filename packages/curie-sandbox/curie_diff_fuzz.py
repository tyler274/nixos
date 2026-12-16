#!/usr/bin/env python3
"""Differential Syscall Fuzzer (`.#curie-diff-fuzz`, M7.5b).

Executes identical deterministic seeded syscall sequences (VFS, VM, IPC, Signal)
inside Firecracker Linux and/or Firecracker Moss, diffs per-op `(ret, errno)`
+ workspace hash + panic/hang status, and optionally delta-shrinks divergences.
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
from typing import Callable, Sequence

JSON_PREFIX = "CURIE_DIFF_FUZZ_JSON="


def parse_diff_fuzz_json(serial_text: str) -> dict | None:
    cleaned = serial_text.replace("\r", "")
    matches = re.findall(r"^" + re.escape(JSON_PREFIX) + r"(\{.*\})$", cleaned, re.MULTILINE)
    if not matches:
        return None
    return json.loads(matches[-1])


def diff_fuzz_reports(
    linux_rc: int,
    linux_report: dict | None,
    moss_rc: int,
    moss_report: dict | None,
) -> dict:
    mismatches: list[dict] = []
    if linux_rc != moss_rc:
        mismatches.append({"kind": "exit_code", "linux": linux_rc, "moss": moss_rc})
    if linux_report is None or moss_report is None:
        mismatches.append(
            {
                "kind": "missing_json",
                "linux_present": linux_report is not None,
                "moss_present": moss_report is not None,
            }
        )
        return {"matched": False, "mismatches": mismatches}

    l_trace = linux_report.get("trace") or []
    m_trace = moss_report.get("trace") or []
    if len(l_trace) != len(m_trace):
        mismatches.append({"kind": "trace_length", "linux": len(l_trace), "moss": len(m_trace)})

    for l_rec, m_rec in zip(l_trace, m_trace):
        if (l_rec.get("i"), l_rec.get("op"), l_rec.get("ret"), l_rec.get("err")) != (
            m_rec.get("i"),
            m_rec.get("op"),
            m_rec.get("ret"),
            m_rec.get("err"),
        ):
            mismatches.append({"kind": "op_divergence", "linux": l_rec, "moss": m_rec})
            break

    if linux_report.get("workspace_hash") != moss_report.get("workspace_hash"):
        mismatches.append(
            {
                "kind": "workspace_hash",
                "linux": linux_report.get("workspace_hash"),
                "moss": moss_report.get("workspace_hash"),
            }
        )

    if linux_report.get("read_hash") != moss_report.get("read_hash"):
        mismatches.append(
            {
                "kind": "read_hash",
                "linux": linux_report.get("read_hash"),
                "moss": moss_report.get("read_hash"),
            }
        )

    return {
        "matched": len(mismatches) == 0,
        "ops_compared": min(len(l_trace), len(m_trace)),
        "linux_workspace_hash": linux_report.get("workspace_hash"),
        "moss_workspace_hash": moss_report.get("workspace_hash"),
        "linux_read_hash": linux_report.get("read_hash"),
        "moss_read_hash": moss_report.get("read_hash"),
        "mismatches": mismatches,
    }


def ddmin_shrink(indices: list[int], test_fn: Callable[[list[int]], bool]) -> list[int]:
    """Classic 1-minimal delta-debugging shrinker over op indices."""
    cur = list(indices)
    n = 2
    while len(cur) >= 2:
        chunk_size = max(1, len(cur) // n)
        reduced = False
        for start in range(0, len(cur), chunk_size):
            candidate = cur[:start] + cur[start + chunk_size :]
            if candidate and test_fn(candidate):
                cur = candidate
                n = max(2, n - 1)
                reduced = True
                break
        if not reduced:
            if n >= len(cur):
                break
            n = min(len(cur), n * 2)
    return cur


def _boot_args(seed: int, ops: int, only_indices: Sequence[int] | None = None) -> str:
    base = f"console=ttyS0 reboot=k panic=1 pci=off i8042.noaux i8042.nomux i8042.dumbkbd curie_fuzz_seed={seed} curie_fuzz_ops={ops}"
    if only_indices is not None:
        base += " curie_fuzz_only=" + ",".join(str(i) for i in only_indices)
    return base


def build_linux_fc_cmd(
    args: argparse.Namespace,
    log_path: Path,
    only_indices: Sequence[int] | None = None,
) -> list[str]:
    if not args.guest_dir:
        raise ValueError("--guest-dir (or CURIE_DIFF_FUZZ_GUEST) is required for --linux-oracle")
    guest = Path(args.guest_dir)
    cmd = [
        args.firecracker_runner,
        "--kernel",
        str((guest / "vmlinux").resolve()),
        "--initrd",
        str((guest / "initrd").resolve()),
        "--no-rootfs",
        "--boot-args",
        _boot_args(args.seed, args.ops, only_indices),
        "--timeout",
        str(args.timeout),
        "--log",
        str(log_path),
    ]
    if args.quiet:
        cmd.append("--quiet")
    return cmd


def build_moss_fc_cmd(
    args: argparse.Namespace,
    log_path: Path,
    only_indices: Sequence[int] | None = None,
    rw_rootfs: Path | None = None,
) -> list[str]:
    if not args.kernel:
        raise ValueError("--kernel is required for Moss run")
    if rw_rootfs is None and not args.moss_rootfs:
        raise ValueError("--moss-rootfs (or CURIE_DIFF_FUZZ_MOSS_ROOTFS) is required for Moss run")
    rootfs_path = rw_rootfs if rw_rootfs is not None else Path(args.moss_rootfs)
    cmd = [
        args.firecracker_runner,
        "--kernel",
        str(Path(args.kernel).resolve()),
        "--no-initrd",
        "--no-rootfs",
        "--rw-rootfs",
        str(rootfs_path.resolve()),
        "--boot-args",
        f"console=ttyS0 init=/sbin/init curie_fuzz_seed={args.seed} curie_fuzz_ops={args.ops}"
        + (f" curie_fuzz_only={','.join(str(i) for i in only_indices)}" if only_indices is not None else ""),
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
    return rc, parse_diff_fuzz_json(text)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="curie-diff-fuzz", description="Differential Syscall Fuzzer (Linux vs Moss)")
    ap.add_argument("--seed", type=int, default=1, help="Deterministic PRNG seed (default: 1)")
    ap.add_argument("--ops", type=int, default=32, help="Number of randomized syscalls per run (1..128, default: 32)")
    ap.add_argument("--shrink", action="store_true", help="Auto-delta-shrink failing op indices on divergence")
    ap.add_argument("--linux-oracle", action="store_true", help="Run against pinned Linux 6.18.67 guest")
    ap.add_argument("--kernel", default=None, help="Path to Moss kernel ELF")
    ap.add_argument("--diff", action="store_true", help="Run both Linux oracle and Moss and diff traces")
    ap.add_argument("--guest-dir", default=os.environ.get("CURIE_DIFF_FUZZ_GUEST"))
    ap.add_argument("--moss-rootfs", default=os.environ.get("CURIE_DIFF_FUZZ_MOSS_ROOTFS"))
    ap.add_argument("--firecracker-runner", default=os.environ.get("CURIE_FC_RUNNER", "curie-firecracker"))
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--out", default=None, help="Optional JSON report path")
    ap.add_argument("--dry-run", action="store_true")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.ops < 1 or args.ops > 128:
        ap.error("--ops must be between 1 and 128")
    if args.diff:
        if not args.kernel:
            ap.error("--kernel is required with --diff")
        if not args.moss_rootfs:
            ap.error("--moss-rootfs (or CURIE_DIFF_FUZZ_MOSS_ROOTFS) is required with --diff")
        if not args.guest_dir:
            ap.error("--guest-dir (or CURIE_DIFF_FUZZ_GUEST) is required with --diff")
    if not args.diff and not args.linux_oracle and not args.kernel:
        args.linux_oracle = True

    if args.dry_run:
        plan: dict[str, object] = {
            "dry_run": True,
            "seed": args.seed,
            "ops": args.ops,
            "shrink": args.shrink,
        }
        if args.diff or args.linux_oracle:
            plan["linux_cmd"] = build_linux_fc_cmd(args, Path("/tmp/diff-fuzz-linux.log"))
        if args.diff or args.kernel:
            plan["moss_cmd"] = build_moss_fc_cmd(args, Path("/tmp/diff-fuzz-moss.log"))
        print(json.dumps(plan, indent=2))
        return 0

    with tempfile.TemporaryDirectory(prefix="curie-diff-fuzz.") as td:
        work = Path(td)

        def stage_moss_rootfs() -> Path:
            src = Path(args.moss_rootfs)
            dst = work / "moss-rootfs.ext4"
            shutil.copyfile(src, dst)
            os.chmod(dst, 0o600)
            return dst

        if args.diff:
            l_log = work / "linux.log"
            m_log = work / "moss.log"
            rw_img = stage_moss_rootfs()
            l_rc, l_rep = _run_fc(build_linux_fc_cmd(args, l_log), l_log)
            m_rc, m_rep = _run_fc(build_moss_fc_cmd(args, m_log, rw_rootfs=rw_img), m_log)
            if l_rc == 125 or m_rc == 125:
                return 125
            result = diff_fuzz_reports(l_rc, l_rep, m_rc, m_rep)
            result["seed"] = args.seed
            result["ops"] = args.ops

            if not result["matched"] and args.shrink:
                def still_diverges(sub_idx: list[int]) -> bool:
                    sl_log = work / "shrink-linux.log"
                    sm_log = work / "shrink-moss.log"
                    srw = stage_moss_rootfs()
                    sl_rc, sl_rep = _run_fc(build_linux_fc_cmd(args, sl_log, sub_idx), sl_log)
                    sm_rc, sm_rep = _run_fc(build_moss_fc_cmd(args, sm_log, sub_idx, rw_rootfs=srw), sm_log)
                    return not diff_fuzz_reports(sl_rc, sl_rep, sm_rc, sm_rep)["matched"]

                shrunk = ddmin_shrink(list(range(args.ops)), still_diverges)
                result["shrunk_indices"] = shrunk
                sl_log = work / "shrink-final-linux.log"
                sm_log = work / "shrink-final-moss.log"
                frw = stage_moss_rootfs()
                sl_rc, sl_rep = _run_fc(build_linux_fc_cmd(args, sl_log, shrunk), sl_log)
                sm_rc, sm_rep = _run_fc(build_moss_fc_cmd(args, sm_log, shrunk, rw_rootfs=frw), sm_log)
                result["shrunk_diff"] = diff_fuzz_reports(sl_rc, sl_rep, sm_rc, sm_rep)

            out_text = json.dumps(result, indent=2)
            if args.out:
                Path(args.out).write_text(out_text + "\n", encoding="utf-8")
            else:
                print(out_text)
            return 0 if result["matched"] else 1

        log_p = work / "single.log"
        if args.linux_oracle:
            cmd = build_linux_fc_cmd(args, log_p)
        else:
            cmd = build_moss_fc_cmd(args, log_p, rw_rootfs=stage_moss_rootfs())
        rc, rep = _run_fc(cmd, log_p)
        if rc == 125:
            return 125
        if rep is None:
            sys.stderr.write("curie-diff-fuzz: missing CURIE_DIFF_FUZZ_JSON in guest output\n")
            return rc if rc != 0 else 1
        out_text = json.dumps(rep, indent=2)
        if args.out:
            Path(args.out).write_text(out_text + "\n", encoding="utf-8")
        else:
            print(out_text)
        return rc


if __name__ == "__main__":
    raise SystemExit(main())
