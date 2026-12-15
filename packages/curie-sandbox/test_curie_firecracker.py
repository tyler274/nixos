"""Offline unit tests for curie_firecracker config, QEMU --gdb fallback, sentinels, and timeouts."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest

import curie_firecracker as cf


class CurieFirecrackerTests(unittest.TestCase):
    def test_firecracker_config_with_readonly_squashfs_and_scratch(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kernel = root / "vmlinux"
            initrd = root / "initrd"
            rootfs = root / "rootfs.squashfs"
            scratch = root / "scratch.img"
            for p in (kernel, initrd, rootfs, scratch):
                p.write_bytes(b"")

            boot_args = cf.build_boot_args(cf.DEFAULT_BOOT_ARGS, cmd="uname -a")
            self.assertIn("pci=off", boot_args)
            self.assertIn("curie_cmd_b64=", boot_args)

            cfg = cf.build_firecracker_config(
                kernel=kernel,
                boot_args=boot_args,
                vcpus=2,
                mem_mib=512,
                initrd=initrd,
                rootfs=rootfs,
                scratch_disk=scratch,
            )
            self.assertEqual(cfg["boot-source"]["kernel_image_path"], str(kernel.resolve()))
            self.assertEqual(cfg["boot-source"]["initrd_path"], str(initrd.resolve()))
            self.assertEqual(len(cfg["drives"]), 2)
            self.assertTrue(cfg["drives"][0]["is_read_only"])
            self.assertEqual(cfg["drives"][0]["drive_id"], "store")
            self.assertFalse(cfg["drives"][1]["is_read_only"])
            self.assertEqual(cfg["drives"][1]["drive_id"], "scratch")

    def test_bare_metal_pvh_config_omits_initrd_and_drives(self):
        with tempfile.TemporaryDirectory() as td:
            kernel = Path(td) / "moss-kernel.elf"
            kernel.write_bytes(b"")
            cfg = cf.build_firecracker_config(
                kernel=kernel,
                boot_args="console=ttyS0 reboot=k panic=1",
                vcpus=1,
                mem_mib=256,
            )
            self.assertNotIn("initrd_path", cfg["boot-source"])
            self.assertEqual(cfg["drives"], [])

    def test_moss_dual_disk_rw_rootfs_and_ro_squashfs_order(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kernel = root / "moss.elf"
            ext4 = root / "rootfs.ext4"
            sqfs = root / "store.squashfs"
            for p in (kernel, ext4, sqfs):
                p.write_bytes(b"")
            cfg = cf.build_firecracker_config(
                kernel=kernel,
                boot_args="console=ttyS0 reboot=k panic=1",
                vcpus=4,
                mem_mib=512,
                rw_rootfs=ext4,
                ro_drives=[sqfs],
            )
            self.assertEqual(len(cfg["drives"]), 2)
            self.assertEqual(cfg["drives"][0]["drive_id"], "rootfs")
            self.assertFalse(cfg["drives"][0]["is_read_only"])
            self.assertEqual(cfg["drives"][1]["drive_id"], "store")
            self.assertTrue(cfg["drives"][1]["is_read_only"])

            qemu_cmd = cf.build_qemu_gdb_command(
                qemu_bin="qemu-system-x86_64",
                kernel=kernel,
                boot_args="console=ttyS0 reboot=k panic=1",
                vcpus=4,
                mem_mib=512,
                rw_rootfs=ext4,
                ro_drives=[sqfs],
            )
            drive_args = [qemu_cmd[i + 1] for i, tok in enumerate(qemu_cmd) if tok == "-drive"]
            self.assertEqual(len(drive_args), 2)
            self.assertIn("rootfs.ext4", drive_args[0])
            self.assertNotIn("readonly=on", drive_args[0])
            self.assertIn("store.squashfs", drive_args[1])
            self.assertIn("readonly=on", drive_args[1])

    def test_qemu_gdb_fallback_drops_pci_off_and_sets_gdb_flags(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kernel = root / "vmlinux"
            rootfs = root / "rootfs.squashfs"
            kernel.write_bytes(b"")
            rootfs.write_bytes(b"")

            args_str = cf.build_boot_args(cf.DEFAULT_BOOT_ARGS, suite="smoke", for_qemu=True)
            self.assertNotIn("pci=off", args_str)
            self.assertIn("curie_suite=smoke", args_str)

            cmd = cf.build_qemu_gdb_command(
                qemu_bin="qemu-system-x86_64",
                kernel=kernel,
                boot_args=args_str,
                vcpus=2,
                mem_mib=512,
                gdb_port=2345,
                wait_for_gdb=True,
                use_kvm=False,
                rootfs=rootfs,
            )
            self.assertIn("-gdb", cmd)
            self.assertIn("tcp:127.0.0.1:2345", cmd)
            self.assertIn("-S", cmd)
            self.assertNotIn("-enable-kvm", cmd)
            self.assertTrue(any("readonly=on,if=virtio" in token for token in cmd))

    def test_parse_sentinel_handles_crlf_and_last_value(self):
        serial = "booting...\r\nCURIE_FC_EXIT=1\r\nCURIE_FC_EXIT=0\r\nrebooting\r\n"
        self.assertEqual(cf.parse_sentinel(serial, "CURIE_FC_EXIT="), 0)
        self.assertIsNone(cf.parse_sentinel("kernel panic - not syncing", "CURIE_FC_EXIT="))

    def test_dry_run_modes(self):
        with tempfile.TemporaryDirectory() as td:
            kernel = Path(td) / "vmlinux"
            kernel.write_bytes(b"")
            for extra, expected_mode in (([], "firecracker"), (["--gdb", "--no-kvm"], "qemu-gdb")):
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cf.main(["--kernel", str(kernel), "--no-initrd", "--no-rootfs", "--dry-run", *extra])
                self.assertEqual(rc, 0)
                data = json.loads(buf.getvalue())
                self.assertEqual(data["mode"], expected_mode)

    def test_runner_with_mock_firecracker_sentinel_and_timeout(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            kernel = root / "vmlinux"
            kernel.write_bytes(b"")
            fake_kvm = root / "kvm"
            fake_kvm.write_bytes(b"")
            log_path = root / "serial.log"

            def write_mock(name: str, body: str) -> Path:
                p = root / name
                p.write_text("#!/usr/bin/env bash\n" + body + "\n", encoding="utf-8")
                p.chmod(p.stat().st_mode | stat.S_IXUSR)
                return p

            ok_fc = write_mock("fc-ok", "echo 'hello from guest'\necho 'CURIE_FC_EXIT=0'")
            rc = cf.main(
                [
                    "--kernel",
                    str(kernel),
                    "--no-initrd",
                    "--no-rootfs",
                    "--firecracker-bin",
                    str(ok_fc),
                    "--kvm-device",
                    str(fake_kvm),
                    "--log",
                    str(log_path),
                    "--expect-pattern",
                    "hello from guest",
                    "--quiet",
                ]
            )
            self.assertEqual(rc, 0)
            self.assertIn("CURIE_FC_EXIT=0", log_path.read_text(encoding="utf-8"))

            fail_fc = write_mock("fc-fail", "echo 'CURIE_FC_EXIT=42'")
            rc = cf.main(
                [
                    "--kernel",
                    str(kernel),
                    "--no-initrd",
                    "--no-rootfs",
                    "--firecracker-bin",
                    str(fail_fc),
                    "--kvm-device",
                    str(fake_kvm),
                    "--log",
                    str(log_path),
                    "--quiet",
                ]
            )
            self.assertEqual(rc, 42)

            hang_fc = write_mock("fc-hang", "echo 'booting...'\nsleep 30")
            rc = cf.main(
                [
                    "--kernel",
                    str(kernel),
                    "--no-initrd",
                    "--no-rootfs",
                    "--firecracker-bin",
                    str(hang_fc),
                    "--kvm-device",
                    str(fake_kvm),
                    "--timeout",
                    "0.5",
                    "--log",
                    str(log_path),
                    "--quiet",
                ]
            )
            self.assertEqual(rc, 124)

            missing_kvm_rc = cf.main(
                [
                    "--kernel",
                    str(kernel),
                    "--no-initrd",
                    "--no-rootfs",
                    "--firecracker-bin",
                    str(ok_fc),
                    "--kvm-device",
                    str(root / "does-not-exist"),
                    "--quiet",
                ]
            )
            self.assertEqual(missing_kvm_rc, 125)


if __name__ == "__main__":
    unittest.main()
