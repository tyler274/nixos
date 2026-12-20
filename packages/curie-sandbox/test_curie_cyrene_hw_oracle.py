#!/usr/bin/env python3
"""Unit tests for `curie_cyrene_hw_oracle.py` (DAB-215)."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import curie_cyrene_hw_oracle as oracle


def _write_synthetic_moss(root: Path, *, include_gap_igpu: bool = False) -> None:
    """Writes minimal synthetic source files covering every matrix entry."""
    for entry in oracle.CYRENE_HARDWARE_MATRIX:
        if entry.expected_gap and not include_gap_igpu:
            continue
        targets = entry.source_files if entry.required_in_source else (entry.source_files[0],)
        for rel in targets:
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            existing = target.read_text(encoding="utf-8") if target.exists() else ""
            lines = [existing, f"// {entry.id}"]
            lines.extend(
                f'const T_{i}: &str = "{tok}";' for i, tok in enumerate(entry.required_tokens)
            )
            lines.extend(f"// quirk {q}" for q in entry.required_quirks)
            target.write_text("\n".join(lines) + "\n", encoding="utf-8")


class CyreneHwOracleTest(unittest.TestCase):
    def test_matrix_ids_and_device_ids_are_unique(self) -> None:
        ids = [e.id for e in oracle.CYRENE_HARDWARE_MATRIX]
        dev_ids = [e.device_id for e in oracle.CYRENE_HARDWARE_MATRIX]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(dev_ids), len(set(dev_ids)))
        self.assertGreaterEqual(len(ids), 30)

    def test_check_matrix_passes_with_expected_gap_and_honest_tiers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "moss"
            out = Path(td) / "cyrene-hw-oracle.json"
            _write_synthetic_moss(root)

            rc = oracle.main(
                ["--check-matrix", "--moss-kernel", str(root), "--emit-json", str(out), "--quiet"]
            )
            self.assertEqual(rc, oracle.EXIT_PASS)

            payload = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema"], oracle.SCHEMA)
            self.assertEqual(payload["tiers"]["static_source_matrix"], "pass")
            self.assertEqual(payload["tiers"]["emulated_qemu_q35"], "skipped:not-requested")
            self.assertEqual(payload["tiers"]["bare_metal_cyrene"], "unverified")
            self.assertEqual(payload["overall"]["verdict"], "pass")
            self.assertEqual(payload["overall"]["counts"]["fail"], 0)
            self.assertEqual(payload["overall"]["counts"]["expected_gap"], 1)
            self.assertEqual(payload["gaps"][0]["device_id"], "1002:13c0")

    def test_strict_gaps_fails_until_igpu_driver_present(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "moss"
            _write_synthetic_moss(root, include_gap_igpu=False)
            self.assertEqual(
                oracle.main(["--check-matrix", "--moss-kernel", str(root), "--strict-gaps", "--quiet"]),
                oracle.EXIT_FAIL,
            )

            _write_synthetic_moss(root, include_gap_igpu=True)
            self.assertEqual(
                oracle.main(["--check-matrix", "--moss-kernel", str(root), "--strict-gaps", "--quiet"]),
                oracle.EXIT_PASS,
            )

    def test_missing_required_vid_pid_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "moss"
            _write_synthetic_moss(root)
            rtl = root / "src/net/rtl8126.rs"
            rtl.write_text(rtl.read_text(encoding="utf-8").replace("0x8126", "0x8125"), encoding="utf-8")

            res = oracle.check_matrix(root)
            self.assertEqual(res["verdict"], "fail")
            self.assertEqual(res["counts"]["fail"], 1)
            failed = [d for d in res["devices"] if d["status"] == "fail"]
            self.assertEqual(failed[0]["id"], "rtl8126-5gbe")
            self.assertIn("0x8126", failed[0]["missing_tokens"])

    def test_missing_required_quirk_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "moss"
            _write_synthetic_moss(root)
            quirks = root / "crates/libkernel-usb/src/quirks.rs"
            quirks.write_text(
                quirks.read_text(encoding="utf-8").replace("REQUIRE_IOMMU_DMA_GUARD", "REMOVED"),
                encoding="utf-8",
            )

            res = oracle.check_matrix(root)
            self.assertEqual(res["verdict"], "fail")
            failed_ids = {d["id"] for d in res["devices"] if d["status"] == "fail"}
            self.assertEqual(failed_ids, {"xhci-asm4242", "usb4-asm4242-router"})

    def test_missing_required_source_file_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "moss"
            _write_synthetic_moss(root)
            (root / "crates/libkernel-wireless/src/btmtk.rs").unlink()

            res = oracle.check_matrix(root)
            self.assertEqual(res["verdict"], "fail")
            failed = [d for d in res["devices"] if d["status"] == "fail"]
            self.assertEqual(failed[0]["id"], "mt7925-bt")
            self.assertEqual(failed[0]["missing_files"], ["crates/libkernel-wireless/src/btmtk.rs"])

    def test_qemu_probe_reports_pass_and_missing_models(self) -> None:
        catalog = "\n".join(f'name "{m}", bus PCI' for m in oracle.QEMU_REQUIRED_MODELS)

        def fake_ok(*_args, **_kwargs):
            return subprocess.CompletedProcess([], 0, stdout=catalog, stderr="")

        ok = oracle.probe_qemu_q35_topology(qemu_bin="/usr/bin/qemu-system-x86_64", runner=fake_ok)
        self.assertEqual(ok["status"], "pass")
        self.assertEqual(ok["missing_models"], [])

        def fake_partial(*_args, **_kwargs):
            return subprocess.CompletedProcess([], 0, stdout='name "nvme", bus PCI\n', stderr="")

        bad = oracle.probe_qemu_q35_topology(qemu_bin="/usr/bin/qemu-system-x86_64", runner=fake_partial)
        self.assertEqual(bad["status"], "fail")
        self.assertIn("qemu-xhci", bad["missing_models"])

    def test_qemu_probe_missing_binary_reports_skipped(self) -> None:
        with mock.patch("shutil.which", return_value=None):
            res = oracle.probe_qemu_q35_topology()
        self.assertEqual(res["status"], "skipped:no-qemu")
        report = oracle.build_report(matrix_result=None, qemu_result=res, strict_gaps=False)
        self.assertEqual(report["overall"]["verdict"], "incomplete")
        self.assertEqual(oracle.exit_code_for_verdict(report["overall"]["verdict"]), oracle.EXIT_INCOMPLETE)

    def test_cli_error_handling_and_list(self) -> None:
        buf_out, buf_err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
            self.assertEqual(oracle.main([]), oracle.EXIT_FAIL)
            self.assertEqual(oracle.main(["--check-matrix"]), oracle.EXIT_FAIL)
            self.assertEqual(
                oracle.main(["--check-matrix", "--moss-kernel", "/nonexistent/moss-path"]),
                oracle.EXIT_FAIL,
            )
            self.assertEqual(oracle.main(["--list"]), oracle.EXIT_PASS)
        listed = json.loads(buf_out.getvalue())
        self.assertEqual(listed["schema"], oracle.SCHEMA)
        self.assertEqual(listed["total"], len(oracle.CYRENE_HARDWARE_MATRIX))


if __name__ == "__main__":
    unittest.main()
