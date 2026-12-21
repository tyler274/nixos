#!/usr/bin/env python3
"""Unit tests for `curie_nested_virt_oracle` (`.#curie-nested-virt-oracle`, DAB-612)."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import curie_nested_virt_oracle as nvirt  # noqa: E402


VALID_PASS_SERIAL = (
    "booting L1...\n"
    "KVM_NESTED_VMM_PASS\n"
    'CURIE_NVIRT_JSON={"l1_svm_vmx_ok":true,"hv_heartbeat_ok":true,'
    '"hv_heartbeat_count":4,"hv_timesync_skew_ms":12,'
    '"clipboard_default_deny":true,"clipboard_roundtrip_ok":true,'
    '"clipboard_oversize_rejected":true}\n'
)


class NestedVirtOracleTests(unittest.TestCase):
    def test_plan_contains_all_five_stages(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = nvirt.main(["plan"])
        self.assertEqual(rc, nvirt.EXIT_PASS)
        doc = json.loads(buf.getvalue())
        self.assertEqual(doc["schema"], nvirt.SCHEMA)
        self.assertEqual([s["id"] for s in doc["stages"]], list(nvirt.STAGE_IDS))
        self.assertEqual(len(doc["stages"]), 5)

    def test_probe_host_ready_and_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kvm = Path(tmp) / "kvm"
            kvm.write_text("", encoding="utf-8")
            amd = Path(tmp) / "amd_nested"
            intel = Path(tmp) / "intel_nested"
            amd.write_text("1\n", encoding="utf-8")
            intel.write_text("0\n", encoding="utf-8")

            ready = nvirt.probe_host(
                kvm_path=str(kvm),
                qemu_bin="/usr/bin/qemu-system-x86_64",
                nested_paths=(("amd", str(amd)), ("intel", str(intel))),
            )
            self.assertTrue(ready["ready"])
            self.assertEqual(ready["missing"], [])

            amd.write_text("0\n", encoding="utf-8")
            not_ready = nvirt.probe_host(
                kvm_path=str(kvm),
                qemu_bin=None,
                nested_paths=(("amd", str(amd)), ("intel", str(intel))),
            )
            self.assertFalse(not_ready["ready"])
            self.assertIn("qemu-system-x86_64", not_ready["missing"])
            self.assertIn("kvm_nested=1", not_ready["missing"])

    def test_render_cmd_sets_svm_vmx_and_nested_cmdline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            k = str(Path(tmp) / "vmlinuz")
            i = str(Path(tmp) / "initrd")
            cmd_amd = nvirt.build_qemu_command(
                qemu_bin="qemu-system-x86_64",
                l1_kernel=k,
                l1_initrd=i,
                vendor="amd",
                accel="kvm",
            )
            self.assertIn("host,+svm", cmd_amd)
            self.assertIn("-no-reboot", cmd_amd)
            self.assertTrue(any("kvm_amd.nested=1" in arg and "curie_kvm_nested=1" in arg for arg in cmd_amd))

            cmd_intel = nvirt.build_qemu_command(
                qemu_bin="qemu-system-x86_64",
                l1_kernel=k,
                l1_initrd=i,
                vendor="intel",
                accel="tcg",
            )
            self.assertIn("qemu64,+vmx", cmd_intel)

    def test_protected_paths_traversal_and_symlink_escape_rejected(self) -> None:
        for bad in (
            "/var/lib/sbctl/keys",
            "/etc/secureboot/db.key",
            "/boot/EFI/foo",
            "/efi/loader",
            "/sys/firmware/efi/efivars/PK-123",
            "/tmp/../etc/passwd",
            "relative/path",
        ):
            with self.assertRaises(ValueError, msg=bad):
                nvirt.validate_ephemeral_workspace(bad, "test")

        with tempfile.TemporaryDirectory() as tmp:
            link = Path(tmp) / "escape"
            os.symlink("/var/lib/sbctl/keys", link)
            with self.assertRaises(ValueError):
                nvirt.validate_ephemeral_workspace(str(link), "l1_kernel")

    def test_run_fails_closed_on_protected_guest_image_path(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = nvirt.main(["run", "--l1-kernel", "/var/lib/sbctl/k", "--l1-initrd", "/tmp/initrd"])
        self.assertEqual(rc, nvirt.EXIT_FAIL)
        doc = json.loads(buf.getvalue())
        self.assertEqual(doc["overall"]["verdict"], "fail")
        self.assertTrue(doc["accounting_ok"])

    def test_run_no_images_reports_incomplete_and_honest_skips(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = nvirt.main(["run"])
        self.assertEqual(rc, nvirt.EXIT_INCOMPLETE)
        doc = json.loads(buf.getvalue())
        self.assertEqual(doc["overall"]["verdict"], "incomplete")
        self.assertTrue(doc["accounting_ok"])
        self.assertEqual(doc["stages"][1]["verdict"], "skipped:no-l1-guest-image")

    def test_run_partial_image_reports_missing_partner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            k = str(Path(tmp) / "vmlinuz")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = nvirt.main(["run", "--l1-kernel", k])
            self.assertEqual(rc, nvirt.EXIT_INCOMPLETE)
            doc = json.loads(buf.getvalue())
            self.assertEqual(doc["stages"][1]["verdict"], "skipped:missing-l1-image")
            self.assertIn("l1_initrd=<unset>", doc["stages"][1]["detail"])

    def test_run_from_serial_log_pass_and_skip_and_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "serial.log"
            log.write_text(VALID_PASS_SERIAL, encoding="utf-8")
            with mock.patch.object(
                nvirt,
                "probe_host",
                return_value={
                    "kvm_path": "/dev/kvm",
                    "kvm_exists": True,
                    "kvm_rw": True,
                    "qemu_bin": "/usr/bin/qemu-system-x86_64",
                    "nested": {"amd": "enabled", "intel": "disabled"},
                    "nested_enabled": True,
                    "ready": True,
                    "can_boot_tcg": True,
                    "missing": [],
                },
            ):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = nvirt.main(["run", "--serial-log", str(log)])
                self.assertEqual(rc, nvirt.EXIT_PASS)
                doc = json.loads(buf.getvalue())
                self.assertEqual(doc["overall"]["verdict"], "pass")
                self.assertTrue(doc["accounting_ok"])

                # KVM_NESTED_VMM_SKIP must result in incomplete (exit 2), never pass.
                log.write_text(
                    VALID_PASS_SERIAL.replace("KVM_NESTED_VMM_PASS", "KVM_NESTED_VMM_SKIP"),
                    encoding="utf-8",
                )
                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    rc2 = nvirt.main(["run", "--serial-log", str(log)])
                self.assertEqual(rc2, nvirt.EXIT_INCOMPLETE)
                doc2 = json.loads(buf2.getvalue())
                self.assertEqual(doc2["stages"][2]["verdict"], "skipped:l1-nested-unavailable")

                # Bool-as-int skew and unrejected oversize clipboard must fail closed.
                log.write_text(
                    VALID_PASS_SERIAL.replace('"hv_timesync_skew_ms":12', '"hv_timesync_skew_ms":true').replace(
                        '"clipboard_oversize_rejected":true', '"clipboard_oversize_rejected":false'
                    ),
                    encoding="utf-8",
                )
                buf3 = io.StringIO()
                with redirect_stdout(buf3):
                    rc3 = nvirt.main(["run", "--serial-log", str(log)])
                self.assertEqual(rc3, nvirt.EXIT_FAIL)
                doc3 = json.loads(buf3.getvalue())
                self.assertEqual(doc3["stages"][3]["verdict"], "fail")
                self.assertEqual(doc3["stages"][4]["verdict"], "fail")

    def test_validate_rejects_missing_or_non_dict_overall(self) -> None:
        stages = [{"id": sid, "layer": "L1", "verdict": "pass", "detail": "ok"} for sid in nvirt.STAGE_IDS]
        errs_missing = nvirt.validate_accounting({"schema": nvirt.SCHEMA, "stages": stages})
        self.assertIn("overall must be a dict", errs_missing)

        errs_nondict = nvirt.validate_accounting(
            {"schema": nvirt.SCHEMA, "stages": stages, "overall": "pass"}
        )
        self.assertIn("overall must be a dict", errs_nondict)

        errs_dup = nvirt.validate_accounting(
            {
                "schema": nvirt.SCHEMA,
                "stages": stages + [stages[0]],
                "overall": nvirt.compute_overall(stages + [stages[0]]),
            }
        )
        self.assertTrue(any("duplicate stage id" in e for e in errs_dup))

    def test_validate_cli_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "nvirt.json"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = nvirt.main(["run", "--out", str(out)])
            self.assertEqual(rc, nvirt.EXIT_INCOMPLETE)
            vbuf = io.StringIO()
            with redirect_stdout(vbuf):
                vrc = nvirt.main(["validate", str(out)])
            self.assertEqual(vrc, nvirt.EXIT_PASS)
            vdoc = json.loads(vbuf.getvalue())
            self.assertTrue(vdoc["accounting_ok"])


if __name__ == "__main__":
    unittest.main()
