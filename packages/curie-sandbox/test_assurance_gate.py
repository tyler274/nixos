#!/usr/bin/env python3
"""Offline unit tests for `.#curie-assurance-gate` verdict aggregation."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest

import curie_assurance_gate as gate

Oracle = gate.Oracle
TMR = Path(__file__).with_name("curie_tmr_chaos.py")


def _script(td: Path, name: str, body: str) -> str:
    path = td / name
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


class AssuranceGateTests(unittest.TestCase):
    def run_gate(self, oracles, bins, *, has_kvm=True, has_v4=True, skip=()):
        return gate.run_gate(
            oracles,
            only=set(),
            skip=set(skip),
            timeout=30,
            has_kvm=has_kvm,
            has_v4=has_v4,
            resolve=lambda o: bins[o.name],
        )

    def test_all_pass_is_pass(self):
        with tempfile.TemporaryDirectory() as td:
            ok = _script(Path(td), "ok", "exit 0")
            oracles = [Oracle("a", "a", ()), Oracle("b", "b", (), kvm=False)]
            rep = self.run_gate(oracles, {"a": ok, "b": ok})
        self.assertEqual([r["verdict"] for r in rep["oracles"]], ["pass", "pass"])
        self.assertEqual(rep["overall"]["verdict"], "pass")
        self.assertEqual(gate.exit_code(rep["overall"]["verdict"]), 0)

    def test_one_failure_fails_overall(self):
        with tempfile.TemporaryDirectory() as td:
            ok = _script(Path(td), "ok", "exit 0")
            bad = _script(Path(td), "bad", "echo boom >&2; exit 1")
            oracles = [Oracle("a", "a", ()), Oracle("b", "b", ())]
            rep = self.run_gate(oracles, {"a": ok, "b": bad})
        self.assertEqual(rep["oracles"][1]["verdict"], "fail")
        self.assertEqual(rep["oracles"][1]["stderr_tail"], ["boom"])
        self.assertEqual(rep["overall"]["verdict"], "fail")
        self.assertEqual(gate.exit_code("fail"), 1)

    def test_no_kvm_skips_kvm_oracles_and_never_passes(self):
        with tempfile.TemporaryDirectory() as td:
            ok = _script(Path(td), "ok", "exit 0")
            oracles = [Oracle("host", "host", (), kvm=False), Oracle("vm", "vm", ())]
            rep = self.run_gate(oracles, {"host": ok, "vm": ok}, has_kvm=False)
        self.assertEqual([r["verdict"] for r in rep["oracles"]], ["pass", "skipped:no-kvm"])
        self.assertEqual(rep["overall"]["verdict"], "incomplete")
        self.assertEqual(rep["overall"]["counts"]["skipped"], 1)
        self.assertEqual(gate.exit_code("incomplete"), 2)

    def test_v4_and_excluded_skips(self):
        oracles = [Oracle("v4", "v4", (), x86_64_v4=True), Oracle("x", "x", ())]
        rep = self.run_gate(oracles, {}, has_v4=False, skip={"x"})
        self.assertEqual([r["verdict"] for r in rep["oracles"]], ["skipped:no-x86-64-v4", "skipped:excluded"])
        self.assertEqual(rep["overall"]["verdict"], "incomplete")

    def test_real_scaffold_reports_scaffold_not_pass(self):
        with tempfile.TemporaryDirectory() as td:
            tmr = _script(Path(td), "tmr", f'exec python3 -B "{TMR}" "$@"')
            oracles = [Oracle("tmr", "tmr", ("run", "--json"), kvm=False, scaffold=True)]
            rep = self.run_gate(oracles, {"tmr": tmr})
        self.assertEqual(rep["oracles"][0]["verdict"], "scaffold")
        self.assertIn("libkernel-ftmr", rep["oracles"][0]["detail"])
        self.assertEqual(rep["overall"]["verdict"], "incomplete")

    def test_scaffold_exit_2_without_blocked_report_fails(self):
        with tempfile.TemporaryDirectory() as td:
            liar = _script(Path(td), "liar", "echo '{\"status\": \"PASS\"}'; exit 2")
            oracles = [Oracle("s", "s", (), scaffold=True)]
            rep = self.run_gate(oracles, {"s": liar})
        self.assertEqual(rep["oracles"][0]["verdict"], "fail")

    def test_exit_2_from_live_oracle_fails(self):
        with tempfile.TemporaryDirectory() as td:
            blocked = _script(Path(td), "b", "echo '{\"status\": \"BLOCKED\"}'; exit 2")
            rep = self.run_gate([Oracle("live", "live", ())], {"live": blocked})
        self.assertEqual(rep["oracles"][0]["verdict"], "fail")

    def test_missing_binary_and_timeout_fail(self):
        with tempfile.TemporaryDirectory() as td:
            slow = _script(Path(td), "slow", "sleep 5")
            rep = gate.run_gate(
                [Oracle("missing", "m", ()), Oracle("slow", "s", ())],
                only=set(),
                skip=set(),
                timeout=0.5,
                has_kvm=True,
                has_v4=True,
                resolve=lambda o: {"missing": str(Path(td) / "nope"), "slow": slow}[o.name],
            )
        self.assertEqual([r["verdict"] for r in rep["oracles"]], ["fail", "fail"])
        self.assertIn("timed out", rep["oracles"][1]["detail"])

    def test_tmp_placeholder_is_substituted(self):
        with tempfile.TemporaryDirectory() as td:
            echo = _script(Path(td), "echo", 'test "$1" != "{tmp}"')
            rep = self.run_gate([Oracle("t", "t", ("{tmp}",), kvm=False)], {"t": echo})
        self.assertEqual(rep["oracles"][0]["verdict"], "pass")

    def test_kvm_probe_rejects_non_kvm_devices(self):
        self.assertFalse(gate.kvm_available("/dev/null"))
        self.assertFalse(gate.kvm_available("/nonexistent/kvm"))

    def test_empty_gate_is_not_pass(self):
        self.assertEqual(gate.overall([])["verdict"], "incomplete")

    def test_inventory_names_unique_and_env_matches_nix(self):
        names = [o.name for o in gate.ORACLES]
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(gate.ORACLES[0].env, "CURIE_ASSURANCE_TTD_CHECK_BIN")
        flake = (Path(__file__).parents[2] / "flake.nix").read_text(encoding="utf-8")
        for app in {o.app for o in gate.ORACLES}:
            self.assertIn(f" {app}", flake, app)

    def test_list_cli(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = gate.main(["--list"])
        self.assertEqual(rc, 0)
        inv = json.loads(buf.getvalue())
        self.assertEqual(len(inv["oracles"]), len(gate.ORACLES))
        self.assertIn("curie-compat-matrix", inv["absent"])

    def test_main_honours_env_override_and_exit_code(self):
        with tempfile.TemporaryDirectory() as td:
            bad = _script(Path(td), "bad", "exit 3")
            env = {gate.Oracle("x", "curie-ttd-check", ()).env: bad}
            buf = io.StringIO()
            old = dict(os.environ)
            os.environ.update(env)
            try:
                with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
                    rc = gate.main(["--only", "curie-ttd-check"])
            finally:
                os.environ.clear()
                os.environ.update(old)
        rep = json.loads(buf.getvalue())
        self.assertEqual(rc, 1)
        ttd = next(r for r in rep["oracles"] if r["oracle"] == "curie-ttd-check")
        self.assertEqual((ttd["verdict"], ttd["rc"]), ("fail", 3))
        self.assertTrue(all(r["verdict"] == "skipped:excluded" for r in rep["oracles"] if r is not ttd))


if __name__ == "__main__":
    unittest.main()
