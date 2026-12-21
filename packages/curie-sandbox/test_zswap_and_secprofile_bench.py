#!/usr/bin/env python3
"""Unit tests for `.#curie-zswap-bench` and `.#curie-secprofile-on-off-bench` (`DAB-632`)."""

from __future__ import annotations

import contextlib
import io
import json
import unittest

import curie_secprofile_on_off_bench as secbench
import curie_zswap_bench as zbench


def _run(module, argv: list[str]) -> tuple[int, dict]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = module.main(argv)
    return rc, json.loads(buf.getvalue())


class ZswapBenchTests(unittest.TestCase):
    def test_dry_run_is_incomplete(self):
        rc, payload = _run(zbench, ["--dry-run"])
        self.assertEqual(rc, zbench.EXIT_INCOMPLETE)
        self.assertEqual(payload["schema"], zbench.SCHEMA)
        self.assertEqual(payload["overall"]["verdict"], "incomplete")

    def test_guest_kernel_mode_skips_honestly(self):
        rc, payload = _run(zbench, ["--kernel", "/nonexistent/vmlinux"])
        self.assertEqual(rc, zbench.EXIT_INCOMPLETE)
        self.assertEqual(payload["mode"], "guest-kernel")

    def test_host_probe_passes_with_zero_corruption(self):
        rc, payload = _run(zbench, ["--host-probe", "--pressure-mb", "4", "--iterations", "2"])
        self.assertEqual(rc, zbench.EXIT_PASS)
        self.assertEqual(payload["metrics"]["corrupt_pages"], 0)
        self.assertEqual(payload["telemetry"]["telemetry_source"], "host")
        self.assertEqual(len(payload["metrics"]["samples_ms"]), 2)

    def test_invalid_bounds_rejected(self):
        self.assertEqual(zbench.main(["--dry-run", "--pressure-mb", "0"]), zbench.EXIT_FAIL)
        self.assertEqual(zbench.main(["--dry-run", "--iterations", "99"]), zbench.EXIT_FAIL)


class SecprofileBenchTests(unittest.TestCase):
    def test_dry_run_and_guest_skip_are_incomplete(self):
        rc, payload = _run(secbench, ["--dry-run"])
        self.assertEqual(rc, secbench.EXIT_INCOMPLETE)
        self.assertEqual(payload["schema"], secbench.SCHEMA)

        rc_g, payload_g = _run(secbench, ["--kernel", "/nonexistent/vmlinux"])
        self.assertEqual(rc_g, secbench.EXIT_INCOMPLETE)
        self.assertEqual(payload_g["scope"], "guest-unwired")

    def test_overhead_math(self):
        self.assertEqual(secbench.compute_overhead(10.0, 12.5), (25.0, 1.25))
        self.assertEqual(secbench.compute_overhead(0.0, 1.0), (0.0, 1.0))

    def test_host_probe_runs_isolated_nnp_vs_baseline(self):
        rc, payload = _run(secbench, ["--host-probe", "--iterations", "100", "--max-overhead-pct", "500"])
        self.assertEqual(rc, secbench.EXIT_PASS)
        self.assertEqual(payload["scope"], "host-nnp-vs-baseline")
        self.assertTrue(payload["metrics"]["nnp_enabled"])
        self.assertGreater(payload["metrics"]["baseline_ms"], 0.0)
        self.assertGreater(payload["metrics"]["hardened_ms"], 0.0)


if __name__ == "__main__":
    unittest.main()
