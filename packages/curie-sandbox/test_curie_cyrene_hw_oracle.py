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


def _write_synthetic_moss(root: Path) -> None:
    """Writes minimal synthetic source files covering every matrix entry."""
    for entry in oracle.CYRENE_HARDWARE_MATRIX:
        for rel in entry.source_files:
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

    def test_check_matrix_passes_31_of_31_with_strict_gaps_and_honest_tiers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "moss"
            out = Path(td) / "cyrene-hw-oracle.json"
            _write_synthetic_moss(root)

            rc = oracle.main(
                [
                    "--check-matrix",
                    "--moss-kernel",
                    str(root),
                    "--strict-gaps",
                    "--emit-json",
                    str(out),
                    "--quiet",
                ]
            )
            self.assertEqual(rc, oracle.EXIT_PASS)

            payload = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema"], oracle.SCHEMA)
            self.assertEqual(payload["tiers"]["static_source_matrix"], "pass")
            self.assertEqual(payload["tiers"]["emulated_qemu_q35"], "skipped:not-requested")
            self.assertEqual(payload["tiers"]["bare_metal_cyrene"], "unverified")
            self.assertEqual(payload["overall"]["verdict"], "pass")
            self.assertEqual(payload["overall"]["counts"], {"pass": 31, "expected_gap": 0, "fail": 0})
            self.assertEqual(payload["gaps"], [])

    def test_any_source_file_accepts_extracted_or_facade_and_fails_when_both_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "moss"
            _write_synthetic_moss(root)
            extracted = root / "crates/libkernel-pci/src/switch.rs"
            facade = root / "src/drivers/pci/switch.rs"
            extracted_text = extracted.read_text(encoding="utf-8")

            # Legacy path only (pre-extraction).
            extracted.unlink()
            self.assertEqual(oracle.check_matrix(root)["verdict"], "pass")

            # Extracted path only (post-extraction).
            extracted.write_text(extracted_text, encoding="utf-8")
            facade.unlink()
            self.assertEqual(oracle.check_matrix(root)["verdict"], "pass")

            # Neither path -> fails closed.
            extracted.unlink()
            res = oracle.check_matrix(root)
            self.assertEqual(res["verdict"], "fail")
            failed_ids = {d["id"] for d in res["devices"] if d["status"] == "fail"}
            self.assertEqual(
                failed_ids,
                {"promontory21-upstream", "promontory21-downstream", "asm4242-upstream", "asm4242-downstream"},
            )

    def test_missing_radeon_610m_igpu_now_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "moss"
            _write_synthetic_moss(root)
            (root / "crates/libkernel-pci/src/amd.rs").unlink()
            self.assertEqual(
                oracle.main(["--check-matrix", "--moss-kernel", str(root), "--quiet"]),
                oracle.EXIT_FAIL,
            )

    def test_missing_required_vid_pid_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "moss"
            _write_synthetic_moss(root)
            for rel in ("crates/libkernel-rtl8126/src/lib.rs", "src/net/rtl8126.rs"):
                rtl = root / rel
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
            self.assertEqual(
                oracle.main(["--compare-sysfs", "/nonexistent/sysfs-path"]),
                oracle.EXIT_FAIL,
            )
            self.assertEqual(oracle.main(["--list"]), oracle.EXIT_PASS)
        listed = json.loads(buf_out.getvalue())
        self.assertEqual(listed["schema"], oracle.SCHEMA)
        self.assertEqual(listed["total"], len(oracle.CYRENE_HARDWARE_MATRIX))


