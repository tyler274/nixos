#!/usr/bin/env python3
"""Headless Nested Virtualization & Hyper-V Guest Tools Oracle (`.#curie-nested-virt-oracle`).

Implements the `DAB-612` (`M8.5c`) validation contract for:
  - L0 host nested KVM capability (`kvm_amd.nested` / `kvm_intel.nested` + `/dev/kvm` + QEMU)
  - L0 -> L1 nested SVM/VMX launch (`+svm`/`+vmx`, `curie_kvm_nested=1`)
  - L1 -> L2 nested guest launch (`KVM_NESTED_VMM_PASS` / honest `skipped:l1-nested-unavailable`)
  - Hyper-V guest tools heartbeat & time-sync envelope (`hv_heartbeat_ok`, skew bound)
  - Hyper-V enhanced-session clipboard gate (default-deny, roundtrip, oversize rejection)

Emits `curie-nested-virt-oracle/v1` JSON compatible with `.#curie-assurance-gate`:
  - `pass` (exit 0)       every stage ran and passed
  - `incomplete` (exit 2) nothing failed, at least one stage skipped or scaffold
  - `fail` (exit 1)       at least one stage failed or input/accounting validation failed

A skipped or scaffold stage never counts as passing.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Mapping, Sequence

SCHEMA = "curie-nested-virt-oracle/v1"
EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCOMPLETE = 2

MAX_TIMESYNC_SKEW_MS = 500
DEFAULT_TIMEOUT_SECS = 120
MARKER_PREFIX = "CURIE_NVIRT_JSON="

FORBIDDEN_HOST_PATHS: tuple[str, ...] = (
    "/var/lib/sbctl",
    "/etc/secureboot",
    "/boot",
    "/efi",
    "/sys/firmware/efi/efivars",
)

NESTED_PARAM_PATHS: tuple[tuple[str, str], ...] = (
    ("amd", "/sys/module/kvm_amd/parameters/nested"),
    ("intel", "/sys/module/kvm_intel/parameters/nested"),
)


@dataclass(frozen=True)
class Stage:
    id: str
    layer: str
    description: str
    marker: str


STAGES: tuple[Stage, ...] = (
    Stage(
        id="l0_host_nested_cap",
        layer="L0",
        description="Host /dev/kvm, QEMU, and kvm_amd/kvm_intel nested=1 capability probe",
        marker="host-probe",
    ),
    Stage(
        id="l1_svm_vmx_launch",
        layer="L1",
        description="L0 -> L1 guest boot with +svm/+vmx and nested virtualization enabled",
        marker="CURIE_NVIRT_JSON:l1_svm_vmx_ok",
    ),
    Stage(
        id="l2_nested_guest_vmlaunch",
        layer="L2",
        description="L1 -> L2 nested KVM guest launch emitting KVM_NESTED_VMM_PASS",
        marker="KVM_NESTED_VMM_PASS",
    ),
    Stage(
        id="hv_guest_heartbeat_time",
        layer="guest-tools",
        description="Hyper-V guest tools heartbeat counter and time-sync skew <= 500ms",
        marker="CURIE_NVIRT_JSON:hv_heartbeat_ok",
    ),
    Stage(
        id="hv_guest_clipboard_gate",
        layer="guest-tools",
        description="Hyper-V enhanced-session clipboard default-deny, roundtrip, and oversize rejection",
        marker="CURIE_NVIRT_JSON:hv_clipboard_ok",
    ),
)

STAGE_IDS: tuple[str, ...] = tuple(s.id for s in STAGES)


def _is_forbidden_path(resolved: Path) -> bool:
    for prefix in FORBIDDEN_HOST_PATHS:
        p = Path(prefix)
        if resolved == p or p in resolved.parents:
            return True
    return False


def validate_ephemeral_workspace(path_str: str, label: str = "path") -> Path:
    """Reject empty, relative, traversal, control-char, or protected host paths."""
    if not isinstance(path_str, str) or not path_str:
        raise ValueError(f"{label} must be a non-empty absolute path")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in path_str):
        raise ValueError(f"{label} contains control characters")
    raw = Path(path_str)
    if not raw.is_absolute():
        raise ValueError(f"{label} must be absolute: {path_str!r}")
    if ".." in raw.parts:
        raise ValueError(f"{label} must not contain '..' traversal: {path_str!r}")
    if _is_forbidden_path(raw):
        raise ValueError(f"{label} targets protected host path: {path_str!r}")
    resolved = raw.resolve(strict=False)
    if _is_forbidden_path(resolved):
        raise ValueError(f"{label} resolves into protected host path: {resolved}")
    return resolved


def _read_nested_flag(path: str) -> str | None:
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if text in ("1", "Y", "y"):
        return "enabled"
    if text in ("0", "N", "n"):
        return "disabled"
    return f"unknown:{text}"


def probe_host(
    *,
    kvm_path: str = "/dev/kvm",
    qemu_bin: str | None = None,
    nested_paths: Sequence[tuple[str, str]] = NESTED_PARAM_PATHS,
) -> dict[str, Any]:
    """Probe L0 host readiness for nested KVM/QEMU execution."""
    kvm_exists = Path(kvm_path).exists()
    kvm_rw = kvm_exists and os.access(kvm_path, os.R_OK | os.W_OK)
    resolved_qemu = qemu_bin if qemu_bin is not None else shutil.which("qemu-system-x86_64")
    nested_state: dict[str, str | None] = {
        vendor: _read_nested_flag(p) for vendor, p in nested_paths
    }
    nested_enabled = any(v == "enabled" for v in nested_state.values())
    missing: list[str] = []
    if not resolved_qemu:
        missing.append("qemu-system-x86_64")
    if not kvm_exists:
        missing.append(kvm_path)
    elif not kvm_rw:
        missing.append(f"{kvm_path}:rw")
    if not nested_enabled:
        missing.append("kvm_nested=1")
    return {
        "kvm_path": kvm_path,
        "kvm_exists": kvm_exists,
        "kvm_rw": kvm_rw,
        "qemu_bin": resolved_qemu,
        "nested": nested_state,
        "nested_enabled": nested_enabled,
        "ready": len(missing) == 0,
        "can_boot_tcg": bool(resolved_qemu),
        "missing": missing,
    }


def _cpu_model_for_vendor(vendor: str, accel: str) -> str:
    if accel == "kvm":
        if vendor == "intel":
            return "host,+vmx"
        if vendor == "amd":
            return "host,+svm"
        return "host"
    if vendor == "intel":
        return "qemu64,+vmx"
    return "EPYC,+svm"


def build_qemu_command(
    *,
    qemu_bin: str,
    l1_kernel: str,
    l1_initrd: str,
    serial_log: str | None = None,
    vendor: str = "amd",
    accel: str = "kvm",
    memory_mib: int = 1024,
    vcpus: int = 2,
    extra_cmdline: str = "",
) -> list[str]:
    """Construct bounded headless QEMU command line for L0 -> L1 -> L2 nested testing."""
    if vendor not in ("amd", "intel", "auto"):
        raise ValueError(f"unsupported cpu vendor: {vendor!r}")
    if accel not in ("kvm", "tcg"):
        raise ValueError(f"unsupported accel: {accel!r}")
    if not isinstance(memory_mib, int) or isinstance(memory_mib, bool) or memory_mib < 256 or memory_mib > 32768:
        raise ValueError(f"memory_mib out of bounds (256..32768): {memory_mib!r}")
    if not isinstance(vcpus, int) or isinstance(vcpus, bool) or vcpus < 1 or vcpus > 64:
        raise ValueError(f"vcpus out of bounds (1..64): {vcpus!r}")

    kernel_path = validate_ephemeral_workspace(l1_kernel, "l1_kernel")
    initrd_path = validate_ephemeral_workspace(l1_initrd, "l1_initrd")
    if serial_log is not None:
        serial_path = validate_ephemeral_workspace(serial_log, "serial_log")
        chardev_args = ["-chardev", f"file,id=ser0,path={serial_path}", "-serial", "chardev:ser0"]
    else:
        chardev_args = ["-serial", "stdio"]

    append_parts = [
        "console=ttyS0,115200n8",
        "panic=-1",
        "curie_kvm_nested=1",
        "kvm_amd.nested=1",
        "kvm_intel.nested=1",
    ]
    if extra_cmdline.strip():
        append_parts.append(extra_cmdline.strip())

    cmd = [
        qemu_bin,
        "-machine",
        f"q35,accel={accel}",
        "-cpu",
        _cpu_model_for_vendor(vendor, accel),
        "-smp",
        str(vcpus),
        "-m",
        str(memory_mib),
        "-no-reboot",
        "-display",
        "none",
        "-monitor",
        "none",
        "-kernel",
        str(kernel_path),
        "-initrd",
        str(initrd_path),
        "-append",
        " ".join(append_parts),
    ]
    cmd.extend(chardev_args)
    return cmd


def _strict_bool(obj: Mapping[str, Any], key: str) -> tuple[bool | None, str | None]:
    if key not in obj:
        return None, f"missing field {key!r}"
    val = obj[key]
    if not isinstance(val, bool):
        return None, f"field {key!r} must be bool"
    return val, None


def _strict_int(obj: Mapping[str, Any], key: str) -> tuple[int | None, str | None]:
    if key not in obj:
        return None, f"missing field {key!r}"
    val = obj[key]
    if isinstance(val, bool) or not isinstance(val, int):
        return None, f"field {key!r} must be int"
    return val, None


def parse_nvirt_markers(serial_text: str) -> dict[str, Any]:
    """Strictly parse `CURIE_NVIRT_JSON=` and `KVM_NESTED_VMM_*` markers from serial output."""
    payload: dict[str, Any] | None = None
    parse_error: str | None = None
    for line in serial_text.splitlines():
        idx = line.find(MARKER_PREFIX)
        if idx == -1:
            continue
        raw = line[idx + len(MARKER_PREFIX) :].strip()
        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError as exc:
            parse_error = f"malformed {MARKER_PREFIX} JSON: {exc}"
            continue
        if not isinstance(decoded, dict):
            parse_error = f"{MARKER_PREFIX} payload must be a JSON object"
            continue
        payload = decoded
        parse_error = None

    nested_pass = bool(re.search(r"\bKVM_NESTED_VMM_PASS\b", serial_text))
    nested_skip = bool(re.search(r"\bKVM_NESTED_VMM_SKIP\b", serial_text))
    nested_fail = bool(re.search(r"\bKVM_NESTED_VMM_FAIL\b", serial_text))

    return {
        "payload": payload,
        "parse_error": parse_error,
        "nested_pass": nested_pass,
        "nested_skip": nested_skip,
        "nested_fail": nested_fail,
    }


def compute_overall(stage_results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Derive fail-closed overall verdict and exit code from per-stage verdicts."""
    passed = 0
    failed = 0
    skipped = 0
    scaffold = 0
    for st in stage_results:
        verdict = st.get("verdict")
        if verdict == "pass":
            passed += 1
        elif verdict == "fail":
            failed += 1
        elif verdict == "scaffold":
            scaffold += 1
        elif isinstance(verdict, str) and verdict.startswith("skipped:"):
            skipped += 1
        else:
            failed += 1

    if failed > 0:
        overall_verdict = "fail"
        exit_code = EXIT_FAIL
    elif skipped > 0 or scaffold > 0 or passed != len(STAGES):
        overall_verdict = "incomplete"
        exit_code = EXIT_INCOMPLETE
    else:
        overall_verdict = "pass"
        exit_code = EXIT_PASS

    return {
        "verdict": overall_verdict,
        "exit_code": exit_code,
        "counts": {
            "total": len(stage_results),
            "pass": passed,
            "fail": failed,
            "skipped": skipped,
            "scaffold": scaffold,
        },
    }


