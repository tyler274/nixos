"""Offline unit tests for curie_ttd_check MOSSTRC1 and Perfetto JSON validation."""

import io
import json
from pathlib import Path
import struct
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

import curie_ttd_check as ttd


class CurieTtdCheckTests(unittest.TestCase):
    def test_self_test_cli(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = ttd.main(["--self-test"])
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue())
        self.assertTrue(out["passed"])
        self.assertEqual(out["self_test"]["trace"]["record_count"], 3)
        self.assertEqual(out["self_test"]["perfetto"]["event_count"], 4)

    def test_valid_and_invalid_files(self):
        with tempfile.TemporaryDirectory() as td:
            tp = Path(td) / "ok.mosstrace"
            pp = Path(td) / "ok.perfetto.json"
            tp.write_bytes(ttd.build_sample_mosstrace())
            pp.write_text(json.dumps(ttd.build_sample_perfetto()), encoding="utf-8")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = ttd.main(["--trace", str(tp), "--perfetto", str(pp)])
            self.assertEqual(rc, 0)
            rep = json.loads(buf.getvalue())
            self.assertTrue(rep["passed"])
            self.assertEqual(rep["trace"]["event_kinds"]["ZioStage"], 1)

            bad_tp = Path(td) / "bad.mosstrace"
            bad_tp.write_bytes(ttd.MOSSTRACE_MAGIC + struct.pack("<QQHBBIQQ", 2, 1_000, 0, 1, 0, 0, 0, 0) + struct.pack("<QQHBBIQQ", 1, 2_000, 0, 1, 0, 0, 0, 0))
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc_bad = ttd.main(["--trace", str(bad_tp)])
            self.assertEqual(rc_bad, 1)
            self.assertIn("non-monotonic seq", err_buf.getvalue())

            bad_pp = Path(td) / "bad.perfetto.json"
            bad_pp.write_text(json.dumps({"traceEvents": [{"name": "x", "ph": "X", "pid": 0, "tid": 0, "ts": -1}]}), encoding="utf-8")
            err_buf2 = io.StringIO()
            with redirect_stderr(err_buf2):
                rc_bad2 = ttd.main(["--perfetto", str(bad_pp)])
            self.assertEqual(rc_bad2, 1)
            self.assertIn("invalid timestamp", err_buf2.getvalue())


if __name__ == "__main__":
    unittest.main()