def _write_synthetic_sysfs(root: Path, *, omit_id: str | None = None, unbind_id: str | None = None) -> None:
    """Writes a minimal synthetic sysfs tree covering every matrix entry."""
    pci_root = root / "bus" / "pci" / "devices"
    usb_root = root / "bus" / "usb" / "devices"
    acpi_root = root / "bus" / "acpi" / "devices"
    drivers_root = root / "drivers"
    for d in (pci_root, usb_root, acpi_root, drivers_root):
        d.mkdir(parents=True, exist_ok=True)

    def _bind(dev_dir: Path, drv_name: str) -> None:
        drv_dir = drivers_root / drv_name
        drv_dir.mkdir(parents=True, exist_ok=True)
        (dev_dir / "driver").symlink_to(drv_dir)

    pci_seq = 0
    usb_seq = 0
    for entry in oracle.CYRENE_HARDWARE_MATRIX:
        if entry.id == omit_id:
            continue
        for inst in range(entry.expected_instances):
            bind_driver = not (entry.id == unbind_id and inst == 0)
            if entry.bus == "pcie":
                vid, did = entry.device_id.split(":", 1)
                dev = pci_root / f"0000:00:{pci_seq:02x}.{inst}"
                pci_seq += 1
                dev.mkdir(parents=True, exist_ok=True)
                (dev / "vendor").write_text(f"0x{vid}\n", encoding="utf-8")
                (dev / "device").write_text(f"0x{did}\n", encoding="utf-8")
                (dev / "class").write_text("0x020000\n", encoding="utf-8")
                if bind_driver:
                    _bind(dev, "mock_pci")
            elif entry.bus == "pcie-class":
                cls_hi, cls_lo = entry.device_id.split(":", 1)
                dev = pci_root / f"0000:05:{pci_seq:02x}.{inst}"
                pci_seq += 1
                dev.mkdir(parents=True, exist_ok=True)
                (dev / "vendor").write_text("0x144d\n", encoding="utf-8")
                (dev / "device").write_text("0xa80d\n", encoding="utf-8")
                (dev / "class").write_text(f"0x{cls_hi}{cls_lo}\n", encoding="utf-8")
                if bind_driver:
                    _bind(dev, "nvme")
            elif entry.bus == "usb":
                vid, pid = entry.device_id.split(":", 1)
                usb_seq += 1
                dev_name = f"1-{usb_seq}"
                dev = usb_root / dev_name
                dev.mkdir(parents=True, exist_ok=True)
                (dev / "idVendor").write_text(f"{vid}\n", encoding="utf-8")
                (dev / "idProduct").write_text(f"{pid}\n", encoding="utf-8")
                iface = usb_root / f"{dev_name}:1.0"
                iface.mkdir(parents=True, exist_ok=True)
                if bind_driver:
                    _bind(iface, "mock_usb")
            elif entry.bus == "acpi":
                dev = acpi_root / f"{entry.device_id}:00"
                dev.mkdir(parents=True, exist_ok=True)
                (dev / "hid").write_text(f"{entry.device_id}\n", encoding="utf-8")
                phys = root / "platform" / f"{entry.device_id}:00"
                phys.mkdir(parents=True, exist_ok=True)
                (dev / "physical_node").symlink_to(phys)
                if bind_driver:
                    _bind(phys, "tpm_crb_acpi")


class CyreneHwOracleSysfsTest(unittest.TestCase):
    def test_compare_sysfs_full_cyrene_passes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sysfs = Path(td) / "sys"
            out = Path(td) / "report.json"
            _write_synthetic_sysfs(sysfs)
            rc = oracle.main(
                ["--compare-sysfs", str(sysfs), "--emit-json", str(out), "--quiet"]
            )
            self.assertEqual(rc, oracle.EXIT_PASS)
            payload = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(payload["tiers"]["bare_metal_cyrene"], "pass")
            self.assertEqual(payload["tiers"]["static_source_matrix"], "skipped:not-requested")
            self.assertEqual(payload["sysfs_inventory"]["counts"], {"pass": len(oracle.CYRENE_HARDWARE_MATRIX), "fail": 0})
            nvme = next(d for d in payload["sysfs_inventory"]["devices"] if d["id"] == "nvme-storage-4x")
            self.assertEqual(nvme["matched_instances"], 4)
            self.assertEqual(nvme["drivers"], ["nvme"])
            ftpm = next(d for d in payload["sysfs_inventory"]["devices"] if d["id"] == "ftpm-crb")
            self.assertEqual(ftpm["drivers"], ["tpm_crb_acpi"])

    def test_compare_sysfs_missing_device_and_acpi_fail_closed(self) -> None:
        for omit in ("mt7925-wifi", "ftpm-crb"):
            with tempfile.TemporaryDirectory() as td:
                sysfs = Path(td) / "sys"
                _write_synthetic_sysfs(sysfs, omit_id=omit)
                res = oracle.compare_sysfs(sysfs)
                self.assertEqual(res["verdict"], "fail")
                failed = [d for d in res["devices"] if d["status"] == "fail"]
                self.assertEqual([d["id"] for d in failed], [omit])

    def test_compare_sysfs_unbound_driver_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sysfs = Path(td) / "sys"
            _write_synthetic_sysfs(sysfs, unbind_id="rtl8126-5gbe")
            res = oracle.compare_sysfs(sysfs)
            self.assertEqual(res["verdict"], "fail")
            failed = [d for d in res["devices"] if d["status"] == "fail"]
            self.assertEqual([d["id"] for d in failed], ["rtl8126-5gbe"])
            self.assertEqual(len(failed[0]["unbound_slots"]), 1)
            self.assertIn("unbound driver", failed[0]["reason"])


