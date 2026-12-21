#!/usr/bin/env python3
"""Unit tests for `curie_libc_oracle.py` (`.#curie-libc-oracle`, DAB-616)."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import curie_libc_oracle as libc  # noqa: E402


def _sample_report(name: str, **overrides: dict) -> dict:
    results = {
        sid: {"exit_code": 0, "errno": 0, "stdout_sha256": f"h-{sid}"}
        for sid in libc.SUITE_IDS
    }
    for k, v in overrides.items():
        results[k] = v
    return {"schema": libc.DIFF_REPORT_SCHEMA, "libc": name, "results": results}


def _good_relibc() -> dict:
    return {
        "schema": libc.RELIBC_ABI_SCHEMA,
        "zero_c": True,
        "static": True,
        "pt_interp": None,
        "tls_alignment_bytes": 16,
        "exported_symbols": list(libc.REQUIRED_RELIBC_SYMBOLS),
        "dt_needed_c_libs": [],
    }


class LibcOracleTests(unittest.TestCase):
    def test_inventory_and_plan_account_all_24_cells(self):
        self.assertEqual(len(libc.LIBC_TARGETS), 4)
        self.assertEqual(len(libc.SUITES), 6)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = libc.main(["plan"])
        self.assertEqual(rc, 2)
        report = json.loads(buf.getvalue())
        self.assertTrue(report["accounting_ok"])
        self.assertEqual(report["summary"], {"pass": 0, "fail": 0, "skipped": 0, "planned": 24, "total": 24})

    def test_self_test_passes_all_reference_models(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = libc.main(["self-test"])
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertTrue(report["accounting_ok"])
        self.assertEqual(report["summary"]["pass"], 24)
        for cell in report["cells"].values():
            self.assertEqual(cell["scope"], "reference-model-only")

    def test_diff_passes_match_and_fails_on_divergence_or_missing(self):
        ref = _sample_report("glibc")
        eyra = _sample_report("eyra")
        self.assertTrue(libc.diff_libc_reports(ref, eyra)["passed"])

        bad = _sample_report("musl", **{"fs-io-openat": {"exit_code": 1, "errno": 40, "stdout_sha256": "diff"}})
        res = libc.diff_libc_reports(ref, bad)
        self.assertFalse(res["passed"])
        self.assertTrue(any("fs-io-openat" in m for m in res["mismatches"]))

        missing = _sample_report("elysian-relibc")
        del missing["results"]["mem-mmap-alloc"]
        res_m = libc.diff_libc_reports(ref, missing)
        self.assertFalse(res_m["passed"])
        self.assertTrue(any("mem-mmap-alloc" in m for m in res_m["mismatches"]))

    def test_validate_relibc_abi_fails_closed(self):
        self.assertEqual(libc.validate_relibc_abi(_good_relibc()), [])
        bad = _good_relibc()
        bad["zero_c"] = False
        bad["pt_interp"] = "/lib64/ld-linux-x86-64.so.2"
        bad["tls_alignment_bytes"] = 8
        bad["exported_symbols"] = ["_start"]
        bad["dt_needed_c_libs"] = ["libc.so.6"]
        errs = libc.validate_relibc_abi(bad)
        self.assertGreaterEqual(len(errs), 5)

    def test_cli_diff_and_validate_relibc_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            r_p = td_p / "ref.json"
            c_p = td_p / "cand.json"
            a_p = td_p / "relibc.json"
            r_p.write_text(json.dumps(_sample_report("glibc")), encoding="utf-8")
            c_p.write_text(json.dumps(_sample_report("eyra")), encoding="utf-8")
            a_p.write_text(json.dumps(_good_relibc()), encoding="utf-8")

            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(libc.main(["diff", "--reference", str(r_p), "--candidate", str(c_p)]), 0)
                self.assertEqual(libc.main(["validate-relibc-abi", "--contract-json", str(a_p)]), 0)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(libc.main(["diff", "--reference", str(td_p / "nope.json"), "--candidate", str(c_p)]), 2)

    def test_accounting_rejects_corrupt_summary(self):
        entries = {f"{t.id}:{s.id}": {"status": "planned", "detail": "x"} for t in libc.LIBC_TARGETS for s in libc.SUITES}
        report = libc.build_report(mode="plan", entries=entries)
        report["summary"]["planned"] = 1
        self.assertTrue(any("summary.planned" in e for e in libc.validate_accounting(report)))


if __name__ == "__main__":
    unittest.main()
