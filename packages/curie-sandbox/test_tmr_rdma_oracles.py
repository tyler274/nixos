#!/usr/bin/env python3
"""Unit tests for the `.#curie-tmr-chaos` and `.#curie-rdma-oracle` scaffolds."""

from __future__ import annotations

import contextlib
import io
import json
import unittest

import curie_rdma_oracle as rdma
import curie_tmr_chaos as tmr


def _run(module, argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rc = module.main(argv)
    return rc, out.getvalue()


class TmrChaosTests(unittest.TestCase):
    def test_reference_model_self_test_passes(self):
        for r in tmr.self_test():
            self.assertEqual(r.status, "PASS", r)

    def test_vote_2oo3(self):
        self.assertEqual(tmr.vote_2oo3([1, 2, 2]), (2, [0]))
        self.assertEqual(tmr.vote_2oo3([None, None, 3]), (None, []))
        with self.assertRaises(ValueError):
            tmr.vote_2oo3([1, 1])

    def test_om1_traitorous_lieutenant(self):
        # Loyal commander sends 1; lieutenant 2 lies to everyone. Loyal
        # lieutenants 0 and 1 must still decide 1.
        relay = [[1, 1, 1], [1, 1, 1], [0, 0, 0]]
        decisions = tmr.om1([1, 1, 1], relay)
        self.assertEqual(decisions[:2], [1, 1])

    def test_comparator_counts_unsafe_outputs(self):
        v = tmr.check_2oo3_trace("t", [[1, 1, 1], [2, 2, 9], [3, None, 4]], [1, 2, None])
        self.assertEqual((v.status, v.unsafe_outputs), ("PASS", 0))
        v = tmr.check_2oo3_trace("t", [[1, 1, 1], [2, 2, 9]], [1, 9])
        self.assertEqual((v.status, v.unsafe_outputs), ("FAIL", 1))

    def test_run_is_blocked_not_passing(self):
        rc, out = _run(tmr, ["run", "--json"])
        self.assertEqual(rc, tmr.EXIT_BLOCKED)
        payload = json.loads(out)
        self.assertEqual(payload["status"], "BLOCKED")
        self.assertEqual({r["status"] for r in payload["results"]}, {"BLOCKED"})
        self.assertEqual(len(payload["results"]), len(tmr.MATRIX))

    def test_plan_lists_matrix(self):
        rc, out = _run(tmr, ["plan", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(json.loads(out)["scenarios"]), 7)


class RdmaOracleTests(unittest.TestCase):
    def test_parsers_self_test_passes(self):
        for r in rdma.self_test():
            self.assertEqual(r.status, "PASS", r)

    def test_parse_perftest_rejects_empty(self):
        with self.assertRaises(ValueError):
            rdma.parse_perftest("no results here\n")

    def test_missing_moss_metric_fails(self):
        linux = rdma.parse_perftest(rdma.SAMPLE_WRITE_LAT)
        self.assertEqual(rdma.compare_perf("x", linux, {}, 0.25).status, "FAIL")

    def test_run_is_blocked_not_passing(self):
        rc, out = _run(rdma, ["run", "--json", "--entry", "rping"])
        self.assertEqual(rc, rdma.EXIT_BLOCKED)
        payload = json.loads(out)
        self.assertEqual([r["status"] for r in payload["results"]], ["BLOCKED"])


if __name__ == "__main__":
    unittest.main()
