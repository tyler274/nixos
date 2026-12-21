#!/usr/bin/env python3
"""Unit tests for `.#curie-zts-live` (`DAB-489`)."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

import curie_zts_live as zts_live
import zts_live_guest as guest


def _make_fake_zfs_tree(root: Path) -> Path:
    func = root / "tests" / "zfs-tests" / "tests" / "functional"
    inc = root / "tests" / "zfs-tests" / "include"
    inc.mkdir(parents=True, exist_ok=True)
    (inc / "libtest.shlib").write_text("# stub\n", encoding="utf-8")

    # Suite A (top-level with setup/cleanup and a nested subdir)
    sa = func / "alpha"
    sa.mkdir(parents=True, exist_ok=True)
    (sa / "setup.ksh").write_text("exit 0\n", encoding="utf-8")
    (sa / "cleanup.ksh").write_text("exit 0\n", encoding="utf-8")
    (sa / "alpha_001_pos.ksh").write_text("echo ok; exit 0\n", encoding="utf-8")
    (sa / "alpha_002_neg.ksh").write_text("echo fail >&2; exit 1\n", encoding="utf-8")
    nested = sa / "sub"
    nested.mkdir(parents=True, exist_ok=True)
    (nested / "nested_001_pos.ksh").write_text("exit 0\n", encoding="utf-8")

    # Suite B (cli_root sub-suite)
    sb = func / "cli_root" / "zpool_demo"
    sb.mkdir(parents=True, exist_ok=True)
    (sb / "zpool_demo_001_pos.ksh").write_text("exit 4\n", encoding="utf-8")  # STF_UNTESTED

    # Suite C (cli_user sub-suite)
    sc = func / "cli_user" / "misc"
    sc.mkdir(parents=True, exist_ok=True)
    (sc / "misc_001_pos.ksh").write_text("exit 0\n", encoding="utf-8")
    return root


def _run_cli(argv: list[str]) -> tuple[int, dict]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = zts_live.main(argv)
    return rc, json.loads(buf.getvalue())


class ZtsLiveAccountingTests(unittest.TestCase):
    def test_inventory_canonical_and_nested_counts(self):
        with tempfile.TemporaryDirectory() as td:
            src = _make_fake_zfs_tree(Path(td))
            inv = zts_live.inventory_zts(src)
            self.assertEqual(inv["suite_count"], 3)
            self.assertEqual(inv["total_ksh_tests"], 4)
            self.assertEqual(inv["nested_subsuite_count"], 1)
            self.assertEqual(inv["nested_ksh_tests"], 1)

            inv_all = zts_live.inventory_zts(src, include_nested=True)
            self.assertEqual(inv_all["suite_count"], 4)
            self.assertEqual(inv_all["total_ksh_tests"], 5)

    def test_plan_accounts_for_all_scripts_without_silent_skips(self):
        with tempfile.TemporaryDirectory() as td:
            src = _make_fake_zfs_tree(Path(td))
            rc, report = _run_cli(["plan", "--zfs-src", str(src)])
            self.assertEqual(rc, zts_live.EXIT_INCOMPLETE)
            self.assertTrue(report["accounting_ok"])
            self.assertEqual(report["summary"]["planned"], 4)
            self.assertEqual(report["summary"]["total"], 4)
            self.assertEqual(report["overall"]["verdict"], "incomplete")

    def test_validate_rejects_missing_or_duplicate_script(self):
        with tempfile.TemporaryDirectory() as td:
            src = _make_fake_zfs_tree(Path(td))
            inv = zts_live.inventory_zts(src)
            _, report = _run_cli(["plan", "--zfs-src", str(src)])
            self.assertEqual(zts_live.validate_accounting(report, inv), [])

            # Drop one script silently: validate MUST catch it.
            broken = json.loads(json.dumps(report))
            broken["suites"]["alpha"]["scripts"].pop()
            errs = zts_live.validate_accounting(broken, inv)
            self.assertTrue(any("missing 1 script" in e for e in errs))

            # Duplicate one script: validate MUST catch it.
            dup = json.loads(json.dumps(report))
            dup["suites"]["alpha"]["scripts"].append(dup["suites"]["alpha"]["scripts"][0])
            errs = zts_live.validate_accounting(dup, inv)
            self.assertTrue(any("duplicate script id" in e for e in errs))

    def test_sharding_and_merge_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            src = _make_fake_zfs_tree(Path(td))
            s0 = Path(td) / "s0.json"
            s1 = Path(td) / "s1.json"
            rc0, r0 = _run_cli(["run", "--backend", "local", "--zfs-src", str(src), "--shard", "0/2", "--ksh", shutil.which("sh") or "/bin/sh", "--out", str(s0)])
            rc1, r1 = _run_cli(["run", "--backend", "local", "--zfs-src", str(src), "--shard", "1/2", "--ksh", shutil.which("sh") or "/bin/sh", "--out", str(s1)])
            # One of the shards runs alpha_002_neg.ksh which exits 1 (fail).
            self.assertIn(zts_live.EXIT_FAIL, (rc0, rc1))
            self.assertTrue(r0["accounting_ok"])
            self.assertTrue(r1["accounting_ok"])

            rc_m, merged = _run_cli(["merge", "--zfs-src", str(src), "--in", str(s0), "--in", str(s1)])
            self.assertEqual(rc_m, zts_live.EXIT_FAIL)
            self.assertTrue(merged["accounting_ok"])
            self.assertEqual(merged["summary"]["pass"], 2)
            self.assertEqual(merged["summary"]["fail"], 1)
            self.assertEqual(merged["summary"]["skip"], 1)
            self.assertEqual(merged["summary"]["total"], 4)

    def test_merge_rejects_duplicate_execution_across_shards(self):
        with tempfile.TemporaryDirectory() as td:
            src = _make_fake_zfs_tree(Path(td))
            inv = zts_live.inventory_zts(src)
            s0 = Path(td) / "s0.json"
            _run_cli(["run", "--backend", "local", "--zfs-src", str(src), "--shard", "0/2", "--ksh", shutil.which("sh") or "/bin/sh", "--out", str(s0)])
            rep = json.loads(s0.read_text(encoding="utf-8"))
            merged = zts_live.merge_reports([rep, rep], inv, openzfs_version="2.4.5")
            self.assertFalse(merged["accounting_ok"])
            self.assertEqual(merged["overall"]["verdict"], "fail")


class ZtsLiveBackendTests(unittest.TestCase):
    def test_stf_exit_code_mapping_is_honest(self):
        self.assertEqual(guest.map_stf_rc(0), ("pass", "STF_PASS"))
        self.assertEqual(guest.map_stf_rc(4), ("skip", "STF_UNTESTED"))
        self.assertEqual(guest.map_stf_rc(5), ("skip", "STF_UNSUPPORTED"))
        self.assertEqual(guest.map_stf_rc(1), ("fail", "STF_FAIL"))
        self.assertEqual(guest.map_stf_rc(2), ("fail", "STF_UNRESOLVED"))
        self.assertEqual(guest.map_stf_rc(124), ("timeout", "TIMEOUT"))

    def test_parse_guest_json_crlf_and_last_marker(self):
        raw = (
            "serial boot\r\n"
            f'{zts_live.JSON_PREFIX}{{"results":[{{"id":"a"}}]}}\r\n'
            f'{zts_live.JSON_PREFIX}{{"results":[{{"id":"b"}}]}}\r\n'
        )
        parsed = zts_live.parse_guest_json(raw)
        assert parsed is not None
        self.assertEqual(parsed["results"][0]["id"], "b")
        self.assertIsNone(zts_live.parse_guest_json("no marker"))

    def test_blocked_firecracker_without_kvm_never_reports_pass(self):
        with tempfile.TemporaryDirectory() as td:
            src = _make_fake_zfs_tree(Path(td))
            with mock.patch.object(zts_live, "kvm_available", return_value=False):
                rc, report = _run_cli(["run", "--backend", "firecracker", "--zfs-src", str(src)])
            self.assertEqual(rc, zts_live.EXIT_INCOMPLETE)
            self.assertTrue(report["accounting_ok"])
            self.assertEqual(report["summary"]["blocked"], 4)
            self.assertEqual(report["summary"]["pass"], 0)
            self.assertEqual(report["overall"]["verdict"], "incomplete")

    def test_firecracker_missing_json_fails_not_skips(self):
        with tempfile.TemporaryDirectory() as td:
            src = _make_fake_zfs_tree(Path(td))
            fake_kernel = Path(td) / "vmlinux"
            fake_kernel.write_text("elf", encoding="utf-8")
            completed = mock.Mock(returncode=2, stdout="", stderr="bad args")
            with (
                mock.patch.object(zts_live, "kvm_available", return_value=True),
                mock.patch.dict("os.environ", {"CURIE_FC_RUNNER": "/bin/false"}),
                mock.patch.object(zts_live.subprocess, "run", return_value=completed),
            ):
                rc, report = _run_cli(["run", "--backend", "firecracker", "--zfs-src", str(src), "--kernel", str(fake_kernel)])
            self.assertEqual(rc, zts_live.EXIT_FAIL)
            self.assertEqual(report["summary"]["fail"], 4)
            self.assertEqual(report["overall"]["verdict"], "fail")

    def test_firecracker_timeout_emits_structured_timeout_report(self):
        with tempfile.TemporaryDirectory() as td:
            src = _make_fake_zfs_tree(Path(td))
            fake_kernel = Path(td) / "vmlinux"
            fake_kernel.write_text("elf", encoding="utf-8")
            timeout_exc = zts_live.subprocess.TimeoutExpired(cmd=["curie-firecracker"], timeout=35)
            with (
                mock.patch.object(zts_live, "kvm_available", return_value=True),
                mock.patch.dict("os.environ", {"CURIE_FC_RUNNER": "/bin/false"}),
                mock.patch.object(zts_live.subprocess, "run", side_effect=timeout_exc),
            ):
                rc, report = _run_cli(["run", "--backend", "firecracker", "--zfs-src", str(src), "--kernel", str(fake_kernel)])
            self.assertEqual(rc, zts_live.EXIT_FAIL)
            self.assertTrue(report["accounting_ok"])
            self.assertEqual(report["summary"]["timeout"], 4)
            self.assertEqual(report["overall"]["verdict"], "fail")

    def test_command_builders_firecracker_and_qemu(self):
        fc = zts_live.build_firecracker_cmd(
            fc_runner="/bin/curie-firecracker",
            kernel="/bin/sh",
            initrd="/bin/sh",
            rootfs="/bin/sh",
            boot_args="console=ttyS0",
            log_path=Path("/tmp/s.log"),
            timeout=60,
            vcpus=2,
            mem_mib=1024,
        )
        self.assertIn("--no-rootfs", fc)
        self.assertIn("--rw-rootfs", fc)
        self.assertIn("--boot-args", fc)

        qemu = zts_live.build_qemu_cmd(
            qemu_bin="qemu-system-x86_64",
            kernel="/bin/sh",
            initrd="/bin/sh",
            rootfs="/bin/sh",
            boot_args="console=ttyS0",
            vcpus=2,
            mem_mib=1024,
            use_kvm=True,
        )
        self.assertIn("-enable-kvm", qemu)
        self.assertIn("-M", qemu)
        self.assertIn("q35", qemu)


if __name__ == "__main__":
    unittest.main()
