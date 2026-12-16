"""Offline unit tests for curie_abi_oracle JSON parsing, ratchet diffing, and CLI dry-run."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest

import curie_abi_oracle as abi


SAMPLE_LINUX = (
    "[    0.200] Linux\r\n"
    'CURIE_ABI_ORACLE_JSON={"sysname":"Linux","release":"6.18.67","machine":"x86_64",'
    '"cases":['
    '{"name":"mm_mmap_anon_rw_munmap","category":"mm","status":"pass","errno":0,"signal":0,"detail":"ok"},'
    '{"name":"ipc_pipe2_cloexec_nonblock","category":"ipc","status":"pass","errno":0,"signal":0,"detail":"ok"},'
    '{"name":"ipc_unix_scm_rights_fd_passing","category":"ipc","status":"pass","errno":0,"signal":0,"detail":"ok"}'
    '],"passed":3,"total":3}\r\n'
    "CURIE_FC_EXIT=0\r\n"
)

SAMPLE_MOSS = {
    "sysname": "Moss",
    "release": "6.12.0",
    "machine": "x86_64",
    "cases": [
        {"name": "mm_mmap_anon_rw_munmap", "category": "mm", "status": "pass", "errno": 0, "signal": 0, "detail": "ok"},
        {"name": "ipc_pipe2_cloexec_nonblock", "category": "ipc", "status": "pass", "errno": 0, "signal": 0, "detail": "ok"},
        {
            "name": "ipc_unix_scm_rights_fd_passing",
            "category": "ipc",
            "status": "fail",
            "errno": 38,
            "signal": 0,
            "detail": "sendmsg failed",
        },
    ],
    "passed": 2,
    "total": 3,
}


class CurieAbiOracleTests(unittest.TestCase):
    def test_parse_abi_oracle_json_handles_crlf(self):
        parsed = abi.parse_abi_oracle_json(SAMPLE_LINUX)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["passed"], 3)
        self.assertEqual(len(parsed["cases"]), 3)

    def test_compare_with_ratchet_detects_regressions_and_improvements(self):
        linux = abi.parse_abi_oracle_json(SAMPLE_LINUX)
        assert linux is not None

        # Exact match with ratchet -> passes with 0 regressions, 1 known gap.
        ratchet = {
            "cases": {
                "mm_mmap_anon_rw_munmap": "pass",
                "ipc_pipe2_cloexec_nonblock": "pass",
                "ipc_unix_scm_rights_fd_passing": "fail",
            }
        }
        res = abi.compare_with_ratchet(SAMPLE_MOSS, ratchet, linux_report=linux)
        self.assertTrue(res["passed"])
        self.assertEqual(res["regressions"], [])
        self.assertEqual(res["improvements"], [])
        self.assertEqual(len(res["known_gaps"]), 1)

        # Regression: previously passing case now fails -> MUST fail closed.
        regressed = json.loads(json.dumps(SAMPLE_MOSS))
        regressed["cases"][1]["status"] = "fail"
        res_reg = abi.compare_with_ratchet(regressed, ratchet, linux_report=linux)
        self.assertFalse(res_reg["passed"])
        self.assertEqual(len(res_reg["regressions"]), 1)
        self.assertIn("ipc_pipe2_cloexec_nonblock", res_reg["regressions"][0])

        # Improvement: previously failing case now passes -> passes and records improvement.
        improved = json.loads(json.dumps(SAMPLE_MOSS))
        improved["cases"][2]["status"] = "pass"
        res_imp = abi.compare_with_ratchet(improved, ratchet, linux_report=linux)
        self.assertTrue(res_imp["passed"])
        self.assertEqual(res_imp["improvements"], ["ipc_unix_scm_rights_fd_passing"])

        # Checked-in oracle-ratchet.json is valid JSON with cases dict.
        checked_in = Path(__file__).resolve().with_name("oracle-ratchet.json")
        self.assertTrue(checked_in.is_file(), f"missing checked-in ratchet: {checked_in}")
        loaded = json.loads(checked_in.read_text(encoding="utf-8"))
        self.assertEqual(loaded["schema_version"], 1)
        self.assertGreaterEqual(len(loaded["cases"]), 76)
        self.assertGreaterEqual(loaded["passed"], 68)

    def test_cli_dry_run_diff_mode(self):
        with tempfile.TemporaryDirectory() as td:
            guest = Path(td) / "guest"
            guest.mkdir()
            moss = Path(td) / "moss.elf"
            rootfs = Path(td) / "moss.ext4"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = abi.main(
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
            self.assertIn(str(moss.resolve()), plan["moss_command"])
            self.assertIn("--no-rootfs", plan["linux_command"])

    def test_capability_sandbox_dry_run(self):
        with tempfile.TemporaryDirectory() as td:
            guest = Path(td) / "guest"
            guest.mkdir()
            moss = Path(td) / "moss.elf"
            rootfs = Path(td) / "moss.ext4"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = abi.main(
                    [
                        "--capability-sandbox",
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
            self.assertIn("curie_cap_sandbox=1", plan["linux_command"])
            self.assertIn("console=ttyS0 init=/sbin/init curie_cap_sandbox=1", plan["moss_command"])

    def test_compare_with_ratchet_rejects_case_set_mismatch(self):
        linux = abi.parse_abi_oracle_json(SAMPLE_LINUX)
        assert linux is not None
        mismatched = json.loads(json.dumps(SAMPLE_MOSS))
        mismatched["cases"] = mismatched["cases"][:2]
        res = abi.compare_with_ratchet(mismatched, {"cases": {}}, linux_report=linux)
        self.assertFalse(res["passed"])
        self.assertEqual(len(res["suite_mismatch"]), 1)

    def test_desktop_runtime_dry_run_and_mutual_exclusion(self):
        with self.assertRaises(SystemExit):
            abi.main(["--capability-sandbox", "--desktop-runtime-test", "--dry-run"])

        with tempfile.TemporaryDirectory() as td:
            guest = Path(td) / "guest"
            guest.mkdir()
            moss = Path(td) / "moss.elf"
            rootfs = Path(td) / "moss.ext4"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = abi.main(
                    [
                        "--desktop-runtime-test",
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
            self.assertIn("curie_desktop_runtime=1", plan["linux_command"])
            self.assertIn("console=ttyS0 init=/sbin/init curie_desktop_runtime=1", plan["moss_command"])

    def test_desktop_ratchet_zero_gaps_and_regression(self):
        rat_path = Path(__file__).resolve().with_name("oracle-ratchet-desktop.json")
        ratchet = json.loads(rat_path.read_text(encoding="utf-8"))
        self.assertEqual(ratchet["passed"], 5)
        self.assertEqual(ratchet["total"], 6)
        moss_rep = {
            "sysname": "Moss",
            "release": "6.12.0",
            "machine": "x86_64",
            "cases": [
                {"name": name, "category": "desktop", "status": st, "errno": 0, "signal": 0, "detail": st}
                for name, st in ratchet["cases"].items()
            ],
        }
        ok = abi.compare_with_ratchet(moss_rep, ratchet, linux_report=moss_rep)
        self.assertTrue(ok["passed"])
        self.assertEqual(ok["summary"]["known_gaps"], 0)
        self.assertEqual(ok["summary"]["regressions"], 0)

        reg = json.loads(json.dumps(moss_rep))
        for c in reg["cases"]:
            if c["name"] == "ntsync_sem_create_post_wait":
                c["status"] = "fail"
        bad = abi.compare_with_ratchet(reg, ratchet, linux_report=moss_rep)
        self.assertFalse(bad["passed"])
        self.assertEqual(bad["summary"]["regressions"], 1)

        reg_skip = json.loads(json.dumps(moss_rep))
        for c in reg_skip["cases"]:
            if c["name"] == "drm_card0_dumb_buffer_or_skip":
                c["status"] = "fail"
        bad_skip = abi.compare_with_ratchet(reg_skip, ratchet, linux_report=moss_rep)
        self.assertFalse(bad_skip["passed"])
        self.assertEqual(bad_skip["summary"]["regressions"], 1)


if __name__ == "__main__":
    unittest.main()