def _is_valid_verdict(verdict: Any) -> bool:
    if verdict in ("pass", "fail", "scaffold"):
        return True
    if isinstance(verdict, str) and verdict.startswith("skipped:") and len(verdict) > len("skipped:"):
        return True
    return False


def validate_accounting(doc: Any) -> list[str]:
    """Validate a `curie-nested-virt-oracle/v1` document fail-closed."""
    errors: list[str] = []
    if not isinstance(doc, dict):
        return ["document must be a dict"]
    if doc.get("schema") != SCHEMA:
        errors.append(f"schema must be {SCHEMA!r}, got {doc.get('schema')!r}")

    stages = doc.get("stages")
    if not isinstance(stages, list):
        errors.append("stages must be a list")
        stages = []

    seen: list[str] = []
    for idx, entry in enumerate(stages):
        if not isinstance(entry, dict):
            errors.append(f"stages[{idx}] must be a dict")
            continue
        sid = entry.get("id")
        if not isinstance(sid, str) or not sid:
            errors.append(f"stages[{idx}].id must be a non-empty string")
        else:
            if sid in seen:
                errors.append(f"duplicate stage id: {sid!r}")
            seen.append(sid)
        if not _is_valid_verdict(entry.get("verdict")):
            errors.append(f"stages[{idx}].verdict invalid: {entry.get('verdict')!r}")

    missing_ids = [sid for sid in STAGE_IDS if sid not in seen]
    unknown_ids = [sid for sid in seen if sid not in STAGE_IDS]
    if missing_ids:
        errors.append(f"missing stage ids: {missing_ids}")
    if unknown_ids:
        errors.append(f"unknown stage ids: {unknown_ids}")

    overall = doc.get("overall")
    if not isinstance(overall, dict):
        errors.append("overall must be a dict")
    else:
        expected = compute_overall(stages)
        if overall.get("verdict") != expected["verdict"]:
            errors.append(
                f"overall.verdict mismatch: got {overall.get('verdict')!r}, expected {expected['verdict']!r}"
            )
        if overall.get("exit_code") != expected["exit_code"]:
            errors.append(
                f"overall.exit_code mismatch: got {overall.get('exit_code')!r}, expected {expected['exit_code']!r}"
            )
        counts = overall.get("counts")
        if counts != expected["counts"]:
            errors.append(f"overall.counts mismatch: got {counts!r}, expected {expected['counts']!r}")

    return errors


