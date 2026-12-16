"""Offline unit tests for curie_redteam and security-ratchet.json."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest

import curie_redteam as crt

SAMPLE_LINUX = (
    'CURIE_REDTEAM_JSON={"sysname":"Linux","release":"6.18.67","machine":"x86_64","passed":2,"total":2,"cases":['
    '{"name":"uaccess_noncanonical_and_kernel_ptr_efault","category":"uaccess","status":"pass","errno":0,"signal":0,"detail":"ok"},'
    '{"name":"nx_and_guard_page_fault_isolation","category":"mm","status":"pass","errno":0,"signal":0,"detail":"ok"}]}\n'
)

SAMPLE_MOSS = (
    'CURIE_REDTEAM_JSON={"sysname":"Moss","release":"6.12.0","machine":"x86_64","passed":2,"total":2,"cases":['
    '{"name":"uaccess_noncanonical_and_kernel_ptr_efault","category":"uaccess","status":"pass","errno":0,"signal":0,"detail":"ok"},'
    '{"name":"nx_and_guard_page_fault_isolation","category":"mm","status":"pass","errno":0,"signal":0,"detail":"ok"}]}\n'
)


class RedteamTests(unittest.TestCase):
    def test_parse_and_ratchet_regression_detection(self):
        lin = crt.parse_redteam_json(SAMPLE_LINUX)
        moss = crt.parse_redteam_json(SAMPLE_MOSS)
        assert lin is not None and moss is not None

        ratchet = crt.build_ratchet_payload(moss, lin)
        ok = crt.compare_with_ratchet(moss, ratchet, linux_report=lin)
        self.assertTrue(ok["passed"])
        self.assertEqual(ok["summary"]["regressions"], 0)

        regressed = json.loads(json.dumps(moss))
        regressed["cases"][0]["status"] = "fail"
        bad = crt.compare_with_ratchet(regressed, ratchet, linux_report=lin)
        self.assertFalse(bad["passed"])
        self.assertEqual(bad["summary"]["regressions"], 1)

    def test_cli_dry_run_and_repro_bundle(self):
        with self.assertRaises(SystemExit):
            crt.main(["--diff", "--dry-run"])

        with tempfile.TemporaryDirectory() as td:
            guest = Path(td) / "guest"
            guest.mkdir()
            moss = Path(td) / "moss.elf"
            rootfs = Path(td) / "moss.ext4"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = crt.main(
                    [
                        "--diff",
                        "--guest-dir",
                        str(guest),
                        "--moss-rootfs",
                        str(rootfs),
                        "--kernel",
                        str(moss),
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc, 0)
            plan = json.loads(buf.getvalue())
            self.assertTrue(plan["dry_run"])
            self.assertTrue(plan["run_linux"])
            self.assertTrue(plan["run_moss"])

            bdir = Path(td) / "repro"
            ns = crt.build_parser().parse_args(["--linux-oracle", "--repro-bundle", str(bdir), "--archive-always"])
            crt._write_repro_bundle(bdir, ns, {"mode": "linux-oracle", "passed": True}, True, serial_log_text="PANIC: test\n")
            self.assertTrue((bdir / "manifest.json").is_file())
            self.assertTrue((bdir / "report.json").is_file())
            self.assertTrue((bdir / "serial.log").is_file())
            self.assertTrue((bdir / "replay.sh").is_file())

            buf_rt = io.StringIO()
            with redirect_stdout(buf_rt):
                rc_rt = crt.main(
                    [
                        "--race-torture",
                        "--diff",
                        "--guest-dir",
                        str(guest),
                        "--moss-rootfs",
                        str(rootfs),
                        "--kernel",
                        str(moss),
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc_rt, 0)
            plan_rt = json.loads(buf_rt.getvalue())
            self.assertIn("curie_race_torture=1", plan_rt["linux_command"])
            self.assertIn("curie_race_torture=1", plan_rt["moss_command"])

            # Verify failing Moss --race-torture case fails closed (no silent false-pass)
            fail_moss = {
                "sysname": "Moss",
                "release": "6.12.0",
                "machine": "x86_64",
                "passed": 0,
                "total": 1,
                "cases": [{"name": "race_mmap_mprotect_munmap_torture", "category": "mm", "status": "fail", "errno": 0, "signal": 14, "detail": "child killed by signal 14"}],
            }
            lin_ok = {"sysname": "Linux", "release": "6.18.67", "machine": "x86_64", "passed": 1, "total": 1, "cases": [{"name": "race_mmap_mprotect_munmap_torture", "category": "mm", "status": "pass", "errno": 0, "signal": 0, "detail": "ok"}]}
            rt_ratchet = {"cases": {c["name"]: "pass" for c in fail_moss["cases"]}}
            res_fail = crt.compare_with_ratchet(fail_moss, rt_ratchet, linux_report=lin_ok)
            self.assertFalse(res_fail["passed"])
            self.assertEqual(res_fail["summary"]["regressions"], 1)

    def test_race_torture_keeps_its_own_skip_policy(self):
        case = "race_mmap_mprotect_munmap_torture"
        moss = {"passed": 1, "total": 1, "cases": [{"name": case, "status": "pass"}]}
        linux = {"passed": 0, "total": 1, "cases": [{"name": case, "status": "skip"}]}
        diff = crt.compare_with_ratchet(moss, {"cases": {case: "pass"}}, linux, race_torture=True)
        self.assertTrue(diff["passed"])

    def test_repo_security_ratchet_valid(self):
        rat_path = Path(__file__).resolve().with_name("security-ratchet.json")
        data = json.loads(rat_path.read_text(encoding="utf-8"))
        self.assertEqual(data.get("schema_version"), 1)
        self.assertEqual(data.get("passed"), 26)
        self.assertEqual(data.get("total"), 26)
        self.assertIn("cases", data)
        self.assertEqual(len(data["cases"]), 26)
        self.assertEqual(set(data["cases"].values()), {"pass"})
        self.assertEqual(data["linux_oracle"]["passed"], 25)
        self.assertEqual(data["linux_oracle"]["total"], 26)


if __name__ == "__main__":
    unittest.main()
