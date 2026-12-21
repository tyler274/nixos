#!/usr/bin/env python3
"""Multi-topology asymmetric scheduler & cpufreq oracle (`.#curie-asym-sched-oracle`).

Tracks `M6.10` / `DAB-536`.

Topologies covered:
  1. amd-9950x3d-vcache-freq  AMDI0101 CCD0 V-Cache + CCD1 frequency, prefcore, EPP
  2. amd-zen5-zen5c-hybrid    Zen 5 + Zen 5c dense cores, asym_packing, misfit, amd-hfi
  3. intel-p-e-lpe-hfi        P + E + LP-E cores, ITMT, Thread Director HFI, thermal APIC
  4. arm64-big-little-eas     ARM64 big.LITTLE, SCMI v3.x, AMU FIE, EAS delta-E
  5. sched-ext-cpuperf        sched_ext cpuperf kfuncs + RT-mask fail-closed rejection
  6. moss-rt-isolation        Hard-RT isolated CPU mask fixed OPP + HFI/thermal IRQ mask

Subcommands:
  inventory          List all 6 topologies and profile schema.
  plan               Validate topology matrix and emit complete JSON (`planned`, exit 2).
  self-test          Run deterministic reference-model checks across all 6 topologies (exit 0).
  validate-profile   Validate a serialized `hardware.elysian.scheduler` JSON profile.
  run                Inspect live host topology/cpufreq or launch Firecracker/QEMU guest
                     (honest `skipped` / exit 2 when target topology/KVM/kernel is absent).
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import fcntl
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any, Mapping, Sequence

SCHEMA = "curie-asym-sched-oracle/v1"
PROFILE_SCHEMA = "elysian-scheduler-profile/v1"
EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCOMPLETE = 2

KVM_GET_API_VERSION = 0xAE00
KVM_API_VERSION = 12

VALID_PROFILES = (
    "balanced",
    "latency",
    "powersave",
    "gaming-x3d",
    "rt-isolated",
    "server-throughput",
)
VALID_GOVERNORS = ("schedutil", "performance", "powersave", "conservative", "userspace")
VALID_EPPS = ("default", "performance", "balance_performance", "balance_power", "power")
VALID_X3D_MODES = ("auto", "cache", "frequency")


@dataclass(frozen=True)
class CoreClass:
    name: str
    count: int
    perf_cap: int  # 0..1024 normalized capacity
    eff_cap: int  # 0..1024 normalized efficiency
    vcache: bool = False
    rt_isolated: bool = False


@dataclass(frozen=True)
class TopologySpec:
    id: str
    arch: str
    driver: str
    description: str
    core_classes: tuple[CoreClass, ...]
    required_invariants: tuple[str, ...]
    recommended_profile: str


TOPOLOGIES: tuple[TopologySpec, ...] = (
    TopologySpec(
        id="amd-9950x3d-vcache-freq",
        arch="x86_64",
        driver="amd_pstate+AMDI0101",
        description="AMD Ryzen 9 9950X3D asymmetric CCD0 (3D V-Cache) + CCD1 (high-frequency) with prefcore and EPP",
        core_classes=(
            CoreClass("ccd0-vcache", count=8, perf_cap=960, eff_cap=880, vcache=True),
            CoreClass("ccd1-freq", count=8, perf_cap=1024, eff_cap=780, vcache=False),
        ),
        required_invariants=("amdi0101_mode_switch", "prefcore_ranking", "epp_monotonic", "misfit_migration"),
        recommended_profile="gaming-x3d",
    ),
    TopologySpec(
        id="amd-zen5-zen5c-hybrid",
        arch="x86_64",
        driver="amd_pstate+amd-hfi",
        description="AMD Zen 5 performance + Zen 5c dense cores with asym_packing, misfit migration, and amd-hfi hints",
        core_classes=(
            CoreClass("zen5-perf", count=8, perf_cap=1024, eff_cap=760),
            CoreClass("zen5c-dense", count=16, perf_cap=720, eff_cap=980),
        ),
        required_invariants=("asym_packing", "misfit_migration", "hfi_class_rating"),
        recommended_profile="balanced",
    ),
    TopologySpec(
        id="intel-p-e-lpe-hfi",
        arch="x86_64",
        driver="intel_pstate+HWP+ITMT+HFI",
        description="Intel P-core + E-core + LP-E hybrid topology with Thread Director HFI and thermal APIC IRQ",
        core_classes=(
            CoreClass("p-core", count=6, perf_cap=1024, eff_cap=700),
            CoreClass("e-core", count=8, perf_cap=680, eff_cap=910),
            CoreClass("lpe-core", count=2, perf_cap=420, eff_cap=1024),
        ),
        required_invariants=("itmt_ranking", "hfi_double_buffer_snapshot", "thermal_throttle_feedback"),
        recommended_profile="balanced",
    ),
    TopologySpec(
        id="arm64-big-little-eas",
        arch="aarch64",
        driver="scmi-v3+amu-fie+eas",
        description="ARM64 big.LITTLE / DynIQ with SCMI v3.x OPP domains, AMU FIE, and EAS delta-E task placement",
        core_classes=(
            CoreClass("prime", count=1, perf_cap=1024, eff_cap=640),
            CoreClass("big", count=3, perf_cap=880, eff_cap=780),
            CoreClass("little", count=4, perf_cap=440, eff_cap=1024),
        ),
        required_invariants=("eas_delta_e_minimization", "amu_fie_scaling", "scmi_opp_bounds"),
        recommended_profile="powersave",
    ),
    TopologySpec(
        id="sched-ext-cpuperf",
        arch="x86_64",
        driver="sched_ext+cpuperf",
        description="sched_ext BPF cpuperf kfuncs (set/cur/cap, core_type, hfi_class_cap) with fail-closed RT mask guard",
        core_classes=(
            CoreClass("scx-managed", count=8, perf_cap=1024, eff_cap=820),
            CoreClass("rt-reserved", count=4, perf_cap=1024, eff_cap=750, rt_isolated=True),
        ),
        required_invariants=("cpuperf_cap_bounds", "rt_mask_reject_eperm", "core_type_query"),
        recommended_profile="balanced",
    ),
    TopologySpec(
        id="moss-rt-isolation",
        arch="x86_64",
        driver="moss-rt-determinism",
        description="Moss-RT hard-RT isolated CPU mask with fixed OPP lock and HFI/thermal IRQ masking outside RT cores",
        core_classes=(
            CoreClass("housekeeping", count=8, perf_cap=980, eff_cap=850),
            CoreClass("rt-isolated", count=8, perf_cap=1024, eff_cap=750, rt_isolated=True),
        ),
        required_invariants=("fixed_opp_lock", "hfi_irq_masked_on_rt", "zero_cross_mask_migration"),
        recommended_profile="rt-isolated",
    ),
)

TOPOLOGY_IDS = tuple(t.id for t in TOPOLOGIES)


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


def validate_profile(profile: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    if profile.get("schema") != PROFILE_SCHEMA:
        errors.append(f"unexpected profile schema: {profile.get('schema')!r}")
    prof = profile.get("profile")
    if prof not in VALID_PROFILES:
        errors.append(f"invalid profile: {prof!r}")
    gov = profile.get("governor")
    if gov not in VALID_GOVERNORS:
        errors.append(f"invalid governor: {gov!r}")
    epp = profile.get("epp")
    if epp not in VALID_EPPS:
        errors.append(f"invalid epp: {epp!r}")
    x3d = profile.get("amdX3dMode")
    if x3d not in VALID_X3D_MODES:
        errors.append(f"invalid amdX3dMode: {x3d!r}")
    if prof == "rt-isolated":
        rt_cpus = profile.get("rtIsolatedCpus")
        if not isinstance(rt_cpus, str) or not rt_cpus.strip():
            errors.append("rt-isolated profile requires non-empty rtIsolatedCpus")
        if profile.get("enableSchedExt") is True:
            errors.append("rt-isolated profile forbids enableSchedExt=true")
        if gov != "performance":
            errors.append("rt-isolated profile requires governor='performance'")
        if profile.get("hfiEnable") is True:
            errors.append("rt-isolated profile requires hfiEnable=false")
        if profile.get("easEnable") is True:
            errors.append("rt-isolated profile requires easEnable=false")
    return errors


# ---------------------------------------------------------------------------
# Pure reference-model evaluators (scope: reference-model-only)
# ---------------------------------------------------------------------------


def rank_x3d_classes(classes: Sequence[CoreClass], mode: str) -> list[str]:
    if mode == "cache":
        return [c.name for c in sorted(classes, key=lambda c: (not c.vcache, -c.perf_cap))]
    return [c.name for c in sorted(classes, key=lambda c: (-c.perf_cap, not c.vcache))]


def select_eas_class(classes: Sequence[CoreClass], util: int) -> str:
    """Choose the lowest estimated energy class capable of carrying `util`."""
    fits = [c for c in classes if c.perf_cap >= util]
    pool = fits if fits else list(classes)
    # Proxy energy model: lower eff_cap -> higher energy per unit work.
    best = min(pool, key=lambda c: (1024 - c.eff_cap) * max(util, 1))
    return best.name


def check_scx_cpuperf_request(target: CoreClass, requested_cap: int) -> tuple[bool, str]:
    if target.rt_isolated:
        return False, "EPERM: target CPU belongs to rt_isolated_cpu_mask"
    if requested_cap < 0 or requested_cap > 1024:
        return False, "EINVAL: cpuperf cap out of range 0..1024"
    return True, "ok"


def run_reference_self_test() -> dict[str, dict[str, Any]]:
    by_id = {t.id: t for t in TOPOLOGIES}
    out: dict[str, dict[str, Any]] = {}

    # 1. AMD 9950X3D V-Cache vs frequency ranking
    t1 = by_id["amd-9950x3d-vcache-freq"]
    cache_order = rank_x3d_classes(t1.core_classes, "cache")
    freq_order = rank_x3d_classes(t1.core_classes, "frequency")
    ok1 = cache_order[0] == "ccd0-vcache" and freq_order[0] == "ccd1-freq"
    out[t1.id] = {
        "status": "pass" if ok1 else "fail",
        "scope": "reference-model-only",
        "detail": f"cache_first={cache_order[0]} freq_first={freq_order[0]}",
    }

    # 2. Zen 5 + Zen 5c hybrid misfit / asym_packing
    t2 = by_id["amd-zen5-zen5c-hybrid"]
    misfit_ok = select_eas_class(t2.core_classes, 900) == "zen5-perf" and select_eas_class(t2.core_classes, 300) == "zen5c-dense"
    out[t2.id] = {
        "status": "pass" if misfit_ok else "fail",
        "scope": "reference-model-only",
        "detail": "heavy util -> zen5-perf, light util -> zen5c-dense",
    }

    # 3. Intel P+E+LP-E HFI
    t3 = by_id["intel-p-e-lpe-hfi"]
    hfi_ok = (
        select_eas_class(t3.core_classes, 200) == "lpe-core"
        and select_eas_class(t3.core_classes, 600) == "e-core"
        and select_eas_class(t3.core_classes, 950) == "p-core"
    )
    out[t3.id] = {
        "status": "pass" if hfi_ok else "fail",
        "scope": "reference-model-only",
        "detail": "lpe/e/p tiers selected monotonically by util",
    }

    # 4. ARM64 big.LITTLE EAS delta-E
    t4 = by_id["arm64-big-little-eas"]
    eas_ok = (
        select_eas_class(t4.core_classes, 300) == "little"
        and select_eas_class(t4.core_classes, 700) == "big"
        and select_eas_class(t4.core_classes, 1000) == "prime"
    )
    out[t4.id] = {
        "status": "pass" if eas_ok else "fail",
        "scope": "reference-model-only",
        "detail": "little/big/prime selected by energy model",
    }

    # 5. sched_ext cpuperf fail-closed on RT mask
    t5 = by_id["sched-ext-cpuperf"]
    managed, rt = t5.core_classes[0], t5.core_classes[1]
    scx_ok = (
        check_scx_cpuperf_request(managed, 512)[0] is True
        and check_scx_cpuperf_request(managed, 2048)[0] is False
        and check_scx_cpuperf_request(rt, 512)[0] is False
    )
    out[t5.id] = {
        "status": "pass" if scx_ok else "fail",
        "scope": "reference-model-only",
        "detail": "cpuperf accepts managed 512, rejects >1024 (EINVAL) and RT mask (EPERM)",
    }

    # 6. Moss-RT isolation profile invariant check
    t6 = by_id["moss-rt-isolation"]
    good_rt = {
        "schema": PROFILE_SCHEMA,
        "profile": "rt-isolated",
        "governor": "performance",
        "epp": "performance",
        "amdX3dMode": "frequency",
        "rtIsolatedCpus": "8-15",
        "hfiEnable": False,
        "easEnable": False,
        "enableSchedExt": False,
    }
    bad_rt = dict(good_rt, enableSchedExt=True, hfiEnable=True)
    rt_ok = (validate_profile(good_rt) == []) and (len(validate_profile(bad_rt)) >= 2)
    out[t6.id] = {
        "status": "pass" if rt_ok else "fail",
        "scope": "reference-model-only",
        "detail": "rt-isolated accepts locked profile and rejects sched_ext/HFI overlap",
    }
    return out


def probe_host_cpufreq() -> dict[str, Any]:
    """Read-only inspection of host CPU governor, EPP, driver, and X3D mode."""
    def _read_first(path: Path) -> str | None:
        try:
            text = path.read_text(encoding="utf-8", errors="replace").strip()
            return text.splitlines()[0] if text else None
        except OSError:
            return None

    cpu0 = Path("/sys/devices/system/cpu/cpu0/cpufreq")
    x3d_paths = list(Path("/sys/bus/platform/drivers/amd_x3d_vcache").glob("*/amd_x3d_mode"))
    return {
        "telemetry_source": "host",
        "kvm": kvm_available(),
        "firecracker_runner": shutil.which("curie-firecracker") or os.environ.get("CURIE_FC_RUNNER"),
        "scaling_driver": _read_first(cpu0 / "scaling_driver"),
        "scaling_governor": _read_first(cpu0 / "scaling_governor"),
        "energy_performance_preference": _read_first(cpu0 / "energy_performance_preference"),
        "amd_x3d_mode": _read_first(x3d_paths[0]) if x3d_paths else None,
        "cpu_count": os.cpu_count(),
    }


def validate_accounting(report: Mapping[str, Any]) -> list[str]:
    errors: list[str] = []
    if report.get("schema") != SCHEMA:
        errors.append(f"unexpected schema: {report.get('schema')!r}")
    topos = report.get("topologies")
    if not isinstance(topos, dict):
        return errors + ["topologies must be a dict"]
    missing = sorted(set(TOPOLOGY_IDS) - set(topos))
    extra = sorted(set(topos) - set(TOPOLOGY_IDS))
    if missing:
        errors.append(f"missing topologies: {missing}")
    if extra:
        errors.append(f"unexpected topologies: {extra}")
    counts = {"pass": 0, "fail": 0, "skipped": 0, "planned": 0}
    for tid, entry in topos.items():
        if not isinstance(entry, dict):
            errors.append(f"{tid}: malformed entry")
            continue
        st = str(entry.get("status", ""))
        bucket = st.split(":", 1)[0]
        if bucket not in counts:
            errors.append(f"{tid}: invalid status {st!r}")
            continue
        counts[bucket] += 1
    summary = report.get("summary") or {}
    for k, v in counts.items():
        if summary.get(k) != v:
            errors.append(f"summary.{k} mismatch ({summary.get(k)} != {v})")
    if summary.get("total") != len(TOPOLOGY_IDS):
        errors.append(f"summary.total mismatch ({summary.get('total')} != {len(TOPOLOGY_IDS)})")
    return errors


def build_report(
    *,
    mode: str,
    entries: Mapping[str, Mapping[str, Any]],
    host_info: Mapping[str, Any] | None = None,
    gaps: Sequence[str] = (),
) -> dict[str, Any]:
    counts = {"pass": 0, "fail": 0, "skipped": 0, "planned": 0}
    topo_out: dict[str, dict[str, Any]] = {}
    for spec in TOPOLOGIES:
        raw = dict(entries[spec.id])
        bucket = str(raw.get("status", "fail")).split(":", 1)[0]
        if bucket not in counts:
            bucket = "fail"
            raw["status"] = "fail"
        counts[bucket] += 1
        topo_out[spec.id] = {
            "id": spec.id,
            "arch": spec.arch,
            "driver": spec.driver,
            "recommended_profile": spec.recommended_profile,
            "required_invariants": list(spec.required_invariants),
            **raw,
        }

    summary = {**counts, "total": len(TOPOLOGIES)}
    report: dict[str, Any] = {
        "schema": SCHEMA,
        "mode": mode,
        "inventory": {
            "topology_count": len(TOPOLOGIES),
            "topology_ids": list(TOPOLOGY_IDS),
        },
        "summary": summary,
        "topologies": topo_out,
        "host_telemetry": dict(host_info) if host_info is not None else None,
        "gaps": list(gaps),
    }
    errors = validate_accounting(report)
    report["accounting_ok"] = len(errors) == 0
    if errors:
        report["gaps"].extend(errors)

    if not report["accounting_ok"] or counts["fail"] > 0:
        verdict, rc = "fail", EXIT_FAIL
    elif counts["pass"] == len(TOPOLOGIES):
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
    ap = argparse.ArgumentParser(prog="curie-asym-sched-oracle", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_inv = sub.add_parser("inventory", help="List all 6 asymmetric scheduler topologies")
    p_inv.add_argument("--out", "--json-out", dest="out", default=None)
    p_inv.add_argument("--quiet", action="store_true")

    p_plan = sub.add_parser("plan", help="Emit complete 6-topology plan (exit 2, zero silent skips)")
    p_plan.add_argument("--out", "--json-out", dest="out", default=None)
    p_plan.add_argument("--quiet", action="store_true")

    p_self = sub.add_parser("self-test", help="Run reference-model self-tests across all 6 topologies")
    p_self.add_argument("--out", "--json-out", dest="out", default=None)
    p_self.add_argument("--quiet", action="store_true")

    p_val = sub.add_parser("validate-profile", help="Validate a hardware.elysian.scheduler profile JSON")
    p_val.add_argument("--profile-json", required=True)
    p_val.add_argument("--out", "--json-out", dest="out", default=None)
    p_val.add_argument("--quiet", action="store_true")

    p_run = sub.add_parser("run", help="Run host probe or guest backend (honest skips when absent)")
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
            "inventory": {"topology_count": len(TOPOLOGIES), "topology_ids": list(TOPOLOGY_IDS)},
            "topologies": [
                {
                    **asdict(t),
                    "core_classes": [asdict(c) for c in t.core_classes],
                    "required_invariants": list(t.required_invariants),
                }
                for t in TOPOLOGIES
            ],
            "valid_profiles": list(VALID_PROFILES),
        }
        _write_json(args.out, payload, quiet=args.quiet)
        return EXIT_PASS

    if args.cmd == "validate-profile":
        profile = json.loads(Path(args.profile_json).read_text(encoding="utf-8"))
        errors = validate_profile(profile)
        payload = {
            "schema": PROFILE_SCHEMA,
            "ok": len(errors) == 0,
            "errors": errors,
            "profile": profile.get("profile"),
        }
        _write_json(args.out, payload, quiet=args.quiet)
        return EXIT_PASS if not errors else EXIT_FAIL

    if args.cmd == "plan":
        entries = {
            t.id: {"status": "planned", "detail": "plan-only; live guest/hardware run not executed"}
            for t in TOPOLOGIES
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
    host_info = probe_host_cpufreq()
    gaps: list[str] = []
    entries: dict[str, dict[str, Any]] = {}
    if args.backend in ("firecracker", "qemu"):
        reason = "no-kvm" if not host_info["kvm"] else ("no-guest-kernel" if not args.kernel else "guest-runner-unwired")
        gaps.append(f"backend={args.backend}: skipped:{reason}")
        for t in TOPOLOGIES:
            entries[t.id] = {"status": f"skipped:{reason}", "detail": f"live {args.backend} topology run not executed"}
    else:
        driver = host_info.get("scaling_driver") or "unknown"
        has_x3d = host_info.get("amd_x3d_mode") is not None
        for t in TOPOLOGIES:
            if t.id == "amd-9950x3d-vcache-freq" and has_x3d and "amd" in driver:
                entries[t.id] = {
                    "status": "pass",
                    "scope": "host-sysfs-readonly",
                    "detail": f"driver={driver} governor={host_info.get('scaling_governor')} amd_x3d_mode={host_info.get('amd_x3d_mode')}",
                }
            else:
                entries[t.id] = {
                    "status": "skipped:hardware-topology-absent",
                    "detail": f"topology {t.id} not directly verified on host (driver={driver}, amd_x3d_mode={host_info.get('amd_x3d_mode')})",
                }
                gaps.append(f"{t.id}: skipped:hardware-topology-absent")

    report = build_report(mode=f"run:{args.backend}", entries=entries, host_info=host_info, gaps=gaps)
    _write_json(args.out, report, quiet=args.quiet)
    return report["overall"]["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
