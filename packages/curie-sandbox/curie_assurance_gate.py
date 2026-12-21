#!/usr/bin/env python3
"""Unified Curie assurance gate (`.#curie-assurance-gate`, TYL-356).

Runs every Curie domain oracle the flake defines against its Linux reference
mode and prints one JSON document: a verdict per oracle plus an overall
verdict.

Per-oracle verdicts:
  pass               the oracle exited 0
  fail               any other exit, a timeout, or a missing binary
  scaffold           a harness whose live run is not wired yet (exit 2, BLOCKED)
  skipped:<reason>   not run: `no-kvm`, `no-x86-64-v4` or `excluded`

Overall verdict and exit status:
  fail (1)        at least one oracle failed
  incomplete (2)  nothing failed, but something was skipped or is a scaffold
  pass (0)        every oracle ran and passed

A scaffold or skipped oracle never counts as passing.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Callable, Mapping, Sequence

SCHEMA = "curie-assurance-gate/v1"
EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCOMPLETE = 2
SCAFFOLD_EXIT = 2

X86_64_V4_FLAGS = ("avx512f", "avx512bw", "avx512cd", "avx512dq", "avx512vl")

# Oracles named by TYL-356 that the flake does not define yet.
ABSENT = ("curie-compat-matrix",)


@dataclass(frozen=True)
class Oracle:
    name: str
    app: str
    args: tuple[str, ...]
    kvm: bool = True
    x86_64_v4: bool = False
    scaffold: bool = False
    json_artifact: str | None = None
    requires_env: str | None = None

    @property
    def env(self) -> str:
        return "CURIE_ASSURANCE_" + self.app.removeprefix("curie-").upper().replace("-", "_") + "_BIN"


# Host-only oracles first so a missing KVM still yields their verdicts quickly.
ORACLES: tuple[Oracle, ...] = (
    Oracle("curie-ttd-check", "curie-ttd-check", ("--self-test", "--quiet"), kvm=False),
    Oracle("curie-tmr-chaos-conform", "curie-tmr-chaos", ("conform",), kvm=False),
    Oracle("curie-tmr-chaos", "curie-tmr-chaos", ("run", "--json"), kvm=False, scaffold=True),
    Oracle("curie-rdma-oracle", "curie-rdma-oracle", ("run", "--json"), kvm=False, scaffold=True),
    Oracle(
        "curie-cyrene-hw-oracle",
        "curie-cyrene-hw-oracle",
        ("--qemu-topology-check", "--emit-json", "{tmp}/cyrene-hw-oracle.json", "--quiet"),
        kvm=False,
        json_artifact="cyrene-hw-oracle.json",
    ),
    Oracle("elysian-realm-info", "elysian-realm", ("info", "--json"), kvm=False),
    Oracle("elysian-realm-privilege-probe", "elysian-realm", ("privilege", "probe", "--json"), kvm=False),
    Oracle(
        "elysian-realm-sshd-dry-run",
        "elysian-realm",
        (
            "sshd",
            "--host-key",
            "/etc/ssh/ssh_host_ed25519_key",
            "--authorized-keys",
            "/etc/ssh/authorized_keys",
            "--sftp-root",
            "/srv/sftp",
            "--dry-run",
            "--json",
        ),
        kvm=False,
    ),
    Oracle(
        "curie-zts-runner",
        "curie-zts-runner",
        ("--json-out", "{tmp}/curie-zts-runner.json"),
        kvm=False,
        json_artifact="curie-zts-runner.json",
        requires_env="CURIE_MOSS_ZFS_CLI",
    ),
    Oracle(
        "curie-zts-live",
        "curie-zts-live",
        ("plan", "--out", "{tmp}/curie-zts-live.json", "--quiet"),
        kvm=False,
        json_artifact="curie-zts-live.json",
    ),
    Oracle(
        "curie-net-oracle",
        "curie-net-oracle",
        ("plan", "--out", "{tmp}/curie-net-oracle.json", "--quiet"),
        kvm=False,
        json_artifact="curie-net-oracle.json",
    ),
    Oracle(
        "curie-bpf-oracle",
        "curie-bpf-oracle",
        ("--dry-run", "--out", "{tmp}/curie-bpf-oracle.json"),
        kvm=False,
        json_artifact="curie-bpf-oracle.json",
    ),
    Oracle(
        "curie-asym-sched-oracle",
        "curie-asym-sched-oracle",
        ("plan", "--out", "{tmp}/curie-asym-sched-oracle.json", "--quiet"),
        kvm=False,
        json_artifact="curie-asym-sched-oracle.json",
    ),
    Oracle(
        "curie-cuda-oracle",
        "curie-cuda-oracle",
        ("plan", "--out", "{tmp}/curie-cuda-oracle.json", "--quiet"),
        kvm=False,
        json_artifact="curie-cuda-oracle.json",
    ),
    Oracle(
        "curie-gpu-vulkan-oracle",
        "curie-gpu-vulkan-oracle",
        ("plan", "--out", "{tmp}/curie-gpu-vulkan-oracle.json", "--quiet"),
        kvm=False,
        json_artifact="curie-gpu-vulkan-oracle.json",
    ),
    Oracle(
        "curie-zswap-bench",
        "curie-zswap-bench",
        ("--host-probe", "--pressure-mb", "8", "--iterations", "2", "--out", "{tmp}/curie-zswap-bench.json", "--quiet"),
        kvm=False,
        json_artifact="curie-zswap-bench.json",
    ),
    Oracle(
        "curie-secprofile-on-off-bench",
        "curie-secprofile-on-off-bench",
        ("--host-probe", "--iterations", "500", "--out", "{tmp}/curie-secprofile-on-off-bench.json", "--quiet"),
        kvm=False,
        json_artifact="curie-secprofile-on-off-bench.json",
    ),
    Oracle(
        "curie-eac-oracle",
        "curie-eac-oracle",
        ("plan", "--out", "{tmp}/curie-eac-oracle.json", "--quiet"),
        kvm=False,
        json_artifact="curie-eac-oracle.json",
    ),
    Oracle(
        "cyrene-stage0-preflight",
        "cyrene-stage0-preflight",
        ("--json-out", "{tmp}/stage0-preflight.json"),
        kvm=False,
        json_artifact="stage0-preflight.json",
    ),
    Oracle(
        "curie-browser-oracle",
        "curie-browser-oracle",
        ("--host-probe", "--stage", "2", "--out", "{tmp}/browser-oracle.json", "--quiet"),
        kvm=False,
        json_artifact="browser-oracle.json",
    ),
    Oracle("curie-abi-oracle", "curie-abi-oracle", ("--linux-oracle", "--quiet")),
    Oracle("curie-abi-oracle-capability", "curie-abi-oracle", ("--capability-sandbox", "--linux-oracle", "--quiet")),
    Oracle("curie-abi-oracle-desktop", "curie-abi-oracle", ("--desktop-runtime-test", "--linux-oracle", "--quiet")),
    Oracle("curie-distro-matrix", "curie-distro-oracle", ("--distro-matrix", "all", "--linux-oracle", "--quiet"), x86_64_v4=True),
    Oracle("curie-rt-bench", "curie-rt-bench", ("--linux-oracle", "--quiet")),
    Oracle("curie-perf-bench", "curie-perf-bench", ("--linux-oracle", "--quiet")),
    Oracle("curie-redteam", "curie-redteam", ("--linux-oracle", "--quiet")),
    Oracle("curie-redteam-race-torture", "curie-redteam", ("--linux-oracle", "--race-torture", "--quiet")),
    Oracle("curie-diff-fuzz", "curie-diff-fuzz", ("--linux-oracle", "--quiet")),
    Oracle("curie-zfs-oracle", "curie-zfs-oracle", ("generate", "--suite", "m1", "--out", "{tmp}")),
    Oracle("curie-chaos-monkey", "curie-chaos-monkey", ("--mode", "storage", "--quiet")),
    Oracle("curie-cyrene-readiness", "curie-cyrene-readiness", ("--quiet",), x86_64_v4=True),
)


KVM_GET_API_VERSION = 0xAE00
KVM_API_VERSION = 12


def kvm_available(path: str = "/dev/kvm") -> bool:
    """True only if `path` opens read-write and answers as a KVM device."""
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


def x86_64_v4_available(cpuinfo: str = "/proc/cpuinfo") -> bool:
    try:
        text = Path(cpuinfo).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    for line in text.splitlines():
        if line.startswith("flags"):
            flags = set(line.split(":", 1)[-1].split())
            return all(f in flags for f in X86_64_V4_FLAGS)
    return False


def skip_reason(
    oracle: Oracle,
    *,
    excluded: bool,
    has_kvm: bool,
    has_v4: bool,
    has_required_env: bool = True,
) -> str | None:
    if excluded:
        return "excluded"
    if oracle.kvm and not has_kvm:
        return "no-kvm"
    if oracle.x86_64_v4 and not has_v4:
        return "no-x86-64-v4"
    if oracle.requires_env and not has_required_env:
        return "no-" + oracle.requires_env.removeprefix("CURIE_").lower().replace("_", "-")
    return None


def classify(oracle: Oracle, rc: int, stdout: str) -> tuple[str, str | None]:
    """Maps an oracle exit to a verdict. Only an explicit BLOCKED report is a scaffold."""
    if rc == 0:
        return "pass", None
    if oracle.scaffold and rc == SCAFFOLD_EXIT:
        try:
            payload = json.loads(stdout)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict) and payload.get("status") == "BLOCKED":
            return "scaffold", str(payload.get("blocker") or "BLOCKED")
        return "fail", "exit 2 without a BLOCKED report"
    return "fail", f"exit {rc}"


def _extra_args_for(oracle: Oracle) -> list[str]:
    if oracle.name == "curie-zts-runner":
        moss_zfs_cli = os.environ.get("CURIE_MOSS_ZFS_CLI")
        return ["--moss-zfs-cli", moss_zfs_cli] if moss_zfs_cli else []
    if oracle.name != "curie-cyrene-hw-oracle":
        return []
    extra: list[str] = []
    moss_dir = os.environ.get("CURIE_MOSS_KERNEL_DIR")
    if moss_dir:
        extra.extend(["--check-matrix", "--moss-kernel", moss_dir])
    kernel_bin = os.environ.get("CURIE_MOSS_KERNEL_BIN")
    if kernel_bin:
        extra.extend(["--qemu-boot-kernel", kernel_bin])
    sysfs_dir = os.environ.get("CURIE_COMPARE_SYSFS")
    if sysfs_dir:
        extra.extend(["--compare-sysfs", sysfs_dir])
    return extra


def _classify_with_artifact(
    oracle: Oracle,
    rc: int,
    stdout: str,
    artifact_payload: dict | None,
) -> tuple[str, str | None]:
    if (
        oracle.name == "curie-eac-oracle"
        and rc == SCAFFOLD_EXIT
        and isinstance(artifact_payload, dict)
        and artifact_payload.get("schema") == "curie-eac-oracle/v1"
        and artifact_payload.get("accounting_ok") is True
        and isinstance(artifact_payload.get("overall"), dict)
        and artifact_payload["overall"].get("verdict") == "incomplete"
    ):
        inv = artifact_payload.get("inventory") or {}
        return (
            "skipped:no-eac-guest",
            f"EAC oracle matrix validated ({inv.get('gate_count')} gates); live guest/HSM enrollment not executed",
        )
    if (
        oracle.name == "curie-asym-sched-oracle"
        and rc == SCAFFOLD_EXIT
        and isinstance(artifact_payload, dict)
        and artifact_payload.get("schema") == "curie-asym-sched-oracle/v1"
        and artifact_payload.get("accounting_ok") is True
        and isinstance(artifact_payload.get("overall"), dict)
        and artifact_payload["overall"].get("verdict") == "incomplete"
    ):
        inv = artifact_payload.get("inventory") or {}
        return (
            "skipped:no-asym-sched-guest",
            f"Asym-sched oracle matrix validated ({inv.get('topology_count')} topologies); live guest/multi-arch HW runs not executed",
        )
    if (
        oracle.name == "curie-cuda-oracle"
        and rc == SCAFFOLD_EXIT
        and isinstance(artifact_payload, dict)
        and artifact_payload.get("schema") == "curie-cuda-oracle/v1"
        and artifact_payload.get("accounting_ok") is True
        and isinstance(artifact_payload.get("overall"), dict)
        and artifact_payload["overall"].get("verdict") == "incomplete"
    ):
        inv = artifact_payload.get("inventory") or {}
        return (
            "skipped:no-cuda-guest",
            f"CUDA SDK oracle matrix validated ({inv.get('suite_count')} suites); live NVIDIA/Linux v7.4 A/B run not executed",
        )
    if (
        oracle.name == "curie-gpu-vulkan-oracle"
        and rc == SCAFFOLD_EXIT
        and isinstance(artifact_payload, dict)
        and artifact_payload.get("schema") == "curie-gpu-vulkan-oracle/v1"
        and artifact_payload.get("accounting_ok") is True
        and isinstance(artifact_payload.get("overall"), dict)
        and artifact_payload["overall"].get("verdict") == "incomplete"
    ):
        inv = artifact_payload.get("inventory") or {}
        return (
            "skipped:no-gpu-vulkan-guest",
            f"Vulkan 1.4 GPU oracle matrix validated ({inv.get('suite_count')} suites); live wgpu/Burn/CubeCL/coop-matrix run not executed",
        )
    if (
        oracle.name == "curie-net-oracle"
        and rc == SCAFFOLD_EXIT
        and isinstance(artifact_payload, dict)
        and artifact_payload.get("schema") == "curie-net-oracle/v1"
        and artifact_payload.get("accounting_ok") is True
        and isinstance(artifact_payload.get("overall"), dict)
        and artifact_payload["overall"].get("verdict") == "incomplete"
    ):
        return (
            "skipped:no-net-guest",
            "Sovereign network oracle matrix validated (plan); live Firecracker/QEMU/SSH guest run not executed",
        )
    if oracle.name == "curie-bpf-oracle" and rc == 0:
        if (
            isinstance(artifact_payload, dict)
            and artifact_payload.get("schema") == "curie-bpf-oracle-run/v1"
            and artifact_payload.get("ratchet_ok") is True
        ):
            mode = artifact_payload.get("mode")
            if mode == "dry-run":
                return (
                    "skipped:no-bpf-guest",
                    "eBPF oracle ratchet validated (dry-run); live host/guest probe not executed",
                )
            if mode in ("host-probe", "linux-oracle", "moss-kernel"):
                return "pass", None
            return "fail", f"curie-bpf-oracle exited 0 with unexpected mode {mode!r}"
        return "fail", "curie-bpf-oracle exited 0 without valid passing ratchet artifact"
    if (
        oracle.name == "curie-zts-live"
        and rc == SCAFFOLD_EXIT
        and isinstance(artifact_payload, dict)
        and artifact_payload.get("schema") == "curie-zts-live/v1"
        and artifact_payload.get("accounting_ok") is True
        and isinstance(artifact_payload.get("overall"), dict)
        and artifact_payload["overall"].get("verdict") == "incomplete"
    ):
        inv = artifact_payload.get("inventory") or {}
        return (
            "skipped:no-zts-guest",
            f"181-suite live ZTS accounting verified ({inv.get('suite_count')} suites / {inv.get('total_ksh_tests')} scripts); guest execution not run",
        )
    if (
        oracle.name == "curie-browser-oracle"
        and rc == SCAFFOLD_EXIT
        and isinstance(artifact_payload, dict)
        and isinstance(artifact_payload.get("overall"), dict)
        and artifact_payload["overall"].get("verdict") == "incomplete"
        and artifact_payload.get("stage2_exemptions") == 0
    ):
        tiers = artifact_payload.get("tiers") or {}
        if tiers.get("sandbox_probe") == "pass":
            return (
                "skipped:no-live-browsers",
                "Stage 2 host sandbox probe passed (zero exemptions); live Wayland browser runs skipped",
            )
    if (
        oracle.name == "curie-cyrene-hw-oracle"
        and rc == SCAFFOLD_EXIT
        and isinstance(artifact_payload, dict)
        and isinstance(artifact_payload.get("overall"), dict)
        and artifact_payload["overall"].get("verdict") == "incomplete"
    ):
        tiers = artifact_payload.get("tiers") or {}
        if tiers.get("static_source_matrix") == "skipped:not-requested" and tiers.get("emulated_qemu_q35") == "pass":
            return "skipped:no-moss-kernel", "QEMU q35 probe passed; set CURIE_MOSS_KERNEL_DIR to run matrix check"
        if tiers.get("emulated_qemu_q35") == "skipped:no-qemu":
            return "skipped:no-qemu", "qemu-system-x86_64 not available"
    return classify(oracle, rc, stdout)


def run_oracle(
    oracle: Oracle,
    binary: str,
    timeout: float,
    *,
    artifact_out_dir: Path | None = None,
) -> dict:
    with tempfile.TemporaryDirectory(prefix="curie-assurance-gate.") as td:
        tmp_out = Path(td) / "out"
        if oracle.name in ("curie-zts-runner", "curie-bpf-oracle"):
            # curie-zts-runner and curie-bpf-oracle write output files without creating parent directories.
            tmp_out.mkdir(parents=True, exist_ok=True)
        cmd = [
            binary,
            *(a.replace("{tmp}", str(tmp_out)) for a in oracle.args),
            *_extra_args_for(oracle),
        ]
        start = time.monotonic()
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return _result(oracle, "fail", None, start, f"timed out after {timeout:g}s", cmd)
        except OSError as err:
            return _result(oracle, "fail", None, start, f"cannot execute: {err}", cmd)

        artifact_payload: dict | None = None
        artifact_path: Path | None = None
        if oracle.json_artifact:
            candidate = tmp_out / oracle.json_artifact
            if candidate.is_file():
                artifact_path = candidate
                try:
                    loaded = json.loads(candidate.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        artifact_payload = loaded
                except (OSError, json.JSONDecodeError):
                    artifact_payload = None

        verdict, detail = _classify_with_artifact(oracle, proc.returncode, proc.stdout, artifact_payload)
        res = _result(oracle, verdict, proc.returncode, start, detail, cmd)
        if artifact_payload is not None and oracle.json_artifact:
            if oracle.name == "curie-zts-runner":
                summary: dict = {
                    "name": oracle.json_artifact,
                    "schema_version": artifact_payload.get("schema_version"),
                    "openzfs_version": artifact_payload.get("openzfs_version"),
                    "inventory": artifact_payload.get("inventory"),
                    "summary": artifact_payload.get("summary"),
                    "prioritized_gaps": artifact_payload.get("prioritized_gaps", []),
                }
            elif oracle.name == "curie-zswap-bench":
                summary = {
                    "name": oracle.json_artifact,
                    "schema": artifact_payload.get("schema"),
                    "mode": artifact_payload.get("mode"),
                    "telemetry": artifact_payload.get("telemetry"),
                    "metrics": artifact_payload.get("metrics"),
                    "overall": artifact_payload.get("overall"),
                    "gaps": artifact_payload.get("gaps", []),
                }
            elif oracle.name == "curie-secprofile-on-off-bench":
                summary = {
                    "name": oracle.json_artifact,
                    "schema": artifact_payload.get("schema"),
                    "mode": artifact_payload.get("mode"),
                    "scope": artifact_payload.get("scope"),
                    "metrics": artifact_payload.get("metrics"),
                    "overall": artifact_payload.get("overall"),
                    "gaps": artifact_payload.get("gaps", []),
                }
            elif oracle.name == "curie-eac-oracle":
                summary = {
                    "name": oracle.json_artifact,
                    "schema": artifact_payload.get("schema"),
                    "mode": artifact_payload.get("mode"),
                    "inventory": artifact_payload.get("inventory"),
                    "summary": artifact_payload.get("summary"),
                    "accounting_ok": artifact_payload.get("accounting_ok"),
                    "overall": artifact_payload.get("overall"),
                    "gaps": artifact_payload.get("gaps", []),
                }
            elif oracle.name == "curie-asym-sched-oracle":
                summary = {
                    "name": oracle.json_artifact,
                    "schema": artifact_payload.get("schema"),
                    "mode": artifact_payload.get("mode"),
                    "inventory": artifact_payload.get("inventory"),
                    "summary": artifact_payload.get("summary"),
                    "accounting_ok": artifact_payload.get("accounting_ok"),
                    "overall": artifact_payload.get("overall"),
                    "gaps": artifact_payload.get("gaps", []),
                }
            elif oracle.name == "curie-net-oracle":
                summary = {
                    "name": oracle.json_artifact,
                    "schema": artifact_payload.get("schema"),
                    "summary": artifact_payload.get("summary"),
                    "overall": artifact_payload.get("overall"),
                    "gaps": artifact_payload.get("gaps", []),
                }
            elif oracle.name == "curie-bpf-oracle":
                summary = {
                    "name": oracle.json_artifact,
                    "schema": artifact_payload.get("schema"),
                    "mode": artifact_payload.get("mode"),
                    "ratchet_ok": artifact_payload.get("ratchet_ok"),
                    "reasons": artifact_payload.get("reasons", []),
                }
            elif oracle.name == "curie-zts-live":
                summary = {
                    "name": oracle.json_artifact,
                    "schema": artifact_payload.get("schema"),
                    "openzfs_version": artifact_payload.get("openzfs_version"),
                    "inventory": artifact_payload.get("inventory"),
                    "summary": artifact_payload.get("summary"),
                    "accounting_ok": artifact_payload.get("accounting_ok"),
                    "overall": artifact_payload.get("overall"),
                    "gaps": artifact_payload.get("gaps", []),
                }
            elif oracle.name == "cyrene-stage0-preflight":
                summary = {
                    "name": oracle.json_artifact,
                    "schema": artifact_payload.get("schema"),
                    "checks": artifact_payload.get("checks", []),
                    "overall": artifact_payload.get("overall"),
                }
            else:
                summary = {
                    "name": oracle.json_artifact,
                    "schema": artifact_payload.get("schema"),
                    "tiers": artifact_payload.get("tiers"),
                    "overall": artifact_payload.get("overall"),
                    "gaps": artifact_payload.get("gaps", []),
                }
            if artifact_out_dir is not None and artifact_path is not None:
                artifact_out_dir.mkdir(parents=True, exist_ok=True)
                dest = artifact_out_dir / oracle.json_artifact
                shutil.copyfile(artifact_path, dest)
                summary["path"] = str(dest)
            res["artifact"] = summary
        if verdict == "fail":
            res["stderr_tail"] = proc.stderr.splitlines()[-5:]
        return res


def _result(oracle: Oracle, verdict: str, rc: int | None, start: float, detail: str | None, cmd: list[str]) -> dict:
    res: dict = {
        "oracle": oracle.name,
        "verdict": verdict,
        "rc": rc,
        "duration_s": round(time.monotonic() - start, 2),
        "command": cmd,
    }
    if detail:
        res["detail"] = detail
    return res


def overall(results: Sequence[dict]) -> dict:
    counts: dict[str, int] = {"pass": 0, "fail": 0, "scaffold": 0, "skipped": 0}
    for r in results:
        counts[r["verdict"].split(":", 1)[0]] += 1
    if counts["fail"]:
        verdict = "fail"
    elif counts["pass"] == len(results) and results:
        verdict = "pass"
    else:
        verdict = "incomplete"
    return {"verdict": verdict, "counts": counts, "total": len(results)}


def exit_code(verdict: str) -> int:
    return {"pass": EXIT_PASS, "fail": EXIT_FAIL}.get(verdict, EXIT_INCOMPLETE)


def run_gate(
    oracles: Sequence[Oracle],
    *,
    only: set[str],
    skip: set[str],
    timeout: float,
    has_kvm: bool,
    has_v4: bool,
    resolve: Callable[[Oracle], str],
    progress: Callable[[str], None] = lambda _msg: None,
    artifact_out_dir: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict:
    lookup = os.environ if env is None else env
    results = []
    for oracle in oracles:
        excluded = oracle.name in skip or bool(only and oracle.name not in only)
        has_req = not oracle.requires_env or bool(lookup.get(oracle.requires_env))
        reason = skip_reason(oracle, excluded=excluded, has_kvm=has_kvm, has_v4=has_v4, has_required_env=has_req)
        if reason:
            results.append({"oracle": oracle.name, "verdict": f"skipped:{reason}", "rc": None})
            continue
        progress(f"curie-assurance-gate: running {oracle.name}")
        res = run_oracle(oracle, resolve(oracle), timeout, artifact_out_dir=artifact_out_dir)
        progress(f"curie-assurance-gate: {oracle.name}: {res['verdict']} ({res['duration_s']}s)")
        results.append(res)
    return {
        "schema": SCHEMA,
        "host": {"kvm": has_kvm, "x86_64_v4": has_v4},
        "oracles": results,
        "absent": list(ABSENT),
        "overall": overall(results),
    }


def build_parser() -> argparse.ArgumentParser:
    names = [o.name for o in ORACLES]
    ap = argparse.ArgumentParser(prog="curie-assurance-gate", description=__doc__.splitlines()[0])
    ap.add_argument("--only", action="append", default=[], choices=names, help="Run only this oracle (repeatable)")
    ap.add_argument("--skip", action="append", default=[], choices=names, help="Report this oracle as skipped:excluded")
    ap.add_argument("--timeout", type=float, default=1800.0, help="Per-oracle timeout in seconds (default: 1800)")
    ap.add_argument("--out", default=None, help="Also write the JSON verdict to this path")
    ap.add_argument("--list", action="store_true", help="Print the oracle inventory as JSON and exit 0")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.list:
        inventory = [
            {"oracle": o.name, "app": o.app, "args": list(o.args), "kvm": o.kvm, "x86_64_v4": o.x86_64_v4, "scaffold": o.scaffold, "env": o.env}
            for o in ORACLES
        ]
        print(json.dumps({"schema": SCHEMA, "oracles": inventory, "absent": list(ABSENT)}, indent=2))
        return EXIT_PASS

    out_path = Path(args.out) if args.out else None
    report = run_gate(
        ORACLES,
        only=set(args.only),
        skip=set(args.skip),
        timeout=args.timeout,
        has_kvm=kvm_available(),
        has_v4=x86_64_v4_available(),
        resolve=lambda o: os.environ.get(o.env, o.app),
        progress=lambda msg: print(msg, file=sys.stderr, flush=True),
        artifact_out_dir=out_path.parent if out_path else None,
    )
    rendered = json.dumps(report, indent=2) + "\n"
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return exit_code(report["overall"]["verdict"])


if __name__ == "__main__":
    raise SystemExit(main())
