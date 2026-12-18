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
            self.assertEqual(abi.load_capability_ratchet(Path(plan["ratchet"]))["passed"], 4)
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

    def test_capability_ratchet_and_regressions(self):
        strict = abi.load_capability_ratchet(Path(__file__).with_name("oracle-ratchet-capability.json"))
        landlock = "cap_landlock_monotonic_drop"
        kvm = "vmm_dev_kvm_readiness"
        self.assertEqual(strict["passed"], 4)
        # A baseline that still tolerates an ENOSYS Landlock skip.
        legacy = {**strict, "passed": 3, "cases": {**strict["cases"], landlock: "skip"}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.json"
            path.write_text(json.dumps(legacy))
            ratchet = abi.load_capability_ratchet(path)

        def guest(exception=None, status="skip", err=0, sig=0):
            cases = [{"name": name, "status": status if name == exception else "pass",
                      "errno": err if name == exception else 0, "signal": sig if name == exception else 0}
                     for name in ratchet["cases"]]
            return {"cases": cases, "total": len(cases), "passed": sum(c["status"] == "pass" for c in cases)}

        moss = guest(landlock, err=38)
        linux = guest(kvm, err=2)
        diff = abi.compare_with_ratchet(moss, ratchet, linux)
        self.assertTrue(diff["passed"])
        self.assertEqual(diff["summary"]["ratchet_required"], 3)
        self.assertEqual(diff["known_gaps"], [f"{landlock}: skip (ENOSYS)"])
        self.assertEqual(diff["regressions"], [])
        full = abi.compare_with_ratchet(guest(), ratchet, guest())
        self.assertTrue(full["passed"])
        self.assertEqual(full["known_gaps"], [])
        self.assertEqual(full["improvements"], [landlock])

        self.assertEqual(abi.compare_with_ratchet(guest(), strict, linux)["summary"]["ratchet_required"], 4)
        self.assertTrue(abi.compare_with_ratchet(guest(), strict, linux)["passed"])
        self.assertFalse(abi.compare_with_ratchet(moss, strict, linux)["passed"])
        self.assertFalse(abi.compare_with_ratchet(guest(), strict, moss)["passed"])
        for name in ratchet["cases"]:
            with self.subTest(case=name):
                for status in ("fail", "skip"):
                    bad = guest(name, status, err=95)
                    self.assertFalse(abi.compare_with_ratchet(bad, ratchet)["passed"])
                    self.assertFalse(abi.compare_with_ratchet(moss, ratchet, bad)["passed"])
                missing = guest()
                missing["cases"] = [c for c in missing["cases"] if c["name"] != name]
                missing.update(total=3, passed=3)
                self.assertFalse(abi.compare_with_ratchet(missing, ratchet, missing)["passed"])
        for bad in (guest(landlock, "fail", 38), guest(landlock, err=38, sig=9),
                    guest(kvm, err=2), {**moss, "passed": 4}, {**moss, "total": 5},
                    {**moss, "cases": moss["cases"] + moss["cases"][:1]},
                    {**moss, "cases": moss["cases"][:-1] + [{"name": [], "status": "pass"}]}):
            self.assertFalse(abi.compare_with_ratchet(bad, ratchet, linux)["passed"])
        for bad in (guest(kvm, err=13), guest(kvm, "fail", 2), guest(landlock, err=38),
                    guest(kvm, err=2, sig=9), {**linux, "passed": 4}):
            self.assertTrue(abi.capability_errors(bad, ratchet, linux=True))
            self.assertFalse(abi.compare_with_ratchet(moss, ratchet, bad)["passed"])

    def test_capability_baseline_rejects_weakened_requirements(self):
        baseline = json.loads(Path(__file__).with_name("oracle-ratchet-capability.json").read_text())
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "baseline.json"
            for key in ("suite", "cases", "passed"):
                path.write_text(json.dumps({k: v for k, v in baseline.items() if k != key}))
                with self.assertRaises(ValueError):
                    abi.load_capability_ratchet(path)
            baseline["cases"]["vmm_dev_kvm_readiness"] = "skip"
            baseline["cases"]["cap_landlock_monotonic_drop"] = "pass"
            path.write_text(json.dumps(baseline))
            with self.assertRaises(ValueError):
                abi.load_capability_ratchet(path)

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
