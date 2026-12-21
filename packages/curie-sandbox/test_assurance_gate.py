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

    def test_elysian_realm_oracles_are_host_only_and_wired(self):
        by_name = {o.name: o for o in gate.ORACLES}
        for name in ("elysian-realm-info", "elysian-realm-privilege-probe", "elysian-realm-sshd-dry-run"):
            oracle = by_name[name]
            self.assertEqual(oracle.app, "elysian-realm")
            self.assertEqual(oracle.env, "CURIE_ASSURANCE_ELYSIAN_REALM_BIN")
            self.assertFalse(oracle.kvm)
            self.assertFalse(oracle.scaffold)

    def test_stage0_preflight_and_browser_oracle_are_wired(self):
        by_name = {o.name: o for o in gate.ORACLES}
        s0 = by_name["cyrene-stage0-preflight"]
        self.assertEqual(s0.env, "CURIE_ASSURANCE_CYRENE_STAGE0_PREFLIGHT_BIN")
        self.assertFalse(s0.kvm)
        self.assertEqual(s0.json_artifact, "stage0-preflight.json")

        br = by_name["curie-browser-oracle"]
        self.assertEqual(br.env, "CURIE_ASSURANCE_BROWSER_ORACLE_BIN")
        self.assertFalse(br.kvm)
        self.assertEqual(br.json_artifact, "browser-oracle.json")

        verdict, _ = gate._classify_with_artifact(
            br,
            2,
            "",
            {
                "overall": {"verdict": "incomplete"},
                "stage2_exemptions": 0,
                "tiers": {"sandbox_probe": "pass"},
            },
        )
        self.assertEqual(verdict, "skipped:no-live-browsers")

        fail_verdict, _ = gate._classify_with_artifact(
            br,
            2,
            "",
            {
                "overall": {"verdict": "incomplete"},
                "stage2_exemptions": 1,
                "tiers": {"sandbox_probe": "pass"},
            },
        )
        self.assertEqual(fail_verdict, "fail")

    def test_zts_live_is_wired_and_validates_accounting(self):
        by_name = {o.name: o for o in gate.ORACLES}
        zl = by_name["curie-zts-live"]
        self.assertEqual(zl.env, "CURIE_ASSURANCE_ZTS_LIVE_BIN")
        self.assertFalse(zl.kvm)
        self.assertEqual(zl.json_artifact, "curie-zts-live.json")

        verdict, detail = gate._classify_with_artifact(
            zl,
            2,
            "",
            {
                "schema": "curie-zts-live/v1",
                "accounting_ok": True,
                "inventory": {"suite_count": 181, "total_ksh_tests": 1504},
                "overall": {"verdict": "incomplete"},
            },
        )
        self.assertEqual(verdict, "skipped:no-zts-guest")
        self.assertIn("181 suites / 1504 scripts", detail or "")

        bad_verdict, _ = gate._classify_with_artifact(
            zl,
            2,
            "",
            {
                "schema": "curie-zts-live/v1",
                "accounting_ok": False,
                "inventory": {"suite_count": 181, "total_ksh_tests": 1504},
                "overall": {"verdict": "incomplete"},
            },
        )
        self.assertEqual(bad_verdict, "fail")

    def test_net_and_bpf_oracles_are_wired_and_honest(self):
        by_name = {o.name: o for o in gate.ORACLES}
        net = by_name["curie-net-oracle"]
        self.assertEqual(net.env, "CURIE_ASSURANCE_NET_ORACLE_BIN")
        self.assertFalse(net.kvm)
        self.assertEqual(net.json_artifact, "curie-net-oracle.json")

        v_net, _ = gate._classify_with_artifact(
            net,
            2,
            "",
            {
                "schema": "curie-net-oracle/v1",
                "accounting_ok": True,
                "overall": {"verdict": "incomplete"},
            },
        )
        self.assertEqual(v_net, "skipped:no-net-guest")
        v_net_bad, _ = gate._classify_with_artifact(
            net,
            2,
            "",
            {"schema": "curie-net-oracle/v1", "accounting_ok": False, "overall": {"verdict": "incomplete"}},
        )
        self.assertEqual(v_net_bad, "fail")
        v_net_missing, _ = gate._classify_with_artifact(
            net,
            2,
            "",
            {"schema": "curie-net-oracle/v1", "overall": {"verdict": "incomplete"}},
        )
        self.assertEqual(v_net_missing, "fail")

        bpf = by_name["curie-bpf-oracle"]
        self.assertEqual(bpf.env, "CURIE_ASSURANCE_BPF_ORACLE_BIN")
        self.assertFalse(bpf.kvm)
        self.assertEqual(bpf.json_artifact, "curie-bpf-oracle.json")

        v_bpf_dry, _ = gate._classify_with_artifact(
            bpf,
            0,
            "",
            {"schema": "curie-bpf-oracle-run/v1", "mode": "dry-run", "ratchet_ok": True},
        )
        self.assertEqual(v_bpf_dry, "skipped:no-bpf-guest")
        v_bpf_bad, _ = gate._classify_with_artifact(
            bpf,
            0,
            "",
            {"schema": "curie-bpf-oracle-run/v1", "mode": "dry-run", "ratchet_ok": False},
        )
        self.assertEqual(v_bpf_bad, "fail")
        v_bpf_unknown_mode, _ = gate._classify_with_artifact(
            bpf,
            0,
            "",
            {"schema": "curie-bpf-oracle-run/v1", "mode": "bogus", "ratchet_ok": True},
        )
        self.assertEqual(v_bpf_unknown_mode, "fail")
        v_bpf_live, _ = gate._classify_with_artifact(
            bpf,
            0,
            "",
            {"schema": "curie-bpf-oracle-run/v1", "mode": "linux-oracle", "ratchet_ok": True},
        )
        self.assertEqual(v_bpf_live, "pass")

        self.assertIn("curie-zswap-bench", gate.ABSENT)
        self.assertIn("curie-secprofile-on-off-bench", gate.ABSENT)

    def test_asym_sched_oracle_is_wired_and_fails_closed(self):
        by_name = {o.name: o for o in gate.ORACLES}
        asym = by_name["curie-asym-sched-oracle"]
        self.assertEqual(asym.env, "CURIE_ASSURANCE_ASYM_SCHED_ORACLE_BIN")
        self.assertFalse(asym.kvm)
        self.assertEqual(asym.json_artifact, "curie-asym-sched-oracle.json")

        v_ok, detail = gate._classify_with_artifact(
            asym,
            2,
            "",
            {
                "schema": "curie-asym-sched-oracle/v1",
                "accounting_ok": True,
                "inventory": {"topology_count": 6},
                "overall": {"verdict": "incomplete"},
            },
        )
        self.assertEqual(v_ok, "skipped:no-asym-sched-guest")
        self.assertIn("6 topologies", detail or "")

        v_missing, _ = gate._classify_with_artifact(
            asym,
            2,
            "",
            {"schema": "curie-asym-sched-oracle/v1", "overall": {"verdict": "incomplete"}},
        )
        self.assertEqual(v_missing, "fail")

    def test_stage1_oracle_and_preflight_are_wired_and_fail_closed(self):
        by_name = {o.name: o for o in gate.ORACLES}
        s1 = by_name["curie-stage1-oracle"]
        pf = by_name["cyrene-stage1-preflight"]
        self.assertEqual(s1.env, "CURIE_ASSURANCE_STAGE1_ORACLE_BIN")
        self.assertEqual(pf.env, "CURIE_ASSURANCE_CYRENE_STAGE1_PREFLIGHT_BIN")
        self.assertFalse(s1.kvm)
        self.assertFalse(pf.kvm)

        v_ok, detail = gate._classify_with_artifact(
            s1,
            2,
            "",
            {
                "schema": "curie-stage1-oracle/v1",
                "accounting_ok": True,
                "inventory": {"stage_count": 6},
                "overall": {"verdict": "incomplete"},
            },
        )
        self.assertEqual(v_ok, "skipped:no-stage1-guest")
        self.assertIn("6 stages", detail or "")

        v_bad, _ = gate._classify_with_artifact(
            s1,
            2,
            "",
            {"schema": "curie-stage1-oracle/v1", "overall": {"verdict": "incomplete"}},
        )
        self.assertEqual(v_bad, "fail")

        v_pf_partial, _ = gate._classify_with_artifact(
            pf,
            2,
            "",
            {
                "schema": "cyrene-stage1-preflight/v1",
                "read_only": True,
                "overall": {"verdict": "incomplete"},
            },
        )
        self.assertEqual(v_pf_partial, "skipped:partial-hardware")

        v_pf_bad, _ = gate._classify_with_artifact(
            pf,
            2,
            "",
            {
                "schema": "cyrene-stage1-preflight/v1",
                "read_only": False,
                "overall": {"verdict": "incomplete"},
            },
        )
        self.assertEqual(v_pf_bad, "fail")

    def test_cuda_and_gpu_vulkan_oracles_wired_and_fail_closed(self):
        by_name = {o.name: o for o in gate.ORACLES}

        cuda = by_name["curie-cuda-oracle"]
        self.assertEqual(cuda.env, "CURIE_ASSURANCE_CUDA_ORACLE_BIN")
        self.assertFalse(cuda.kvm)
        self.assertEqual(cuda.json_artifact, "curie-cuda-oracle.json")
        v_cuda, d_cuda = gate._classify_with_artifact(
            cuda,
            2,
            "",
            {
                "schema": "curie-cuda-oracle/v1",
                "accounting_ok": True,
                "inventory": {"suite_count": 6},
                "overall": {"verdict": "incomplete"},
            },
        )
        self.assertEqual(v_cuda, "skipped:no-cuda-guest")
        self.assertIn("6 suites", d_cuda or "")
        v_cuda_bad, _ = gate._classify_with_artifact(
            cuda,
            2,
            "",
            {"schema": "curie-cuda-oracle/v1", "overall": {"verdict": "incomplete"}},
        )
        self.assertEqual(v_cuda_bad, "fail")

        vk = by_name["curie-gpu-vulkan-oracle"]
        self.assertEqual(vk.env, "CURIE_ASSURANCE_GPU_VULKAN_ORACLE_BIN")
        self.assertFalse(vk.kvm)
        self.assertEqual(vk.json_artifact, "curie-gpu-vulkan-oracle.json")
        v_vk, d_vk = gate._classify_with_artifact(
            vk,
            2,
            "",
            {
                "schema": "curie-gpu-vulkan-oracle/v1",
                "accounting_ok": True,
                "inventory": {"suite_count": 6},
                "overall": {"verdict": "incomplete"},
            },
        )
        self.assertEqual(v_vk, "skipped:no-gpu-vulkan-guest")
        self.assertIn("6 suites", d_vk or "")
        v_vk_bad, _ = gate._classify_with_artifact(
            vk,
            2,
            "",
            {"schema": "curie-gpu-vulkan-oracle/v1", "overall": {"verdict": "incomplete"}},
        )
        self.assertEqual(v_vk_bad, "fail")

    def test_zts_runner_skips_without_moss_zfs_cli_and_emits_artifact_when_set(self):
        by_name = {o.name: o for o in gate.ORACLES}
        oracle = by_name["curie-zts-runner"]
        self.assertEqual(oracle.env, "CURIE_ASSURANCE_ZTS_RUNNER_BIN")
        self.assertFalse(oracle.kvm)
        self.assertFalse(oracle.scaffold)
        self.assertEqual(oracle.requires_env, "CURIE_MOSS_ZFS_CLI")

        old = dict(os.environ)
        os.environ.pop("CURIE_MOSS_ZFS_CLI", None)
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
                rc = gate.main(["--only", "curie-zts-runner"])
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertEqual(rc, 2)
        rep = json.loads(buf.getvalue())
        zts = next(r for r in rep["oracles"] if r["oracle"] == "curie-zts-runner")
        self.assertEqual(zts["verdict"], "skipped:no-moss-zfs-cli")

        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            args_log = td_path / "args.txt"
            fake_zts = _script(
                td_path,
                "fake-zts",
                f"""
echo "$@" > "{args_log}"
out=""
while [ $# -gt 0 ]; do
  if [ "$1" = "--json-out" ]; then out="$2"; shift 2; else shift; fi
done
cat <<'EOF' > "$out"
{{"schema_version":1,"openzfs_version":"2.4.5","inventory":{{"total_ksh_tests":10,"suite_count":2}},"summary":{{"passed":8,"failed":0,"skipped":1,"expected_gaps":1,"total":10}},"prioritized_gaps":[]}}
EOF
exit 0
""",
            )
            gate_out = td_path / "gate.json"
            old = dict(os.environ)
            os.environ["CURIE_ASSURANCE_ZTS_RUNNER_BIN"] = fake_zts
            os.environ["CURIE_MOSS_ZFS_CLI"] = "/tmp/moss-zfs"
            try:
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc = gate.main(["--only", "curie-zts-runner", "--out", str(gate_out)])
            finally:
                os.environ.clear()
                os.environ.update(old)
            self.assertEqual(rc, 2)
            self.assertIn("--moss-zfs-cli /tmp/moss-zfs", args_log.read_text(encoding="utf-8"))
            rep = json.loads(gate_out.read_text(encoding="utf-8"))
            zts = next(r for r in rep["oracles"] if r["oracle"] == "curie-zts-runner")
            self.assertEqual(zts["verdict"], "pass")
            self.assertEqual(zts["artifact"]["openzfs_version"], "2.4.5")
            self.assertEqual(zts["artifact"]["summary"]["passed"], 8)
            self.assertTrue((td_path / "curie-zts-runner.json").is_file())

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

    def test_hw_oracle_incomplete_without_moss_kernel_and_emits_artifact(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            fake_hw = _script(
                td_path,
                "fake-hw",
                """
out=""
while [ $# -gt 0 ]; do
  if [ "$1" = "--emit-json" ]; then out="$2"; shift 2; else shift; fi
done
mkdir -p "$(dirname "$out")"
cat <<'EOF' > "$out"
{"schema":"curie-cyrene-hw-oracle/v1","tiers":{"static_source_matrix":"skipped:not-requested","emulated_qemu_q35":"pass","bare_metal_cyrene":"unverified"},"overall":{"verdict":"incomplete","counts":{"pass":0,"expected_gap":0,"fail":0},"total":31},"gaps":[]}
EOF
exit 2
""",
            )
            gate_out = td_path / "gate.json"
            old = dict(os.environ)
            os.environ.pop("CURIE_MOSS_KERNEL_DIR", None)
            os.environ.pop("CURIE_COMPARE_SYSFS", None)
            os.environ["CURIE_ASSURANCE_CYRENE_HW_ORACLE_BIN"] = fake_hw
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
                    rc = gate.main(["--only", "curie-cyrene-hw-oracle", "--out", str(gate_out)])
            finally:
                os.environ.clear()
                os.environ.update(old)
            self.assertEqual(rc, 2)
            rep = json.loads(gate_out.read_text(encoding="utf-8"))
            hw = next(r for r in rep["oracles"] if r["oracle"] == "curie-cyrene-hw-oracle")
            self.assertEqual(hw["verdict"], "skipped:no-moss-kernel")
            self.assertEqual(hw["artifact"]["name"], "cyrene-hw-oracle.json")
            self.assertTrue((td_path / "cyrene-hw-oracle.json").is_file())

    def test_hw_oracle_forwards_env_and_passes_when_complete(self):
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            args_log = td_path / "args.txt"
            fake_hw = _script(
                td_path,
                "fake-hw-ok",
                f"""
echo "$@" > "{args_log}"
out=""
while [ $# -gt 0 ]; do
  if [ "$1" = "--emit-json" ]; then out="$2"; shift 2; else shift; fi
done
mkdir -p "$(dirname "$out")"
cat <<'EOF' > "$out"
{{"schema":"curie-cyrene-hw-oracle/v1","tiers":{{"static_source_matrix":"pass","emulated_qemu_q35":"pass","bare_metal_cyrene":"pass"}},"overall":{{"verdict":"pass","counts":{{"pass":30,"expected_gap":1,"fail":0}},"total":31}},"gaps":[]}}
EOF
exit 0
""",
            )
            gate_out = td_path / "gate.json"
            old = dict(os.environ)
            os.environ["CURIE_ASSURANCE_CYRENE_HW_ORACLE_BIN"] = fake_hw
            os.environ["CURIE_MOSS_KERNEL_DIR"] = "/tmp/moss-src"
            os.environ["CURIE_MOSS_KERNEL_BIN"] = "/tmp/moss-elf"
            os.environ["CURIE_COMPARE_SYSFS"] = "/tmp/fake-sysfs"
            try:
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    rc = gate.main(["--only", "curie-cyrene-hw-oracle", "--out", str(gate_out)])
            finally:
                os.environ.clear()
                os.environ.update(old)
            # Other oracles were skipped via --only, so overall gate is incomplete (exit 2) while hw passed.
            self.assertEqual(rc, 2)
            recorded = args_log.read_text(encoding="utf-8")
            self.assertIn("--check-matrix --moss-kernel /tmp/moss-src", recorded)
            self.assertIn("--qemu-boot-kernel /tmp/moss-elf", recorded)
            self.assertIn("--compare-sysfs /tmp/fake-sysfs", recorded)
            rep = json.loads(gate_out.read_text(encoding="utf-8"))
            hw = next(r for r in rep["oracles"] if r["oracle"] == "curie-cyrene-hw-oracle")
            self.assertEqual(hw["verdict"], "pass")
            self.assertEqual(hw["artifact"]["tiers"]["bare_metal_cyrene"], "pass")

    def test_hw_oracle_failure_fails_gate(self):
        with tempfile.TemporaryDirectory() as td:
            fake_hw = _script(Path(td), "fake-hw-fail", "exit 1")
            rep = self.run_gate(
                [next(o for o in gate.ORACLES if o.name == "curie-cyrene-hw-oracle")],
                {"curie-cyrene-hw-oracle": fake_hw},
            )
            self.assertEqual(rep["oracles"][0]["verdict"], "fail")
            self.assertEqual(rep["overall"]["verdict"], "fail")


if __name__ == "__main__":
    unittest.main()
