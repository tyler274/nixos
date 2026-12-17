#!/usr/bin/env python3
"""Unified Cyrene Readiness & Compatibility Dashboard (`.#curie-cyrene-readiness`).

Aggregates:
  1. `.#curie-abi-oracle` (60-case POSIX/Linux/Proton/Wayland/pjdfstest ABI)
  2. `.#curie-abi-oracle --capability-sandbox` (4-case M8.1/M8.2 capability/KVM/Landlock)
  3. `.#curie-distro-oracle --distro-matrix all` (Debian, Fedora, Bazzite, CachyOS)
  4. `.#curie-rt-bench` (`pi`/`dl`, `--segv-recovery`, `--cpu-features`)
  5. Optional `.#curie-redteam` conformance and race-torture suites
into one structured JSON summary report for Linux oracle or `--kernel <moss.elf>`.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Sequence

from curie_redteam import compare_with_ratchet, linux_reference_error


def build_suite_commands(args: argparse.Namespace) -> dict[str, list[str]]:
    cmds: dict[str, list[str]] = {}
    kernel_args = ["--diff", "--kernel", str(Path(args.kernel).resolve())] if args.kernel else ["--linux-oracle"]
    rt_kernel_args = ["--kernel", str(Path(args.kernel).resolve())] if args.kernel else ["--linux-oracle"]

    if not args.skip_abi:
        cmds["abi_oracle"] = [args.abi_oracle_bin, *kernel_args, "--quiet"]
    if not args.skip_cap:
        cmds["capability_sandbox"] = [args.abi_oracle_bin, "--capability-sandbox", *kernel_args, "--quiet"]
    if not args.skip_distro:
        cmds["distro_matrix"] = [args.distro_oracle_bin, "--distro-matrix", "all", *kernel_args, "--quiet"]
    if not args.skip_rt:
        cmds["rt_pi_dl"] = [args.rt_bench_bin, *rt_kernel_args, "--require-pi", "--require-deadline", "--quiet"]
        cmds["rt_segv_recovery"] = [args.rt_bench_bin, *rt_kernel_args, "--segv-recovery", "--quiet"]
        cmds["rt_cpu_features"] = [args.rt_bench_bin, *rt_kernel_args, "--cpu-features", "--quiet"]
    m10_gate = bool(getattr(args, "cyrene_m10_gate", False))
    if m10_gate or args.include_zfs_boot:
        if not args.kernel:
            raise ValueError("--include-zfs-boot / --cyrene-m10-gate requires --kernel <moss.elf>")
        k_resolved = str(Path(args.kernel).resolve())
        cmds["zfs_boot_virtio"] = [args.qemu_debug_bin, "--moss-zfs-boot-test", "--zfs-bus", "virtio", "--kernel", k_resolved, "--quiet"]
        cmds["zfs_boot_nvme"] = [args.qemu_debug_bin, "--moss-zfs-boot-test", "--zfs-bus", "nvme", "--kernel", k_resolved, "--quiet"]
    if m10_gate or args.include_zfs_rw:
        if not args.kernel:
            raise ValueError("--include-zfs-rw / --cyrene-m10-gate requires --kernel <moss.elf>")
        k_resolved = str(Path(args.kernel).resolve())
        cmds["zfs_boot_rw"] = [args.qemu_debug_bin, "--moss-zfs-boot-test", "--zfs-rw", "--kernel", k_resolved, "--quiet"]
    if m10_gate or args.include_gpu_input:
        cmds["gpu_input"] = [args.qemu_debug_bin, "--moss-drm-uinput-test", *rt_kernel_args, "--quiet"]
    if m10_gate or args.include_nested_vmm:
        cmds["nested_vmm"] = [args.qemu_debug_bin, "--nested-vmm-test", *rt_kernel_args, "--quiet"]
    if m10_gate or args.include_perf_bench:
        cmds["perf_bench"] = [args.perf_bench_bin, *kernel_args, "--quiet"]
    if m10_gate or args.include_desktop_runtime:
        cmds["desktop_runtime"] = [args.abi_oracle_bin, "--desktop-runtime-test", *kernel_args, "--quiet"]
    if m10_gate or args.include_redteam:
        cmds["redteam"] = [args.redteam_bin, *kernel_args, "--quiet"]
    if m10_gate or args.include_race_torture:
        cmds["race_torture"] = [args.redteam_bin, "--race-torture", *kernel_args, "--quiet"]
    if getattr(args, "include_zfs_redteam", False):
        if not args.moss_zfs_bin:
            raise ValueError("--include-zfs-redteam requires --moss-zfs-bin <path> (or MOSS_ZFS_BIN)")
        cmds["zfs_redteam"] = [
            args.zfs_oracle_bin,
            "redteam-audit",
            "--moss-zfs-bin",
            str(Path(args.moss_zfs_bin).resolve()),
        ]
    return cmds


def check_redteam_coverage(report: dict, *, is_moss: bool) -> str | None:
    ratchet = Path(os.environ.get("CURIE_REDTEAM_RATCHET", Path(__file__).with_name("security-ratchet.json")))
    baseline = json.loads(ratchet.read_text(encoding="utf-8"))
    expected = set(baseline["cases"])
    if len(expected) != 26:
        return "Expected 26 cases in the security ratchet"
    targets = ("linux", "moss") if is_moss else ("linux",)
    for target in targets:
        result = report.get(target)
        if not isinstance(result, dict) or not isinstance(result.get("cases"), list):
            return f"Missing {target} conformance cases"
        if target == "linux":
            error = linux_reference_error(result, expected)
            if error:
                return error
            continue
        cases = result["cases"]
        names = {c["name"] for c in cases if isinstance(c, dict) and isinstance(c.get("name"), str)}
        if not expected or names != expected or len(cases) != len(expected) or result.get("total") != len(expected):
            return f"Expected {len(expected)} distinct {target} cases matching the security ratchet"
        statuses = [c.get("status") for c in cases]
        if any(status not in ("pass", "skip", "fail") for status in statuses):
            return f"Invalid {target} conformance status"
        if result.get("passed") != statuses.count("pass"):
            return f"Inconsistent {target} conformance pass count"
    if is_moss:
        diff = report.get("diff")
        comparison = compare_with_ratchet(report["moss"], baseline, report["linux"])
        if not isinstance(diff, dict) or diff.get("summary") != comparison["summary"]:
            return "Missing or inconsistent security ratchet comparison"
        if diff.get("passed") is not True or not comparison["passed"]:
            return "Security ratchet comparison failed"
    return None


def run_json_suite(name: str, cmd: Sequence[str], expect_json: bool = True) -> dict:
    proc = subprocess.run(list(cmd), capture_output=True, text=True)
    payload: dict | None = None
    if expect_json and proc.stdout.strip():
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            idx = proc.stdout.find("{")
            if idx >= 0:
                try:
                    payload = json.loads(proc.stdout[idx:])
                except json.JSONDecodeError:
                    payload = None
    if not isinstance(payload, dict):
        payload = None
    stderr = proc.stderr.splitlines()
    passed = proc.returncode == 0
    if name == "redteam" and payload is not None:
        error = check_redteam_coverage(payload, is_moss="--diff" in cmd)
        if error:
            stderr.append(error)
        passed = passed and error is None and payload.get("passed") is True
    elif expect_json:
        passed = passed and payload is not None and bool(payload.get("passed", True))
    return {
        "suite": name,
        "rc": proc.returncode,
        "passed": passed,
        "report": payload,
        "stderr_tail": stderr[-5:],
    }


def capability_score(report: dict, is_moss: bool) -> dict:
    target = report.get("moss" if is_moss else "linux") or {}
    diff = report.get("diff") or {}
    summary = diff.get("summary") or {}
    score = {
        "passed": summary.get("target_passed") if is_moss else target.get("passed"),
        "total": summary.get("target_total") if is_moss else target.get("total"),
    }
    if is_moss:
        for key in ("linux_passed", "linux_total", "ratchet_required", "known_gaps", "regressions"):
            score[key] = summary.get(key)

    # A passing comparison can include both skips and failures. Missing case
    # details in older reports must not be mistaken for zero failures.
    cases = target.get("cases")
    if not isinstance(cases, list) or not cases or len(cases) != score["total"]:
        return score
    if not all(
        isinstance(c, dict) and isinstance(c.get("name"), str) and c["name"].isidentifier()
        and c.get("status") in ("pass", "skip", "fail")
        for c in cases
    ):
        return score
    if len({c["name"] for c in cases}) != len(cases) or sum(c["status"] == "pass" for c in cases) != score["passed"]:
        return score
    for status, key in (("skip", "skipped"), ("fail", "failed")):
        names = [c["name"] for c in cases if c["status"] == status]
        score[key] = len(names)
        score[f"{key}_cases"] = names
    return score


def summarize_results(results: dict[str, dict], is_moss: bool) -> dict:
    score: dict[str, object] = {}

    if "abi_oracle" in results:
        rep = results["abi_oracle"].get("report") or {}
        if is_moss:
            summ = (rep.get("diff") or {}).get("summary") or {}
            score["abi_oracle"] = {
                "passed": summ.get("target_passed"),
                "total": summ.get("target_total"),
                "linux_passed": summ.get("linux_passed"),
                "regressions": summ.get("regressions"),
            }
        else:
            lin = rep.get("linux") or {}
            score["abi_oracle"] = {"passed": lin.get("passed"), "total": lin.get("total")}

    if "capability_sandbox" in results:
        rep = results["capability_sandbox"].get("report") or {}
        score["capability_sandbox"] = capability_score(rep, is_moss)

    if "desktop_runtime" in results:
        rep = results["desktop_runtime"].get("report") or {}
        if is_moss:
            summ = (rep.get("diff") or {}).get("summary") or {}
            score["desktop_runtime"] = {
                "passed": summ.get("target_passed"),
                "total": summ.get("target_total"),
                "linux_passed": summ.get("linux_passed"),
                "regressions": summ.get("regressions"),
            }
        else:
            lin = rep.get("linux") or {}
            score["desktop_runtime"] = {"passed": lin.get("passed"), "total": lin.get("total")}

    if "distro_matrix" in results:
        rep = results["distro_matrix"].get("report") or {}
        if is_moss:
            moss_d = rep.get("moss") or {}
            lin_d = rep.get("linux") or {}
            score["distro_matrix"] = {
                "passed": moss_d.get("passed"),
                "gaps": moss_d.get("gaps"),
                "total": moss_d.get("total"),
                "linux_passed": lin_d.get("passed"),
            }
        else:
            lin_d = rep.get("linux") or {}
            score["distro_matrix"] = {"passed": lin_d.get("passed"), "total": lin_d.get("total")}

    rt_keys = [k for k in ("rt_pi_dl", "rt_segv_recovery", "rt_cpu_features") if k in results]
    if rt_keys:
        score["rt_bench"] = {k: results[k]["passed"] for k in rt_keys}

    hw_keys = [k for k in ("zfs_boot_virtio", "zfs_boot_nvme", "zfs_boot_rw", "gpu_input", "nested_vmm") if k in results]
    if hw_keys:
        score["hardware"] = {k: results[k]["passed"] for k in hw_keys}

    if "perf_bench" in results:
        pb_rep = results["perf_bench"].get("report") or {}
        score["perf_bench"] = {
            "passed": results["perf_bench"]["passed"],
            "ratchet_passed": (pb_rep.get("ratchet") or {}).get("passed"),
        }

    if "redteam" in results:
        rep = results["redteam"].get("report") or {}
        if is_moss:
            diff = rep.get("diff")
            summ = diff.get("summary") if isinstance(diff, dict) else None
            if not isinstance(summ, dict):
                summ = {}
            score["redteam"] = {
                "passed": summ.get("target_passed"),
                "total": summ.get("target_total"),
                "linux_passed": summ.get("linux_passed"),
                "regressions": summ.get("regressions"),
                "ratchet_required": summ.get("ratchet_required"),
                "known_gaps": summ.get("known_gaps"),
            }
        else:
            lin = rep["linux"] if isinstance(rep.get("linux"), dict) else {}
            cases = lin.get("cases")
            score["redteam"] = {
                "passed": lin.get("passed"),
                "total": lin.get("total"),
                "skipped": sum(c.get("status") == "skip" for c in cases if isinstance(c, dict))
                if isinstance(cases, list) else None,
            }

    if "race_torture" in results:
        rep = results["race_torture"].get("report") or {}
        if is_moss:
            summ = (rep.get("diff") or {}).get("summary") or {}
            score["race_torture"] = {
                "passed": summ.get("target_passed"),
                "total": summ.get("target_total"),
                "linux_passed": summ.get("linux_passed"),
                "regressions": summ.get("regressions"),
            }
        else:
            lin = rep.get("linux") or {}
            score["race_torture"] = {"passed": lin.get("passed"), "total": lin.get("total")}

    if "zfs_redteam" in results:
        rep = results["zfs_redteam"].get("report") or {}
        score["zfs_redteam"] = {
            "passed": rep.get("passed_checks"),
            "total": rep.get("total_checks"),
            "ok": results["zfs_redteam"]["passed"],
        }

    suites_passed = sum(1 for r in results.values() if r["passed"])
    score["suites_passed"] = suites_passed
    score["suites_total"] = len(results)
    return {
        "schema_version": 1,
        "target": "moss" if is_moss else "linux-oracle",
        "overall_passed": suites_passed == len(results),
        "score": score,
        "suites": results,
    }


def render_markdown_summary(summary: dict) -> str:
    target = summary.get("target", "unknown")
    overall = "PASS" if summary.get("overall_passed") else "FAIL"
    score = summary.get("score") or {}
    suites = summary.get("suites") or {}

    lines = [
        "# Cyrene Readiness Dashboard",
        "",
        f"- **Target**: `{target}`",
        f"- **Overall Verdict**: **{overall}** ({score.get('suites_passed', 0)}/{score.get('suites_total', len(suites))} suites passed)",
        "",
        "| Suite | Status | Score / Detail |",
        "| --- | --- | --- |",
    ]
    for name, res in suites.items():
        st = "PASS" if res.get("passed") else "FAIL"
        detail = f"rc={res.get('rc')}"
        sc = score.get(name)
        if isinstance(sc, dict):
            if name == "capability_sandbox":
                st = f"Gate {st}"
                if sc.get("passed") is not None and sc.get("total") is not None:
                    detail = f"{sc['passed']}/{sc['total']} cases passed"
                if "skipped" not in sc:
                    detail += ", case details unavailable"
                else:
                    for key in ("skipped", "failed"):
                        detail += f", {key}={sc[key]}"
                        if sc[f"{key}_cases"]:
                            names = ", ".join(f"`{case}`" for case in sc[f"{key}_cases"])
                            detail += f" ({names})"
                for key in ("known_gaps", "regressions", "ratchet_required"):
                    if sc.get(key) is not None:
                        detail += f", {key.replace('_', ' ')}={sc[key]}"
            elif "passed" in sc and "total" in sc:
                detail = f"{sc['passed']}/{sc['total']}"
                if sc.get("regressions") is not None:
                    detail += f" (regressions={sc['regressions']})"
                if name == "redteam":
                    if sc.get("known_gaps") is not None:
                        detail += f", known gaps={sc['known_gaps']}, required={sc['ratchet_required']}"
                    if sc.get("skipped") is not None:
                        detail += f", skipped={sc['skipped']}"
            elif name == "perf_bench":
                detail = f"passed={sc.get('passed')}, regressions={sc.get('regressions')}"
                rep = res.get("report") or {}
                tel = (rep.get("moss") or rep.get("linux") or {}).get("telemetry")
                if isinstance(tel, dict):
                    detail += f", moss_trace={tel.get('moss_trace_magic')}, perf_event={tel.get('perf_event_open_ok')}"
        lines.append(f"| `{name}` | **{st}** | {detail} |")
    return "\n".join(lines) + "\n"


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--kernel", default=None, help="Optional Moss kernel ELF (runs differential/Moss mode)")
    ap.add_argument("--abi-oracle-bin", default=os.environ.get("CURIE_ABI_ORACLE_BIN", "curie-abi-oracle"))
    ap.add_argument("--distro-oracle-bin", default=os.environ.get("CURIE_DISTRO_ORACLE_BIN", "curie-distro-oracle"))
    ap.add_argument("--rt-bench-bin", default=os.environ.get("CURIE_RT_BENCH_BIN", "curie-rt-bench"))
    ap.add_argument("--qemu-debug-bin", default=os.environ.get("CURIE_QEMU_DEBUG_BIN", "curie-qemu-debug"))
    ap.add_argument("--perf-bench-bin", default=os.environ.get("CURIE_PERF_BENCH_BIN", "curie-perf-bench"))
    ap.add_argument("--redteam-bin", default=os.environ.get("CURIE_REDTEAM_BIN", "curie-redteam"))
    ap.add_argument("--zfs-oracle-bin", default=os.environ.get("CURIE_ZFS_ORACLE_BIN", "curie-zfs-oracle"))
    ap.add_argument("--moss-zfs-bin", default=os.environ.get("MOSS_ZFS_BIN"))
    ap.add_argument("--skip-abi", action="store_true", help="Skip 68-case ABI oracle")
    ap.add_argument("--skip-cap", action="store_true", help="Skip 4-case capability sandbox oracle")
    ap.add_argument("--skip-distro", action="store_true", help="Skip 4-distro profile matrix")
    ap.add_argument("--skip-rt", action="store_true", help="Skip RT bench / SEGV / CPU features")
    ap.add_argument("--include-zfs-boot", action="store_true", help="Include QEMU --moss-zfs-boot-test (virtio + nvme, requires --kernel)")
    ap.add_argument("--include-zfs-rw", action="store_true", help="Include QEMU --moss-zfs-boot-test --zfs-rw (requires --kernel)")
    ap.add_argument("--include-gpu-input", action="store_true", help="Include QEMU --moss-drm-uinput-test (virtio-gpu + uinput)")
    ap.add_argument("--include-nested-vmm", action="store_true", help="Include QEMU --nested-vmm-test (M8.5 nested KVM oracle)")
    ap.add_argument("--include-perf-bench", action="store_true", help="Include .#curie-perf-bench differential benchmark")
    ap.add_argument("--include-desktop-runtime", action="store_true", help="Include .#curie-abi-oracle --desktop-runtime-test (Wayland/Container/ntsync/DRM/uinput)")
    ap.add_argument("--include-redteam", action="store_true", help="Include .#curie-redteam exploit-mitigation oracle")
    ap.add_argument("--include-race-torture", action="store_true", help="Include .#curie-redteam --race-torture multi-threaded stress oracle")
    ap.add_argument("--include-zfs-redteam", action="store_true", help="Include .#curie-zfs-oracle redteam-audit (requires --moss-zfs-bin)")
    ap.add_argument("--cyrene-m10-gate", action="store_true", help="Enable full M10 end-to-end Cyrene readiness gate (ZFS boot+RW, GPU/input, perf-bench, nested-vmm, desktop-runtime, redteam, race-torture)")
    ap.add_argument("--out", default=None, help="Optional path to write full JSON dashboard report")
    ap.add_argument("--markdown-summary", default=None, help="Optional path to write Markdown readiness summary")
    ap.add_argument("--quiet", action="store_true", help="Accepted for CLI parity")
    ap.add_argument("--dry-run", action="store_true", help="Print command plan JSON and exit 0")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        cmds = build_suite_commands(args)
    except ValueError as err:
        ap.error(str(err))

    if args.dry_run:
        print(
            json.dumps(
                {
                    "dry_run": True,
                    "target": "moss" if args.kernel else "linux-oracle",
                    "markdown_summary": args.markdown_summary,
                    "commands": cmds,
                },
                indent=2,
            )
        )
        return 0

    results = {
        name: run_json_suite(name, cmd, expect_json=(name not in ("zfs_boot_virtio", "zfs_boot_nvme", "zfs_boot_rw", "gpu_input", "nested_vmm")))
        for name, cmd in cmds.items()
    }
    summary = summarize_results(results, is_moss=bool(args.kernel))
    rendered = json.dumps(summary, indent=2) + "\n"
    if args.out:
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(rendered, encoding="utf-8")
    if args.markdown_summary:
        md_p = Path(args.markdown_summary)
        md_p.parent.mkdir(parents=True, exist_ok=True)
        md_p.write_text(render_markdown_summary(summary), encoding="utf-8")
    try:
        os.set_blocking(sys.stdout.fileno(), True)
    except OSError:
        pass
    print(rendered, end="")
    return 0 if summary["overall_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
