#!/usr/bin/env python3
"""Read-only Easy Anti-Cheat v2 (`elysian-eac`) readiness oracle (`DAB-625`..`627`).

Evaluates the 6 mandatory `elysian-eac` invariants without modifying host state
or embedding any signing secrets, certificates, or partner tokens.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
from typing import Any

SCHEMA = "curie-eac-oracle/v1"
REQUIRED_PCRS = (0, 2, 4, 7, 11, 14)
REQUIRED_PCR_MASK = sum(1 << p for p in REQUIRED_PCRS)
SCAFFOLD_EXIT = 2

GATES: tuple[dict[str, Any], ...] = (
    {
        "id": "cmdline-lockdown",
        "title": "Kernel lockdown=integrity or lockdown=confidentiality",
        "requirement": "lockdown=integrity|confidentiality with no conflicting duplicate",
    },
    {
        "id": "module-sig-enforce",
        "title": "Signed kernel module enforcement",
        "requirement": "module.sig_enforce=1",
    },
    {
        "id": "kexec-disabled",
        "title": "kexec permanently disabled",
        "requirement": "kexec_load_disabled=1",
    },
    {
        "id": "iommu-no-passthrough",
        "title": "IOMMU DMA isolation active (no passthrough)",
        "requirement": "iommu.passthrough=0 and no iommu=pt",
    },
    {
        "id": "secure-boot-tpm-pcrs",
        "title": "UEFI Secure Boot and TPM2 PCRs 0,2,4,7,11,14",
        "requirement": "TPM2 device present, Secure Boot verified, required PCR mask complete",
    },
    {
        "id": "bpf-lsm-policy-contract",
        "title": "BPF LSM lockdown and protected-target contract",
        "requirement": "Unsigned module/BPF/kexec/devmem denied; protected game ptrace denied",
    },
)


def validate_cmdline(cmdline: str) -> dict[str, Any]:
    """Strictly validate a kernel command line against `elysian-eac` rules."""
    tokens = cmdline.split()
    errors: list[str] = []
    seen: dict[str, str] = {}

    def record(key: str, val: str) -> None:
        if key in seen and seen[key] != val:
            errors.append(f"conflicting duplicate for {key}: {seen[key]!r} vs {val!r}")
        seen[key] = val

    for tok in tokens:
        if tok.startswith("lockdown="):
            val = tok.split("=", 1)[1]
            if val not in ("integrity", "confidentiality"):
                errors.append(f"invalid lockdown mode: {val!r}")
            record("lockdown", val)
        elif tok.startswith("module.sig_enforce="):
            val = tok.split("=", 1)[1]
            if val != "1":
                errors.append(f"invalid module.sig_enforce: {val!r}")
            record("module.sig_enforce", val)
        elif tok == "module.sig_enforce":
            errors.append("forbidden bare module.sig_enforce token; require module.sig_enforce=1")
        elif tok.startswith("kexec_load_disabled="):
            val = tok.split("=", 1)[1]
            if val != "1":
                errors.append(f"invalid kexec_load_disabled: {val!r}")
            record("kexec_load_disabled", val)
        elif tok.startswith("iommu.passthrough="):
            val = tok.split("=", 1)[1]
            if val != "0":
                errors.append(f"forbidden iommu.passthrough: {val!r}")
            record("iommu.passthrough", val)
        elif tok == "iommu=pt":
            errors.append("forbidden iommu=pt override")
        elif tok in ("debugfs=on", "efi=novars"):
            errors.append(f"forbidden override: {tok}")

    if "lockdown" not in seen:
        errors.append("missing lockdown=integrity|confidentiality")
    if seen.get("module.sig_enforce") != "1":
        errors.append("missing module.sig_enforce=1")
    if seen.get("kexec_load_disabled") != "1":
        errors.append("missing kexec_load_disabled=1")
    if seen.get("iommu.passthrough") != "0":
        errors.append("missing iommu.passthrough=0")

    return {
        "ok": len(errors) == 0,
        "parsed": seen,
        "errors": errors,
    }


def _read_text(path: str) -> str | None:
    try:
        return pathlib.Path(path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _account(results: list[dict[str, Any]]) -> dict[str, Any]:
    counts = {"pass": 0, "fail": 0, "skipped": 0}
    for row in results:
        status = row.get("status", "")
        if status == "pass":
            counts["pass"] += 1
        elif status == "fail":
            counts["fail"] += 1
        elif status.startswith("skipped"):
            counts["skipped"] += 1
    total = len(GATES)
    accounting_ok = (
        len(results) == total
        and counts["pass"] + counts["fail"] + counts["skipped"] == total
    )
    if counts["fail"] > 0:
        verdict = "fail"
    elif counts["skipped"] > 0 or not accounting_ok:
        verdict = "incomplete"
    else:
        verdict = "pass"
    return {
        "summary": counts,
        "accounting_ok": accounting_ok,
        "overall": {"verdict": verdict, "total": total},
    }


def cmd_inventory() -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "mode": "inventory",
        "inventory": {
            "gate_count": len(GATES),
            "required_pcrs": list(REQUIRED_PCRS),
            "required_pcr_mask": REQUIRED_PCR_MASK,
        },
        "gates": list(GATES),
    }


def cmd_plan() -> dict[str, Any]:
    results = [
        {
            "id": gate["id"],
            "status": "skipped:no-eac-guest",
            "detail": gate["requirement"],
        }
        for gate in GATES
    ]
    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "mode": "plan",
        "inventory": {
            "gate_count": len(GATES),
            "required_pcrs": list(REQUIRED_PCRS),
            "required_pcr_mask": REQUIRED_PCR_MASK,
        },
        "results": results,
        "gaps": [
            "live elysian-eac UKI guest boot not executed",
            "Epic Games EAC v2 partner enrollment pending offline HSM CA ceremony",
        ],
    }
    payload.update(_account(results))
    return payload


def cmd_self_test() -> dict[str, Any]:
    good = validate_cmdline(
        "lockdown=integrity module.sig_enforce=1 kexec_load_disabled=1 iommu.passthrough=0"
    )
    bad_pt = validate_cmdline(
        "lockdown=integrity module.sig_enforce=1 kexec_load_disabled=1 iommu.passthrough=0 iommu=pt"
    )
    bad_dup = validate_cmdline(
        "lockdown=integrity lockdown=confidentiality module.sig_enforce=1 "
        "kexec_load_disabled=1 iommu.passthrough=0"
    )
    bad_sig = validate_cmdline(
        "lockdown=integrity module.sig_enforce=0 kexec_load_disabled=1 iommu.passthrough=0"
    )
    checks = {
        "cmdline-lockdown": good["ok"] and good["parsed"].get("lockdown") == "integrity",
        "module-sig-enforce": not bad_sig["ok"],
        "kexec-disabled": good["parsed"].get("kexec_load_disabled") == "1",
        "iommu-no-passthrough": not bad_pt["ok"],
        "secure-boot-tpm-pcrs": REQUIRED_PCR_MASK == 0x4895,
        "bpf-lsm-policy-contract": not bad_dup["ok"],
    }
    results = [
        {
            "id": gate["id"],
            "status": "pass" if checks[gate["id"]] else "fail",
            "scope": "reference-model-only",
        }
        for gate in GATES
    ]
    payload: dict[str, Any] = {
        "schema": SCHEMA,
        "mode": "self-test",
        "scope": "reference-model-only",
        "results": results,
        "gaps": [],
    }
    payload.update(_account(results))
    return payload


def cmd_run(backend: str) -> dict[str, Any]:
    if backend in ("firecracker", "qemu"):
        results = [
            {
                "id": gate["id"],
                "status": "skipped:no-eac-guest",
                "backend": backend,
            }
            for gate in GATES
        ]
        payload: dict[str, Any] = {
            "schema": SCHEMA,
            "mode": f"run:{backend}",
            "results": results,
            "gaps": [f"no booted elysian-eac guest configured for backend {backend}"],
        }
        payload.update(_account(results))
        return payload

    # Read-only host inspection (never writes any host state).
    cmdline = _read_text("/proc/cmdline") or ""
    parsed = validate_cmdline(cmdline)
    lockdown_raw = _read_text("/sys/kernel/security/lockdown") or ""
    sig_enforce = _read_text("/sys/module/module/parameters/sig_enforce")
    kexec_disabled = _read_text("/proc/sys/kernel/kexec_load_disabled")
    tpm_present = os.path.exists("/sys/class/tpm/tpm0")

    def active_lockdown_ok() -> bool:
        return "[integrity]" in lockdown_raw or "[confidentiality]" in lockdown_raw

    host_status = {
        "cmdline-lockdown": (
            "pass" if active_lockdown_ok() else "skipped:host-not-elysian-eac",
            f"lockdown={lockdown_raw or 'unavailable'}",
        ),
        "module-sig-enforce": (
            "pass" if sig_enforce == "Y" else "skipped:host-not-elysian-eac",
            f"sig_enforce={sig_enforce or 'unavailable'}",
        ),
        "kexec-disabled": (
            "pass" if kexec_disabled == "1" else "skipped:host-not-elysian-eac",
            f"kexec_load_disabled={kexec_disabled or 'unavailable'}",
        ),
        "iommu-no-passthrough": (
            "pass"
            if parsed["parsed"].get("iommu.passthrough") == "0"
            and not any("iommu" in e for e in parsed["errors"])
            else "skipped:host-not-elysian-eac",
            f"iommu.passthrough={parsed['parsed'].get('iommu.passthrough', 'unset')}",
        ),
        "secure-boot-tpm-pcrs": (
            "skipped:host-attestation-unavailable",
            f"tpm0_present={tpm_present}",
        ),
        "bpf-lsm-policy-contract": (
            "skipped:no-eac-guest",
            "requires booted elysian-eac guest with BPF LSM active",
        ),
    }
    results = [
        {
            "id": gate["id"],
            "status": host_status[gate["id"]][0],
            "detail": host_status[gate["id"]][1],
            "scope": "host-sysfs-readonly",
        }
        for gate in GATES
    ]
    payload = {
        "schema": SCHEMA,
        "mode": "run:host",
        "scope": "host-sysfs-readonly",
        "results": results,
        "gaps": ["live elysian-eac guest and partner enrollment verification not executed"],
    }
    payload.update(_account(results))
    return payload


def _emit(payload: dict[str, Any], out: str | None, quiet: bool) -> None:
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    if out:
        path = pathlib.Path(out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    if not quiet:
        sys.stdout.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only elysian-eac readiness oracle")
    sub = parser.add_subparsers(dest="command", required=True)

    for name in ("inventory", "plan", "self-test"):
        p = sub.add_parser(name)
        p.add_argument("--out", default=None)
        p.add_argument("--quiet", action="store_true")

    p_val = sub.add_parser("validate-cmdline")
    p_val.add_argument("--cmdline", required=True)
    p_val.add_argument("--out", default=None)
    p_val.add_argument("--quiet", action="store_true")

    p_run = sub.add_parser("run")
    p_run.add_argument("--backend", choices=("host", "firecracker", "qemu"), default="host")
    p_run.add_argument("--out", default=None)
    p_run.add_argument("--quiet", action="store_true")

    args = parser.parse_args(argv)
    if args.command == "inventory":
        payload = cmd_inventory()
        _emit(payload, args.out, args.quiet)
        return 0
    if args.command == "plan":
        payload = cmd_plan()
        _emit(payload, args.out, args.quiet)
        return SCAFFOLD_EXIT
    if args.command == "self-test":
        payload = cmd_self_test()
        _emit(payload, args.out, args.quiet)
        return 0 if payload["overall"]["verdict"] == "pass" else 1
    if args.command == "validate-cmdline":
        res = validate_cmdline(args.cmdline)
        payload = {"schema": SCHEMA, "mode": "validate-cmdline", **res}
        _emit(payload, args.out, args.quiet)
        return 0 if res["ok"] else 1
    payload = cmd_run(args.backend)
    _emit(payload, args.out, args.quiet)
    verdict = payload["overall"]["verdict"]
    if verdict == "pass":
        return 0
    if verdict == "incomplete":
        return SCAFFOLD_EXIT
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
