#!/usr/bin/env python3
"""Host orchestrator for `.#curie-bpf-oracle` (DAB-470 / DAB-465 / DAB-468).

Modes:
  --dry-run            Validate ratchet config and emit schema skeleton (exit 0)
  --host-probe         Run the static musl probe directly on the host kernel
  --linux-oracle       Boot pinned Linux Firecracker oracle with the probe
  --kernel <moss.elf>  Boot Moss ELF in Firecracker against the probe rootfs
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any


def load_ratchet(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("schema") != "curie-bpf-oracle-ratchet/v1":
        raise ValueError(f"unexpected ratchet schema: {data.get('schema')}")
    return data


def extract_probe_json(text: str) -> dict[str, Any]:
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped.startswith('{"schema":"curie-bpf-oracle/v1"'):
            return json.loads(stripped)
    raise ValueError("probe JSON payload not found in output")


def evaluate_ratchet(report: dict[str, Any], ratchet: dict[str, Any]) -> tuple[bool, list[str]]:
    reasons: list[str] = []
    checks = {c["name"]: c for c in report.get("checks", [])}
    failed = int(report.get("failed", 0))
    passed = int(report.get("passed", 0))
    if failed > int(ratchet.get("max_failures", 0)):
        reasons.append(f"failed={failed} exceeds max_failures={ratchet['max_failures']}")
    if passed < int(ratchet.get("min_passed", 0)):
        reasons.append(f"passed={passed} below min_passed={ratchet['min_passed']}")
    for name in ratchet.get("required_checks", []):
        entry = checks.get(name)
        if entry is None:
            reasons.append(f"missing required check: {name}")
        elif entry.get("status") != "pass":
            reasons.append(f"required check {name} has status={entry.get('status')}")
    return (len(reasons) == 0, reasons)


def run_host_probe(probe_bin: str) -> tuple[int, dict[str, Any]]:
    proc = subprocess.run([probe_bin, "--json"], capture_output=True, text=True, check=False)
    report = extract_probe_json(proc.stdout)
    return proc.returncode, report


def run_firecracker(fc_runner: str, kernel: str, extra_args: list[str]) -> tuple[int, dict[str, Any]]:
    cmd = [fc_runner, "--kernel", kernel, *extra_args]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    combined = proc.stdout + "\n" + proc.stderr
    report = extract_probe_json(combined)
    return proc.returncode, report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Curie eBPF & Linux v7.4 Oracle")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--host-probe", action="store_true")
    mode.add_argument("--linux-oracle", action="store_true")
    mode.add_argument("--kernel", type=str, help="Path to Moss ELF kernel image")
    parser.add_argument("--ratchet", type=str, default=os.environ.get("CURIE_BPF_ORACLE_RATCHET", ""))
    parser.add_argument("--out", type=str, default="")
    args = parser.parse_args(argv)

    ratchet_path = Path(args.ratchet) if args.ratchet else Path(__file__).parent / "bpf-oracle-ratchet.json"
    ratchet = load_ratchet(ratchet_path)

    if args.dry_run:
        payload = {
            "schema": "curie-bpf-oracle-run/v1",
            "mode": "dry-run",
            "ratchet_ok": True,
            "ratchet": ratchet,
            "reasons": [],
        }
        out_text = json.dumps(payload, indent=2)
        if args.out:
            Path(args.out).write_text(out_text + "\n", encoding="utf-8")
        print(out_text)
        return 0

    if args.host_probe:
        probe_bin = os.environ["CURIE_BPF_PROBE_BIN"]
        rc, report = run_host_probe(probe_bin)
        mode_name = "host-probe"
    elif args.linux_oracle:
        fc_runner = os.environ["CURIE_FC_RUNNER"]
        guest_dir = os.environ["CURIE_BPF_ORACLE_GUEST"]
        rc, report = run_firecracker(
            fc_runner,
            os.path.join(guest_dir, "vmlinux"),
            ["--initrd", os.path.join(guest_dir, "initrd"), "--no-rootfs"],
        )
        mode_name = "linux-oracle"
    else:
        fc_runner = os.environ["CURIE_FC_RUNNER"]
        moss_rootfs = os.environ["CURIE_BPF_ORACLE_MOSS_ROOTFS"]
        rc, report = run_firecracker(
            fc_runner,
            args.kernel,
            ["--rw-rootfs", moss_rootfs],
        )
        mode_name = "moss-kernel"

    ok, reasons = evaluate_ratchet(report, ratchet)
    payload = {
        "schema": "curie-bpf-oracle-run/v1",
        "mode": mode_name,
        "exit_code": rc,
        "ratchet_ok": ok,
        "reasons": reasons,
        "report": report,
    }
    out_text = json.dumps(payload, indent=2)
    if args.out:
        Path(args.out).write_text(out_text + "\n", encoding="utf-8")
    print(out_text)
    return 0 if (rc == 0 and ok) else 1


if __name__ == "__main__":
    sys.exit(main())
