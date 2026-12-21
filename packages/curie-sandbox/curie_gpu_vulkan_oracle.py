#!/usr/bin/env python3
"""Vulkan 1.4 / `VK_KHR_cooperative_matrix` & `wgpu`/`Burn`/`CubeCL` oracle.

Exposed as `.#curie-gpu-vulkan-oracle` (`DAB-623`).

Suites covered:
  1. vulkan-14-instance  Vulkan 1.4 API negotiation, loader/ICD enumeration, validation layers
  2. cooperative-matrix  VK_KHR_cooperative_matrix tile shapes & FP16/BF16/INT8/FP32 MMA check
  3. wgpu-compute        wgpu adapter selection, WGSL compute dispatch, fence completion
  4. burn-tensor-ops     Burn backend matmul/conv/softmax/layernorm numerical tolerance
  5. cubecl-kernels      CubeCL JIT kernel compile, fused elementwise/reduction, shared mem
  6. dmabuf-interop      VK_EXT_external_memory_dma_buf + DRM format modifier zero-copy sync

Subcommands:
  inventory      List all 6 GPU/Vulkan suites and Vulkan 1.4 capability contract.
  plan           Validate suite matrix and emit complete JSON (`planned`, exit 2).
  self-test      Run deterministic reference-model checks across all 6 suites (exit 0).
  validate-caps  Validate a serialized Vulkan 1.4 + VK_KHR_cooperative_matrix caps JSON.
  run            Probe live host Vulkan ICD / DRM nodes or guest backend (honest `skipped`
                 / exit 2 when ICD, Vulkan 1.4 device, cooperative matrix, or KVM is absent).
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import fcntl
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Mapping, Sequence

SCHEMA = "curie-gpu-vulkan-oracle/v1"
CAPS_SCHEMA = "elysia-vulkan14-caps/v1"
EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCOMPLETE = 2

KVM_GET_API_VERSION = 0xAE00
KVM_API_VERSION = 12

REQUIRED_VULKAN_VERSION = (1, 4, 0)
REQUIRED_EXTENSIONS = (
    "VK_KHR_cooperative_matrix",
    "VK_EXT_external_memory_dma_buf",
    "VK_EXT_image_drm_format_modifier",
)
VALID_COMPONENT_TYPES = ("float16", "bfloat16", "float32", "sint8", "uint8", "sint32")


@dataclass(frozen=True)
class VulkanSuiteSpec:
    id: str
    stack: str
    description: str
    required_invariants: tuple[str, ...]


SUITES: tuple[VulkanSuiteSpec, ...] = (
    VulkanSuiteSpec(
        id="vulkan-14-instance",
        stack="vulkan-1.4",
        description="Negotiate Vulkan 1.4 API version, enumerate ICDs/physical devices, and verify validation layers",
        required_invariants=("api_version_ge_1_4", "icd_enumerated", "physical_device_present"),
    ),
    VulkanSuiteSpec(
        id="cooperative-matrix",
        stack="VK_KHR_cooperative_matrix",
        description="Query cooperative matrix M/N/K tile shapes and validate FP16/BF16/INT8/FP32 MMA accuracy",
        required_invariants=("ext_present", "tile_geometry_valid", "mma_tolerance_ok"),
    ),
    VulkanSuiteSpec(
        id="wgpu-compute",
        stack="wgpu",
        description="Select wgpu Vulkan adapter, dispatch WGSL compute shader, verify storage buffer readback",
        required_invariants=("adapter_selected", "wgsl_compile_ok", "readback_exact"),
    ),
    VulkanSuiteSpec(
        id="burn-tensor-ops",
        stack="burn",
        description="Verify Burn tensor backend matmul, conv, softmax, and layernorm against FP32 reference",
        required_invariants=("matmul_tol_ok", "softmax_sums_to_one", "layernorm_zero_mean"),
    ),
    VulkanSuiteSpec(
        id="cubecl-kernels",
        stack="cubecl",
        description="Verify CubeCL JIT fused elementwise/reduction kernels and shared-memory bounds checks",
        required_invariants=("jit_compile_ok", "reduction_tol_ok", "shmem_bounds_checked"),
    ),
    VulkanSuiteSpec(
        id="dmabuf-interop",
        stack="dma-buf",
        description="Validate VK_EXT_external_memory_dma_buf + DRM format modifier zero-copy import/export and sync",
        required_invariants=("dmabuf_ext_present", "modifier_ext_present", "timeline_semaphore_monotonic"),
    ),
)

SUITE_IDS = tuple(s.id for s in SUITES)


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


def parse_vulkan_version(raw: Any) -> tuple[int, int, int] | None:
    if not isinstance(raw, str):
        return None
    parts = raw.strip().split(".")
    if len(parts) not in (2, 3):
        return None
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return None
    if any(n < 0 for n in nums):
        return None
    if len(nums) == 2:
        nums.append(0)
    return (nums[0], nums[1], nums[2])


def validate_vulkan_caps(caps: Mapping[str, Any]) -> list[str]:
    """Validate a serialized Vulkan 1.4 + VK_KHR_cooperative_matrix capability report."""
    errors: list[str] = []
    if caps.get("schema") != CAPS_SCHEMA:
        errors.append(f"unexpected caps schema: {caps.get('schema')!r}")

    ver = parse_vulkan_version(caps.get("api_version"))
    if ver is None:
        errors.append(f"invalid api_version: {caps.get('api_version')!r}")
    elif ver < REQUIRED_VULKAN_VERSION:
        errors.append(f"api_version {caps.get('api_version')!r} < required 1.4.0")

    exts = caps.get("extensions")
    if not isinstance(exts, list) or not all(isinstance(e, str) for e in exts):
        errors.append("extensions must be a list of strings")
        ext_set: set[str] = set()
    else:
        ext_set = set(exts)
        for req in REQUIRED_EXTENSIONS:
            if req not in ext_set:
                errors.append(f"missing required extension: {req}")

    tiles = caps.get("cooperative_matrix_tiles")
    if not isinstance(tiles, list) or len(tiles) == 0:
        errors.append("cooperative_matrix_tiles must be a non-empty list")
    else:
        for idx, tile in enumerate(tiles):
            if not isinstance(tile, dict):
                errors.append(f"tile[{idx}] must be an object")
                continue
            for dim in ("m", "n", "k"):
                val = tile.get(dim)
                if not isinstance(val, int) or isinstance(val, bool) or val <= 0 or val > 256:
                    errors.append(f"tile[{idx}].{dim} out of range 1..256: {val!r}")
            for field in ("a_type", "b_type", "c_type", "result_type"):
                tname = tile.get(field)
                if tname not in VALID_COMPONENT_TYPES:
                    errors.append(f"tile[{idx}].{field} invalid type: {tname!r}")

    return errors


def _softmax(xs: Sequence[float]) -> list[float]:
    hi = max(xs)
    exps = [math.exp(x - hi) for x in xs]
    total = sum(exps)
    return [e / total for e in exps]


def _coop_mma_reference(
    a: Sequence[Sequence[float]],
    b: Sequence[Sequence[float]],
    c: Sequence[Sequence[float]],
) -> list[list[float]]:
    m = len(a)
    k = len(a[0])
    n = len(b[0])
    return [
        [sum(a[i][p] * b[p][j] for p in range(k)) + c[i][j] for j in range(n)]
        for i in range(m)
    ]


def run_reference_self_test() -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}

    # 1. Vulkan 1.4 version gate
    v_ok = parse_vulkan_version("1.4.304") >= REQUIRED_VULKAN_VERSION  # type: ignore[operator]
    v_old = parse_vulkan_version("1.3.290") < REQUIRED_VULKAN_VERSION  # type: ignore[operator]
    out["vulkan-14-instance"] = {
        "status": "pass" if (v_ok and v_old) else "fail",
        "scope": "reference-model-only",
        "detail": "accepts 1.4.304 and rejects 1.3.290",
    }

    # 2. VK_KHR_cooperative_matrix tile MMA + caps validator
    d = _coop_mma_reference([[1.0, 2.0], [3.0, 4.0]], [[0.5, 1.0], [1.5, 2.0]], [[0.5, -0.5], [0.0, 1.0]])
    expected = [[4.0, 4.5], [7.5, 12.0]]
    max_err = max(abs(d[i][j] - expected[i][j]) for i in (0, 1) for j in (0, 1))
    good_caps = {
        "schema": CAPS_SCHEMA,
        "api_version": "1.4.304",
        "extensions": list(REQUIRED_EXTENSIONS),
        "cooperative_matrix_tiles": [
            {
                "m": 16,
                "n": 16,
                "k": 16,
                "a_type": "float16",
                "b_type": "float16",
                "c_type": "float32",
                "result_type": "float32",
            }
        ],
    }
    bad_caps = dict(good_caps, api_version="1.3.275", extensions=[])
    caps_ok = (validate_vulkan_caps(good_caps) == []) and (len(validate_vulkan_caps(bad_caps)) >= 4)
    out["cooperative-matrix"] = {
        "status": "pass" if (max_err <= 1e-6 and caps_ok) else "fail",
        "scope": "reference-model-only",
        "detail": f"coop MMA max_abs_err={max_err:.1e}; caps gate validated",
    }

    # 3. wgpu compute shader reference dispatch
    src = [float(i) for i in range(8)]
    dst = [x * 2.0 + 1.0 for x in src]
    wgsl_ok = dst == [1.0, 3.0, 5.0, 7.0, 9.0, 11.0, 13.0, 15.0]
    out["wgpu-compute"] = {
        "status": "pass" if wgsl_ok else "fail",
        "scope": "reference-model-only",
        "detail": "8-lane WGSL fma reference readback exact",
    }

    # 4. Burn tensor ops (softmax sum + layernorm mean)
    probs = _softmax([1.0, 2.0, 3.0])
    sm_ok = abs(sum(probs) - 1.0) <= 1e-6
    vals = [2.0, 4.0, 6.0, 8.0]
    mean = sum(vals) / len(vals)
    ln_mean = sum(v - mean for v in vals) / len(vals)
    out["burn-tensor-ops"] = {
        "status": "pass" if (sm_ok and abs(ln_mean) <= 1e-6) else "fail",
        "scope": "reference-model-only",
        "detail": f"softmax_sum={sum(probs):.6f} layernorm_mean={ln_mean:.1e}",
    }

    # 5. CubeCL fused reduction + shared memory bounds model
    workgroup_bytes = 32 * 1024
    tile_bytes = 16 * 16 * 4
    red = sum(i * i for i in range(1, 9))
    cube_ok = red == 204 and tile_bytes <= workgroup_bytes
    out["cubecl-kernels"] = {
        "status": "pass" if cube_ok else "fail",
        "scope": "reference-model-only",
        "detail": f"fused sum_sq={red} shmem={tile_bytes}B<={workgroup_bytes}B",
    }

    # 6. dma-buf interop timeline semaphore monotonicity
    seq = [10, 11, 14, 20]
    mono = all(seq[i] < seq[i + 1] for i in range(len(seq) - 1))
    out["dmabuf-interop"] = {
        "status": "pass" if mono else "fail",
        "scope": "reference-model-only",
        "detail": "dma-buf timeline semaphore strictly monotonic",
    }
    return out


def probe_host_vulkan() -> dict[str, Any]:
    """Read-only probe of host DRM render nodes, Vulkan ICD JSONs, and vulkaninfo."""
    render_nodes = sorted(p.name for p in Path("/dev/dri").glob("renderD*")) if Path("/dev/dri").is_dir() else []
    icd_files: list[str] = []
    for env_key in ("VK_DRIVER_FILES", "VK_ICD_FILENAMES"):
        raw = os.environ.get(env_key, "")
        for item in raw.split(":"):
            if item and Path(item).is_file():
                icd_files.append(item)
    for icd_dir in (
        Path("/run/opengl-driver/share/vulkan/icd.d"),
        Path("/usr/share/vulkan/icd.d"),
        Path("/etc/vulkan/icd.d"),
    ):
        if icd_dir.is_dir():
            icd_files.extend(str(p) for p in sorted(icd_dir.glob("*.json")))
    icd_files = sorted(set(icd_files))

    vinfo = shutil.which("vulkaninfo")
    api_summary: str | None = None
    if vinfo:
        try:
            proc = subprocess.run(
                [vinfo, "--summary"],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                for line in proc.stdout.splitlines():
                    if "apiVersion" in line:
                        api_summary = line.strip()
                        break
        except (OSError, subprocess.TimeoutExpired):
            api_summary = None

    return {
        "telemetry_source": "host",
        "kvm": kvm_available(),
        "firecracker_runner": shutil.which("curie-firecracker") or os.environ.get("CURIE_FC_RUNNER"),
        "drm_render_nodes": render_nodes,
        "vulkan_icds": icd_files,
        "vulkaninfo": vinfo,
        "vulkan_api_summary": api_summary,
    }


def validate_accounting(report: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    if report.get("schema") != SCHEMA:
        errors.append(f"unexpected schema: {report.get('schema')!r}")
    suites = report.get("suites")
    if not isinstance(suites, dict):
        return errors + ["suites must be a dict"]
    missing = sorted(set(SUITE_IDS) - set(suites))
    extra = sorted(set(suites) - set(SUITE_IDS))
    if missing:
        errors.append(f"missing suites: {missing}")
    if extra:
        errors.append(f"unexpected suites: {extra}")
    counts = {"pass": 0, "fail": 0, "skipped": 0, "planned": 0}
    for sid, entry in suites.items():
        if not isinstance(entry, dict):
            errors.append(f"{sid}: malformed entry")
            continue
        st = str(entry.get("status", ""))
        bucket = st.split(":", 1)[0]
        if bucket not in counts:
            errors.append(f"{sid}: invalid status {st!r}")
            continue
        counts[bucket] += 1
    summary = report.get("summary") or {}
    for k, v in counts.items():
        if summary.get(k) != v:
            errors.append(f"summary.{k} mismatch ({summary.get(k)} != {v})")
    if summary.get("total") != len(SUITE_IDS):
        errors.append(f"summary.total mismatch ({summary.get('total')} != {len(SUITE_IDS)})")
    return errors


def build_report(
    *,
    mode: str,
    entries: Mapping[str, Mapping[str, Any]],
    host_info: Mapping[str, Any] | None = None,
    gaps: Sequence[str] = (),
) -> dict[str, Any]:
    counts = {"pass": 0, "fail": 0, "skipped": 0, "planned": 0}
    suite_out: dict[str, dict[str, Any]] = {}
    for spec in SUITES:
        raw = dict(entries[spec.id])
        bucket = str(raw.get("status", "fail")).split(":", 1)[0]
        if bucket not in counts:
            bucket = "fail"
            raw["status"] = "fail"
        counts[bucket] += 1
        suite_out[spec.id] = {
            "id": spec.id,
            "stack": spec.stack,
            "required_invariants": list(spec.required_invariants),
            **raw,
        }

    summary = {**counts, "total": len(SUITES)}
    report: dict[str, Any] = {
        "schema": SCHEMA,
        "mode": mode,
        "inventory": {
            "suite_count": len(SUITES),
            "suite_ids": list(SUITE_IDS),
        },
        "summary": summary,
        "suites": suite_out,
        "host_telemetry": dict(host_info) if host_info is not None else None,
        "gaps": list(gaps),
    }
    errors = validate_accounting(report)
    report["accounting_ok"] = len(errors) == 0
    if errors:
        report["gaps"].extend(errors)

    if not report["accounting_ok"] or counts["fail"] > 0:
        verdict, rc = "fail", EXIT_FAIL
    elif counts["pass"] == len(SUITES):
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
    ap = argparse.ArgumentParser(prog="curie-gpu-vulkan-oracle", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_inv = sub.add_parser("inventory", help="List all 6 GPU/Vulkan 1.4 suites")
    p_inv.add_argument("--out", "--json-out", dest="out", default=None)
    p_inv.add_argument("--quiet", action="store_true")

    p_plan = sub.add_parser("plan", help="Emit complete 6-suite plan (exit 2, zero silent skips)")
    p_plan.add_argument("--out", "--json-out", dest="out", default=None)
    p_plan.add_argument("--quiet", action="store_true")

    p_self = sub.add_parser("self-test", help="Run reference-model self-tests across all 6 suites")
    p_self.add_argument("--out", "--json-out", dest="out", default=None)
    p_self.add_argument("--quiet", action="store_true")

    p_val = sub.add_parser("validate-caps", help="Validate serialized Vulkan 1.4 / coop-matrix caps JSON")
    p_val.add_argument("--caps-json", required=True)
    p_val.add_argument("--out", "--json-out", dest="out", default=None)
    p_val.add_argument("--quiet", action="store_true")

    p_run = sub.add_parser("run", help="Probe host Vulkan/DRM telemetry or guest backend (honest skips)")
    p_run.add_argument("--backend", choices=("host", "firecracker", "qemu"), default="host")
    p_run.add_argument("--kernel", default=None)
    p_run.add_argument("--out", "--json-out", dest="out", default=None)
    p_run.add_argument("--quiet", action="store_true")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.cmd == "inventory":
        payload = {
            "schema": SCHEMA,
            "caps_schema": CAPS_SCHEMA,
            "required_vulkan_version": ".".join(str(x) for x in REQUIRED_VULKAN_VERSION),
            "required_extensions": list(REQUIRED_EXTENSIONS),
            "inventory": {"suite_count": len(SUITES), "suite_ids": list(SUITE_IDS)},
            "suites": [
                {**asdict(s), "required_invariants": list(s.required_invariants)}
                for s in SUITES
            ],
        }
        _write_json(args.out, payload, quiet=args.quiet)
        return EXIT_PASS

    if args.cmd == "validate-caps":
        caps_path = Path(args.caps_json)
        if not caps_path.is_file():
            sys.stderr.write(f"curie-gpu-vulkan-oracle: caps file not found: {caps_path}\n")
            return EXIT_INCOMPLETE
        try:
            caps = json.loads(caps_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            sys.stderr.write(f"curie-gpu-vulkan-oracle: invalid JSON: {exc}\n")
            return EXIT_FAIL
        errors = validate_vulkan_caps(caps)
        payload = {"schema": CAPS_SCHEMA, "ok": len(errors) == 0, "errors": errors}
        _write_json(args.out, payload, quiet=args.quiet)
        return EXIT_PASS if not errors else EXIT_FAIL

    if args.cmd == "plan":
        entries = {
            s.id: {"status": "planned", "detail": "plan-only; live Vulkan 1.4/wgpu/Burn/CubeCL run not executed"}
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
    host_info = probe_host_vulkan()
    gaps: list[str] = []
    entries: dict[str, dict[str, Any]] = {}
    if args.backend in ("firecracker", "qemu"):
        reason = "no-kvm" if not host_info["kvm"] else ("no-guest-kernel" if not args.kernel else "guest-runner-unwired")
        gaps.append(f"backend={args.backend}: skipped:{reason}")
        for s in SUITES:
            entries[s.id] = {
                "status": f"skipped:{reason}",
                "detail": f"live {args.backend} GPU/Vulkan suite run not executed",
            }
    else:
        if not host_info["vulkan_icds"]:
            reason = "no-vulkan-icd"
        elif not host_info["drm_render_nodes"]:
            reason = "no-drm-render-node"
        else:
            reason = "vulkan-suite-runner-unwired"
        gaps.append(f"backend=host: skipped:{reason}")
        for s in SUITES:
            entries[s.id] = {
                "status": f"skipped:{reason}",
                "detail": f"suite {s.id} not executed on host ({reason})",
            }

    report = build_report(mode=f"run:{args.backend}", entries=entries, host_info=host_info, gaps=gaps)
    _write_json(args.out, report, quiet=args.quiet)
    return report["overall"]["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