def _stage_entry(stage: Stage, verdict: str, detail: str) -> dict[str, Any]:
    return {
        "id": stage.id,
        "layer": stage.layer,
        "verdict": verdict,
        "detail": detail,
    }


def _evaluate_serial_stages(serial_text: str) -> list[dict[str, Any]]:
    parsed = parse_nvirt_markers(serial_text)
    payload = parsed["payload"]
    parse_error = parsed["parse_error"]
    results: list[dict[str, Any]] = []

    # L1 SVM/VMX launch
    if payload is None:
        detail = parse_error or f"missing {MARKER_PREFIX} marker in serial log"
        results.append(_stage_entry(STAGES[1], "fail", detail))
    else:
        ok, err = _strict_bool(payload, "l1_svm_vmx_ok")
        if err:
            results.append(_stage_entry(STAGES[1], "fail", err))
        elif ok:
            results.append(_stage_entry(STAGES[1], "pass", "L1 booted with SVM/VMX enabled"))
        else:
            results.append(_stage_entry(STAGES[1], "fail", "l1_svm_vmx_ok is false"))

    # L2 nested guest launch
    if parsed["nested_fail"]:
        results.append(_stage_entry(STAGES[2], "fail", "KVM_NESTED_VMM_FAIL observed"))
    elif parsed["nested_pass"]:
        results.append(_stage_entry(STAGES[2], "pass", "KVM_NESTED_VMM_PASS observed"))
    elif parsed["nested_skip"]:
        results.append(
            _stage_entry(STAGES[2], "skipped:l1-nested-unavailable", "KVM_NESTED_VMM_SKIP observed")
        )
    else:
        results.append(
            _stage_entry(STAGES[2], "fail", "neither KVM_NESTED_VMM_PASS nor KVM_NESTED_VMM_SKIP observed")
        )

    # Hyper-V heartbeat & time sync
    if payload is None:
        results.append(_stage_entry(STAGES[3], "fail", parse_error or "missing guest-tools payload"))
    else:
        hb_ok, hb_err = _strict_bool(payload, "hv_heartbeat_ok")
        hb_cnt, cnt_err = _strict_int(payload, "hv_heartbeat_count")
        skew, skew_err = _strict_int(payload, "hv_timesync_skew_ms")
        errs = [e for e in (hb_err, cnt_err, skew_err) if e]
        if errs:
            results.append(_stage_entry(STAGES[3], "fail", "; ".join(errs)))
        elif not hb_ok:
            results.append(_stage_entry(STAGES[3], "fail", "hv_heartbeat_ok is false"))
        elif hb_cnt is not None and hb_cnt <= 0:
            results.append(_stage_entry(STAGES[3], "fail", f"hv_heartbeat_count must be > 0, got {hb_cnt}"))
        elif skew is not None and (skew < 0 or skew > MAX_TIMESYNC_SKEW_MS):
            results.append(
                _stage_entry(
                    STAGES[3],
                    "fail",
                    f"hv_timesync_skew_ms out of bounds (0..{MAX_TIMESYNC_SKEW_MS}): {skew}",
                )
            )
        else:
            results.append(
                _stage_entry(
                    STAGES[3],
                    "pass",
                    f"heartbeat_count={hb_cnt}, timesync_skew_ms={skew}",
                )
            )

    # Hyper-V enhanced-session clipboard gate
    if payload is None:
        results.append(_stage_entry(STAGES[4], "fail", parse_error or "missing clipboard payload"))
    else:
        dd_ok, dd_err = _strict_bool(payload, "clipboard_default_deny")
        rt_ok, rt_err = _strict_bool(payload, "clipboard_roundtrip_ok")
        ov_ok, ov_err = _strict_bool(payload, "clipboard_oversize_rejected")
        errs = [e for e in (dd_err, rt_err, ov_err) if e]
        if errs:
            results.append(_stage_entry(STAGES[4], "fail", "; ".join(errs)))
        elif dd_ok and rt_ok and ov_ok:
            results.append(
                _stage_entry(STAGES[4], "pass", "default-deny, roundtrip, and oversize rejection verified")
            )
        else:
            results.append(
                _stage_entry(
                    STAGES[4],
                    "fail",
                    f"clipboard gate failed (default_deny={dd_ok}, roundtrip={rt_ok}, oversize_rejected={ov_ok})",
                )
            )

    return results


