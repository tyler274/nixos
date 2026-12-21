#!/usr/bin/env python3
"""Unit tests for `.#curie-asym-sched-oracle` (`M6.10` / `DAB-536`)."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import curie_asym_sched_oracle as oracle


def _run_cli(argv: list[str]) -> tuple[int, dict]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = oracle.main(argv)
    return rc, json.loads(buf.getvalue())


class AsymSchedOracleTests(unittest.TestCase):
    def test_inventory_covers_all_six_required_topologies(self):
        rc, inv = _run_cli(["inventory"])
        self.assertEqual(rc, oracle.EXIT_PASS)
        expected = {
            "amd-9950x3d-vcache-freq",
            "amd-zen5-zen5c-hybrid",
            "intel-p-e-lpe-hfi",
            "arm64-big-little-eas",
            "sched-ext-cpuperf",
            "moss-rt-isolation",
        }
        self.assertEqual(set(inv["inventory"]["topology_ids"]), expected)
        self.assertEqual(inv["inventory"]["topology_count"], 6)

    def test_plan_accounts_for_all_topologies_and_exits_incomplete(self):
        rc, report = _run_cli(["plan"])
        self.assertEqual(rc, oracle.EXIT_INCOMPLETE)
        self.assertTrue(report["accounting_ok"])
        self.assertEqual(report["summary"]["planned"], 6)
        self.assertEqual(report["summary"]["total"], 6)
        self.assertEqual(report["overall"]["verdict"], "incomplete")

    def test_reference_self_test_passes_all_six_topologies(self):
        rc, report = _run_cli(["self-test"])
        self.assertEqual(rc, oracle.EXIT_PASS)
        self.assertTrue(report["accounting_ok"])
        self.assertEqual(report["summary"]["pass"], 6)
        for entry in report["topologies"].values():
            self.assertEqual(entry["scope"], "reference-model-only")

    def test_validate_accounting_rejects_missing_topology(self):
        _, report = _run_cli(["plan"])
        broken = json.loads(json.dumps(report))
        del broken["topologies"]["moss-rt-isolation"]
        errs = oracle.validate_accounting(broken)
        self.assertTrue(any("missing topologies" in e for e in errs))

    def test_validate_profile_enforces_rt_isolation_invariants(self):
        good = {
            "schema": oracle.PROFILE_SCHEMA,
            "profile": "rt-isolated",
            "governor": "performance",
            "epp": "performance",
            "amdX3dMode": "frequency",
            "rtIsolatedCpus": "8-15",
            "hfiEnable": False,
            "easEnable": False,
            "enableSchedExt": False,
        }
        self.assertEqual(oracle.validate_profile(good), [])
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "good.json"
            p.write_text(json.dumps(good), encoding="utf-8")
            rc, res = _run_cli(["validate-profile", "--profile-json", str(p)])
            self.assertEqual(rc, oracle.EXIT_PASS)
            self.assertTrue(res["ok"])

            bad = dict(good, rtIsolatedCpus="", enableSchedExt=True, governor="schedutil", hfiEnable=True, easEnable=True)
            pb = Path(td) / "bad.json"
            pb.write_text(json.dumps(bad), encoding="utf-8")
            rc_b, res_b = _run_cli(["validate-profile", "--profile-json", str(pb)])
            self.assertEqual(rc_b, oracle.EXIT_FAIL)
            self.assertFalse(res_b["ok"])
            self.assertGreaterEqual(len(res_b["errors"]), 5)

    def test_firecracker_backend_skips_honestly_without_kvm(self):
        fake_host = {
            "telemetry_source": "host",
            "kvm": False,
            "firecracker_runner": None,
            "scaling_driver": None,
            "scaling_governor": None,
            "energy_performance_preference": None,
            "amd_x3d_mode": None,
            "cpu_count": 16,
        }
        with mock.patch.object(oracle, "probe_host_cpufreq", return_value=fake_host):
            rc, report = _run_cli(["run", "--backend", "firecracker"])
        self.assertEqual(rc, oracle.EXIT_INCOMPLETE)
        self.assertEqual(report["summary"]["skipped"], 6)
        self.assertEqual(report["summary"]["pass"], 0)
        self.assertEqual(report["overall"]["verdict"], "incomplete")


if __name__ == "__main__":
    unittest.main()
