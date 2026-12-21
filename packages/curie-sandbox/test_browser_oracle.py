#!/usr/bin/env python3
"""Unit tests for `.#curie-browser-oracle` (`DAB-273`, `DAB-268`, `DAB-253`)."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import curie_browser_oracle as oracle


RATCHET_PATH = Path(__file__).with_name("browser-oracle-ratchet.json")


def _make_probe_report(
    *,
    stage: int = 2,
    no_sandbox: bool = False,
    stage2_exemptions: int = 0,
    overrides: dict[str, str] | None = None,
) -> dict:
    ov = overrides or {}
    cases = []
    for name, s1_mand, s2_mand in oracle.SANDBOX_CASES:
        status = ov.get(name, "pass")
        cases.append(
            {
                "name": name,
                "status": status,
                "mandatory": s2_mand if stage == 2 else s1_mand,
                "errno": 38 if status == "skip" else (1 if status == "fail" else 0),
                "signal": 0,
                "detail": f"mock {status}",
            }
        )
    return {
        "schema": oracle.PROBE_SCHEMA,
        "stage": stage,
        "no_sandbox_requested": no_sandbox,
        "stage2_exemptions": stage2_exemptions,
        "target_kernel": {"sysname": "Linux", "release": "7.3", "machine": "x86_64"},
        "cases": cases,
        "passed": sum(1 for c in cases if c["status"] == "pass"),
        "skipped": sum(1 for c in cases if c["status"] == "skip"),
        "failed": sum(1 for c in cases if c["status"] == "fail"),
        "mandatory_failures": 0,
        "total": len(cases),
        "verdict": "pass",
    }


def _run_cli(argv: list[str]) -> tuple[int, dict]:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = oracle.main(argv)
    return rc, json.loads(buf.getvalue())


class BrowserOraclePolicyTests(unittest.TestCase):
    def test_ratchet_loads_and_forbids_stage2_exemptions(self):
        ratchet = oracle.load_ratchet(RATCHET_PATH)
        self.assertEqual(ratchet["suite"], "browser-electron-sandbox")
        self.assertEqual(ratchet["stage2_exemptions_allowed"], 0)
        self.assertEqual(ratchet["total"], len(oracle.SANDBOX_CASE_NAMES) + len(oracle.BROWSERS) * len(oracle.BROWSER_CHECKS))

    def test_ratchet_rejects_exemptions_or_bad_counts(self):
        bad = json.loads(RATCHET_PATH.read_text(encoding="utf-8"))
        bad["stage2_exemptions_allowed"] = 1
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bad.json"
            p.write_text(json.dumps(bad), encoding="utf-8")
            with self.assertRaises(ValueError):
                oracle.load_ratchet(p)

        bad_count = json.loads(RATCHET_PATH.read_text(encoding="utf-8"))
        bad_count["passed"] = 999
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bad_count.json"
            p.write_text(json.dumps(bad_count), encoding="utf-8")
            with self.assertRaises(ValueError):
                oracle.load_ratchet(p)

    def test_stage1_allows_optional_skip_but_stage2_forbids_it(self):
        optional_skip = _make_probe_report(
            stage=1,
            overrides={"landlock_monotonic_restrict": "skip", "mseal_immutable_mapping": "skip"},
        )
        self.assertEqual(oracle.evaluate_probe_report(optional_skip, stage=1), [])

        stage2_skip = _make_probe_report(stage=2, overrides={"landlock_monotonic_restrict": "skip"})
        errs = oracle.evaluate_probe_report(stage2_skip, stage=2)
        self.assertTrue(any("landlock_monotonic_restrict" in e for e in errs))

    def test_stage1_fails_on_mandatory_skip_or_any_failure(self):
        s1_mand_skip = _make_probe_report(stage=1, overrides={"seccomp_bpf_tsync_sigsys_broker": "skip"})
        errs = oracle.evaluate_probe_report(s1_mand_skip, stage=1)
        self.assertTrue(any("seccomp_bpf_tsync_sigsys_broker" in e for e in errs))

        s1_opt_fail = _make_probe_report(stage=1, overrides={"mseal_immutable_mapping": "fail"})
        errs = oracle.evaluate_probe_report(s1_opt_fail, stage=1)
        self.assertTrue(any("mseal_immutable_mapping" in e for e in errs))

    def test_stage2_rejects_no_sandbox_flag_and_report_exemption(self):
        self.assertTrue(oracle.validate_no_sandbox_policy(["--no-sandbox"], stage=2))
        self.assertTrue(oracle.validate_no_sandbox_policy(["--disable-seccomp-filter-sandbox"], stage=2))
        self.assertEqual(oracle.validate_no_sandbox_policy(["--no-sandbox"], stage=1), [])

        bad_report = _make_probe_report(stage=2, no_sandbox=True, stage2_exemptions=1)
        errs = oracle.evaluate_probe_report(bad_report, stage=2)
        self.assertGreaterEqual(len(errs), 2)

        rc, payload = _run_cli(["--dry-run", "--stage", "2", "--no-sandbox", "--ratchet", str(RATCHET_PATH)])
        self.assertEqual(rc, oracle.EXIT_FAIL)
        self.assertEqual(payload["overall"]["verdict"], "fail")
        self.assertEqual(payload["stage2_exemptions"], 1)

    def test_ratchet_detects_regressions_and_improvements(self):
        ratchet = oracle.load_ratchet(RATCHET_PATH)
        observed = dict(ratchet["cases"])
        self.assertTrue(oracle.compare_with_ratchet(observed, ratchet)["ok"])

        regressed = dict(observed)
        regressed["sandbox:mseal_immutable_mapping"] = "skip"
        res = oracle.compare_with_ratchet(regressed, ratchet)
        self.assertFalse(res["ok"])
        self.assertTrue(any("mseal_immutable_mapping" in r for r in res["regressions"]))

        improved = dict(observed)
        improved["browser:chromium:dom_css_non_blank"] = "pass"
        res = oracle.compare_with_ratchet(improved, ratchet)
        self.assertTrue(res["ok"])
        self.assertIn("browser:chromium:dom_css_non_blank", res["improvements"])


class BrowserOracleRuntimeTests(unittest.TestCase):
    def test_parse_probe_json_handles_crlf_and_last_marker(self):
        raw = (
            "boot noise\r\n"
            f'{oracle.JSON_PREFIX}{{"schema":"curie-browser-probe/v1","stage":1}}\r\n'
            f'{oracle.JSON_PREFIX}{{"schema":"curie-browser-probe/v1","stage":2}}\r\n'
        )
        parsed = oracle.parse_probe_json(raw)
        assert parsed is not None
        self.assertEqual(parsed["stage"], 2)
        self.assertIsNone(oracle.parse_probe_json("no marker here"))

    def test_dry_run_schema_compatible_with_assurance_gate(self):
        with tempfile.TemporaryDirectory() as td:
            out_path = Path(td) / "browser-oracle.json"
            rc, payload = _run_cli(["--dry-run", "--ratchet", str(RATCHET_PATH), "--out", str(out_path)])
            self.assertEqual(rc, oracle.EXIT_INCOMPLETE)
            self.assertTrue(out_path.is_file())
        for key in ("schema", "tiers", "overall", "gaps", "sandbox_probe", "browsers", "ratchet"):
            self.assertIn(key, payload)
        self.assertEqual(payload["schema"], oracle.SCHEMA)
        self.assertEqual(payload["overall"]["verdict"], "incomplete")
        self.assertEqual(payload["stage2_exemptions"], 0)

    def test_honest_skip_when_binaries_and_kvm_absent(self):
        empty_caps = {
            "kvm": False,
            "firecracker_runner": None,
            "compositor": None,
            "weston": None,
            "cage": None,
            "chromium": None,
            "firefox": None,
            "electron": None,
            "wl_copy": None,
            "wl_paste": None,
            "wtype": None,
            "lavapipe_icd": None,
            "wayland_display": None,
        }
        with mock.patch.object(oracle, "probe_host_capabilities", return_value=empty_caps):
            rc, payload = _run_cli(["--linux-oracle", "--live-browsers", "--ratchet", str(RATCHET_PATH)])
        self.assertEqual(rc, oracle.EXIT_INCOMPLETE)
        self.assertEqual(payload["tiers"]["sandbox_probe"], "skipped:no-kvm")
        for b in oracle.BROWSERS:
            self.assertEqual(payload["browsers"][b]["status"], f"skipped:no-{b}")
            self.assertTrue(all(c["status"] == "skip" for c in payload["browsers"][b]["checks"]))

    def test_browser_metrics_evaluator_and_electron_harness(self):
        good = {
            "dom_css_non_blank": True,
            "js_jit_wasm_oob_trap": True,
            "webgl2_canvas2d_readback": True,
            "canvas2d_ok": True,
            "webgl2_ok": True,
            "main_renderer_ipc": True,
            "clipboard_roundtrip": True,
            "clicks": 1,
            "keys": 1,
        }
        checks = oracle.evaluate_browser_metrics(good, clean_exit_ok=True)
        self.assertTrue(all(c.status == "pass" for c in checks))

        bad = dict(good, dom_css_non_blank=False, clicks=0, keys=0)
        checks = {c.name: c.status for c in oracle.evaluate_browser_metrics(bad, clean_exit_ok=False)}
        self.assertEqual(checks["dom_css_non_blank"], "fail")
        self.assertEqual(checks["synthetic_input"], "fail")
        self.assertEqual(checks["clean_exit"], "fail")

        with tempfile.TemporaryDirectory() as td:
            hdir = oracle.write_electron_harness(Path(td) / "harness")
            for fn in ("package.json", "main.js", "preload.js", "index.html"):
                self.assertTrue((hdir / fn).is_file())
            main_js = (hdir / "main.js").read_text(encoding="utf-8")
            self.assertIn("sandbox: true", main_js)
            self.assertIn("ipcMain.handle", main_js)

    def test_firecracker_rc2_without_json_fails_not_skips(self):
        fake_caps = {
            "kvm": True,
            "firecracker_runner": "/bin/false",
            "compositor": None,
            "weston": None,
            "cage": None,
            "chromium": None,
            "firefox": None,
            "electron": None,
            "wl_copy": None,
            "wl_paste": None,
            "wtype": None,
            "lavapipe_icd": None,
            "wayland_display": None,
        }
        completed = mock.Mock(returncode=2, stdout="", stderr="unrecognized arguments")
        with (
            mock.patch.object(oracle, "probe_host_capabilities", return_value=fake_caps),
            mock.patch.dict("os.environ", {"CURIE_BROWSER_ORACLE_GUEST": "/nonexistent-guest"}),
            mock.patch.object(oracle.subprocess, "run", return_value=completed),
        ):
            rc, payload = _run_cli(["--linux-oracle", "--ratchet", str(RATCHET_PATH)])
        self.assertEqual(rc, oracle.EXIT_FAIL)
        self.assertEqual(payload["tiers"]["sandbox_probe"], "fail")


class BrowserOracleWaylandAndMatrixTests(unittest.TestCase):
    def test_wayland_env_and_compositor_builders(self):
        caps = {
            "lavapipe_icd": "/icd/lvp.json",
            "swiftshader_icd": "/icd/swiftshader.json",
        }
        lvp_env = oracle.build_wayland_env(
            caps,
            renderer="lavapipe",
            wayland_display="wayland-curie-0",
            xdg_runtime_dir="/tmp/rt",
            base_env={},
        )
        self.assertEqual(lvp_env["WAYLAND_DISPLAY"], "wayland-curie-0")
        self.assertEqual(lvp_env["VK_ICD_FILENAMES"], "/icd/lvp.json")
        self.assertEqual(lvp_env["MOZ_ENABLE_WAYLAND"], "1")
        self.assertEqual(lvp_env["ELECTRON_OZONE_PLATFORM_HINT"], "wayland")
        self.assertEqual(lvp_env["LIBGL_ALWAYS_SOFTWARE"], "1")

        sw_env = oracle.build_wayland_env(caps, renderer="swiftshader", base_env={})
        self.assertEqual(sw_env["VK_ICD_FILENAMES"], "/icd/swiftshader.json")

        wcmd = oracle.build_compositor_cmd("/usr/bin/weston", socket_name="wayland-test")
        self.assertIn("--backend=headless-backend.so", wcmd)
        self.assertIn("--socket=wayland-test", wcmd)
        self.assertEqual(oracle.build_compositor_cmd("/usr/bin/cage", socket_name="wayland-test"), ["/usr/bin/cage"])

    def test_parse_bidi_eval_value(self):
        reply = {
            "result": {
                "result": {
                    "type": "object",
                    "value": [
                        ["dom_css_non_blank", {"type": "boolean", "value": True}],
                        ["clicks", {"type": "number", "value": 1}],
                        ["keys", {"type": "number", "value": 1}],
                    ],
                }
            }
        }
        parsed = oracle.parse_bidi_eval_value(reply)
        self.assertTrue(parsed["dom_css_non_blank"])
        self.assertEqual(parsed["clicks"], 1)
        self.assertEqual(oracle.parse_bidi_eval_value({}), {})

    def test_cross_feature_matrix_m79_m86_m67(self):
        mits = {
            "kptr_restrict": "2",
            "unprivileged_bpf_disabled": "1",
            "randomize_va_space": "2",
            "zswap_enabled": "Y",
            "mem_available_kb": 1024000,
            "cpu_flags": {"shstk": True, "ibt": True, "pku": False, "ospke": False},
        }
        good = _make_probe_report(stage=2)
        for c in good["cases"]:
            if c["name"] == "zswap_memory_pressure_safety":
                c["detail"] = "16MiB reclaim cycle clean (zswap=N pressure_mb=16)"
        matrix = oracle.evaluate_cross_feature_matrix(
            good,
            stage=2,
            stage2_exemptions=0,
            host_mitigations=mits,
            pressure_mb=16,
        )
        self.assertEqual(matrix["m79_strict_mitigations"]["status"], "pass")
        self.assertEqual(matrix["m86_hardened_memory_policy"]["status"], "pass")
        self.assertEqual(matrix["m67_zswap_pressure"]["status"], "pass")
        self.assertEqual(matrix["m67_zswap_pressure"]["pressure_mb"], 16)
        self.assertEqual(matrix["m67_zswap_pressure"]["probe_zswap_enabled"], "N")
        self.assertEqual(matrix["m67_zswap_pressure"]["host_zswap_enabled"], "Y")
        self.assertEqual(matrix["m67_zswap_pressure"]["host_telemetry_source"], "host")

        bad = _make_probe_report(stage=2, overrides={"mseal_immutable_mapping": "skip", "zswap_memory_pressure_safety": "fail"})
        bad_matrix = oracle.evaluate_cross_feature_matrix(
            bad,
            stage=2,
            stage2_exemptions=1,
            host_mitigations=mits,
            pressure_mb=16,
        )
        self.assertEqual(bad_matrix["m79_strict_mitigations"]["status"], "fail")
        self.assertEqual(bad_matrix["m86_hardened_memory_policy"]["status"], "fail")
        self.assertEqual(bad_matrix["m67_zswap_pressure"]["status"], "fail")

        skipped_matrix = oracle.evaluate_cross_feature_matrix(
            None,
            stage=2,
            stage2_exemptions=0,
            host_mitigations=mits,
            pressure_mb=8,
        )
        self.assertEqual(skipped_matrix["m79_strict_mitigations"]["status"], "skipped:no-probe-data")

    def test_pressure_mb_bounds_rejected(self):
        rc = oracle.main(["--dry-run", "--pressure-mb", "0", "--ratchet", str(RATCHET_PATH)])
        self.assertEqual(rc, oracle.EXIT_FAIL)
        rc = oracle.main(["--dry-run", "--pressure-mb", "512", "--ratchet", str(RATCHET_PATH)])
        self.assertEqual(rc, oracle.EXIT_FAIL)

    def test_firefox_bidi_honest_skip_without_compositor(self):
        caps = {
            "kvm": False,
            "firecracker_runner": None,
            "compositor": None,
            "weston": None,
            "cage": None,
            "chromium": None,
            "firefox": "/usr/bin/firefox",
            "electron": None,
            "wl_copy": None,
            "wl_paste": None,
            "wtype": None,
            "lavapipe_icd": None,
            "swiftshader_icd": None,
            "wayland_display": None,
        }
        res = oracle.run_browser_matrix(
            caps,
            stage=2,
            browsers=("firefox",),
            extra_args=(),
            timeout=5.0,
            execute_live=True,
        )
        self.assertEqual(res["firefox"]["status"], "skipped:no-wayland-compositor")


if __name__ == "__main__":
    unittest.main()