def _make_doc(stages: list[dict[str, Any]], host: dict[str, Any] | None = None) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "schema": SCHEMA,
        "stages": stages,
        "overall": compute_overall(stages),
    }
    if host is not None:
        doc["host"] = host
    return doc


def _write_output(doc: dict[str, Any], out_path: str | None) -> None:
    text = json.dumps(doc, indent=2, sort_keys=False) + "\n"
    if out_path:
        dest = validate_ephemeral_workspace(out_path, "output")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")
    sys.stdout.write(text)


def _run_oracle(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    host = probe_host()
    if host["ready"]:
        l0_stage = _stage_entry(STAGES[0], "pass", "KVM, QEMU, and nested=1 available on L0 host")
    else:
        l0_stage = _stage_entry(
            STAGES[0],
            "skipped:no-l0-nested-kvm",
            f"missing host prerequisites: {', '.join(host['missing'])}",
        )

    if args.serial_log is not None:
        log_path = validate_ephemeral_workspace(args.serial_log, "serial_log")
        if not log_path.is_file():
            fail_stages = [l0_stage] + [
                _stage_entry(s, "fail", f"serial log does not exist: {log_path}") for s in STAGES[1:]
            ]
            doc = _make_doc(fail_stages, host)
            return doc, doc["overall"]["exit_code"]
        serial_text = log_path.read_text(encoding="utf-8", errors="replace")
        doc = _make_doc([l0_stage] + _evaluate_serial_stages(serial_text), host)
        return doc, doc["overall"]["exit_code"]

    if args.l1_kernel or args.l1_initrd:
        if not args.l1_kernel or not args.l1_initrd:
            missing = "l1_kernel=<unset>" if not args.l1_kernel else "l1_initrd=<unset>"
            if args.l1_kernel:
                validate_ephemeral_workspace(args.l1_kernel, "l1_kernel")
            if args.l1_initrd:
                validate_ephemeral_workspace(args.l1_initrd, "l1_initrd")
            stages = [l0_stage] + [
                _stage_entry(s, "skipped:missing-l1-image", f"partner image unset: {missing}")
                for s in STAGES[1:]
            ]
            doc = _make_doc(stages, host)
            return doc, doc["overall"]["exit_code"]

        validate_ephemeral_workspace(args.l1_kernel, "l1_kernel")
        validate_ephemeral_workspace(args.l1_initrd, "l1_initrd")
        accel = "kvm" if host["ready"] else ("tcg" if args.allow_tcg else None)
        if accel is None or not host["qemu_bin"]:
            reason = "skipped:no-qemu" if not host["qemu_bin"] else "skipped:no-l0-nested-kvm"
            stages = [l0_stage] + [
                _stage_entry(s, reason, f"cannot launch L1 VM: {', '.join(host['missing'])}")
                for s in STAGES[1:]
            ]
            doc = _make_doc(stages, host)
            return doc, doc["overall"]["exit_code"]

        cmd = build_qemu_command(
            qemu_bin=host["qemu_bin"],
            l1_kernel=args.l1_kernel,
            l1_initrd=args.l1_initrd,
            vendor=args.vendor,
            accel=accel,
        )
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=args.timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            stages = [l0_stage] + [
                _stage_entry(s, "fail", f"QEMU timed out after {args.timeout}s") for s in STAGES[1:]
            ]
            doc = _make_doc(stages, host)
            return doc, doc["overall"]["exit_code"]

        serial_text = proc.stdout + "\n" + proc.stderr
        doc = _make_doc([l0_stage] + _evaluate_serial_stages(serial_text), host)
        return doc, doc["overall"]["exit_code"]

    stages = [l0_stage] + [
        _stage_entry(s, "skipped:no-l1-guest-image", "pass --l1-kernel and --l1-initrd or --serial-log")
        for s in STAGES[1:]
    ]
    doc = _make_doc(stages, host)
    return doc, doc["overall"]["exit_code"]


def _fail_closed_doc(reason: str) -> dict[str, Any]:
    stages = [_stage_entry(s, "fail", reason) for s in STAGES]
    return _make_doc(stages)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="curie-nested-virt-oracle",
        description="Headless nested virtualization (L0->L1->L2) & Hyper-V guest tools oracle.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_plan = sub.add_parser("plan", help="Emit the oracle stage matrix plan as JSON.")
    p_plan.add_argument("--out", help="Write JSON output to this absolute ephemeral path.")

    p_probe = sub.add_parser("probe-host", help="Probe L0 host nested KVM & QEMU readiness.")
    p_probe.add_argument("--out", help="Write JSON output to this absolute ephemeral path.")

    p_render = sub.add_parser("render-cmd", help="Print the bounded QEMU command line.")
    p_render.add_argument("--l1-kernel", required=True)
    p_render.add_argument("--l1-initrd", required=True)
    p_render.add_argument("--serial-log")
    p_render.add_argument("--vendor", choices=("amd", "intel", "auto"), default="amd")
    p_render.add_argument("--accel", choices=("kvm", "tcg"), default="kvm")
    p_render.add_argument("--qemu-bin", default="qemu-system-x86_64")

    p_run = sub.add_parser("run", help="Run the nested virtualization oracle and emit accounting JSON.")
    p_run.add_argument("--l1-kernel")
    p_run.add_argument("--l1-initrd")
    p_run.add_argument("--serial-log")
    p_run.add_argument("--vendor", choices=("amd", "intel", "auto"), default="amd")
    p_run.add_argument("--allow-tcg", action="store_true")
    p_run.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SECS)
    p_run.add_argument("--out", help="Write JSON output to this absolute ephemeral path.")

    p_val = sub.add_parser("validate", help="Validate a curie-nested-virt-oracle/v1 JSON file.")
    p_val.add_argument("path")

    args = parser.parse_args(argv)

    try:
        if args.cmd == "plan":
            doc = {
                "schema": SCHEMA,
                "max_timesync_skew_ms": MAX_TIMESYNC_SKEW_MS,
                "stages": [
                    {
                        "id": s.id,
                        "layer": s.layer,
                        "description": s.description,
                        "marker": s.marker,
                    }
                    for s in STAGES
                ],
            }
            _write_output(doc, args.out)
            return EXIT_PASS

        if args.cmd == "probe-host":
            doc = probe_host()
            _write_output(doc, args.out)
            return EXIT_PASS if doc["ready"] else EXIT_INCOMPLETE

        if args.cmd == "render-cmd":
            cmd = build_qemu_command(
                qemu_bin=args.qemu_bin,
                l1_kernel=args.l1_kernel,
                l1_initrd=args.l1_initrd,
                serial_log=args.serial_log,
                vendor=args.vendor,
                accel=args.accel,
            )
            sys.stdout.write(json.dumps({"command": cmd}, indent=2) + "\n")
            return EXIT_PASS

        if args.cmd == "run":
            if args.out:
                validate_ephemeral_workspace(args.out, "output")
            doc, code = _run_oracle(args)
            errors = validate_accounting(doc)
            doc["accounting_ok"] = len(errors) == 0
            if errors:
                doc["accounting_errors"] = errors
                code = EXIT_FAIL
            _write_output(doc, args.out)
            return code

        if args.cmd == "validate":
            raw = Path(args.path).read_text(encoding="utf-8")
            parsed = json.loads(raw)
            errors = validate_accounting(parsed)
            result = {"schema": SCHEMA, "accounting_ok": len(errors) == 0, "errors": errors}
            sys.stdout.write(json.dumps(result, indent=2) + "\n")
            return EXIT_PASS if not errors else EXIT_FAIL

    except (ValueError, OSError, json.JSONDecodeError) as exc:
        if args.cmd == "run":
            doc = _fail_closed_doc(str(exc))
            doc["accounting_ok"] = len(validate_accounting(doc)) == 0
            sys.stdout.write(json.dumps(doc, indent=2) + "\n")
            return EXIT_FAIL
        sys.stderr.write(f"curie-nested-virt-oracle: error: {exc}\n")
        return EXIT_FAIL

    return EXIT_FAIL


if __name__ == "__main__":
    raise SystemExit(main())
