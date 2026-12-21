#!/usr/bin/env python3
"""Unit tests for `curie_gpu_vulkan_oracle.py` (`.#curie-gpu-vulkan-oracle`, DAB-623)."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import curie_gpu_vulkan_oracle as vk  # noqa: E402


def _good_caps() -> dict:
    return {
        "schema": vk.CAPS_SCHEMA,
        "api_version": "1.4.304",
        "extensions": list(vk.REQUIRED_EXTENSIONS),
        "cooperative_matrix_tiles": [
            {
                "m": 16,
                "n": 16,
                "k": 16,
                "a_type": "float16",
                "b_type": "float16",
                "c_type": "float32",
                "result_type": "float32",
            }
        ],
    }


class GpuVulkanOracleTests(unittest.TestCase):
    def test_inventory_and_plan_account_all_six_suites(self):
        self.assertEqual(len(vk.SUITES), 6)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = vk.main(["plan"])
        self.assertEqual(rc, 2)
        report = json.loads(buf.getvalue())
        self.assertTrue(report["accounting_ok"])
        self.assertEqual(report["summary"], {"pass": 0, "fail": 0, "skipped": 0, "planned": 6, "total": 6})
        self.assertEqual(report["overall"]["verdict"], "incomplete")

    def test_self_test_passes_reference_models(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = vk.main(["self-test"])
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertTrue(report["accounting_ok"])
        self.assertEqual(report["summary"]["pass"], 6)
        for entry in report["suites"].values():
            self.assertEqual(entry["scope"], "reference-model-only")

    def test_validate_caps_accepts_vulkan_14_and_rejects_defects(self):
        self.assertEqual(vk.validate_vulkan_caps(_good_caps()), [])

        bad = _good_caps()
        bad["api_version"] = "1.3.290"
        bad["extensions"] = ["VK_KHR_cooperative_matrix"]
        bad["cooperative_matrix_tiles"] = [
            {"m": 0, "n": 16, "k": 512, "a_type": "fp8_unknown", "b_type": "float16", "c_type": "float32", "result_type": "float32"}
        ]
        errs = vk.validate_vulkan_caps(bad)
        self.assertTrue(any("1.4.0" in e for e in errs))
        self.assertTrue(any("VK_EXT_external_memory_dma_buf" in e for e in errs))
        self.assertTrue(any("tile[0].m" in e for e in errs))
        self.assertTrue(any("tile[0].k" in e for e in errs))
        self.assertTrue(any("tile[0].a_type" in e for e in errs))

    def test_validate_caps_cli_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "caps.json"
            p.write_text(json.dumps(_good_caps()), encoding="utf-8")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = vk.main(["validate-caps", "--caps-json", str(p)])
            self.assertEqual(rc, 0)
            self.assertTrue(json.loads(buf.getvalue())["ok"])

            bad = _good_caps()
            bad["cooperative_matrix_tiles"] = []
            p.write_text(json.dumps(bad), encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                rc_bad = vk.main(["validate-caps", "--caps-json", str(p)])
            self.assertEqual(rc_bad, 1)

    def test_accounting_rejects_corrupt_summary(self):
        entries = {s.id: {"status": "planned", "detail": "x"} for s in vk.SUITES}
        report = vk.build_report(mode="plan", entries=entries)
        report["summary"]["total"] = 99
        errs = vk.validate_accounting(report)
        self.assertTrue(any("summary.total" in e for e in errs))

    def test_parse_vulkan_version_edge_cases(self):
        self.assertEqual(vk.parse_vulkan_version("1.4"), (1, 4, 0))
        self.assertEqual(vk.parse_vulkan_version("1.4.304"), (1, 4, 304))
        self.assertIsNone(vk.parse_vulkan_version("1.-4.0"))
        self.assertIsNone(vk.parse_vulkan_version("invalid"))
        self.assertIsNone(vk.parse_vulkan_version(14))


if __name__ == "__main__":
    unittest.main()