class CyreneHwOracleQemuBootTest(unittest.TestCase):
    SAMPLE_SERIAL_OK = "\n".join(
        [
            "pcie: 0000:01:00.0 1b36:0010 class=01.08.02 msi=Some(80) msix=Some(96) pcie=Some(64)",
            "pcie: 0000:02:00.0 1b36:000d class=0c.03.30 msi=None msix=Some(80) pcie=Some(64)",
            "pcie: 0000:04:00.0 8086:293e class=04.03.00 msi=Some(80) msix=None pcie=None",
            'nvme: attached nvme0n1 at 01:00.0 "QEMU NVMe Ctrl" nsid=1 lbas=131072 (64 MiB, lba_size=512)',
            "MOSS_NVME_GPU_SMOKE_PASS",
        ]
    )

    def test_build_qemu_boot_cmd_includes_cyrene_q35_devices(self) -> None:
        cmd = oracle.build_qemu_boot_cmd(
            "qemu-system-x86_64",
            Path("/tmp/moss"),
            Path("/tmp/nvme.img"),
            tpm_sock=Path("/tmp/swtpm.sock"),
            use_kvm=True,
        )
        self.assertIn("q35", cmd)
        self.assertIn("-enable-kvm", cmd)
        joined = " ".join(cmd)
        for token in (
            "pcie-root-port,id=rp0",
            "nvme,drive=nvme0",
            "qemu-xhci,id=xhci",
            "usb-kbd,bus=xhci.0",
            "virtio-gpu-pci",
            "ich9-intel-hda",
            "tpm-crb,tpmdev=tpm0",
        ):
            self.assertIn(token, joined)

    def test_parse_qemu_boot_markers_pass_and_missing(self) -> None:
        ok = oracle.parse_qemu_boot_markers(self.SAMPLE_SERIAL_OK)
        self.assertEqual(ok["missing_markers"], [])
        self.assertTrue(all(ok["markers"].values()))

        no_nvme = "\n".join(l for l in self.SAMPLE_SERIAL_OK.splitlines() if "nvme:" not in l)
        bad_nvme = oracle.parse_qemu_boot_markers(no_nvme)
        self.assertEqual(bad_nvme["missing_markers"], ["nvme"])

        no_pcie = "MOSS_NVME_GPU_SMOKE_PASS\n"
        bad_pcie = oracle.parse_qemu_boot_markers(no_pcie)
        self.assertEqual(set(bad_pcie["missing_markers"]), {"pcie", "nvme", "xhci", "hda"})

    def test_probe_qemu_q35_boot_missing_kernel_and_missing_qemu(self) -> None:
        missing_k = oracle.probe_qemu_q35_boot(Path("/nonexistent/moss-kernel"))
        self.assertEqual(missing_k["status"], "fail")
        self.assertIn("does not exist", missing_k["error"])

        with tempfile.TemporaryDirectory() as td:
            k = Path(td) / "moss"
            k.write_bytes(b"ELF")
            with mock.patch("shutil.which", return_value=None):
                skipped = oracle.probe_qemu_q35_boot(k)
            self.assertEqual(skipped["status"], "skipped:no-qemu")
            rep = oracle.build_report(
                matrix_result=None,
                qemu_result=None,
                qemu_boot_result=skipped,
                strict_gaps=False,
            )
            self.assertEqual(rep["tiers"]["emulated_qemu_q35_boot"], "skipped:no-qemu")
            self.assertEqual(rep["overall"]["verdict"], "incomplete")

    def test_probe_qemu_q35_boot_pass_and_timeout_fail_closed(self) -> None:
        class FakeProc:
            def __init__(self, stdout_fh, payload: bytes, hang: bool = False):
                self._hang = hang
                self._done = False
                self.returncode = None
                if payload:
                    stdout_fh.write(payload)
                    stdout_fh.flush()

            def poll(self):
                if self._hang and self.returncode is None:
                    return None
                if not self._done:
                    self._done = True
                    return None
                if self.returncode is None:
                    self.returncode = 0
                return self.returncode

            def terminate(self):
                self.returncode = -15

            def kill(self):
                self.returncode = -9

            def wait(self, timeout=None):
                return self.returncode

        with tempfile.TemporaryDirectory() as td:
            k = Path(td) / "moss"
            k.write_bytes(b"ELF")
            ok_res = oracle.probe_qemu_q35_boot(
                k,
                qemu_bin="/usr/bin/qemu-system-x86_64",
                timeout=5.0,
                use_kvm=False,
                popen=lambda _cmd, stdout, **_kw: FakeProc(stdout, self.SAMPLE_SERIAL_OK.encode("utf-8")),
            )
            self.assertEqual(ok_res["status"], "pass")
            self.assertEqual(ok_res["missing_markers"], [])
            rep = oracle.build_report(
                matrix_result=None,
                qemu_result=None,
                qemu_boot_result=ok_res,
                strict_gaps=False,
            )
            self.assertEqual(rep["schema"], oracle.SCHEMA)
            self.assertEqual(rep["tiers"]["emulated_qemu_q35_boot"], "pass")
            self.assertEqual(rep["overall"]["verdict"], "pass")
            self.assertIn("qemu_q35_boot", rep)

            to_res = oracle.probe_qemu_q35_boot(
                k,
                qemu_bin="/usr/bin/qemu-system-x86_64",
                timeout=0.3,
                use_kvm=False,
                popen=lambda _cmd, stdout, **_kw: FakeProc(stdout, b"booting...\n", hang=True),
            )
            self.assertEqual(to_res["status"], "fail")
            self.assertTrue(to_res["timed_out"])
            self.assertIn("kernel_boot", to_res["missing_markers"])


if __name__ == "__main__":
    unittest.main()
