"""Unit tests for curie_isolation_audit (DAB-658 / M8.8d)."""

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import curie_isolation_audit as mod


class IsolationAuditTests(unittest.TestCase):
    def test_tar_path_validation(self) -> None:
        self.assertEqual(mod.validate_tar_path("a/b/../c"), 2)
        for bad in ("", "/etc/passwd", "a/../../etc/shadow", "a\x00b", "a\\b", "C:foo"):
            with self.assertRaises(ValueError):
                mod.validate_tar_path(bad)

    def test_tar_link_and_pax_desync(self) -> None:
        mod.validate_tar_link_target("dir/sub/link", "../sibling.txt")
        with self.assertRaises(ValueError):
            mod.validate_tar_link_target("dir/link", "../../etc/passwd")
        with self.assertRaises(ValueError):
            mod.validate_tar_entry("safe/file", pax_path="evil/override")
        with self.assertRaises(ValueError):
            mod.validate_tar_entry("safe/file", pax_path="safe/file", dup_pax_override=True)

    def test_build_tar_bytes_roundtrip(self) -> None:
        raw = mod.build_tar_bytes([("ok/hello.txt", b"elysia", None), ("ok/lnk", b"", "hello.txt")])
        self.assertGreater(len(raw), 512)

    def test_report_and_validate(self) -> None:
        report = mod.build_report(iterations=32)
        self.assertEqual(report["verdict"], "pass")
        self.assertTrue(report["accounting_ok"])
        self.assertEqual(mod.validate_report(report), [])
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            json.dump(report, tf)
            path = tf.name
        try:
            self.assertEqual(mod.main(["validate", "--report", path]), 0)
        finally:
            os.unlink(path)

    def test_hyperbench_bounds(self) -> None:
        with self.assertRaises(ValueError):
            mod.run_hyperbench_loop(0)
        with self.assertRaises(ValueError):
            mod.run_hyperbench_loop(5000)


if __name__ == "__main__":
    unittest.main()
