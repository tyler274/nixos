#!/usr/bin/env python3
"""Moss Developer MCP Server (`.#curie-moss-dev-mcp`, M7.7c).

Pure Python stdio JSON-RPC 2.0 MCP server exposing fail-closed tools to run/query
`curie-abi-oracle`, `curie-perf-bench`, `curie-qemu-debug`, `curie-zfs-oracle`,
and inspect `--repro-bundle` / `.mosstrace` artifacts with strict path validation
and zero secret leakage.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys
from typing import Any, Sequence

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "curie-moss-dev-mcp"
SERVER_VERSION = "0.1.0"
MAX_ARTIFACT_BYTES = 256 * 1024
MAX_JSONRPC_BYTES = 4 * 1024 * 1024
MOSSTRACE_MAGIC = b"MOSSTRC1"

FORBIDDEN_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".der")
FORBIDDEN_NAMES = ("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", "shadow", "gshadow", ".env")
FORBIDDEN_PREFIXES = ("/var/lib/sbctl", "/etc/shadow", "/etc/gshadow", "/proc")


class ValidationError(ValueError):
    """Raised on fail-closed path or argument validation errors."""


def validate_safe_path(
    raw_path: object,
    *,
    expect_dir: bool = False,
    must_exist: bool = True,
) -> Path:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValidationError("Path must be a non-empty string")
    if "\x00" in raw_path:
        raise ValidationError("Path contains NUL byte")
    p = Path(raw_path)
    if ".." in p.parts:
        raise ValidationError(f"Path traversal ('..') is forbidden: {raw_path!r}")
    resolved = p.resolve()
    s_resolved = str(resolved)
    for pref in FORBIDDEN_PREFIXES:
        if s_resolved == pref or s_resolved.startswith(pref + "/"):
            raise ValidationError(f"Access to protected path is forbidden: {raw_path!r}")
    if ".ssh" in resolved.parts:
        raise ValidationError(f"Access to SSH directory is forbidden: {raw_path!r}")
    if (
        resolved.name in FORBIDDEN_NAMES
        or resolved.name.startswith(".env")
        or resolved.suffix.lower() in FORBIDDEN_SUFFIXES
    ):
        raise ValidationError(f"Access to secret/key material is forbidden: {raw_path!r}")
    if must_exist:
        if expect_dir and not resolved.is_dir():
            raise ValidationError(f"Directory does not exist: {resolved}")
        if not expect_dir and not resolved.is_file():
            raise ValidationError(f"File does not exist: {resolved}")
    return resolved


def _bin_map(env: dict[str, str] | None = None) -> dict[str, str]:
    e = env if env is not None else os.environ
    return {
        "abi_oracle": e.get("CURIE_ABI_ORACLE_BIN", "curie-abi-oracle"),
        "distro_oracle": e.get("CURIE_DISTRO_ORACLE_BIN", "curie-distro-oracle"),
        "perf_bench": e.get("CURIE_PERF_BENCH_BIN", "curie-perf-bench"),
        "qemu_debug": e.get("CURIE_QEMU_DEBUG_BIN", "curie-qemu-debug"),
        "zfs_oracle": e.get("CURIE_ZFS_ORACLE_BIN", "curie-zfs-oracle"),
        "redteam": e.get("CURIE_REDTEAM_BIN", "curie-redteam"),
        "cyrene_readiness": e.get("CURIE_CYRENE_READINESS_BIN", "curie-cyrene-readiness"),
        "diff_fuzz": e.get("CURIE_DIFF_FUZZ_BIN", "curie-diff-fuzz"),
        "chaos_monkey": e.get("CURIE_CHAOS_MONKEY_BIN", "curie-chaos-monkey"),
    }


def _run_tool_cmd(cmd: list[str], timeout_s: float = 120.0) -> dict[str, Any]:
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_s)
    parsed_json: Any = None
    if proc.stdout.strip():
        try:
            parsed_json = json.loads(proc.stdout)
        except json.JSONDecodeError:
            idx = proc.stdout.find("{")
            if idx >= 0:
                try:
                    parsed_json = json.loads(proc.stdout[idx:])
                except json.JSONDecodeError:
                    parsed_json = None
    return {
        "returncode": proc.returncode,
        "command": cmd,
        "json": parsed_json,
        "stdout_tail": proc.stdout.splitlines()[-20:] if parsed_json is None else [],
        "stderr_tail": proc.stderr.splitlines()[-10:],
    }


def tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": "run_abi_oracle",
            "description": "Run curie-abi-oracle (Linux oracle or differential Moss ELF vs Linux + ratchet).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "kernel": {"type": "string", "description": "Optional Moss kernel ELF path"},
                    "capability_sandbox": {"type": "boolean", "default": False},
                    "desktop_runtime": {"type": "boolean", "default": False},
                    "dry_run": {"type": "boolean", "default": False},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "run_distro_matrix",
            "description": "Run curie-distro-oracle --distro-matrix (Linux oracle or differential Moss ELF vs Linux).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "kernel": {"type": "string", "description": "Optional Moss kernel ELF path"},
                    "distro": {
                        "type": "string",
                        "enum": ["all", "debian", "fedora", "bazzite", "cachyos"],
                        "default": "all",
                    },
                    "dry_run": {"type": "boolean", "default": False},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "run_perf_bench",
            "description": "Run curie-perf-bench (Linux oracle or differential Moss vs Linux + perf-ratchet).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "kernel": {"type": "string", "description": "Optional Moss kernel ELF path"},
                    "tolerance": {"type": "number", "minimum": 1.0, "default": 3.0},
                    "archive_always": {"type": "boolean", "default": False},
                    "artifact_dir": {"type": "string", "description": "Optional artifact bundle output directory"},
                    "dry_run": {"type": "boolean", "default": False},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "run_qemu_debug_probe",
            "description": "Run a bounded curie-qemu-debug smoke/oracle probe.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": [
                            "kvm_vmm",
                            "nested_vmm",
                            "moss_zfs_boot",
                            "moss_zfs_rw",
                            "moss_nvme_gpu",
                            "moss_drm_uinput",
                        ],
                    },
                    "kernel": {"type": "string", "description": "Optional Moss kernel ELF path"},
                    "zfs_disk": {"type": "string", "description": "Optional ZFS pool .img path"},
                    "dry_run": {"type": "boolean", "default": False},
                },
                "required": ["mode"],
                "additionalProperties": False,
            },
        },
        {
            "name": "verify_zfs_image",
            "description": "Run curie-zfs-oracle verify-image on one or more ZFS pool images.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "pool_imgs": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                    },
                    "pool_name": {"type": "string"},
                    "dry_run": {"type": "boolean", "default": False},
                },
                "required": ["pool_imgs"],
                "additionalProperties": False,
            },
        },
        {
            "name": "run_zfs_redteam_audit",
            "description": "Run curie-zfs-oracle redteam-audit against a validated moss-zfs binary.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "moss_zfs_bin": {"type": "string", "description": "Path to moss-zfs CLI binary"},
                    "dry_run": {"type": "boolean", "default": False},
                },
                "required": ["moss_zfs_bin"],
                "additionalProperties": False,
            },
        },
        {
            "name": "inspect_repro_bundle",
            "description": "Inspect manifest.json, report.json, and replay.sh from a --repro-bundle directory.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "bundle_dir": {"type": "string"},
                },
                "required": ["bundle_dir"],
                "additionalProperties": False,
            },
        },
        {
            "name": "inspect_mosstrace",
            "description": "Inspect a .mosstrace binary artifact (size, sha256, 40-byte record count).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "trace_path": {"type": "string"},
                },
                "required": ["trace_path"],
                "additionalProperties": False,
            },
        },
        {
            "name": "inspect_perf_report",
            "description": "Inspect a validated perf-report.json produced by curie-perf-bench --archive-always.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "report_path": {"type": "string"},
                },
                "required": ["report_path"],
                "additionalProperties": False,
            },
        },
        {
            "name": "run_redteam_suite",
            "description": "Run curie-redteam exploit-mitigation suite (Linux oracle or differential Moss vs Linux + security-ratchet).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "kernel": {"type": "string", "description": "Optional Moss kernel ELF path"},
                    "repro_bundle": {"type": "string", "description": "Optional repro bundle directory"},
                    "race_torture": {"type": "boolean", "default": False},
                    "archive_always": {"type": "boolean", "default": False},
                    "dry_run": {"type": "boolean", "default": False},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "triage_security_repro",
            "description": "Summarize failed redteam checks, serial panic lines, and --repro-bundle artifacts.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "bundle_dir": {"type": "string"},
                },
                "required": ["bundle_dir"],
                "additionalProperties": False,
            },
        },
        {
            "name": "audit_unsafe_tcb",
            "description": "Run read-only ./scripts/tcb-unsafe-audit.sh inside a validated kernel repository directory.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "repo_dir": {"type": "string"},
                },
                "required": ["repo_dir"],
                "additionalProperties": False,
            },
        },
        {
            "name": "diff_perf_reports",
            "description": "Compare two perf-report JSON files (baseline vs candidate) with tolerance bounds.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "baseline_path": {"type": "string"},
                    "candidate_path": {"type": "string"},
                    "tolerance": {"type": "number", "minimum": 1.0, "default": 3.0},
                },
                "required": ["baseline_path", "candidate_path"],
                "additionalProperties": False,
            },
        },
        {
            "name": "diff_repro_bundles",
            "description": "Compare two validated --repro-bundle directories (newly passing, newly regressing, persistent gaps).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "baseline_dir": {"type": "string"},
                    "candidate_dir": {"type": "string"},
                },
                "required": ["baseline_dir", "candidate_dir"],
                "additionalProperties": False,
            },
        },
        {
            "name": "run_cyrene_readiness",
            "description": "Run curie-cyrene-readiness dashboard (quick, redteam conformance only, or m10_gate).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "kernel": {"type": "string", "description": "Optional Moss kernel ELF path (required for m10_gate)"},
                    "preset": {
                        "type": "string",
                        "enum": ["quick", "redteam", "m10_gate"],
                        "default": "quick",
                    },
                    "markdown_summary": {"type": "string", "description": "Optional path to write Markdown readiness summary"},
                    "dry_run": {"type": "boolean", "default": False},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "run_diff_fuzz",
            "description": "Run curie-diff-fuzz deterministic differential syscall/VFS fuzzer (Linux oracle or Moss vs Linux).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "kernel": {"type": "string", "description": "Optional Moss kernel ELF path"},
                    "zfs": {"type": "boolean", "default": False},
                    "ops": {"type": "integer", "minimum": 1, "maximum": 128, "default": 32},
                    "seed": {"type": "integer", "minimum": 0, "maximum": 4294967295, "default": 1},
                    "dry_run": {"type": "boolean", "default": False},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": "run_chaos_monkey",
            "description": "Run curie-chaos-monkey fault-injection harness (storage, rt-faults, or zfs-raidz).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["storage", "rt-faults", "zfs-raidz"],
                        "default": "storage",
                    },
                    "kernel": {"type": "string", "description": "Optional Moss kernel ELF path"},
                    "seed": {"type": "integer", "minimum": 0, "maximum": 4294967295, "default": 1},
                    "dry_run": {"type": "boolean", "default": False},
                },
                "additionalProperties": False,
            },
        },
    ]


def _check_allowed_keys(arguments: dict[str, Any], allowed: set[str]) -> None:
    unknown = set(arguments.keys()) - allowed
    if unknown:
        raise ValidationError(f"Unknown argument(s): {', '.join(sorted(unknown))}")


def _require_bool(arguments: dict[str, Any], key: str, default: bool = False) -> bool:
    if key not in arguments:
        return default
    val = arguments[key]
    if not isinstance(val, bool):
        raise ValidationError(f"{key} must be a boolean")
    return val


def _require_bounded_int(arguments: dict[str, Any], key: str, default: int, *, min_val: int, max_val: int) -> int:
    if key not in arguments:
        return default
    val = arguments[key]
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValidationError(f"{key} must be an integer")
    if val < min_val or val > max_val:
        raise ValidationError(f"{key} must be between {min_val} and {max_val}")
    return val


def dispatch_tool_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise ValidationError("Tool arguments must be a JSON object")
    bins = _bin_map()

    if name == "run_abi_oracle":
        _check_allowed_keys(arguments, {"kernel", "capability_sandbox", "desktop_runtime", "dry_run"})
        dry_run = _require_bool(arguments, "dry_run", False)
        cap_sandbox = _require_bool(arguments, "capability_sandbox", False)
        desktop_rt = _require_bool(arguments, "desktop_runtime", False)
        if cap_sandbox and desktop_rt:
            raise ValidationError("capability_sandbox and desktop_runtime are mutually exclusive")
        cmd = [bins["abi_oracle"], "--quiet"]
        if cap_sandbox:
            cmd.append("--capability-sandbox")
        elif desktop_rt:
            cmd.append("--desktop-runtime-test")
        if "kernel" in arguments and arguments["kernel"] is not None:
            k = validate_safe_path(arguments["kernel"], must_exist=not dry_run)
            cmd.extend(["--diff", "--kernel", str(k)])
        else:
            cmd.append("--linux-oracle")
        if dry_run:
            cmd.append("--dry-run")
        return _run_tool_cmd(cmd)

    if name == "run_distro_matrix":
        _check_allowed_keys(arguments, {"kernel", "distro", "dry_run"})
        dry_run = _require_bool(arguments, "dry_run", False)
        distro = arguments.get("distro", "all")
        if not isinstance(distro, str) or distro not in ("all", "debian", "fedora", "bazzite", "cachyos"):
            raise ValidationError(f"Unsupported distro: {distro!r}")
        cmd = [bins["distro_oracle"], "--distro-matrix", distro, "--quiet"]
        if "kernel" in arguments and arguments["kernel"] is not None:
            k = validate_safe_path(arguments["kernel"], must_exist=not dry_run)
            cmd.extend(["--diff", "--kernel", str(k)])
        else:
            cmd.append("--linux-oracle")
        if dry_run:
            cmd.append("--dry-run")
        return _run_tool_cmd(cmd)

    if name == "run_perf_bench":
        _check_allowed_keys(arguments, {"kernel", "tolerance", "archive_always", "artifact_dir", "dry_run"})
        dry_run = _require_bool(arguments, "dry_run", False)
        archive_always = _require_bool(arguments, "archive_always", False)
        if "tolerance" in arguments:
            raw_tol = arguments["tolerance"]
            if isinstance(raw_tol, bool) or not isinstance(raw_tol, (int, float)):
                raise ValidationError("tolerance must be a finite number >= 1.0")
            tol = float(raw_tol)
            if not math.isfinite(tol) or tol < 1.0:
                raise ValidationError("tolerance must be a finite number >= 1.0")
        else:
            tol = 3.0
        cmd = [bins["perf_bench"], "--tolerance", str(tol), "--quiet"]
        if "kernel" in arguments and arguments["kernel"] is not None:
            k = validate_safe_path(arguments["kernel"], must_exist=not dry_run)
            cmd.extend(["--diff", "--kernel", str(k)])
        else:
            cmd.append("--linux-oracle")
        if archive_always:
            cmd.append("--archive-always")
        if "artifact_dir" in arguments and arguments["artifact_dir"] is not None:
            adir = validate_safe_path(arguments["artifact_dir"], must_exist=False)
            cmd.extend(["--artifact-dir", str(adir)])
        if dry_run:
            cmd.append("--dry-run")
        return _run_tool_cmd(cmd)

    if name == "run_qemu_debug_probe":
        _check_allowed_keys(arguments, {"mode", "kernel", "zfs_disk", "dry_run"})
        dry_run = _require_bool(arguments, "dry_run", False)
        mode = arguments.get("mode")
        mode_flags = {
            "kvm_vmm": ["--kvm-vmm-test"],
            "nested_vmm": ["--nested-vmm-test"],
            "moss_zfs_boot": ["--moss-zfs-boot-test"],
            "moss_zfs_rw": ["--moss-zfs-boot-test", "--zfs-rw"],
            "moss_nvme_gpu": ["--moss-nvme-gpu-test"],
            "moss_drm_uinput": ["--moss-drm-uinput-test"],
        }
        if mode not in mode_flags:
            raise ValidationError(f"Unsupported mode: {mode!r}")
        cmd = [bins["qemu_debug"], *mode_flags[mode], "--quiet"]
        if "kernel" in arguments and arguments["kernel"] is not None:
            k = validate_safe_path(arguments["kernel"], must_exist=not dry_run)
            cmd.extend(["--kernel", str(k)])
        elif mode in ("moss_zfs_boot", "moss_zfs_rw", "moss_nvme_gpu"):
            raise ValidationError(f"mode={mode} requires kernel")
        if "zfs_disk" in arguments and arguments["zfs_disk"] is not None:
            zd = validate_safe_path(arguments["zfs_disk"], must_exist=not dry_run)
            cmd.extend(["--zfs-disk", str(zd)])
        if dry_run:
            cmd.append("--dry-run")
        return _run_tool_cmd(cmd)

    if name == "verify_zfs_image":
        _check_allowed_keys(arguments, {"pool_imgs", "pool_name", "dry_run"})
        dry_run = _require_bool(arguments, "dry_run", False)
        raw_imgs = arguments.get("pool_imgs")
        if not isinstance(raw_imgs, list) or not raw_imgs:
            raise ValidationError("pool_imgs must be a non-empty list")
        imgs = [str(validate_safe_path(p, must_exist=not dry_run)) for p in raw_imgs]
        cmd = [bins["zfs_oracle"], "verify-image", *imgs]
        if "pool_name" in arguments and arguments["pool_name"]:
            pn = arguments["pool_name"]
            if not isinstance(pn, str) or any(ch.isspace() for ch in pn):
                raise ValidationError("Invalid pool_name")
            cmd.extend(["--pool-name", pn])
        if dry_run:
            cmd.insert(1, "--dry-run")
        return _run_tool_cmd(cmd)

    if name == "run_zfs_redteam_audit":
        _check_allowed_keys(arguments, {"moss_zfs_bin", "dry_run"})
        dry_run = _require_bool(arguments, "dry_run", False)
        mzb = validate_safe_path(arguments.get("moss_zfs_bin"), must_exist=not dry_run)
        cmd = [bins["zfs_oracle"]]
        if dry_run:
            cmd.append("--dry-run")
        cmd.extend(["redteam-audit", "--moss-zfs-bin", str(mzb)])
        return _run_tool_cmd(cmd)

    if name == "inspect_repro_bundle":
        _check_allowed_keys(arguments, {"bundle_dir"})
        bdir = validate_safe_path(arguments.get("bundle_dir"), expect_dir=True, must_exist=True)
        manifest_p = validate_safe_path(str(bdir / "manifest.json"), must_exist=True)
        report_p = validate_safe_path(str(bdir / "report.json"), must_exist=True)
        replay_p = validate_safe_path(str(bdir / "replay.sh"), must_exist=True)
        for p in (manifest_p, report_p, replay_p):
            if not p.is_relative_to(bdir):
                raise ValidationError(f"Bundle file escapes bundle_dir: {p.name}")
            if p.stat().st_size > MAX_ARTIFACT_BYTES:
                raise ValidationError(f"Artifact exceeds {MAX_ARTIFACT_BYTES} bytes: {p.name}")
        return {
            "bundle_dir": str(bdir),
            "manifest": json.loads(manifest_p.read_text(encoding="utf-8")),
            "report": json.loads(report_p.read_text(encoding="utf-8")),
            "replay_sh": replay_p.read_text(encoding="utf-8"),
        }

    if name == "inspect_mosstrace":
        _check_allowed_keys(arguments, {"trace_path"})
        tp = validate_safe_path(arguments.get("trace_path"), must_exist=True)
        sz = tp.stat().st_size
        if sz > 16 * 1024 * 1024:
            raise ValidationError("Trace file exceeds 16 MiB limit")
        data = tp.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        rec_size = 40
        has_magic = data.startswith(MOSSTRACE_MAGIC)
        offset = len(MOSSTRACE_MAGIC) if has_magic else 0
        payload_bytes = sz - offset
        rec_count = payload_bytes // rec_size
        trailing = payload_bytes % rec_size
        kind_names = {
            1: "SchedSwitch",
            2: "DeadlineAdmit",
            3: "PiBoost",
            4: "FaultRecover",
            5: "IrqEnterExit",
            6: "ZioStage",
            7: "BranchCheckpoint",
        }
        event_kinds: dict[str, int] = {}
        for i in range(rec_count):
            kind_byte = data[offset + i * rec_size + 18]
            kname = kind_names.get(kind_byte, "Unknown")
            event_kinds[kname] = event_kinds.get(kname, 0) + 1
        return {
            "trace_path": str(tp),
            "size_bytes": sz,
            "sha256": digest,
            "has_magic": has_magic,
            "record_size_bytes": rec_size,
            "record_count": rec_count,
            "trailing_bytes": trailing,
            "truncated_records": 1 if trailing > 0 else 0,
            "event_kinds": event_kinds,
        }

    if name == "inspect_perf_report":
        _check_allowed_keys(arguments, {"report_path"})
        rp = validate_safe_path(arguments.get("report_path"), must_exist=True)
        if rp.stat().st_size > MAX_ARTIFACT_BYTES:
            raise ValidationError(f"Perf report exceeds {MAX_ARTIFACT_BYTES} bytes: {rp.name}")
        try:
            data = json.loads(rp.read_text(encoding="utf-8"))
        except json.JSONDecodeError as err:
            raise ValidationError(f"Invalid JSON in perf report: {err}") from err
        if not isinstance(data, dict):
            raise ValidationError("perf-report.json must be a JSON object")
        ratchet = data.get("ratchet")
        if ratchet is not None and not isinstance(ratchet, dict):
            raise ValidationError("perf-report.json ratchet field must be an object")
        return {
            "report_path": str(rp),
            "passed": bool(data.get("passed", True)),
            "has_linux": "linux" in data,
            "has_moss": "moss" in data,
            "ratchet_passed": ratchet.get("passed") if isinstance(ratchet, dict) else None,
            "regressions": (ratchet.get("regressions") or []) if isinstance(ratchet, dict) else [],
            "report": data,
        }

    if name == "run_redteam_suite":
        _check_allowed_keys(arguments, {"kernel", "repro_bundle", "race_torture", "archive_always", "dry_run"})
        dry_run = _require_bool(arguments, "dry_run", False)
        archive_always = _require_bool(arguments, "archive_always", False)
        race_torture = _require_bool(arguments, "race_torture", False)
        cmd = [bins["redteam"], "--quiet"]
        if race_torture:
            cmd.append("--race-torture")
        if "kernel" in arguments and arguments["kernel"] is not None:
            k = validate_safe_path(arguments["kernel"], must_exist=not dry_run)
            cmd.extend(["--diff", "--kernel", str(k)])
        else:
            cmd.append("--linux-oracle")
        if "repro_bundle" in arguments and arguments["repro_bundle"] is not None:
            rb = validate_safe_path(arguments["repro_bundle"], must_exist=False)
            cmd.extend(["--repro-bundle", str(rb)])
        if archive_always:
            cmd.append("--archive-always")
        if dry_run:
            cmd.append("--dry-run")
        return _run_tool_cmd(cmd)

    if name == "triage_security_repro":
        _check_allowed_keys(arguments, {"bundle_dir"})
        bdir = validate_safe_path(arguments.get("bundle_dir"), expect_dir=True, must_exist=True)
        manifest_p = validate_safe_path(str(bdir / "manifest.json"), must_exist=True)
        report_p = validate_safe_path(str(bdir / "report.json"), must_exist=True)
        artifacts = ["manifest.json", "report.json"]
        for p in (manifest_p, report_p):
            if not p.is_relative_to(bdir):
                raise ValidationError(f"Bundle file escapes bundle_dir: {p.name}")
            if p.stat().st_size > MAX_ARTIFACT_BYTES:
                raise ValidationError(f"Artifact exceeds {MAX_ARTIFACT_BYTES} bytes: {p.name}")
        manifest = json.loads(manifest_p.read_text(encoding="utf-8"))
        report = json.loads(report_p.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or not isinstance(report, dict):
            raise ValidationError("manifest.json and report.json must be JSON objects")
        if (bdir / "replay.sh").exists():
            replay_p = validate_safe_path(str(bdir / "replay.sh"), must_exist=True)
            if not replay_p.is_relative_to(bdir):
                raise ValidationError("Bundle file escapes bundle_dir: replay.sh")
            artifacts.append("replay.sh")
        panic_lines: list[str] = []
        if (bdir / "serial.log").exists():
            ser_p = validate_safe_path(str(bdir / "serial.log"), must_exist=True)
            if not ser_p.is_relative_to(bdir):
                raise ValidationError("Bundle file escapes bundle_dir: serial.log")
            if ser_p.stat().st_size > 1024 * 1024:
                raise ValidationError("serial.log exceeds 1 MiB limit")
            artifacts.append("serial.log")
            for line in ser_p.read_text(encoding="utf-8", errors="replace").splitlines():
                low = line.lower()
                if any(tok in low for tok in ("panic", "bug:", "oops:", "kasan", "curie_fc_exit=")):
                    panic_lines.append(line)
                    if len(panic_lines) >= 20:
                        break
        failed_checks: list[dict[str, Any]] = []
        for target_key in ("moss", "linux"):
            t_rep = report.get(target_key)
            if isinstance(t_rep, dict):
                for c in t_rep.get("cases") or []:
                    if isinstance(c, dict) and c.get("status") == "fail":
                        failed_checks.append({"target": target_key, "name": c.get("name"), "detail": c.get("detail")})
        return {
            "bundle_dir": str(bdir),
            "tool": manifest.get("tool"),
            "mode": manifest.get("mode"),
            "passed": bool(report.get("passed", False)),
            "error": report.get("error"),
            "failed_checks": failed_checks,
            "panic_lines": panic_lines,
            "artifacts": artifacts,
        }

    if name == "audit_unsafe_tcb":
        _check_allowed_keys(arguments, {"repo_dir"})
        rdir = validate_safe_path(arguments.get("repo_dir"), expect_dir=True, must_exist=True)
        script_p = validate_safe_path(str(rdir / "scripts" / "tcb-unsafe-audit.sh"), must_exist=True)
        if not script_p.is_relative_to(rdir):
            raise ValidationError("Audit script escapes repo_dir")
        proc = subprocess.run(["bash", str(script_p)], cwd=str(rdir), capture_output=True, text=True, timeout=30.0)
        return {
            "repo_dir": str(rdir),
            "returncode": proc.returncode,
            "passed": proc.returncode == 0,
            "stdout_tail": proc.stdout.splitlines()[-25:],
            "stderr_tail": proc.stderr.splitlines()[-10:],
        }

    if name == "diff_perf_reports":
        _check_allowed_keys(arguments, {"baseline_path", "candidate_path", "tolerance"})
        bp = validate_safe_path(arguments.get("baseline_path"), must_exist=True)
        cp = validate_safe_path(arguments.get("candidate_path"), must_exist=True)
        for p in (bp, cp):
            if p.stat().st_size > MAX_ARTIFACT_BYTES:
                raise ValidationError(f"Perf report exceeds {MAX_ARTIFACT_BYTES} bytes: {p.name}")
        if "tolerance" in arguments:
            raw_tol = arguments["tolerance"]
            if isinstance(raw_tol, bool) or not isinstance(raw_tol, (int, float)):
                raise ValidationError("tolerance must be a finite number >= 1.0")
            tol = float(raw_tol)
            if not math.isfinite(tol) or tol < 1.0:
                raise ValidationError("tolerance must be a finite number >= 1.0")
        else:
            tol = 3.0
        try:
            bdata = json.loads(bp.read_text(encoding="utf-8"))
            cdata = json.loads(cp.read_text(encoding="utf-8"))
        except json.JSONDecodeError as err:
            raise ValidationError(f"Invalid JSON in perf report: {err}") from err
        if not isinstance(bdata, dict) or not isinstance(cdata, dict):
            raise ValidationError("Both perf reports must be JSON objects")
        return _run_tool_cmd([bins["perf_bench"], "--diff-reports", str(bp), str(cp), "--tolerance", str(tol)])

    if name == "diff_repro_bundles":
        _check_allowed_keys(arguments, {"baseline_dir", "candidate_dir"})
        bdir = validate_safe_path(arguments.get("baseline_dir"), expect_dir=True, must_exist=True)
        cdir = validate_safe_path(arguments.get("candidate_dir"), expect_dir=True, must_exist=True)

        def _load_cases(rdir: Path) -> tuple[bool, dict[str, str]]:
            rp = validate_safe_path(str(rdir / "report.json"), must_exist=True)
            if not rp.is_relative_to(rdir):
                raise ValidationError(f"Bundle report.json escapes {rdir}")
            if rp.stat().st_size > MAX_ARTIFACT_BYTES:
                raise ValidationError(f"report.json exceeds {MAX_ARTIFACT_BYTES} bytes")
            try:
                rep = json.loads(rp.read_text(encoding="utf-8"))
            except json.JSONDecodeError as err:
                raise ValidationError(f"Invalid JSON in report.json: {err}") from err
            if not isinstance(rep, dict):
                raise ValidationError("report.json must be a JSON object")
            target_obj = rep.get("moss") if isinstance(rep.get("moss"), dict) else rep.get("linux")
            cases: dict[str, str] = {}
            if isinstance(target_obj, dict):
                for c in target_obj.get("cases") or []:
                    if isinstance(c, dict) and isinstance(c.get("name"), str) and isinstance(c.get("status"), str):
                        cases[c["name"]] = c["status"]
            return bool(rep.get("passed", False)), cases

        b_passed, b_cases = _load_cases(bdir)
        c_passed, c_cases = _load_cases(cdir)
        newly_passing: list[str] = []
        newly_regressing: list[str] = []
        persistent_gaps: list[str] = []
        for cname in sorted(set(b_cases.keys()) | set(c_cases.keys())):
            bs = b_cases.get(cname, "missing")
            cs = c_cases.get(cname, "missing")
            if bs != "pass" and cs == "pass":
                newly_passing.append(cname)
            elif bs == "pass" and cs not in ("pass", "skip"):
                newly_regressing.append(cname)
            elif bs not in ("pass", "skip") and cs not in ("pass", "skip"):
                persistent_gaps.append(cname)
        return {
            "baseline_dir": str(bdir),
            "candidate_dir": str(cdir),
            "baseline_passed": b_passed,
            "candidate_passed": c_passed,
            "newly_passing": newly_passing,
            "newly_regressing": newly_regressing,
            "persistent_gaps": persistent_gaps,
        }

    if name == "run_cyrene_readiness":
        _check_allowed_keys(arguments, {"kernel", "preset", "markdown_summary", "dry_run"})
        dry_run = _require_bool(arguments, "dry_run", False)
        preset = arguments.get("preset", "quick")
        if not isinstance(preset, str) or preset not in ("quick", "redteam", "m10_gate"):
            raise ValidationError(f"Unsupported preset: {preset!r}")
        cmd = [bins["cyrene_readiness"], "--quiet"]
        if preset == "m10_gate":
            cmd.append("--cyrene-m10-gate")
        elif preset == "redteam":
            cmd.extend(["--skip-abi", "--skip-cap", "--skip-distro", "--skip-rt", "--include-redteam"])
        if "kernel" in arguments and arguments["kernel"] is not None:
            k = validate_safe_path(arguments["kernel"], must_exist=not dry_run)
            cmd.extend(["--kernel", str(k)])
        elif preset == "m10_gate":
            raise ValidationError("preset='m10_gate' requires kernel")
        if "markdown_summary" in arguments and arguments["markdown_summary"] is not None:
            md_p = validate_safe_path(arguments["markdown_summary"], must_exist=False)
            cmd.extend(["--markdown-summary", str(md_p)])
        if dry_run:
            cmd.append("--dry-run")
        return _run_tool_cmd(cmd)

    if name == "run_diff_fuzz":
        _check_allowed_keys(arguments, {"kernel", "zfs", "ops", "seed", "dry_run"})
        dry_run = _require_bool(arguments, "dry_run", False)
        zfs = _require_bool(arguments, "zfs", False)
        ops = _require_bounded_int(arguments, "ops", 32, min_val=1, max_val=128)
        seed = _require_bounded_int(arguments, "seed", 1, min_val=0, max_val=4294967295)
        cmd = [bins["diff_fuzz"], "--seed", str(seed), "--ops", str(ops), "--quiet"]
        if zfs:
            cmd.append("--zfs")
        if "kernel" in arguments and arguments["kernel"] is not None:
            k = validate_safe_path(arguments["kernel"], must_exist=not dry_run)
            cmd.extend(["--kernel", str(k), "--diff"])
        else:
            cmd.append("--linux-oracle")
        if dry_run:
            cmd.append("--dry-run")
        return _run_tool_cmd(cmd)

    if name == "run_chaos_monkey":
        _check_allowed_keys(arguments, {"mode", "kernel", "seed", "dry_run"})
        dry_run = _require_bool(arguments, "dry_run", False)
        mode = arguments.get("mode", "storage")
        if not isinstance(mode, str) or mode not in ("storage", "rt-faults", "zfs-raidz"):
            raise ValidationError(f"Unsupported mode: {mode!r}")
        seed = _require_bounded_int(arguments, "seed", 1, min_val=0, max_val=4294967295)
        cmd = [bins["chaos_monkey"], "--mode", mode, "--seed", str(seed), "--quiet"]
        if "kernel" in arguments and arguments["kernel"] is not None:
            k = validate_safe_path(arguments["kernel"], must_exist=not dry_run)
            cmd.extend(["--kernel", str(k)])
        if dry_run:
            cmd.append("--dry-run")
        return _run_tool_cmd(cmd)

    raise ValidationError(f"Unknown tool: {name!r}")


def handle_jsonrpc_request(req: Any) -> dict[str, Any] | None:
    if not isinstance(req, dict):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request: expected JSON object"},
        }
    req_id = req.get("id")
    method = req.get("method")
    if not isinstance(method, str):
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32600, "message": "Invalid Request: missing method"},
        }
    raw_params = req.get("params")
    if raw_params is None:
        params: dict[str, Any] = {}
    elif isinstance(raw_params, dict):
        params = raw_params
    else:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32602, "message": "Invalid params: expected JSON object"},
        }

    if method == "notifications/initialized":
        return None
    if req_id is None and isinstance(method, str) and method.startswith("notifications/"):
        return None

    def ok_resp(result: Any) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def err_resp(code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    if method == "initialize":
        return ok_resp(
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            }
        )
    if method == "ping":
        return ok_resp({})
    if method == "tools/list":
        return ok_resp({"tools": tool_definitions()})
    if method == "tools/call":
        tool_name = params.get("name")
        raw_tool_args = params.get("arguments")
        if raw_tool_args is None:
            tool_args: dict[str, Any] = {}
        elif isinstance(raw_tool_args, dict):
            tool_args = raw_tool_args
        else:
            return err_resp(-32602, "Invalid params: arguments must be a JSON object")
        if not isinstance(tool_name, str):
            return err_resp(-32602, "Missing tool name")
        try:
            res = dispatch_tool_call(tool_name, tool_args)
            return ok_resp(
                {
                    "content": [{"type": "text", "text": json.dumps(res, indent=2)}],
                    "isError": False,
                }
            )
        except ValidationError as err:
            return ok_resp(
                {
                    "content": [{"type": "text", "text": f"ValidationError: {err}"}],
                    "isError": True,
                }
            )
        except Exception as err:  # noqa: BLE001
            return ok_resp(
                {
                    "content": [{"type": "text", "text": f"ExecutionError: {err}"}],
                    "isError": True,
                }
            )
    return err_resp(-32601, f"Method not found: {method!r}")


def _read_message(stream: Any) -> tuple[dict[str, Any] | None, bool]:
    """Read either newline-delimited JSON or Content-Length framed JSON-RPC.

    Returns `(message, framed)` where `framed` indicates Content-Length framing.
    """
    while True:
        line = stream.readline()
        if not line:
            return None, False
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            if length < 0 or length > MAX_JSONRPC_BYTES:
                raise ValueError(f"Invalid Content-Length: {length}")
            while True:
                hdr = stream.readline()
                if not hdr or hdr.strip() == b"":
                    break
            body = stream.read(length)
            if body is None or len(body) != length:
                raise ValueError(f"Truncated Content-Length body: expected {length} bytes")
            return json.loads(body.decode("utf-8")), True
        return json.loads(stripped.decode("utf-8")), False


def _write_message(stream: Any, payload: dict[str, Any], framed: bool) -> None:
    encoded = json.dumps(payload).encode("utf-8")
    if framed:
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stream.write(header + encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()


def serve_stdio() -> int:
    in_stream = sys.stdin.buffer
    out_stream = sys.stdout.buffer
    while True:
        try:
            msg, framed = _read_message(in_stream)
        except (ValueError, json.JSONDecodeError) as err:
            _write_message(
                out_stream,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {err}"}},
                False,
            )
            continue
        if msg is None:
            return 0
        resp = handle_jsonrpc_request(msg)
        if resp is not None:
            _write_message(out_stream, resp, framed)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="curie-moss-dev-mcp", description=__doc__)
    ap.add_argument("--list-tools", action="store_true", help="Print MCP tool definitions as JSON and exit 0")
    args = ap.parse_args(argv)
    if args.list_tools:
        print(json.dumps({"tools": tool_definitions()}, indent=2))
        return 0
    return serve_stdio()


if __name__ == "__main__":
    raise SystemExit(main())
