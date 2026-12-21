"""Unit tests for curie_bpf_oracle.py (schema, JSON extraction, ratchet)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import curie_bpf_oracle as oracle  # noqa: E402


class TestBpfOracle(unittest.TestCase):
    def setUp(self) -> None:
        self.ratchet = oracle.load_ratchet(Path(__file__).parent / "bpf-oracle-ratchet.json")

    def test_extract_probe_json(self) -> None:
        sample = (
            "booting kernel...\n"
            '{"schema":"curie-bpf-oracle/v1","passed":6,"failed":0,"skipped":3,"checks":[]}\n'
            "CURIE_FC_EXIT=0\n"
        )
        parsed = oracle.extract_probe_json(sample)
        self.assertEqual(parsed["passed"], 6)
        self.assertEqual(parsed["failed"], 0)

    def test_extract_probe_json_missing_raises(self) -> None:
        with self.assertRaises(ValueError):
            oracle.extract_probe_json("no json here\n")

    def test_evaluate_ratchet_passes(self) -> None:
        report = {
            "schema": "curie-bpf-oracle/v1",
            "passed": 6,
            "failed": 0,
            "skipped": 3,
            "checks": [
                {"name": n, "status": "pass", "errno": 0, "detail": "ok"}
                for n in self.ratchet["required_checks"]
            ],
        }
        ok, reasons = oracle.evaluate_ratchet(report, self.ratchet)
        self.assertTrue(ok)
        self.assertEqual(reasons, [])

    def test_evaluate_ratchet_rejects_failure_and_missing(self) -> None:
        report = {
            "schema": "curie-bpf-oracle/v1",
            "passed": 2,
            "failed": 1,
            "skipped": 0,
            "checks": [
                {"name": "map_crud_and_iter", "status": "pass", "errno": 0, "detail": "ok"},
                {"name": "prog_load_and_test_run", "status": "fail", "errno": 22, "detail": "bad"},
            ],
        }
        ok, reasons = oracle.evaluate_ratchet(report, self.ratchet)
        self.assertFalse(ok)
        self.assertTrue(any("failed=1" in r for r in reasons))
        self.assertTrue(any("min_passed" in r for r in reasons))
        self.assertTrue(any("missing required check" in r for r in reasons))

    def test_dry_run_cli_emits_valid_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "out.json"
            rc = oracle.main(["--dry-run", "--out", str(out_path)])
            self.assertEqual(rc, 0)
            data = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(data["schema"], "curie-bpf-oracle-run/v1")
            self.assertEqual(data["mode"], "dry-run")
            self.assertTrue(data["ratchet_ok"])


if __name__ == "__main__":
    unittest.main()
