"""Unit tests for curie_eac_oracle.py."""

from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import curie_eac_oracle as oracle  # noqa: E402


class TestCurieEacOracle(unittest.TestCase):
    def test_inventory_and_pcr_mask(self) -> None:
        inv = oracle.cmd_inventory()
        self.assertEqual(inv["schema"], "curie-eac-oracle/v1")
        self.assertEqual(inv["inventory"]["gate_count"], 6)
        self.assertEqual(inv["inventory"]["required_pcr_mask"], 0x4895)

    def test_self_test_passes_all_six_gates(self) -> None:
        res = oracle.cmd_self_test()
        self.assertTrue(res["accounting_ok"])
        self.assertEqual(res["overall"]["verdict"], "pass")
        self.assertEqual(res["summary"]["pass"], 6)
        self.assertEqual(res["scope"], "reference-model-only")

    def test_plan_reports_honest_incomplete_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = pathlib.Path(td) / "eac.json"
            rc = oracle.main(["plan", "--out", str(out), "--quiet"])
            self.assertEqual(rc, oracle.SCAFFOLD_EXIT)
            data = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(data["schema"], "curie-eac-oracle/v1")
            self.assertTrue(data["accounting_ok"])
            self.assertEqual(data["overall"]["verdict"], "incomplete")
            self.assertEqual(data["summary"]["skipped"], 6)

    def test_validate_cmdline_fail_closed(self) -> None:
        good = oracle.validate_cmdline(
            "root=zfs:rpool lockdown=integrity module.sig_enforce=1 "
            "kexec_load_disabled=1 iommu.passthrough=0"
        )
        self.assertTrue(good["ok"])
        for bad in (
            "module.sig_enforce=1 kexec_load_disabled=1 iommu.passthrough=0",
            "lockdown=none module.sig_enforce=1 kexec_load_disabled=1 iommu.passthrough=0",
            "lockdown=integrity module.sig_enforce=0 kexec_load_disabled=1 iommu.passthrough=0",
            "lockdown=integrity module.sig_enforce=1 kexec_load_disabled=0 iommu.passthrough=0",
            "lockdown=integrity module.sig_enforce=1 kexec_load_disabled=1 iommu.passthrough=1",
            "lockdown=integrity module.sig_enforce=1 kexec_load_disabled=1 iommu.passthrough=0 iommu=pt",
            "lockdown=integrity lockdown=confidentiality module.sig_enforce=1 kexec_load_disabled=1 iommu.passthrough=0",
            "lockdown=integrity module.sig_enforce=1 kexec_load_disabled=1 iommu.passthrough=0 debugfs=on",
            "lockdown=integrity module.sig_enforce kexec_load_disabled=1 iommu.passthrough=0",
        ):
            self.assertFalse(oracle.validate_cmdline(bad)["ok"], bad)

    def test_run_guest_backends_skip_honestly(self) -> None:
        for backend in ("firecracker", "qemu"):
            res = oracle.cmd_run(backend)
            self.assertTrue(res["accounting_ok"])
            self.assertEqual(res["overall"]["verdict"], "incomplete")
            self.assertEqual(res["summary"]["skipped"], 6)


if __name__ == "__main__":
    unittest.main()
