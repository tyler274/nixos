#!/usr/bin/env python3
"""Headless Firecracker/QEMU live unmodified OpenZFS 2.4.5 `.ksh` ZTS runner.

Exposes `.#curie-zts-live` (`DAB-489`).

Subcommands:
  inventory    Enumerate unmodified OpenZFS `tests/zfs-tests/tests/functional`
               (canonical 181 suites / 1,504 `.ksh` scripts, plus nested count).
  plan         Emit complete per-suite/per-script JSON execution plan (`planned`,
               zero silent skips, exit 2).
  run          Execute live unmodified `.ksh` scripts via `--backend firecracker`
               (default), `--backend qemu`, or `--backend local`.
  merge        Merge sharded `curie-zts-live/v1` JSON reports and verify exact
               181-suite / 1,504-script accounting with zero duplicates/drops.
  validate     Verify a `curie-zts-live/v1` JSON report against the OpenZFS
               source inventory (hard-fails on any silent skip or mismatch).
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any, Mapping, Sequence

import zts_live_guest as guest

SCHEMA = "curie-zts-live/v1"
OPENZFS_VERSION_DEFAULT = "2.4.5"
JSON_PREFIX = guest.JSON_PREFIX

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCOMPLETE = 2

VALID_STATUSES = ("pass", "fail", "skip", "timeout", "blocked", "planned")
KVM_GET_API_VERSION = 0xAE00
KVM_API_VERSION = 12


def kvm_available(path: str = "/dev/kvm") -> bool:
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


def inventory_zts(zfs_src: Path, *, include_nested: bool = False) -> dict[str, Any]:
    """Enumerate OpenZFS functional ZTS suites and `.ksh` scripts.

    Matches `curie_zts_runner.inventory_functional_suites` exactly when
    `include_nested=False` (181 suites / 1,504 scripts on OpenZFS 2.4.5) and
    also counts deeper nested sub-suite scripts transparently.
    """
    func_dir = zfs_src / "tests" / "zfs-tests" / "tests" / "functional"
    if not func_dir.is_dir():
        raise FileNotFoundError(f"OpenZFS functional ZTS directory not found: {func_dir}")

    suites: dict[str, dict[str, Any]] = {}
    nested_suites: dict[str, list[str]] = {}
    total_scripts = 0
    total_nested_scripts = 0

    for top in sorted(func_dir.iterdir()):
        if not top.is_dir():
            continue
        if top.name in ("cli_root", "cli_user"):
            for sub in sorted(top.iterdir()):
                if not sub.is_dir():
                    continue
                key = f"{top.name}/{sub.name}"
                scripts = sorted(
                    str(p.relative_to(func_dir))
                    for p in sub.glob("*.ksh")
                    if p.name not in ("setup.ksh", "cleanup.ksh")
                )
                suites[key] = {
                    "has_setup": (sub / "setup.ksh").is_file(),
                    "has_cleanup": (sub / "cleanup.ksh").is_file(),
                    "scripts": scripts,
                    "count": len(scripts),
                }
                total_scripts += len(scripts)
        else:
            scripts = sorted(
                str(p.relative_to(func_dir))
                for p in top.glob("*.ksh")
                if p.name not in ("setup.ksh", "cleanup.ksh")
            )
            suites[top.name] = {
                "has_setup": (top / "setup.ksh").is_file(),
                "has_cleanup": (top / "cleanup.ksh").is_file(),
                "scripts": scripts,
                "count": len(scripts),
            }
            total_scripts += len(scripts)
            for deeper in sorted(top.rglob("*.ksh")):
                if deeper.parent == top or deeper.name in ("setup.ksh", "cleanup.ksh"):
                    continue
                nkey = str(deeper.parent.relative_to(func_dir))
                nested_suites.setdefault(nkey, []).append(str(deeper.relative_to(func_dir)))
                total_nested_scripts += 1

    if include_nested:
        for nkey, nscripts in sorted(nested_suites.items()):
            ndir = func_dir / nkey
            suites[nkey] = {
                "has_setup": (ndir / "setup.ksh").is_file(),
                "has_cleanup": (ndir / "cleanup.ksh").is_file(),
                "scripts": sorted(nscripts),
                "count": len(nscripts),
            }
            total_scripts += len(nscripts)

    return {
        "suite_count": len(suites),
        "total_ksh_tests": total_scripts,
        "nested_subsuite_count": len(nested_suites),
        "nested_ksh_tests": total_nested_scripts,
        "include_nested": include_nested,
        "suites": suites,
    }


def parse_shard(spec: str | None) -> tuple[int, int]:
    if not spec:
        return 0, 1
    m = re.fullmatch(r"(\d+)/(\d+)", spec.strip())
    if not m:
        raise ValueError(f"invalid --shard {spec!r} (expected IDX/TOTAL)")
    idx, total = int(m.group(1)), int(m.group(2))
    if total < 1 or idx < 0 or idx >= total:
        raise ValueError(f"out-of-range --shard {spec!r} (expected 0 <= IDX < TOTAL)")
    return idx, total


def select_scripts(
    inventory: Mapping[str, Any],
    *,
    suite_filters: Sequence[str] = (),
    script_filters: Sequence[str] = (),
    shard: tuple[int, int] = (0, 1),
) -> tuple[list[dict[str, Any]], set[str]]:
    """Return `(selected_suite_manifests, selected_script_ids)` deterministically."""
    suite_set = {s.strip() for s in suite_filters if s.strip()}
    script_set = {s.strip() for s in script_filters if s.strip()}
    suites_map: Mapping[str, Mapping[str, Any]] = inventory["suites"]

    unknown_suites = sorted(s for s in suite_set if s not in suites_map)
    if unknown_suites:
        raise ValueError(f"unknown suite(s): {', '.join(unknown_suites)}")

    idx, total = shard
    selected_manifests: list[dict[str, Any]] = []
    selected_ids: set[str] = set()
    suite_keys = sorted(suites_map)

    for s_pos, suite in enumerate(suite_keys):
        if suite_set and suite not in suite_set:
            continue
        if total > 1 and (s_pos % total) != idx:
            continue
        scripts = list(suites_map[suite]["scripts"])
        if script_set:
            scripts = [
                rel
                for rel in scripts
                if rel in script_set or Path(rel).name in script_set or f"{suite}:{Path(rel).name}" in script_set
            ]
        if not scripts:
            continue
        selected_manifests.append({"suite": suite, "scripts": scripts})
        for rel in scripts:
            selected_ids.add(f"{suite}:{Path(rel).name}")

    return selected_manifests, selected_ids


def parse_guest_json(serial_text: str) -> dict[str, Any] | None:
    cleaned = serial_text.replace("\r", "")
    matches = re.findall(r"^" + re.escape(JSON_PREFIX) + r"(\{.*\})$", cleaned, re.MULTILINE)
    if not matches:
        return None
    payload = json.loads(matches[-1])
    if not isinstance(payload, dict):
        raise ValueError("guest JSON payload must be an object")
    return payload


def _empty_counts() -> dict[str, int]:
    return {st: 0 for st in VALID_STATUSES}


def build_report(
    *,
    inventory: Mapping[str, Any],
    openzfs_version: str,
    mode: str,
    backend: str,
    shard: tuple[int, int],
    results_by_id: Mapping[str, dict[str, Any]],
    default_status: str,
    default_reason: str,
    selected_ids: set[str] | None,
    lifecycle: Mapping[str, Any] | None = None,
    extra_gaps: Sequence[str] = (),
) -> dict[str, Any]:
    """Build a complete `curie-zts-live/v1` report covering every single script."""
    suites_out: dict[str, dict[str, Any]] = {}
    summary = _empty_counts()
    gaps: list[str] = list(extra_gaps)
    life = lifecycle or {}

    for suite in sorted(inventory["suites"]):
        meta = inventory["suites"][suite]
        s_counts = _empty_counts()
        script_entries: list[dict[str, Any]] = []
        for rel in meta["scripts"]:
            script_id = f"{suite}:{Path(rel).name}"
            if script_id in results_by_id:
                rec = dict(results_by_id[script_id])
            elif selected_ids is not None and script_id not in selected_ids:
                rec = {
                    "id": script_id,
                    "suite": suite,
                    "script": rel,
                    "status": "skip",
                    "stf": "FILTERED_OUT",
                    "rc": None,
                    "duration_ms": 0,
                    "reason": "filtered-out",
                }
            else:
                rec = {
                    "id": script_id,
                    "suite": suite,
                    "script": rel,
                    "status": default_status,
                    "stf": default_status.upper(),
                    "rc": None,
                    "duration_ms": 0,
                    "reason": default_reason,
                }
            status = str(rec.get("status", "fail"))
            if status not in s_counts:
                status = "fail"
                rec["status"] = "fail"
                rec["reason"] = f"invalid status normalized to fail"
            s_counts[status] += 1
            summary[status] += 1
            script_entries.append(rec)

        suites_out[suite] = {
            "has_setup": bool(meta["has_setup"]),
            "has_cleanup": bool(meta["has_cleanup"]),
            "lifecycle": life.get(suite, {"setup": "not-run", "cleanup": "not-run"}),
            **s_counts,
            "total": len(script_entries),
            "scripts": script_entries,
        }

    total = sum(summary.values())
    summary_with_total = {**summary, "total": total}

    report: dict[str, Any] = {
        "schema": SCHEMA,
        "openzfs_version": openzfs_version,
        "mode": mode,
        "backend": backend,
        "shard": {"index": shard[0], "total": shard[1]},
        "inventory": {
            "suite_count": inventory["suite_count"],
            "total_ksh_tests": inventory["total_ksh_tests"],
            "nested_subsuite_count": inventory["nested_subsuite_count"],
            "nested_ksh_tests": inventory["nested_ksh_tests"],
            "include_nested": bool(inventory.get("include_nested", False)),
        },
        "summary": summary_with_total,
        "suites": suites_out,
        "gaps": gaps,
    }

    acct_errors = validate_accounting(report, inventory)
    report["accounting_ok"] = len(acct_errors) == 0
    if acct_errors:
        report["gaps"].extend(acct_errors)

    verdict, rc = compute_overall(summary_with_total, accounting_ok=report["accounting_ok"])
    report["overall"] = {"verdict": verdict, "exit_code": rc, "accounting_errors": acct_errors}
    return report


def validate_accounting(report: Mapping[str, Any], inventory: Mapping[str, Any]) -> list[str]:
    """Ensure zero missing, duplicate, or silently dropped suites/scripts."""
    errors: list[str] = []
    if report.get("schema") != SCHEMA:
        errors.append(f"unexpected schema: {report.get('schema')!r}")

    expected_suites: Mapping[str, Mapping[str, Any]] = inventory["suites"]
    actual_suites = report.get("suites")
    if not isinstance(actual_suites, dict):
        return errors + ["report.suites must be a dict"]

    missing_suites = sorted(set(expected_suites) - set(actual_suites))
    extra_suites = sorted(set(actual_suites) - set(expected_suites))
    if missing_suites:
        errors.append(f"missing {len(missing_suites)} suite(s): {missing_suites[:5]}")
    if extra_suites:
        errors.append(f"unexpected {len(extra_suites)} suite(s): {extra_suites[:5]}")

    agg = _empty_counts()
    seen_ids: set[str] = set()
    expected_ids: set[str] = set()
    for suite, meta in expected_suites.items():
        for rel in meta["scripts"]:
            expected_ids.add(f"{suite}:{Path(rel).name}")

    for suite, sdata in sorted(actual_suites.items()):
        if not isinstance(sdata, dict):
            errors.append(f"suite {suite}: malformed object")
            continue
        scripts = sdata.get("scripts")
        if not isinstance(scripts, list):
            errors.append(f"suite {suite}: scripts must be a list")
            continue
        local_counts = _empty_counts()
        for entry in scripts:
            if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
                errors.append(f"suite {suite}: malformed script entry")
                continue
            sid = entry["id"]
            if sid in seen_ids:
                errors.append(f"duplicate script id: {sid}")
            seen_ids.add(sid)
            st = entry.get("status")
            if st not in local_counts:
                errors.append(f"script {sid}: invalid status {st!r}")
                continue
            local_counts[st] += 1
            agg[st] += 1
        for st in VALID_STATUSES:
            if sdata.get(st) != local_counts[st]:
                errors.append(f"suite {suite}: count mismatch for {st} ({sdata.get(st)} != {local_counts[st]})")
        if sdata.get("total") != len(scripts):
            errors.append(f"suite {suite}: total mismatch ({sdata.get('total')} != {len(scripts)})")

    missing_ids = sorted(expected_ids - seen_ids)
    extra_ids = sorted(seen_ids - expected_ids)
    if missing_ids:
        errors.append(f"missing {len(missing_ids)} script(s): {missing_ids[:5]}")
    if extra_ids:
        errors.append(f"unexpected {len(extra_ids)} script(s): {extra_ids[:5]}")

    summary = report.get("summary") or {}
    for st in VALID_STATUSES:
        if summary.get(st) != agg[st]:
            errors.append(f"summary count mismatch for {st} ({summary.get(st)} != {agg[st]})")
    expected_total = sum(agg.values())
    if summary.get("total") != expected_total:
        errors.append(f"summary total mismatch ({summary.get('total')} != {expected_total})")
    if expected_total != inventory["total_ksh_tests"]:
        errors.append(f"total {expected_total} != inventory total {inventory['total_ksh_tests']}")
    return errors


def compute_overall(summary: Mapping[str, int], *, accounting_ok: bool) -> tuple[str, int]:
    if not accounting_ok or summary.get("fail", 0) > 0 or summary.get("timeout", 0) > 0:
        return "fail", EXIT_FAIL
    total = summary.get("total", 0)
    if total > 0 and summary.get("pass", 0) == total:
        return "pass", EXIT_PASS
    return "incomplete", EXIT_INCOMPLETE


def merge_reports(
    reports: Sequence[Mapping[str, Any]],
    inventory: Mapping[str, Any],
    *,
    openzfs_version: str,
) -> dict[str, Any]:
    """Merge sharded reports, rejecting duplicate non-filtered results."""
    merged: dict[str, dict[str, Any]] = {}
    lifecycle: dict[str, Any] = {}
    gaps: list[str] = []

    for rep in reports:
        for suite, sdata in (rep.get("suites") or {}).items():
            lc = sdata.get("lifecycle")
            if isinstance(lc, dict) and lc.get("setup") not in (None, "not-run"):
                lifecycle[suite] = lc
            for rec in sdata.get("scripts") or []:
                sid = rec.get("id")
                if not isinstance(sid, str):
                    continue
                if rec.get("reason") == "filtered-out":
                    continue
                if sid in merged:
                    gaps.append(f"duplicate executed result across shards for {sid}")
                    continue
                merged[sid] = dict(rec)

    report = build_report(
        inventory=inventory,
        openzfs_version=openzfs_version,
        mode="merged",
        backend="merged",
        shard=(0, 1),
        results_by_id=merged,
        default_status="blocked",
        default_reason="missing-from-shards",
        selected_ids=None,
        lifecycle=lifecycle,
        extra_gaps=gaps,
    )
    if gaps:
        report["accounting_ok"] = False
        report["overall"] = {"verdict": "fail", "exit_code": EXIT_FAIL, "accounting_errors": list(gaps)}
    return report


def build_firecracker_cmd(
    *,
    fc_runner: str,
    kernel: str,
    initrd: str | None,
    rootfs: str | None,
    boot_args: str,
    log_path: Path,
    timeout: float,
    vcpus: int,
    mem_mib: int,
) -> list[str]:
    cmd = [
        fc_runner,
        "--kernel",
        str(Path(kernel).resolve()),
        "--vcpus",
        str(vcpus),
        "--mem-mib",
        str(mem_mib),
        "--timeout",
        str(int(timeout)),
        "--log",
        str(log_path),
        "--quiet",
    ]
    if initrd:
        cmd.extend(["--initrd", str(Path(initrd).resolve())])
    else:
        cmd.append("--no-initrd")
    if rootfs:
        cmd.extend(["--no-rootfs", "--rw-rootfs", str(Path(rootfs).resolve())])
    else:
        cmd.append("--no-rootfs")
    if boot_args:
        cmd.extend(["--boot-args", boot_args])
    return cmd


def build_qemu_cmd(
    *,
    qemu_bin: str,
    kernel: str,
    initrd: str | None,
    rootfs: str | None,
    boot_args: str,
    vcpus: int,
    mem_mib: int,
    use_kvm: bool,
) -> list[str]:
    cmd = [
        qemu_bin,
        "-M",
        "q35",
        "-nographic",
        "-no-reboot",
        "-serial",
        "stdio",
        "-monitor",
        "none",
        "-smp",
        str(vcpus),
        "-m",
        str(mem_mib),
        "-kernel",
        str(Path(kernel).resolve()),
    ]
    if use_kvm:
        cmd.extend(["-enable-kvm", "-cpu", "host"])
    if initrd:
        cmd.extend(["-initrd", str(Path(initrd).resolve())])
    if rootfs:
        cmd.extend(["-drive", f"file={Path(rootfs).resolve()},format=raw,if=virtio"])
    if boot_args:
        cmd.extend(["-append", boot_args])
    return cmd


def _write_json(path_str: str | None, payload: dict[str, Any], *, quiet: bool) -> None:
    rendered = json.dumps(payload, indent=2) + "\n"
    if path_str:
        out_path = Path(path_str)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    if not (quiet and path_str):
        print(rendered, end="")


def _add_common_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--zfs-src", default=os.environ.get("CURIE_OPENZFS_SRC"), help="Unmodified OpenZFS source root")
    p.add_argument("--openzfs-version", default=OPENZFS_VERSION_DEFAULT, help="OpenZFS version label")
    p.add_argument("--include-nested", action="store_true", help="Include nested sub-suites beyond canonical 181 suites")
    p.add_argument("--out", "--json-out", dest="out", default=None, help="Write JSON output to path")
    p.add_argument("--quiet", action="store_true", help="Suppress stdout JSON when --out is set")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="curie-zts-live", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_inv = sub.add_parser("inventory", help="Enumerate OpenZFS ZTS suites and scripts")
    _add_common_args(p_inv)

    p_plan = sub.add_parser("plan", help="Emit complete execution plan (exit 2, zero silent skips)")
    _add_common_args(p_plan)
    p_plan.add_argument("--suite", action="append", default=[], help="Suite filter (repeatable)")
    p_plan.add_argument("--script", action="append", default=[], help="Script filter (repeatable)")
    p_plan.add_argument("--shard", default=None, help="Shard IDX/TOTAL")

    p_run = sub.add_parser("run", help="Run live unmodified OpenZFS .ksh ZTS scripts")
    _add_common_args(p_run)
    p_run.add_argument("--backend", choices=("firecracker", "qemu", "local"), default="firecracker")
    p_run.add_argument("--kernel", default=None, help="Guest Linux or Moss kernel ELF")
    p_run.add_argument("--initrd", default=None, help="Optional guest initrd")
    p_run.add_argument("--rootfs", default=None, help="Optional guest rootfs image")
    p_run.add_argument("--ksh", default=os.environ.get("CURIE_ZTS_LIVE_KSH") or shutil.which("ksh"), help="ksh binary")
    p_run.add_argument("--disks", default=os.environ.get("DISKS", ""), help="Space-separated DISKS for ZTS")
    p_run.add_argument("--suite", action="append", default=[], help="Suite filter (repeatable)")
    p_run.add_argument("--script", action="append", default=[], help="Script filter (repeatable)")
    p_run.add_argument("--shard", default=None, help="Shard IDX/TOTAL")
    p_run.add_argument("--vcpus", type=int, default=2)
    p_run.add_argument("--mem-mib", type=int, default=2048)
    p_run.add_argument("--timeout", type=float, default=120.0, help="Per-script timeout (local) or VM timeout")
    p_run.add_argument("--boot-args", default="console=ttyS0 reboot=k panic=1")

    p_merge = sub.add_parser("merge", help="Merge sharded curie-zts-live JSON reports")
    _add_common_args(p_merge)
    p_merge.add_argument("--in", dest="inputs", action="append", required=True, help="Input shard JSON (repeatable)")

    p_val = sub.add_parser("validate", help="Validate a curie-zts-live JSON report against inventory")
    _add_common_args(p_val)
    p_val.add_argument("--report", required=True, help="Path to curie-zts-live/v1 JSON report")

    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.zfs_src:
        print("error: --zfs-src or CURIE_OPENZFS_SRC is required", file=sys.stderr)
        return EXIT_FAIL
    zfs_src = Path(args.zfs_src)
    inventory = inventory_zts(zfs_src, include_nested=args.include_nested)

    if args.cmd == "inventory":
        payload = {
            "schema": SCHEMA,
            "openzfs_version": args.openzfs_version,
            "inventory": {
                "suite_count": inventory["suite_count"],
                "total_ksh_tests": inventory["total_ksh_tests"],
                "nested_subsuite_count": inventory["nested_subsuite_count"],
                "nested_ksh_tests": inventory["nested_ksh_tests"],
                "include_nested": inventory["include_nested"],
            },
            "suites": {
                k: {
                    "count": v["count"],
                    "has_setup": v["has_setup"],
                    "has_cleanup": v["has_cleanup"],
                }
                for k, v in sorted(inventory["suites"].items())
            },
        }
        _write_json(args.out, payload, quiet=args.quiet)
        return EXIT_PASS

    if args.cmd == "plan":
        shard = parse_shard(args.shard)
        _, selected_ids = select_scripts(
            inventory,
            suite_filters=args.suite,
            script_filters=args.script,
            shard=shard,
        )
        report = build_report(
            inventory=inventory,
            openzfs_version=args.openzfs_version,
            mode="plan",
            backend="none",
            shard=shard,
            results_by_id={},
            default_status="planned",
            default_reason="dry-run-plan",
            selected_ids=selected_ids,
        )
        _write_json(args.out, report, quiet=args.quiet)
        return report["overall"]["exit_code"]

    if args.cmd == "validate":
        report = json.loads(Path(args.report).read_text(encoding="utf-8"))
        errors = validate_accounting(report, inventory)
        payload = {
            "schema": SCHEMA,
            "report": args.report,
            "accounting_ok": len(errors) == 0,
            "errors": errors,
        }
        _write_json(args.out, payload, quiet=args.quiet)
        return EXIT_PASS if not errors else EXIT_FAIL

    if args.cmd == "merge":
        reports = [json.loads(Path(p).read_text(encoding="utf-8")) for p in args.inputs]
        merged = merge_reports(reports, inventory, openzfs_version=args.openzfs_version)
        _write_json(args.out, merged, quiet=args.quiet)
        return merged["overall"]["exit_code"]

    # args.cmd == "run"
    shard = parse_shard(args.shard)
    manifest_suites, selected_ids = select_scripts(
        inventory,
        suite_filters=args.suite,
        script_filters=args.script,
        shard=shard,
    )
    manifest = {"schema": "curie-zts-live-manifest/v1", "suites": manifest_suites}

    results_by_id: dict[str, dict[str, Any]] = {}
    lifecycle: dict[str, Any] = {}
    gaps: list[str] = []
    default_status = "blocked"
    default_reason = "not-executed"

    if args.backend == "local":
        ksh_bin = args.ksh
        if not ksh_bin or not (Path(ksh_bin).is_file() or shutil.which(ksh_bin)):
            default_status = "blocked"
            default_reason = "no-ksh"
            gaps.append("ksh binary not found; set --ksh or CURIE_ZTS_LIVE_KSH")
        else:
            disks = [d for d in args.disks.split() if d]
            guest_out = guest.execute_manifest(
                manifest,
                zfs_src=zfs_src,
                ksh_bin=str(ksh_bin),
                disks=disks,
                timeout=args.timeout,
            )
            lifecycle = guest_out.get("lifecycle") or {}
            for rec in guest_out.get("results") or []:
                results_by_id[str(rec["id"])] = rec
    else:
        has_kvm = kvm_available()
        fc_runner = shutil.which("curie-firecracker") or os.environ.get("CURIE_FC_RUNNER")
        qemu_bin = shutil.which("qemu-system-x86_64")
        if args.backend == "firecracker" and not has_kvm:
            default_reason = "no-kvm"
            gaps.append("/dev/kvm unavailable for Firecracker backend")
        elif args.backend == "firecracker" and not fc_runner:
            default_reason = "no-firecracker"
            gaps.append("curie-firecracker runner unavailable")
        elif args.backend == "qemu" and not qemu_bin:
            default_reason = "no-qemu"
            gaps.append("qemu-system-x86_64 unavailable")
        elif not args.kernel:
            default_reason = "no-guest-kernel"
            gaps.append(f"--kernel required for live --backend {args.backend}")
        else:
            with tempfile.TemporaryDirectory(prefix=f"curie-zts-{args.backend}.") as td:
                td_path = Path(td)
                log_path = td_path / "serial.log"
                manifest_path = td_path / "manifest.json"
                manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
                boot_args = args.boot_args
                if "curie_zts_manifest=" not in boot_args:
                    boot_args = f"{boot_args} curie_zts_manifest={manifest_path.name}".strip()
                rw_rootfs: str | None = None
                if args.rootfs:
                    copy = td_path / "guest-rootfs.img"
                    shutil.copyfile(args.rootfs, copy)
                    os.chmod(copy, 0o644)
                    rw_rootfs = str(copy)
                if args.backend == "firecracker":
                    cmd = build_firecracker_cmd(
                        fc_runner=str(fc_runner),
                        kernel=args.kernel,
                        initrd=args.initrd,
                        rootfs=rw_rootfs,
                        boot_args=boot_args,
                        log_path=log_path,
                        timeout=args.timeout,
                        vcpus=args.vcpus,
                        mem_mib=args.mem_mib,
                    )
                else:
                    cmd = build_qemu_cmd(
                        qemu_bin=str(qemu_bin),
                        kernel=args.kernel,
                        initrd=args.initrd,
                        rootfs=rw_rootfs,
                        boot_args=boot_args,
                        vcpus=args.vcpus,
                        mem_mib=args.mem_mib,
                        use_kvm=has_kvm,
                    )
                try:
                    proc = subprocess.run(
                        cmd,
                        capture_output=True,
                        text=True,
                        timeout=args.timeout + 30,
                        stdin=subprocess.DEVNULL,
                        check=False,
                    )
                except subprocess.TimeoutExpired:
                    default_status = "timeout"
                    default_reason = f"{args.backend} timed out after {args.timeout + 30:g}s"
                    gaps.append(default_reason)
                    parsed = None
                else:
                    combined = proc.stdout
                    if log_path.is_file():
                        combined += "\n" + log_path.read_text(encoding="utf-8", errors="replace")
                    parsed = parse_guest_json(combined)
                    if parsed is None:
                        default_status = "fail"
                        default_reason = f"{args.backend} exited {proc.returncode} without {JSON_PREFIX}"
                        gaps.append(default_reason)
                if parsed is not None:
                    lifecycle = parsed.get("lifecycle") or {}
                    for rec in parsed.get("results") or []:
                        results_by_id[str(rec["id"])] = rec

    report = build_report(
        inventory=inventory,
        openzfs_version=args.openzfs_version,
        mode="run",
        backend=args.backend,
        shard=shard,
        results_by_id=results_by_id,
        default_status=default_status,
        default_reason=default_reason,
        selected_ids=selected_ids,
        lifecycle=lifecycle,
        extra_gaps=gaps,
    )
    _write_json(args.out, report, quiet=args.quiet)
    return report["overall"]["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
