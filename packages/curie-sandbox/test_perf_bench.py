"""Offline unit tests for curie_perf_bench and perf-ratchet.json."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest

import curie_perf_bench as cpb


class PerfBenchTests(unittest.TestCase):
    def test_parse_and_ratchet_pass_and_regression(self):
        sample = (
            'CURIE_PERF_BENCH_JSON={"sysname":"Moss","release":"6.12.0",'
            '"boot_to_pid1_ms":45.0,"getpid_ns":180.0,"pipe_ctx_switch_us":4.5,'
            '"fork_exec_us":150.0,"mmap_pagefault_us":2.0,"tmpfs_io_mb_s":1200.0,'
            '"fsync_us":10.0,"cyclictest":{"p50_us":5,"p99_us":40,"p999_us":80},'
            '"segv_checkpoint":{"moss_supported":true,"latency_ns":950.0}}\n'
        )
        rep = cpb.parse_perf_bench_json(sample)
        self.assertIsNotNone(rep)
        assert rep is not None
        ratchet = cpb.build_ratchet_payload(rep, rep)
        ok_res = cpb.check_ratchet(rep, ratchet, tolerance=3.0)
        self.assertTrue(ok_res["passed"])

        regressed = dict(rep)
        regressed["getpid_ns"] = 2000.0
        regressed["tmpfs_io_mb_s"] = 50.0
        bad_res = cpb.check_ratchet(regressed, ratchet, tolerance=3.0)
        self.assertFalse(bad_res["passed"])
        self.assertEqual(len(bad_res["regressions"]), 2)

        # Fail-closed on missing metrics
        self.assertFalse(cpb.check_ratchet({}, ratchet, tolerance=3.0)["passed"])

        # Fail-closed on segv_checkpoint moss_supported drop or latency regression
        segv_drop = dict(rep)
        segv_drop["segv_checkpoint"] = {"moss_supported": False, "latency_ns": 950.0}
        self.assertFalse(cpb.check_ratchet(segv_drop, ratchet, tolerance=3.0)["passed"])

        segv_slow = dict(rep)
        segv_slow["segv_checkpoint"] = {"moss_supported": True, "latency_ns": 100000.0}
        self.assertFalse(cpb.check_ratchet(segv_slow, ratchet, tolerance=3.0)["passed"])

    def test_cli_dry_run_and_validation(self):
        with self.assertRaises(SystemExit):
            cpb.main(["--diff", "--dry-run"])
        with self.assertRaises(SystemExit):
            cpb.main(["--tolerance", "0", "--dry-run"])

        with tempfile.TemporaryDirectory() as td:
            guest = Path(td) / "guest"
            guest.mkdir()
            rc_missing_ratchet = cpb.main(
                [
                    "--guest-dir",
                    str(guest),
                    "--moss-rootfs",
                    str(Path(td) / "moss.ext4"),
                    "--kernel",
                    str(Path(td) / "moss.elf"),
                    "--ratchet",
                    str(Path(td) / "does-not-exist.json"),
                ]
            )
            self.assertEqual(rc_missing_ratchet, 2)

        with tempfile.TemporaryDirectory() as td:
            guest = Path(td) / "guest"
            guest.mkdir()
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cpb.main(
                    [
                        "--guest-dir",
                        str(guest),
                        "--moss-rootfs",
                        str(Path(td) / "moss.ext4"),
                        "--kernel",
                        str(Path(td) / "moss.elf"),
                        "--diff",
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc, 0)
            plan = json.loads(buf.getvalue())
            self.assertTrue(plan["dry_run"])
            self.assertIn("linux_cmd", plan)
            self.assertIn("moss_cmd", plan)

    def test_repo_perf_ratchet_json_valid(self):
        rat_path = Path(__file__).resolve().with_name("perf-ratchet.json")
        data = json.loads(rat_path.read_text(encoding="utf-8"))
        self.assertEqual(data.get("schema_version"), 1)
        self.assertIn("baseline", data)

    def test_perf_artifact_bundle_writer_and_dry_run(self):
        with tempfile.TemporaryDirectory() as td:
            guest = Path(td) / "guest"
            guest.mkdir()
            art_dir = Path(td) / "artifacts"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cpb.main(["--guest-dir", str(guest), "--archive-always", "--artifact-dir", str(art_dir), "--dry-run"])
            self.assertEqual(rc, 0)
            plan = json.loads(buf.getvalue())
            self.assertTrue(plan["archive_always"])
            self.assertEqual(plan["artifact_dir"], str(art_dir))

            ns = cpb.build_parser().parse_args(["--linux-oracle", "--archive-always", "--artifact-dir", str(art_dir)])
            cpb._write_perf_artifact_bundle(art_dir, ns, {"passed": True, "linux": {"getpid_ns": 120.0}}, True)
            self.assertTrue((art_dir / "manifest.json").is_file())
            self.assertTrue((art_dir / "perf-report.json").is_file())
            self.assertTrue((art_dir / "report.json").is_file())
            self.assertTrue((art_dir / "replay.sh").is_file())
            manifest = json.loads((art_dir / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["tool"], "curie-perf-bench")
            self.assertTrue(manifest["passed"])

    def test_diff_reports_cli_and_regression(self):
        base_rep = {
            "passed": True,
            "linux": {
                "boot_to_pid1_ms": 100.0,
                "getpid_ns": 200.0,
                "pipe_ctx_switch_us": 10.0,
                "fork_exec_us": 500.0,
                "mmap_pagefault_us": 2.0,
                "tmpfs_io_mb_s": 1000.0,
                "fsync_us": 5.0,
                "cyclictest": {"p99_us": 100},
                "segv_checkpoint": {"moss_supported": True, "latency_ns": 1000.0},
            },
        }
        cand_ok = json.loads(json.dumps(base_rep))
        cand_ok["linux"]["getpid_ns"] = 250.0
        res_ok = cpb.diff_perf_reports(base_rep, cand_ok, tolerance=3.0)
        self.assertTrue(res_ok["passed"])
        self.assertEqual(res_ok["deltas"]["getpid_ns"]["delta"], 50.0)

        with tempfile.TemporaryDirectory() as td:
            bp = Path(td) / "base.json"
            cp = Path(td) / "cand.json"
            bp.write_text(json.dumps(base_rep), encoding="utf-8")
            cand_bad = json.loads(json.dumps(base_rep))
            cand_bad["linux"]["getpid_ns"] = 2000.0
            cp.write_text(json.dumps(cand_bad), encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cpb.main(["--diff-reports", str(bp), str(cp)])
            self.assertEqual(rc, 1)
            out = json.loads(buf.getvalue())
            self.assertFalse(out["passed"])
            self.assertTrue(out["deltas"]["getpid_ns"]["regressed"])

    def test_diff_reports_throughput_and_within_budget(self):
        base_rep = {
            "passed": True,
            "linux": {
                "boot_to_pid1_ms": 100.0,
                "getpid_ns": 200.0,
                "pipe_ctx_switch_us": 10.0,
                "fork_exec_us": 500.0,
                "mmap_pagefault_us": 2.0,
                "tmpfs_io_mb_s": 1000.0,
                "fsync_us": 5.0,
                "cyclictest": {"p99_us": 100},
                "segv_checkpoint": {"moss_supported": True, "latency_ns": 1000.0},
            },
        }
        with tempfile.TemporaryDirectory() as td:
            bp = Path(td) / "base.json"
            cp_ok = Path(td) / "cand_ok.json"
            cp_tp_bad = Path(td) / "cand_tp_bad.json"
            bp.write_text(json.dumps(base_rep), encoding="utf-8")

            cand_ok = json.loads(json.dumps(base_rep))
            cand_ok["linux"]["getpid_ns"] = 250.0
            cand_ok["linux"]["tmpfs_io_mb_s"] = 800.0
            cp_ok.write_text(json.dumps(cand_ok), encoding="utf-8")

            cand_tp_bad = json.loads(json.dumps(base_rep))
            cand_tp_bad["linux"]["tmpfs_io_mb_s"] = 100.0
            cp_tp_bad.write_text(json.dumps(cand_tp_bad), encoding="utf-8")

            buf_ok = io.StringIO()
            with redirect_stdout(buf_ok):
                rc_ok = cpb.main(["--diff-reports", str(bp), str(cp_ok), "--tolerance", "2.0"])
            self.assertEqual(rc_ok, 0)
            self.assertTrue(json.loads(buf_ok.getvalue())["passed"])

            buf_bad = io.StringIO()
            with redirect_stdout(buf_bad):
                rc_bad = cpb.main(["--diff-reports", str(bp), str(cp_tp_bad), "--tolerance", "2.0"])
            self.assertEqual(rc_bad, 1)
            out_bad = json.loads(buf_bad.getvalue())
            self.assertFalse(out_bad["passed"])
            self.assertTrue(out_bad["deltas"]["tmpfs_io_mb_s"]["regressed"])


if __name__ == "__main__":
    unittest.main()
