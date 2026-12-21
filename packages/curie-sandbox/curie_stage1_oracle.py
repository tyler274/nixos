#!/usr/bin/env python3
"""Unified end-to-end Stage 1 oracle (`.#curie-stage1-oracle`).

Tracks `DAB-215`, `DAB-457`, and `DAB-632`.

Chains the 6 Elysia / PhiLia093 Stage 1 bring-up gates with strict accounting
and zero silent skips:
  1. stage0_handoff         PhiLia093 Stage 0 -> Stage 1 contract preflight
  2. stage1_preflight       Read-only Cyrene Stage 1 hardware/security preflight
  3. encrypted_rpool_boot   PCIe switch + dual NVMe + GPT mirror + OVMF/swtpm boot
  4. xhci_hid_fb_console    xHCI + HID keyboard + GOP/simpledrm TTY0 console
  5. acpi_smp_root_pivot    Zen 5 ACPI MADT/MCFG/IVRS + x2APIC SMP + root pivot
  6. elysia_zfs_cli_smoke   Elysia-ZFS CLI/ZTS smoke inside booted guest

Subcommands:
  plan        Emit complete 6-stage chain JSON (`planned`, exit 2).
  run         Execute host preflight checks and report unexecuted guest stages
              honestly as `skipped` (exit 2); never reports absent runs as pass.
  validate    Verify a `curie-stage1-oracle/v1` JSON report against all 6 stages.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Mapping, Sequence

import cyrene_stage1_preflight as preflight

SCHEMA = "curie-stage1-oracle/v1"
EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCOMPLETE = 2


@dataclass(frozen=True)
class StageSpec:
    id: str
    order: int
    ticket: str
    description: str
    requires_guest: bool


STAGE_CHAIN: tuple[StageSpec, ...] = (
    StageSpec("stage0_handoff", 1, "DAB-276", "PhiLia093 Stage 0 preflight & EFI Configuration Table handoff", False),
    StageSpec("stage1_preflight", 2, "DAB-215", "Read-only Cyrene Stage 1 hardware/security preflight", False),
    StageSpec("encrypted_rpool_boot", 3, "DAB-235", "PCIe switch + dual NVMe + GPT mirror + OVMF/swtpm encrypted rpool", True),
    StageSpec("xhci_hid_fb_console", 4, "DAB-238", "xHCI controller enumeration + HID keyboard + GOP/simpledrm TTY0", True),
    StageSpec("acpi_smp_root_pivot", 5, "DAB-332", "Zen 5 ACPI MADT/MCFG/IVRS + x2APIC SMP + encrypted-root pivot", True),
    StageSpec("elysia_zfs_cli_smoke", 6, "DAB-633", "Elysia-ZFS zpool/zfs CLI smoke inside booted Stage 1 guest", True),
)

STAGE_IDS = tuple(s.id for s in STAGE_CHAIN)


def validate_accounting(report: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    if report.get("schema") != SCHEMA:
        errors.append(f"unexpected schema: {report.get('schema')!r}")
    stages = report.get("stages")
    if not isinstance(stages, dict):
        return errors + ["stages must be a dict"]
    missing = sorted(set(STAGE_IDS) - set(stages))
    extra = sorted(set(stages) - set(STAGE_IDS))
    if missing:
        errors.append(f"missing stages: {missing}")
    if extra:
        errors.append(f"unexpected stages: {extra}")
    counts = {"pass": 0, "fail": 0, "skipped": 0, "planned": 0}
    for sid, entry in stages.items():
        if not isinstance(entry, dict):
            errors.append(f"{sid}: malformed entry")
            continue
        bucket = str(entry.get("status", "")).split(":", 1)[0]
        if bucket not in counts:
            errors.append(f"{sid}: invalid status {entry.get('status')!r}")
            continue
        counts[bucket] += 1
    summary = report.get("summary") or {}
    for k, v in counts.items():
        if summary.get(k) != v:
            errors.append(f"summary.{k} mismatch ({summary.get(k)} != {v})")
    if summary.get("total") != len(STAGE_IDS):
        errors.append(f"summary.total mismatch ({summary.get('total')} != {len(STAGE_IDS)})")
    return errors


def build_report(
    *,
    mode: str,
    entries: Mapping[str, Mapping[str, Any]],
    gaps: Sequence[str] = (),
) -> dict[str, Any]:
    counts = {"pass": 0, "fail": 0, "skipped": 0, "planned": 0}
    stages_out: dict[str, dict[str, Any]] = {}
    for spec in STAGE_CHAIN:
        raw = dict(entries[spec.id])
        bucket = str(raw.get("status", "fail")).split(":", 1)[0]
        if bucket not in counts:
            bucket = "fail"
            raw["status"] = "fail"
        counts[bucket] += 1
        stages_out[spec.id] = {
            **asdict(spec),
            **raw,
        }
    summary = {**counts, "total": len(STAGE_CHAIN)}
    report: dict[str, Any] = {
        "schema": SCHEMA,
        "mode": mode,
        "inventory": {"stage_count": len(STAGE_CHAIN), "stage_ids": list(STAGE_IDS)},
        "summary": summary,
        "stages": stages_out,
        "gaps": list(gaps),
    }
    errors = validate_accounting(report)
    report["accounting_ok"] = len(errors) == 0
    if errors:
        report["gaps"].extend(errors)
    if not report["accounting_ok"] or counts["fail"] > 0:
        verdict, rc = "fail", EXIT_FAIL
    elif counts["pass"] == len(STAGE_CHAIN):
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


def _run_stage0(stage0_bin: str | None) -> dict[str, Any]:
    if not stage0_bin:
        return {"status": "skipped:no-stage0-bin", "detail": "CYRENE_STAGE0_PREFLIGHT_BIN not set"}
    try:
        proc = subprocess.run([stage0_bin], capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.TimeoutExpired) as err:
        return {"status": "fail", "detail": f"stage0 preflight failed: {err}"}
    if proc.returncode == 0:
        return {"status": "pass", "detail": "cyrene-stage0-preflight passed"}
    return {"status": "fail", "detail": f"cyrene-stage0-preflight exited {proc.returncode}"}


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="curie-stage1-oracle", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_plan = sub.add_parser("plan", help="Emit complete 6-stage Stage 1 plan (exit 2)")
    p_plan.add_argument("--out", "--json-out", dest="out", default=None)
    p_plan.add_argument("--quiet", action="store_true")

    p_run = sub.add_parser("run", help="Run host Stage 1 preflight and honest guest-stage accounting")
    p_run.add_argument("--backend", choices=("host", "firecracker", "qemu"), default="host")
    p_run.add_argument("--kernel", default=None)
    p_run.add_argument("--stage0-bin", default=os.environ.get("CYRENE_STAGE0_PREFLIGHT_BIN"))
    p_run.add_argument("--use-sprout-default", default=os.environ.get("CYRENE_USE_SPROUT_DEFAULT"))
    p_run.add_argument("--out", "--json-out", dest="out", default=None)
    p_run.add_argument("--quiet", action="store_true")

    p_val = sub.add_parser("validate", help="Validate a curie-stage1-oracle/v1 JSON report")
    p_val.add_argument("--report", required=True)
    p_val.add_argument("--out", "--json-out", dest="out", default=None)
    p_val.add_argument("--quiet", action="store_true")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.cmd == "plan":
        entries = {s.id: {"status": "planned", "detail": "plan-only; not executed"} for s in STAGE_CHAIN}
        report = build_report(mode="plan", entries=entries)
        _write_json(args.out, report, quiet=args.quiet)
        return report["overall"]["exit_code"]

    if args.cmd == "validate":
        report = json.loads(Path(args.report).read_text(encoding="utf-8"))
        errors = validate_accounting(report)
        payload = {"schema": SCHEMA, "report": args.report, "accounting_ok": len(errors) == 0, "errors": errors}
        _write_json(args.out, payload, quiet=args.quiet)
        return EXIT_PASS if not errors else EXIT_FAIL

    # args.cmd == "run"
    gaps: list[str] = []
    entries: dict[str, dict[str, Any]] = {}
    entries["stage0_handoff"] = _run_stage0(args.stage0_bin)
    if entries["stage0_handoff"]["status"].startswith("skipped:"):
        gaps.append(f"stage0_handoff: {entries['stage0_handoff']['status']}")

    pf_report, pf_rc = preflight.build_report(args.use_sprout_default)
    pf_verdict = pf_report["overall"]["verdict"]
    if pf_rc == 0:
        entries["stage1_preflight"] = {"status": "pass", "detail": f"read-only preflight passed ({pf_report['overall']['counts']['pass']}/{pf_report['overall']['total']})"}
    elif pf_rc == 2:
        entries["stage1_preflight"] = {"status": "skipped:partial-hardware", "detail": f"counts={pf_report['overall']['counts']}"}
        gaps.append("stage1_preflight: skipped:partial-hardware")
    else:
        entries["stage1_preflight"] = {"status": "fail", "detail": f"preflight failed verdict={pf_verdict}"}
        gaps.append("stage1_preflight: fail")

    guest_reason = "no-guest-kernel" if not args.kernel else f"{args.backend}-guest-runner-unwired"
    for spec in STAGE_CHAIN:
        if spec.requires_guest:
            entries[spec.id] = {"status": f"skipped:{guest_reason}", "detail": f"live Stage 1 {args.backend} guest not executed"}
            gaps.append(f"{spec.id}: skipped:{guest_reason}")

    report = build_report(mode=f"run:{args.backend}", entries=entries, gaps=gaps)
    _write_json(args.out, report, quiet=args.quiet)
    return report["overall"]["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
