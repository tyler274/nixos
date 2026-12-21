#!/usr/bin/env python3
"""Unit tests for `.#curie-stage1-oracle` and `.#cyrene-stage1-preflight` (`DAB-215`, `DAB-457`, `DAB-632`)."""

from __future__ import annotations

import contextlib
import io
import json
import unittest
from unittest import mock

import curie_stage1_oracle as s1
import cyrene_stage1_preflight as pf


def _run(module, argv: list[str]) -> tuple[int, dict]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = module.main(argv)
    return rc, json.loads(buf.getvalue())


class Stage1PreflightTests(unittest.TestCase):
    def test_use_sprout_default_must_be_false(self):
        self.assertEqual(pf.check_use_sprout_default("false")["status"], "pass")
        self.assertEqual(pf.check_use_sprout_default("true")["status"], "fail")
        self.assertEqual(pf.check_use_sprout_default(None)["status"], "skipped:not-provided")

    def test_match_cyrene_pci_ids(self):
        res = pf.match_cyrene_pci_ids({"1022:43f4", "10de:2684", "ffff:0000"})
        self.assertEqual(res["matched"], ["1022:43f4", "10de:2684"])
        self.assertIn("10ec:8126", res["missing"])

    def test_build_report_is_read_only_and_fails_on_use_sprout_true(self):
        rep, rc = pf.build_report("true")
        self.assertTrue(rep["read_only"])
        self.assertEqual(rep["schema"], pf.SCHEMA)
        self.assertEqual(rep["overall"]["verdict"], "fail")
        self.assertEqual(rc, pf.EXIT_FAIL)


class Stage1OracleTests(unittest.TestCase):
    def test_plan_accounts_for_all_six_stages(self):
        rc, rep = _run(s1, ["plan"])
        self.assertEqual(rc, s1.EXIT_INCOMPLETE)
        self.assertTrue(rep["accounting_ok"])
        self.assertEqual(rep["summary"]["planned"], 6)
        self.assertEqual(rep["summary"]["total"], 6)

    def test_validate_rejects_missing_stage(self):
        _, rep = _run(s1, ["plan"])
        broken = json.loads(json.dumps(rep))
        del broken["stages"]["elysia_zfs_cli_smoke"]
        errs = s1.validate_accounting(broken)
        self.assertTrue(any("missing stages" in e for e in errs))

    def test_run_without_kernel_skips_guest_stages_honestly(self):
        fake_pf = ({"overall": {"verdict": "pass", "counts": {"pass": 9, "fail": 0, "skipped": 0}, "total": 9}}, 0)
        with mock.patch.object(pf, "build_report", return_value=fake_pf):
            rc, rep = _run(s1, ["run", "--backend", "firecracker"])
        self.assertEqual(rc, s1.EXIT_INCOMPLETE)
        self.assertTrue(rep["accounting_ok"])
        self.assertEqual(rep["stages"]["stage1_preflight"]["status"], "pass")
        self.assertEqual(rep["stages"]["encrypted_rpool_boot"]["status"], "skipped:no-guest-kernel")
        self.assertEqual(rep["stages"]["elysia_zfs_cli_smoke"]["status"], "skipped:no-guest-kernel")

    def test_run_fails_when_preflight_fails(self):
        fake_pf = ({"overall": {"verdict": "fail", "counts": {"pass": 8, "fail": 1, "skipped": 0}, "total": 9}}, 1)
        with mock.patch.object(pf, "build_report", return_value=fake_pf):
            rc, rep = _run(s1, ["run", "--backend", "host"])
        self.assertEqual(rc, s1.EXIT_FAIL)
        self.assertEqual(rep["overall"]["verdict"], "fail")


if __name__ == "__main__":
    unittest.main()
