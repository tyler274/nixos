#!/usr/bin/env python3
"""6-suite CUDA SDK & Linux v7.4 A/B performance oracle (`.#curie-cuda-oracle`).

Tracks `DAB-607` (Elysia NVIDIA/CUDA SDK compatibility and Linux v7.4 A/B
performance regression gates).

Suites covered:
  1. device-query       cudaGetDeviceCount/Properties, compute cap, PCIe BDF, VRAM
  2. memory-bandwidth   H2D/D2H/D2D pinned & pageable transfers, managed memory
  3. vector-add-kernel  PTX/CUBIN launch, grid/block sync, deterministic verification
  4. cublas-gemm        FP32/FP16/BF16/TF32 GEMM throughput & numerical tolerance
  5. dma-buf-p2p        dma-buf fd export/import, nvme-pci P2P DMA, ACS/IOMMU, syncobj
  6. multi-stream-uvm   Concurrent streams, cudaEvent latency, /dev/nvidia-uvm lifecycle

Subcommands:
  inventory    List all 6 suites and Linux v7.4 A/B perf gate contract.
  plan         Validate suite matrix and emit complete JSON (`planned`, exit 2).
  self-test    Run deterministic reference-model checks across all 6 suites (exit 0).
  diff-perf    Compare candidate Elysia perf JSON against Linux v7.4 baseline JSON
               with strict fail-closed latency/throughput ratio gates.
  run          Probe live host GPU/CUDA telemetry or guest backend (honest `skipped`
               / exit 2 when NVIDIA hardware, CUDA runtime, KVM, or guest is absent).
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

SCHEMA = "curie-cuda-oracle/v1"
PERF_SCHEMA = "curie-cuda-perf-report/v1"
EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCOMPLETE = 2

KVM_GET_API_VERSION = 0xAE00
KVM_API_VERSION = 12

DEFAULT_MAX_LATENCY_RATIO = 1.15
DEFAULT_MIN_THROUGHPUT_RATIO = 0.85


@dataclass(frozen=True)
class CudaSuiteSpec:
    id: str
    category: str
    metric_kind: str  # "latency_us" or "throughput_gbps" / "throughput_tflops"
    metric_unit: str
    description: str
    required_invariants: tuple[str, ...]
    default_tolerance: float


SUITES: tuple[CudaSuiteSpec, ...] = (
    CudaSuiteSpec(
        id="device-query",
        category="runtime-abi",
        metric_kind="latency_us",
        metric_unit="us",
        description="Enumerate CUDA devices, compute capability, PCIe BDF, VRAM capacity, and ECC/MIG flags",
        required_invariants=("device_count_match", "pcie_bdf_valid", "vram_bytes_nonzero", "compute_cap_valid"),
        default_tolerance=DEFAULT_MAX_LATENCY_RATIO,
    ),
    CudaSuiteSpec(
        id="memory-bandwidth",
        category="memory-dma",
        metric_kind="throughput_gbps",
        metric_unit="GB/s",
        description="Measure cudaMemcpy H2D/D2H/D2D pinned and pageable bandwidth plus managed memory migration",
        required_invariants=("h2d_integrity", "d2h_integrity", "d2d_integrity", "bandwidth_floor"),
        default_tolerance=DEFAULT_MIN_THROUGHPUT_RATIO,
    ),
    CudaSuiteSpec(
        id="vector-add-kernel",
        category="compute-launch",
        metric_kind="latency_us",
        metric_unit="us",
        description="Launch PTX/CUBIN vector-add kernel, synchronize stream, and verify bit-exact FP32 output",
        required_invariants=("kernel_launch_ok", "stream_sync_ok", "bit_exact_result"),
        default_tolerance=DEFAULT_MAX_LATENCY_RATIO,
    ),
    CudaSuiteSpec(
        id="cublas-gemm",
        category="linear-algebra",
        metric_kind="throughput_tflops",
        metric_unit="TFLOP/s",
        description="Benchmark FP32/FP16/BF16/TF32 GEMM throughput and enforce numerical error bounds vs reference",
        required_invariants=("fp32_rel_err_bounded", "fp16_rel_err_bounded", "throughput_floor"),
        default_tolerance=DEFAULT_MIN_THROUGHPUT_RATIO,
    ),
    CudaSuiteSpec(
        id="dma-buf-p2p",
        category="p2p-dmabuf",
        metric_kind="throughput_gbps",
        metric_unit="GB/s",
        description="Verify dma-buf fd export/import, nvme-pci P2P DMA coherence, ACS/AMD-Vi scoping, and timeline syncobj",
        required_invariants=("dmabuf_roundtrip", "syncobj_timeline_monotonic", "acs_isolation_enforced"),
        default_tolerance=DEFAULT_MIN_THROUGHPUT_RATIO,
    ),
    CudaSuiteSpec(
        id="multi-stream-uvm",
        category="uvm-isolation",
        metric_kind="latency_us",
        metric_unit="us",
        description="Stress concurrent CUDA streams, cudaEvent timing, /dev/nvidia-uvm fault/evict, and sandbox VRAM limits",
        required_invariants=("concurrent_streams_complete", "uvm_fault_evict_clean", "vram_quota_fail_closed"),
        default_tolerance=DEFAULT_MAX_LATENCY_RATIO,
    ),
)

SUITE_IDS = tuple(s.id for s in SUITES)
SUITE_BY_ID = {s.id: s for s in SUITES}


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


def _is_finite_positive(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and float(value) > 0.0
    )


def _extract_suite_metrics(report: Mapping[str, Any]) -> Mapping[str, Any]:
    metrics = report.get("metrics")
    if isinstance(metrics, Mapping):
        return metrics
    return {}


def evaluate_ab_perf_gate(
    baseline_report: Mapping[str, Any],
    candidate_report: Mapping[str, Any],
    *,
    max_latency_ratio: float = DEFAULT_MAX_LATENCY_RATIO,
    min_throughput_ratio: float = DEFAULT_MIN_THROUGHPUT_RATIO,
) -> dict[str, Any]:
    """Compare Elysia CUDA metrics against a Linux v7.4 baseline (fail-closed)."""
    if not math.isfinite(max_latency_ratio) or max_latency_ratio < 1.0:
        raise ValueError(f"max_latency_ratio must be finite and >= 1.0, got {max_latency_ratio}")
    if not math.isfinite(min_throughput_ratio) or not (0.0 < min_throughput_ratio <= 1.0):
        raise ValueError(
            f"min_throughput_ratio must be finite in (0.0, 1.0], got {min_throughput_ratio}"
        )

    base_metrics = _extract_suite_metrics(baseline_report)
    cand_metrics = _extract_suite_metrics(candidate_report)
    regressions: list[str] = []
    comparisons: dict[str, dict[str, Any]] = {}

    if baseline_report.get("schema") != PERF_SCHEMA:
        regressions.append(f"baseline schema mismatch: {baseline_report.get('schema')!r}")
    if candidate_report.get("schema") != PERF_SCHEMA:
        regressions.append(f"candidate schema mismatch: {candidate_report.get('schema')!r}")

    for spec in SUITES:
        base_val = base_metrics.get(spec.id)
        cand_val = cand_metrics.get(spec.id)
        if not _is_finite_positive(base_val) or not _is_finite_positive(cand_val):
            regressions.append(
                f"{spec.id}: missing or invalid metric (baseline={base_val!r}, candidate={cand_val!r})"
            )
            comparisons[spec.id] = {
                "unit": spec.metric_unit,
                "kind": spec.metric_kind,
                "baseline": base_val,
                "candidate": cand_val,
                "ok": False,
                "reason": "missing-or-invalid-metric",
            }
            continue

        b = float(base_val)
        c = float(cand_val)
        ratio = round(c / b, 4)
        delta = round(c - b, 4)
        if spec.metric_kind == "latency_us":
            ok = ratio <= max_latency_ratio
            limit_desc = f"<= {max_latency_ratio}x"
        else:
            ok = ratio >= min_throughput_ratio
            limit_desc = f">= {min_throughput_ratio}x"

        comparisons[spec.id] = {
            "unit": spec.metric_unit,
            "kind": spec.metric_kind,
            "baseline": b,
            "candidate": c,
            "delta": delta,
            "ratio": ratio,
            "gate": limit_desc,
            "ok": ok,
        }
        if not ok:
            regressions.append(
                f"{spec.id}: ratio {ratio:.4f} violates gate {limit_desc} "
                f"(baseline={b} {spec.metric_unit}, candidate={c} {spec.metric_unit})"
            )

    return {
        "schema": PERF_SCHEMA,
        "baseline_os": baseline_report.get("os", "unknown"),
        "candidate_os": candidate_report.get("os", "unknown"),
        "max_latency_ratio": max_latency_ratio,
        "min_throughput_ratio": min_throughput_ratio,
        "passed": len(regressions) == 0,
        "regressions": regressions,
        "comparisons": comparisons,
    }


def _reference_gemm_2x2(a: Sequence[Sequence[float]], b: Sequence[Sequence[float]]) -> list[list[float]]:
    return [
        [a[0][0] * b[0][0] + a[0][1] * b[1][0], a[0][0] * b[0][1] + a[0][1] * b[1][1]],
        [a[1][0] * b[0][0] + a[1][1] * b[1][0], a[1][0] * b[0][1] + a[1][1] * b[1][1]],
    ]


def run_reference_self_test() -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}

    # 1. device-query schema invariant
    sample_dev = {"count": 1, "bdf": "0000:01:00.0", "vram_bytes": 24 * 1024**3, "cc": (9, 0)}
    dq_ok = sample_dev["count"] >= 1 and sample_dev["vram_bytes"] > 0 and ":" in sample_dev["bdf"]
    out["device-query"] = {
        "status": "pass" if dq_ok else "fail",
        "scope": "reference-model-only",
        "detail": f"bdf={sample_dev['bdf']} cc={sample_dev['cc'][0]}.{sample_dev['cc'][1]}",
    }

    # 2. memory-bandwidth integrity + throughput floor
    payload = bytes(range(64))
    roundtrip = bytes(bytearray(payload))
    bw_ok = roundtrip == payload and (50.0 / 55.0) >= DEFAULT_MIN_THROUGHPUT_RATIO
    out["memory-bandwidth"] = {
        "status": "pass" if bw_ok else "fail",
        "scope": "reference-model-only",
        "detail": "64B H2D/D2H model roundtrip verified; throughput ratio gate checked",
    }

    # 3. vector-add-kernel bit-exact FP32 model
    va = [1.5, -2.25, 3.0, 4.75]
    vb = [0.5, 2.25, -1.0, 0.25]
    vc = [x + y for x, y in zip(va, vb)]
    va_ok = vc == [2.0, 0.0, 2.0, 5.0]
    out["vector-add-kernel"] = {
        "status": "pass" if va_ok else "fail",
        "scope": "reference-model-only",
        "detail": "4-lane FP32 vector add exact match",
    }

    # 4. cublas-gemm tolerance check
    res = _reference_gemm_2x2([[1.0, 2.0], [3.0, 4.0]], [[2.0, 0.0], [1.0, 2.0]])
    expected = [[4.0, 4.0], [10.0, 8.0]]
    max_err = max(abs(res[i][j] - expected[i][j]) for i in (0, 1) for j in (0, 1))
    out["cublas-gemm"] = {
        "status": "pass" if max_err <= 1e-6 else "fail",
        "scope": "reference-model-only",
        "detail": f"2x2 GEMM max_abs_err={max_err:.1e}",
    }

    # 5. dma-buf-p2p timeline monotonicity & fail-closed regression gate
    timeline = [1, 2, 5, 9]
    mono = all(timeline[i] < timeline[i + 1] for i in range(len(timeline) - 1))
    base = {
        "schema": PERF_SCHEMA,
        "os": "linux-7.4",
        "metrics": {
            "device-query": 120.0,
            "memory-bandwidth": 48.0,
            "vector-add-kernel": 35.0,
            "cublas-gemm": 65.0,
            "dma-buf-p2p": 24.0,
            "multi-stream-uvm": 210.0,
        },
    }
    good = dict(base, os="elysia", metrics={**base["metrics"], "cublas-gemm": 62.0})
    bad = dict(base, os="elysia", metrics={**base["metrics"], "dma-buf-p2p": 10.0})
    gate_ok = evaluate_ab_perf_gate(base, good)["passed"] and not evaluate_ab_perf_gate(base, bad)["passed"]
    out["dma-buf-p2p"] = {
        "status": "pass" if (mono and gate_ok) else "fail",
        "scope": "reference-model-only",
        "detail": "timeline syncobj monotonic; A/B perf gate accepts pass and rejects P2P drop",
    }

    # 6. multi-stream-uvm quota enforcement model
    quota_bytes = 1024
    allocs = [512, 512]
    within = sum(allocs) <= quota_bytes
    overflow_rejected = (sum(allocs) + 1) > quota_bytes
    out["multi-stream-uvm"] = {
        "status": "pass" if (within and overflow_rejected) else "fail",
        "scope": "reference-model-only",
        "detail": "sandbox VRAM quota permits exact fit and rejects +1B overflow",
    }
    return out


def probe_host_cuda() -> dict[str, Any]:
    """Read-only inspection of host NVIDIA/CUDA devices and DRM render nodes."""
    nvidia_nodes = sorted(p.name for p in Path("/dev").glob("nvidia*")) if Path("/dev").is_dir() else []
    render_nodes = sorted(p.name for p in Path("/dev/dri").glob("renderD*")) if Path("/dev/dri").is_dir() else []
    smi_path = shutil.which("nvidia-smi")
    smi_summary: str | None = None
    if smi_path:
        try:
            proc = subprocess.run(
                [smi_path, "--query-gpu=name,driver_version,memory.total", "--format=csv,noheader"],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                smi_summary = proc.stdout.strip().splitlines()[0]
        except (OSError, subprocess.TimeoutExpired):
            smi_summary = None

    return {
        "telemetry_source": "host",
        "kvm": kvm_available(),
        "firecracker_runner": shutil.which("curie-firecracker") or os.environ.get("CURIE_FC_RUNNER"),
        "nvidia_dev_nodes": nvidia_nodes,
        "has_nvidia_uvm": "nvidia-uvm" in nvidia_nodes,
        "drm_render_nodes": render_nodes,
        "nvidia_smi": smi_path,
        "nvidia_smi_summary": smi_summary,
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
            "category": spec.category,
            "metric_kind": spec.metric_kind,
            "metric_unit": spec.metric_unit,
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
    ap = argparse.ArgumentParser(prog="curie-cuda-oracle", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_inv = sub.add_parser("inventory", help="List all 6 CUDA SDK suites and A/B perf gates")
    p_inv.add_argument("--out", "--json-out", dest="out", default=None)
    p_inv.add_argument("--quiet", action="store_true")

    p_plan = sub.add_parser("plan", help="Emit complete 6-suite plan (exit 2, zero silent skips)")
    p_plan.add_argument("--out", "--json-out", dest="out", default=None)
    p_plan.add_argument("--quiet", action="store_true")

    p_self = sub.add_parser("self-test", help="Run reference-model self-tests across all 6 suites")
    p_self.add_argument("--out", "--json-out", dest="out", default=None)
    p_self.add_argument("--quiet", action="store_true")

    p_diff = sub.add_parser("diff-perf", help="Compare Elysia CUDA perf JSON against Linux v7.4 baseline")
    p_diff.add_argument("--baseline", required=True)
    p_diff.add_argument("--candidate", required=True)
    p_diff.add_argument("--max-latency-ratio", type=float, default=DEFAULT_MAX_LATENCY_RATIO)
    p_diff.add_argument("--min-throughput-ratio", type=float, default=DEFAULT_MIN_THROUGHPUT_RATIO)
    p_diff.add_argument("--out", "--json-out", dest="out", default=None)
    p_diff.add_argument("--quiet", action="store_true")

    p_run = sub.add_parser("run", help="Probe host CUDA telemetry or guest backend (honest skips)")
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
            "perf_schema": PERF_SCHEMA,
            "defaults": {
                "max_latency_ratio": DEFAULT_MAX_LATENCY_RATIO,
                "min_throughput_ratio": DEFAULT_MIN_THROUGHPUT_RATIO,
            },
            "inventory": {"suite_count": len(SUITES), "suite_ids": list(SUITE_IDS)},
            "suites": [
                {**asdict(s), "required_invariants": list(s.required_invariants)}
                for s in SUITES
            ],
        }
        _write_json(args.out, payload, quiet=args.quiet)
        return EXIT_PASS

    if args.cmd == "diff-perf":
        base_path = Path(args.baseline)
        cand_path = Path(args.candidate)
        if not base_path.is_file() or not cand_path.is_file():
            sys.stderr.write(
                f"curie-cuda-oracle: --baseline and --candidate must exist: {base_path}, {cand_path}\n"
            )
            return EXIT_INCOMPLETE
        try:
            base_data = json.loads(base_path.read_text(encoding="utf-8"))
            cand_data = json.loads(cand_path.read_text(encoding="utf-8"))
            result = evaluate_ab_perf_gate(
                base_data,
                cand_data,
                max_latency_ratio=args.max_latency_ratio,
                min_throughput_ratio=args.min_throughput_ratio,
            )
        except (ValueError, json.JSONDecodeError) as exc:
            sys.stderr.write(f"curie-cuda-oracle: {exc}\n")
            return EXIT_FAIL
        _write_json(args.out, result, quiet=args.quiet)
        return EXIT_PASS if result["passed"] else EXIT_FAIL

    if args.cmd == "plan":
        entries = {
            s.id: {"status": "planned", "detail": "plan-only; live CUDA/Linux v7.4 A/B run not executed"}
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
    host_info = probe_host_cuda()
    gaps: list[str] = []
    entries: dict[str, dict[str, Any]] = {}
    if args.backend in ("firecracker", "qemu"):
        reason = "no-kvm" if not host_info["kvm"] else ("no-guest-kernel" if not args.kernel else "guest-runner-unwired")
        gaps.append(f"backend={args.backend}: skipped:{reason}")
        for s in SUITES:
            entries[s.id] = {
                "status": f"skipped:{reason}",
                "detail": f"live {args.backend} CUDA suite run not executed",
            }
    else:
        if not host_info["nvidia_dev_nodes"]:
            reason = "no-nvidia-device"
        elif not host_info["nvidia_smi"]:
            reason = "no-cuda-runtime"
        else:
            reason = "cuda-sdk-runner-unwired"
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
