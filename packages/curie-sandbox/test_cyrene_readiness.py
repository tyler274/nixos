"""Offline unit tests for curie_cyrene_readiness dashboard aggregation and CLI dry-run."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import curie_cyrene_readiness as ccr
import curie_redteam as crt


class CurieCyreneReadinessTests(unittest.TestCase):
    def test_dry_run_linux_and_moss(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = ccr.main(["--dry-run"])
        self.assertEqual(rc, 0)
        plan = json.loads(buf.getvalue())
        self.assertTrue(plan["dry_run"])
        self.assertEqual(plan["target"], "linux-oracle")
        self.assertEqual(
            set(plan["commands"].keys()),
            {"abi_oracle", "capability_sandbox", "distro_matrix", "rt_pi_dl", "rt_segv_recovery", "rt_cpu_features"},
        )

        with tempfile.TemporaryDirectory() as td:
            moss = Path(td) / "moss.elf"
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = ccr.main(["--kernel", str(moss), "--skip-rt", "--dry-run"])
            self.assertEqual(rc2, 0)
            plan2 = json.loads(buf2.getvalue())
            self.assertEqual(plan2["target"], "moss")
            self.assertEqual(set(plan2["commands"].keys()), {"abi_oracle", "capability_sandbox", "distro_matrix"})
            self.assertIn("--diff", plan2["commands"]["abi_oracle"])

            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc3 = ccr.main(
                    [
                        "--kernel",
                        str(moss),
                        "--skip-abi",
                        "--skip-cap",
                        "--skip-distro",
                        "--skip-rt",
                        "--include-zfs-boot",
                        "--include-zfs-rw",
                        "--include-gpu-input",
                        "--include-nested-vmm",
                        "--include-perf-bench",
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc3, 0)
            plan3 = json.loads(buf3.getvalue())
            self.assertEqual(
                set(plan3["commands"].keys()),
                {"zfs_boot_virtio", "zfs_boot_nvme", "zfs_boot_rw", "gpu_input", "nested_vmm", "perf_bench"},
            )

    def test_summarize_results_moss_and_linux(self):
        moss_results = {
            "abi_oracle": {
                "suite": "abi_oracle",
                "rc": 0,
                "passed": True,
                "report": {"passed": True, "diff": {"summary": {"target_passed": 51, "target_total": 60, "linux_passed": 60, "regressions": 0}}},
            },
            "capability_sandbox": {
                "suite": "capability_sandbox",
                "rc": 0,
                "passed": True,
                "report": {"passed": True, "diff": {"summary": {"target_passed": 1, "target_total": 4, "linux_passed": 3}}},
            },
            "distro_matrix": {
                "suite": "distro_matrix",
                "rc": 0,
                "passed": True,
                "report": {"passed": True, "linux": {"passed": 4, "total": 4}, "moss": {"passed": 2, "gaps": 2, "total": 4}},
            },
        }
        moss_results["desktop_runtime"] = {
            "suite": "desktop_runtime",
            "rc": 0,
            "passed": True,
            "report": {"passed": True, "diff": {"summary": {"target_passed": 3, "target_total": 6, "linux_passed": 4, "regressions": 0}}},
        }
        summary = ccr.summarize_results(moss_results, is_moss=True)
        self.assertTrue(summary["overall_passed"])
        self.assertEqual(summary["score"]["suites_passed"], 4)
        self.assertEqual(summary["score"]["abi_oracle"]["passed"], 51)
        self.assertEqual(summary["score"]["desktop_runtime"]["passed"], 3)
        self.assertEqual(summary["score"]["distro_matrix"]["gaps"], 2)
        self.assertNotIn("failed", summary["score"]["capability_sandbox"])
        self.assertIn("1/4 cases passed, case details unavailable", ccr.render_markdown_summary(summary))

    def test_capability_gate_and_case_outcomes(self):
        import curie_abi_oracle as abi

        names = ("cap_seccomp_strict_allowlist_containment", "cap_landlock_monotonic_drop",
                 "vmm_dev_kvm_readiness", "cap_fd_close_range_cloexec_hygiene")

        def guest(statuses):
            return {"passed": statuses.count("pass"), "total": 4, "cases": [
                {"name": name, "status": status} for name, status in zip(names, statuses, strict=True)
            ]}

        linux = guest(["pass", "pass", "skip", "pass"])
        moss = guest(["pass", "fail", "skip", "pass"])
        for required in (False, True):
            with self.subTest(required=required):
                baseline = {"cases": {names[1]: "pass"} if required else {}}
                diff = abi.compare_with_ratchet(moss, baseline, linux)
                report = {"moss": moss, "linux": linux, "diff": diff, "passed": diff["passed"]}
                result = {"passed": diff["passed"], "report": report}
                summary = ccr.summarize_results({"capability_sandbox": result}, is_moss=True)
                self.assertEqual(summary["overall_passed"], not required)
                score = summary["score"]["capability_sandbox"]
                self.assertEqual((score["passed"], score["total"], score["linux_passed"]), (2, 4, 3))
                self.assertEqual(score["skipped_cases"], [names[2]])
                self.assertEqual(score["failed_cases"], [names[1]])
                self.assertEqual(score["known_gaps"], 1 if required else 2)
                self.assertEqual(score["regressions"], int(required))
                md = ccr.render_markdown_summary(summary)
                for text in ("Gate FAIL" if required else "Gate PASS", "2/4 cases passed",
                             f"skipped=1 (`{names[2]}`)", f"failed=1 (`{names[1]}`)",
                             f"known gaps={score['known_gaps']}", f"regressions={int(required)}",
                             f"ratchet required={int(required)}"):
                    self.assertIn(text, md)

        result = {"passed": True, "report": {"linux": linux}}
        summary = ccr.summarize_results({"capability_sandbox": result}, is_moss=False)
        self.assertIn("3/4 cases passed, skipped=1", ccr.render_markdown_summary(summary))
        self.assertEqual(summary["score"]["capability_sandbox"]["failed"], 0)
        self.assertNotIn("known_gaps", summary["score"]["capability_sandbox"])

    def test_redteam_readiness_coverage_and_gaps(self):
        ratchet = json.loads(Path(__file__).with_name("security-ratchet.json").read_text(encoding="utf-8"))
        moss = {"passed": ratchet["passed"], "total": ratchet["total"], "cases": [
            {"name": name, "status": status} for name, status in ratchet["cases"].items()
        ]}
        kvm = "kvm_invalid_memslot_and_kptr_uaccess"
        other = "noexec_mount_mmap_exec_denied"

        def reference(skipped):
            return {"passed": 26 - len(skipped), "total": 26, "cases": [
                {"name": name, "status": "skip" if name in skipped else "pass"} for name in ratchet["cases"]
            ]}

        linux = reference({kvm})

        def run(report, is_moss=False):
            args = ["--skip-abi", "--skip-cap", "--skip-distro", "--skip-rt", "--include-redteam"]
            if is_moss:
                args.extend(["--kernel", "moss.elf"])
            proc = mock.Mock(returncode=0, stdout=json.dumps(report), stderr="")
            with mock.patch.object(ccr.subprocess, "run", return_value=proc) as runner, redirect_stdout(io.StringIO()) as out:
                rc = ccr.main(args)
            runner.assert_called_once()
            self.assertIn("--diff" if is_moss else "--linux-oracle", runner.call_args.args[0])
            summary = json.loads(out.getvalue())
            self.assertEqual(rc, 0 if summary["overall_passed"] else 1)
            return summary

        for skipped, allowed in ((set(), True), ({kvm}, True), ({other}, False),
                                 ({kvm, other}, False), (set(ratchet["cases"]), False)):
            with self.subTest(skipped=skipped):
                ref = reference(skipped)
                diff = crt.compare_with_ratchet(moss, ratchet, ref)
                envelope = {"passed": True, "linux": ref}
                self.assertEqual(run(envelope)["overall_passed"], allowed)
                # Even a stale runner claiming success must not mask invalid Linux skips.
                envelope.update(moss=moss, diff={**diff, "passed": True})
                self.assertEqual(run(envelope, is_moss=True)["overall_passed"], allowed)
                self.assertEqual(diff["passed"], allowed)

        report = {"passed": True, "linux": linux}
        summary = run(report)
        self.assertTrue(summary["overall_passed"])
        self.assertIn("25/26, skipped=1", ccr.render_markdown_summary(summary))
        for cases in ([], linux["cases"][:-1], linux["cases"][1:] + linux["cases"][1:2]):
            bad = {**linux, "cases": cases}
            self.assertFalse(run({**report, "linux": bad})["overall_passed"])
        self.assertFalse(run({"linux": linux})["overall_passed"])
        self.assertFalse(run({**report, "linux": {**linux, "passed": 26}})["overall_passed"])

        failed = {**linux, "cases": [{**c, "status": "fail"} if c["name"] == kvm else c for c in linux["cases"]]}
        self.assertFalse(run({**report, "linux": failed})["overall_passed"])

        diff = crt.compare_with_ratchet(moss, ratchet, linux)
        report.update(moss=moss, diff=diff, passed=diff["passed"])
        summary = run(report, is_moss=True)
        self.assertTrue(summary["overall_passed"])
        required = ratchet["passed"]
        self.assertIn(f"known gaps={ratchet['total'] - required}, required={required}", ccr.render_markdown_summary(summary))
        self.assertFalse(run({**report, "diff": {}}, is_moss=True)["overall_passed"])
        self.assertFalse(run({**report, "moss": {}}, is_moss=True)["overall_passed"])
        for field in ("target_passed", "target_total", "linux_passed", "regressions", "known_gaps"):
            with self.subTest(field=field):
                stale = {**diff, "summary": {**diff["summary"], field: diff["summary"][field] + 1}}
                self.assertFalse(run({**report, "diff": stale}, is_moss=True)["overall_passed"])
        self.assertFalse(run({**report, "diff": {**diff, "passed": False}}, is_moss=True)["overall_passed"])

    def test_include_desktop_runtime_dry_run(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = ccr.main(["--skip-abi", "--skip-cap", "--skip-distro", "--skip-rt", "--include-desktop-runtime", "--dry-run"])
        self.assertEqual(rc, 0)
        plan = json.loads(buf.getvalue())
        self.assertEqual(set(plan["commands"].keys()), {"desktop_runtime"})
        self.assertIn("--desktop-runtime-test", plan["commands"]["desktop_runtime"])

    def test_cyrene_m10_gate_preset_requires_kernel_and_enables_all(self):
        with self.assertRaises(SystemExit):
            ccr.main(["--cyrene-m10-gate", "--dry-run"])

        with tempfile.TemporaryDirectory() as td:
            moss = Path(td) / "moss.elf"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = ccr.main(["--cyrene-m10-gate", "--kernel", str(moss), "--dry-run"])
            self.assertEqual(rc, 0)
            plan = json.loads(buf.getvalue())
            for key in ("abi_oracle", "capability_sandbox", "distro_matrix", "rt_pi_dl", "zfs_boot_virtio", "zfs_boot_nvme", "zfs_boot_rw", "gpu_input", "nested_vmm", "perf_bench", "desktop_runtime", "redteam", "race_torture"):
                self.assertIn(key, plan["commands"])

            with self.assertRaises(SystemExit):
                ccr.main(["--include-zfs-redteam", "--dry-run"])

            mzb = Path(td) / "moss-zfs"
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = ccr.main(["--include-zfs-redteam", "--moss-zfs-bin", str(mzb), "--dry-run"])
            self.assertEqual(rc2, 0)
            plan2 = json.loads(buf2.getvalue())
            self.assertIn("zfs_redteam", plan2["commands"])
            self.assertIn("redteam-audit", plan2["commands"]["zfs_redteam"])

            md_text = ccr.render_markdown_summary(
                ccr.summarize_results(
                    {
                        "abi_oracle": {"suite": "abi_oracle", "rc": 0, "passed": True, "report": {"diff": {"summary": {"target_passed": 76, "target_total": 76, "linux_passed": 76, "regressions": 0}}}},
                        "perf_bench": {"suite": "perf_bench", "rc": 0, "passed": True, "report": {"passed": True, "regressions": [], "moss": {"telemetry": {"moss_trace_magic": True, "perf_event_open_ok": True}}}},
                    },
                    is_moss=True,
                )
            )
            self.assertIn("# Cyrene Readiness Dashboard", md_text)
            self.assertIn("Overall Verdict**: **PASS**", md_text)
            self.assertIn("`abi_oracle`", md_text)
            self.assertIn("moss_trace=True", md_text)


if __name__ == "__main__":
    unittest.main()
