"""Offline unit tests for curie_rt_bench JSON parser, thresholds, and CLI dry-run."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest

import curie_rt_bench as rt


SAMPLE_SERIAL = (
    "[    0.120000] Linux version 6.18.67\r\n"
    'CURIE_RT_BENCH_JSON={"cyclictest":{"loops":300,"interval_ns":1000000,'
    '"sched_fifo":true,"overruns":0,"min_ns":12000,"avg_ns":35000,'
    '"p50_ns":31000,"p99_ns":95000,"p999_ns":140000,"max_ns":180000},'
    '"pi_mutex":{"status":"pass","errno":0,"sched_fifo":true,"completed":60,'
    '"min_ns":110000,"p50_ns":130000,"p99_ns":170000,"max_ns":210000},'
    '"sched_deadline":{"status":"pass","errno":0,"loops":40,"period_ns":4000000,'
    '"runtime_ns":1000000,"overruns":0,"min_ns":5000,"p50_ns":25000,'
    '"p99_ns":90000,"max_ns":120000}}\r\n'
    "CURIE_FC_EXIT=0\r\n"
)


class CurieRtBenchTests(unittest.TestCase):
    def test_cpu_load_requires_paired_samples_and_live_peer(self):
        args = rt.build_parser().parse_args(["--cpu-load", "--max-p99-us", "100"])
        idle = rt.parse_rt_bench_json(SAMPLE_SERIAL)["cyclictest"]
        report = {"idle": idle, "loaded": idle.copy(), "peer_batches": 1}
        self.assertEqual(rt.evaluate_cpu_load(report, args), [])
        for bad in (0, -1, True, None):
            self.assertTrue(rt.evaluate_cpu_load(dict(report, peer_batches=bad), args))
        for phase in ("idle", "loaded"):
            for bad in (None, {}, dict(idle, loops=299), dict(idle, overruns=301), dict(idle, min_ns=-1)):
                self.assertTrue(rt.evaluate_cpu_load({**report, phase: bad}, args))
            errors = rt.evaluate_cpu_load({**report, phase: dict(idle, p99_ns=150000)}, args)
            self.assertEqual(len(errors), 1)
            self.assertIn(phase, errors[0])

    def test_cpu_load_boot_args_and_bounds(self):
        for guest in (["--guest-dir", "/guest"], ["--kernel", "/moss"]):
            buf = io.StringIO()
            with redirect_stdout(buf):
                self.assertEqual(rt.main([*guest, "--cpu-load", "--dry-run"]), 0)
            plan = json.loads(buf.getvalue())
            self.assertTrue(plan["mode"].endswith(":cpu-load"))
            self.assertIn("curie_rt_mode=cpu-load curie_rt_loops=300 curie_rt_interval_us=1000", plan["command"])
        for extra in (["--loops", "9"], ["--interval-us", "99"], ["--loops", "10001"],
                      ["--cpu-features"], ["--require-pi"], ["--require-deadline"]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                rt.main(["--cpu-load", "--dry-run", *extra])

    def test_parse_rt_bench_json_handles_crlf(self):
        parsed = rt.parse_rt_bench_json(SAMPLE_SERIAL)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["cyclictest"]["p99_ns"], 95000)
        self.assertEqual(parsed["pi_mutex"]["status"], "pass")
        self.assertEqual(parsed["sched_deadline"]["status"], "pass")

    def test_evaluate_thresholds_pass_and_violations(self):
        parsed = rt.parse_rt_bench_json(SAMPLE_SERIAL)
        assert parsed is not None
        self.assertEqual(
            rt.evaluate_thresholds(
                parsed,
                max_p99_us=250.0,
                max_jitter_us=500.0,
                require_pi=True,
                require_deadline=True,
            ),
            [],
        )

        violations = rt.evaluate_thresholds(parsed, max_p99_us=50.0, max_jitter_us=100.0)
        self.assertEqual(len(violations), 2)

        unsupported_dl = json.loads(json.dumps(parsed))
        unsupported_dl["sched_deadline"]["status"] = "unsupported"
        unsupported_dl["sched_deadline"]["errno"] = 38
        self.assertEqual(rt.evaluate_thresholds(unsupported_dl, require_deadline=False), [])
        self.assertEqual(len(rt.evaluate_thresholds(unsupported_dl, require_deadline=True)), 1)

    def test_cli_dry_run_linux_oracle_and_moss_kernel(self):
        with tempfile.TemporaryDirectory() as td:
            guest = Path(td) / "guest"
            guest.mkdir()
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = rt.main(
                    [
                        "--linux-oracle",
                        "--guest-dir",
                        str(guest),
                        "--loops",
                        "500",
                        "--interval-us",
                        "500",
                        "--require-pi",
                        "--require-deadline",
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc, 0)
            plan = json.loads(buf.getvalue())
            self.assertTrue(plan["dry_run"])
            self.assertEqual(plan["mode"], "linux-oracle")
            cmd_str = " ".join(plan["command"])
            self.assertIn("curie_rt_loops=500", cmd_str)
            self.assertIn("curie_rt_interval_us=500", cmd_str)
            self.assertTrue(plan["thresholds"]["require_pi"])

            moss = Path(td) / "moss.elf"
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc = rt.main(["--kernel", str(moss), "--dry-run"])
            self.assertEqual(rc, 0)
            plan2 = json.loads(buf2.getvalue())
            self.assertEqual(plan2["mode"], "custom-kernel")
            self.assertIn(str(moss.resolve()), plan2["command"])

    def test_segv_recovery_evaluation_and_cli_dry_run(self):
        sample_segv = (
            'CURIE_RT_BENCH_JSON={"mode":"segv-recovery","segv_recovery":{'
            '"fail_closed_default":{"status":"pass","signal":11},'
            '"sigsegv_seh_guard_page":{"status":"pass","guard_page_mprotect_retry":true,'
            '"ucontext_rip_mutation":true,"altstack_stack_overflow":true,"altstack_sp_verified":true},'
            '"userfaultfd_user_mode":{"status":"pass","errno":0,"copy_ok":true,"zeropage_ok":true,"faults_handled":2},'
            '"anti_livelock_budget":{"status":"pass","budget":8,"faults_seen":9,"signal":11}}}\r\n'
        )
        parsed = rt.parse_rt_bench_json(sample_segv)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(rt.evaluate_segv_recovery(parsed, require_uffd=True), [])

        # Missing/unsupported uffd is allowed without --require-uffd, rejected with --require-uffd.
        no_uffd = json.loads(json.dumps(parsed))
        no_uffd["segv_recovery"]["userfaultfd_user_mode"]["status"] = "unsupported"
        no_uffd["segv_recovery"]["userfaultfd_user_mode"]["errno"] = 38
        self.assertEqual(rt.evaluate_segv_recovery(no_uffd, require_uffd=False), [])
        self.assertEqual(len(rt.evaluate_segv_recovery(no_uffd, require_uffd=True)), 1)

        # Failing fail-closed or anti-livelock is always rejected.
        bad = json.loads(json.dumps(parsed))
        bad["segv_recovery"]["fail_closed_default"]["status"] = "fail"
        bad["segv_recovery"]["anti_livelock_budget"]["status"] = "fail"
        self.assertEqual(len(rt.evaluate_segv_recovery(bad, require_uffd=False)), 2)

        with tempfile.TemporaryDirectory() as td:
            guest = Path(td) / "guest"
            guest.mkdir()
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = rt.main(
                    [
                        "--linux-oracle",
                        "--guest-dir",
                        str(guest),
                        "--segv-recovery",
                        "--require-uffd",
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc, 0)
            plan = json.loads(buf.getvalue())
            self.assertEqual(plan["mode"], "linux-oracle:segv-recovery")
            self.assertTrue(plan["segv_recovery"])
            self.assertTrue(plan["thresholds"]["require_uffd"])
            self.assertIn("curie_rt_mode=segv-recovery", " ".join(plan["command"]))

    def test_cpu_features_evaluation_and_cli_dry_run(self):
        sample_cf = (
            'CURIE_RT_BENCH_JSON={"mode":"cpu-features","cpu_features":{'
            '"vendor":"AuthenticAMD","family":26,"model":68,"stepping":0,'
            '"timers":{"tsc":true,"invariant_tsc":true,"tsc_deadline":true,"arat":true,'
            '"rdtscp":true,"rdpid":true,"tsc_monotonic_ok":true,"rdtscp_ok":true},'
            '"xsave":{"xsave":true,"osxsave":true,"xsaveopt":true,"xsavec":true,"xsaves":true,'
            '"xcr0":"0xe7","xsave_size_bytes":2432,"os_avx":true,"os_avx512":true},'
            '"memory_security":{"clzero":true,"erms":true,"fsrm":true,"rdrand":true,"rdseed":true},'
            '"parity_checks":{"avx2_status":"pass","avx2_signal_preserve":true,'
            '"avx512f_status":"pass","avx512f_signal_preserve":true,'
            '"clzero_status":"pass","erms_status":"pass","rdrand_status":"pass","rdseed_status":"pass"}}}\r\n'
        )
        parsed = rt.parse_rt_bench_json(sample_cf)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(
            rt.evaluate_cpu_features(
                parsed, require_avx512=True, require_xsave=True, require_arat=True, require_clzero=True
            ),
            [],
        )

        # Unsupported AVX-512 / CLZERO passes without --require-* flags, fails when required.
        minimal = json.loads(json.dumps(parsed))
        minimal["cpu_features"]["parity_checks"]["avx512f_status"] = "unsupported"
        minimal["cpu_features"]["parity_checks"]["clzero_status"] = "unsupported"
        self.assertEqual(rt.evaluate_cpu_features(minimal), [])
        self.assertEqual(len(rt.evaluate_cpu_features(minimal, require_avx512=True, require_clzero=True)), 2)

        with tempfile.TemporaryDirectory() as td:
            guest = Path(td) / "guest"
            guest.mkdir()
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = rt.main(
                    [
                        "--linux-oracle",
                        "--guest-dir",
                        str(guest),
                        "--cpu-features",
                        "--require-avx512",
                        "--require-xsave",
                        "--require-arat",
                        "--require-clzero",
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc, 0)
            plan = json.loads(buf.getvalue())
            self.assertEqual(plan["mode"], "linux-oracle:cpu-features")
            self.assertTrue(plan["cpu_features"])
            self.assertTrue(plan["thresholds"]["require_avx512"])
            self.assertIn("curie_rt_mode=cpu-features", " ".join(plan["command"]))

    def test_fault_policy_and_pku_probe_dry_run(self):
        with tempfile.TemporaryDirectory() as td:
            guest = Path(td) / "guest"
            guest.mkdir()
            for flag, mode_tok in (("--fault-policy", "fault-policy"), ("--pku-probe", "pku-probe")):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = rt.main(["--guest-dir", str(guest), flag, "--dry-run"])
                self.assertEqual(rc, 0)
                plan = json.loads(buf.getvalue())
                self.assertEqual(plan["mode"], f"linux-oracle:{mode_tok}")
                self.assertIn(f"curie_rt_mode={mode_tok}", " ".join(plan["command"]))


if __name__ == "__main__":
    unittest.main()
