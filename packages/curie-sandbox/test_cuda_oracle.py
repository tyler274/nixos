#!/usr/bin/env python3
"""Unit tests for `curie_cuda_oracle.py` (`.#curie-cuda-oracle`, DAB-607)."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import curie_cuda_oracle as cuda  # noqa: E402


def _sample_perf(os_name: str, **overrides: float) -> dict:
    metrics = {
        "device-query": 100.0,
        "memory-bandwidth": 50.0,
        "vector-add-kernel": 40.0,
        "cublas-gemm": 60.0,
        "dma-buf-p2p": 25.0,
        "multi-stream-uvm": 200.0,
    }
    metrics.update(overrides)
    return {"schema": cuda.PERF_SCHEMA, "os": os_name, "metrics": metrics}


class CudaOracleTests(unittest.TestCase):
    def test_inventory_and_plan_account_all_six_suites(self):
        self.assertEqual(len(cuda.SUITES), 6)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cuda.main(["plan"])
        self.assertEqual(rc, 2)
        report = json.loads(buf.getvalue())
        self.assertTrue(report["accounting_ok"])
        self.assertEqual(report["summary"], {"pass": 0, "fail": 0, "skipped": 0, "planned": 6, "total": 6})
        self.assertEqual(report["overall"]["verdict"], "incomplete")

    def test_self_test_passes_reference_models(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cuda.main(["self-test"])
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertTrue(report["accounting_ok"])
        self.assertEqual(report["summary"]["pass"], 6)
        for entry in report["suites"].values():
            self.assertEqual(entry["scope"], "reference-model-only")

    def test_ab_perf_gate_passes_within_bounds_and_rejects_regressions(self):
        base = _sample_perf("linux-7.4")
        good = _sample_perf("elysia", **{"device-query": 110.0, "cublas-gemm": 54.0})
        res_ok = cuda.evaluate_ab_perf_gate(base, good)
        self.assertTrue(res_ok["passed"])
        self.assertEqual(res_ok["regressions"], [])

        lat_reg = _sample_perf("elysia", **{"vector-add-kernel": 80.0})
        res_lat = cuda.evaluate_ab_perf_gate(base, lat_reg)
        self.assertFalse(res_lat["passed"])
        self.assertTrue(any("vector-add-kernel" in r for r in res_lat["regressions"]))

        tp_reg = _sample_perf("elysia", **{"dma-buf-p2p": 10.0})
        res_tp = cuda.evaluate_ab_perf_gate(base, tp_reg)
        self.assertFalse(res_tp["passed"])
        self.assertTrue(any("dma-buf-p2p" in r for r in res_tp["regressions"]))

    def test_ab_perf_gate_fails_closed_on_missing_or_nan_metrics(self):
        base = _sample_perf("linux-7.4")
        bad = _sample_perf("elysia", **{"cublas-gemm": float("nan")})
        del bad["metrics"]["multi-stream-uvm"]
        res = cuda.evaluate_ab_perf_gate(base, bad)
        self.assertFalse(res["passed"])
        self.assertEqual(len(res["regressions"]), 2)

        with self.assertRaises(ValueError):
            cuda.evaluate_ab_perf_gate(base, base, max_latency_ratio=0.5)
        with self.assertRaises(ValueError):
            cuda.evaluate_ab_perf_gate(base, base, min_throughput_ratio=1.5)

    def test_diff_perf_cli_roundtrip_and_missing_file(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            base_p = td_path / "base.json"
            cand_p = td_path / "cand.json"
            base_p.write_text(json.dumps(_sample_perf("linux-7.4")), encoding="utf-8")
            cand_p.write_text(json.dumps(_sample_perf("elysia", **{"cublas-gemm": 58.0})), encoding="utf-8")

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cuda.main(["diff-perf", "--baseline", str(base_p), "--candidate", str(cand_p)])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["passed"])

            with contextlib.redirect_stderr(io.StringIO()):
                rc_missing = cuda.main(["diff-perf", "--baseline", str(td_path / "nope.json"), "--candidate", str(cand_p)])
            self.assertEqual(rc_missing, 2)

    def test_accounting_rejects_corrupt_summary(self):
        entries = {s.id: {"status": "planned", "detail": "x"} for s in cuda.SUITES}
        report = cuda.build_report(mode="plan", entries=entries)
        report["summary"]["planned"] = 99
        errs = cuda.validate_accounting(report)
        self.assertTrue(any("summary.planned" in e for e in errs))


if __name__ == "__main__":
    unittest.main()
