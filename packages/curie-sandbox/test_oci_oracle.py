"""Unit tests for `.#curie-oci-oracle` (DAB-605 / M8.7f)."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import curie_oci_oracle as oci  # noqa: E402


def _run_cli(argv: list[str]) -> tuple[int, dict]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = oci.main(argv)
    return rc, json.loads(buf.getvalue())


class OciOracleTest(unittest.TestCase):
    def test_plan_emits_all_four_checks_and_exits_incomplete(self) -> None:
        rc, report = _run_cli(["plan"])
        self.assertEqual(rc, oci.EXIT_INCOMPLETE)
        self.assertEqual(report["schema"], oci.SCHEMA)
        self.assertEqual(report["oci_spec_version"], "1.2.0")
        self.assertTrue(report["accounting_ok"])
        self.assertTrue(report["ephemeral_only"])
        self.assertEqual(report["inventory"]["check_count"], 4)
        self.assertEqual(report["summary"], {"pass": 0, "fail": 0, "skipped": 0, "planned": 4, "total": 4})
        self.assertEqual(report["overall"]["verdict"], "incomplete")

    def test_self_test_passes_all_cases(self) -> None:
        rc, res = _run_cli(["self-test"])
        self.assertEqual(rc, oci.EXIT_PASS)
        self.assertEqual(res["failed"], 0)
        self.assertGreaterEqual(res["passed"], 12)

    def test_validate_accounting_fails_closed_on_missing_overall_and_bad_skip(self) -> None:
        _, report = _run_cli(["plan"])
        bad = json.loads(json.dumps(report))
        del bad["overall"]
        bad["checks"]["am_i_isolated_hook"]["status"] = "skipped"
        bad["ephemeral_only"] = False
        errors = oci.validate_accounting(bad)
        self.assertTrue(any("overall must be a dict" in e for e in errors))
        self.assertTrue(any("must include a reason" in e for e in errors))
        self.assertTrue(any("ephemeral_only" in e for e in errors))

    def test_ephemeral_workspace_guard_rejects_protected_paths(self) -> None:
        for protected in ("/", "/boot", "/var/lib/sbctl", "/etc/secureboot", "/efi", "/sys/firmware/efi/efivars", "/dev/mem"):
            with self.assertRaises(ValueError):
                oci.validate_ephemeral_workspace(Path(protected))

    def test_run_fails_closed_on_protected_workspace(self) -> None:
        rc, report = _run_cli(["run", "--workspace", "/boot"])
        self.assertEqual(rc, oci.EXIT_FAIL)
        self.assertEqual(report["overall"]["verdict"], "fail")
        self.assertEqual(report["summary"]["fail"], 4)

    def test_validate_spec_and_cdi_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            spec_path = d / "spec.json"
            cdi_path = d / "cdi.json"
            spec_path.write_text(
                json.dumps(
                    {
                        "ociVersion": "1.2.0",
                        "id": "demo-01",
                        "tier": "elysian-microvm",
                        "rootless": True,
                        "uidMappings": [{"containerID": 0, "hostID": 100000, "size": 65536}],
                        "env": ["LANG=C.UTF-8"],
                        "mounts": [{"source": str(d / "rootfs"), "destination": "/"}],
                    }
                ),
                encoding="utf-8",
            )
            cdi_path.write_text(
                json.dumps(
                    {
                        "cdiVersion": "0.6.0",
                        "kind": "elysia.io/gpu",
                        "devices": [{"name": "dri0", "containerEdits": {"deviceNodes": [{"path": "/dev/dri/renderD128"}]}}],
                    }
                ),
                encoding="utf-8",
            )
            rc, payload = _run_cli(["validate-spec", "--spec", str(spec_path), "--cdi", str(cdi_path)])
            self.assertEqual(rc, oci.EXIT_PASS)
            self.assertTrue(payload["valid"])

            # Bad CDI path (/dev/nvme0n1) fails closed.
            cdi_path.write_text(
                json.dumps(
                    {
                        "cdiVersion": "0.6.0",
                        "kind": "elysia.io/gpu",
                        "devices": [{"name": "bad0", "containerEdits": {"deviceNodes": [{"path": "/dev/nvme0n1"}]}}],
                    }
                ),
                encoding="utf-8",
            )
            rc_bad, bad_payload = _run_cli(["validate-spec", "--spec", str(spec_path), "--cdi", str(cdi_path)])
            self.assertEqual(rc_bad, oci.EXIT_FAIL)
            self.assertFalse(bad_payload["valid"])

    def test_run_with_mock_am_i_isolated_and_lease_report(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            hook = d / "am-i-isolated"
            hook.write_text('#!/bin/sh\necho \'{"verdict":"pass","isolated":true}\'\n', encoding="utf-8")
            hook.chmod(hook.stat().st_mode | stat.S_IXUSR)

            lease = d / "lease.json"
            lease.write_text(
                json.dumps(
                    {
                        "acquired_leases": 3,
                        "released_leases": 3,
                        "lingering_leases": 0,
                        "lingering_mounts": 0,
                        "lingering_clones": 0,
                        "lingering_gpu_attachments": 0,
                    }
                ),
                encoding="utf-8",
            )
            rc, report = _run_cli(["run", "--am-i-isolated-bin", str(hook), "--lease-report", str(lease)])
            self.assertEqual(rc, oci.EXIT_INCOMPLETE)
            self.assertTrue(report["accounting_ok"])
            self.assertEqual(report["checks"]["am_i_isolated_hook"]["status"], "pass")
            self.assertEqual(report["checks"]["zfs_lease_zero_leak_teardown"]["status"], "pass")
            self.assertTrue(report["checks"]["rootless_oci_lifecycle"]["status"].startswith("skipped:"))
            self.assertTrue(report["checks"]["gpu_dmabuf_cdi_contract"]["status"].startswith("skipped:"))

    def test_am_i_isolated_rejects_malformed_json_and_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "am-i-isolated"
            bad.write_text("#!/bin/sh\necho 'not-json'\n", encoding="utf-8")
            bad.chmod(bad.stat().st_mode | stat.S_IXUSR)
            res = oci.run_am_i_isolated_hook(str(bad))
            self.assertEqual(res["status"], "fail")

            res_missing = oci.run_am_i_isolated_hook(None)
            self.assertEqual(res_missing["status"], "skipped:no-am-i-isolated-bin")

    def test_run_without_tools_reports_honest_skips(self) -> None:
        rc, report = _run_cli(["run", "--am-i-isolated-bin", os.path.join("/nonexistent", "am-i-isolated")])
        self.assertEqual(rc, oci.EXIT_INCOMPLETE)
        self.assertTrue(report["accounting_ok"])
        self.assertEqual(report["summary"]["pass"], 0)
        self.assertEqual(report["summary"]["skipped"], 4)


if __name__ == "__main__":
    unittest.main()
