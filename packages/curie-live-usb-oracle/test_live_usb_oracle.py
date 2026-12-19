#!/usr/bin/env python3
"""Offline unit tests for curie-live-usb-oracle (DAB-457 / M6.9e)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import unittest

import curie_live_usb_oracle as oracle


class DiskTopologyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="oracle-test-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_nvme_mdadm_raid1_topology_has_3_disks(self) -> None:
        topo = oracle.build_disk_topology(self.tmp, disk_bus="nvme", swap_backend="mdadm-raid1")
        self.assertEqual(len(topo["disks"]), 3)
        self.assertEqual(topo["boot_disks"], ["/dev/nvme0n1", "/dev/nvme1n1"])
        self.assertEqual(topo["agents_disk"], "/dev/nvme2n1")
        self.assertIsNone(topo["swap_disk"])
        self.assertEqual(topo["disks"][0]["role"], "rpool")
        self.assertEqual(topo["disks"][1]["role"], "rpool")
        self.assertEqual(topo["disks"][2]["role"], "agents")

    def test_virtio_partition_swap_topology_has_4_disks(self) -> None:
        topo = oracle.build_disk_topology(self.tmp, disk_bus="virtio", swap_backend="partition")
        self.assertEqual(len(topo["disks"]), 4)
        self.assertEqual(topo["boot_disks"], ["/dev/vda", "/dev/vdb"])
        self.assertEqual(topo["agents_disk"], "/dev/vdc")
        self.assertEqual(topo["swap_disk"], "/dev/vdd")
        self.assertEqual(topo["disks"][3]["role"], "swap")

    def test_rejects_invalid_bus_backend_and_sizes(self) -> None:
        with self.assertRaises(oracle.OracleError):
            oracle.build_disk_topology(self.tmp, disk_bus="scsi")
        with self.assertRaises(oracle.OracleError):
            oracle.build_disk_topology(self.tmp, swap_backend="zvol")
        with self.assertRaises(oracle.OracleError):
            oracle.build_disk_topology(self.tmp, rpool_size_gib=1)


class QemuArgvTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="oracle-qemu-"))
        self.ovmf_code = self.tmp / "OVMF_CODE.fd"
        self.ovmf_vars = self.tmp / "OVMF_VARS.fd"
        self.iso = self.tmp / "cyrene-live.iso"
        self.ovmf_code.write_bytes(b"code")
        self.ovmf_vars.write_bytes(b"vars")
        self.iso.write_bytes(b"iso")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_live_iso_nvme_argv(self) -> None:
        topo = oracle.build_disk_topology(self.tmp, disk_bus="nvme")
        argv = oracle.build_qemu_argv(
            ovmf_code=self.ovmf_code,
            ovmf_vars=self.ovmf_vars,
            topology=topo,
            iso_path=self.iso,
            boot_from_iso=True,
            accel="tcg",
            memory_mib=2048,
            smp=2,
        )
        joined = " ".join(argv)
        self.assertIn("q35,accel=tcg", joined)
        self.assertIn(f"readonly=on,file={self.ovmf_code}", joined)
        self.assertIn(f"file={self.ovmf_vars}", joined)
        self.assertIn(f"readonly=on,file={self.iso}", joined)
        self.assertIn("ide-cd,drive=liveiso,bootindex=1", joined)
        self.assertIn("nvme,serial=curie-rpool-0,drive=rpool0", joined)
        self.assertIn("nvme,serial=curie-rpool-1,drive=rpool1", joined)
        self.assertIn("nvme,serial=curie-agents-0,drive=agents0", joined)
        self.assertNotIn("bootindex=2", joined)

    def test_reboot_target_virtio_argv_omits_iso_and_sets_bootindex(self) -> None:
        topo = oracle.build_disk_topology(self.tmp, disk_bus="virtio")
        argv = oracle.build_qemu_argv(
            ovmf_code=self.ovmf_code,
            ovmf_vars=self.ovmf_vars,
            topology=topo,
            iso_path=None,
            boot_from_iso=False,
            accel="kvm",
        )
        joined = " ".join(argv)
        self.assertIn("q35,accel=kvm", joined)
        self.assertIn("-cpu host", joined)
        self.assertNotIn("liveiso", joined)
        self.assertIn("virtio-blk-pci,serial=curie-rpool-0,drive=rpool0,bootindex=1", joined)
        self.assertIn("virtio-blk-pci,serial=curie-rpool-1,drive=rpool1,bootindex=2", joined)

    def test_boot_from_iso_requires_iso_and_rejects_secrets(self) -> None:
        topo = oracle.build_disk_topology(self.tmp)
        with self.assertRaises(oracle.OracleError):
            oracle.build_qemu_argv(
                ovmf_code=self.ovmf_code,
                ovmf_vars=self.ovmf_vars,
                topology=topo,
                iso_path=None,
                boot_from_iso=True,
            )
        with self.assertRaises(oracle.OracleError):
            oracle.build_qemu_argv(
                ovmf_code=self.ovmf_code,
                ovmf_vars=self.ovmf_vars,
                topology=topo,
                iso_path=self.tmp / "super-secret-token.iso",
                boot_from_iso=True,
                forbidden_secrets=("super-secret-token",),
            )


class KeyHygieneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="oracle-keys-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_ephemeral_keys_are_0600_and_wiped_on_exit(self) -> None:
        with oracle.SecureKeyMaterial(base_dir=self.tmp) as keys:
            assert keys.root_key_path is not None and keys.agents_key_path is not None
            root_path = keys.root_key_path
            agents_path = keys.agents_key_path
            self.assertEqual(stat.S_IMODE(os.stat(root_path).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(agents_path).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(root_path.parent).st_mode), 0o700)
            self.assertTrue(len(keys.secret_values) >= 2)
            with self.assertRaises(oracle.OracleError):
                oracle.assert_no_secret_leak(
                    f"leaked={keys.secret_values[0]}", keys.secret_values, "test"
                )
        self.assertFalse(root_path.exists())
        self.assertFalse(agents_path.exists())
        self.assertFalse(root_path.parent.exists())

    def test_rejects_world_readable_source_key_file(self) -> None:
        bad_key = self.tmp / "bad.key"
        bad_key.write_bytes(b"secret-material")
        os.chmod(bad_key, 0o644)
        with self.assertRaises(oracle.OracleError):
            with oracle.SecureKeyMaterial(root_key_src=bad_key, base_dir=self.tmp):
                pass

    def test_inline_secret_field_rejected(self) -> None:
        with self.assertRaises(oracle.OracleError):
            oracle.check_no_inline_secrets({"pools": [{"passphrase": "oops"}]})


class ProvisionerIntegrationAndParserTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="oracle-parse-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_provisioner_argv_never_allows_unsafe_zvol_swap(self) -> None:
        topo = oracle.build_disk_topology(self.tmp, disk_bus="nvme", swap_backend="mdadm-raid1")
        argv = oracle.build_provisioner_argv(
            topology=topo,
            swap_encryption="dm-crypt",
            root_key_path="/run/keys/rpool.key",
            agents_key_path="/run/keys/agents.key",
            plan_out="/run/plan.json",
            nix_out="/run/hardware-storage.nix",
            apply_changes=False,
        )
        self.assertNotIn("--allow-unsafe-zvol-swap", argv)
        self.assertIn("--dry-run", argv)
        self.assertIn("file:///run/keys/rpool.key", argv)

    def test_zvol_refusal_parser(self) -> None:
        res = oracle.parse_zvol_refusal_output(
            1, "", "error: swap.devices[0]: ZVOL swap is refused by default"
        )
        self.assertTrue(res["refused"])
        with self.assertRaises(oracle.OracleError):
            oracle.parse_zvol_refusal_output(0, "ok", "")
        with self.assertRaises(oracle.OracleError):
            oracle.parse_zvol_refusal_output(1, "", "some unrelated error")

    def test_memory_pressure_parser_pass_and_fail_closed(self) -> None:
        good = "\n".join(
            [
                "ZVOL_SWAP_COUNT=0",
                "ENCRYPTED_SWAP_COUNT=1",
                "ZSWAP_ENABLED=Y",
                "ZSWAP_COMPRESSOR=zstd",
                "ZSWAP_ZPOOL=zsmalloc",
                "SWAPPINESS=10",
                "ALLOC_MIB=128",
                "SWAP_USED_BYTES=4096",
                "ZSWAP_STORED_PAGES=12",
                "POOL_STATE=ONLINE",
                "DEADLOCK=0",
                "MEMPRESSURE_STATUS=PASS",
            ]
        )
        parsed = oracle.parse_memory_pressure_output(good)
        self.assertEqual(parsed["status"], "pass")
        self.assertEqual(parsed["zvol_swap_count"], 0)
        self.assertEqual(parsed["encrypted_swap_count"], 1)

        # Missing marker fails closed.
        with self.assertRaises(oracle.OracleError):
            oracle.parse_memory_pressure_output(good.replace("ZSWAP_ENABLED=Y\n", ""))
        # Active ZVOL swap fails closed.
        with self.assertRaises(oracle.OracleError):
            oracle.parse_memory_pressure_output(good.replace("ZVOL_SWAP_COUNT=0", "ZVOL_SWAP_COUNT=1"))
        # Zero encrypted swap fails closed.
        with self.assertRaises(oracle.OracleError):
            oracle.parse_memory_pressure_output(
                good.replace("ENCRYPTED_SWAP_COUNT=1", "ENCRYPTED_SWAP_COUNT=0")
            )
        # Deadlock fails closed.
        with self.assertRaises(oracle.OracleError):
            oracle.parse_memory_pressure_output(good.replace("DEADLOCK=0", "DEADLOCK=1"))
        # Malformed integer fails closed.
        with self.assertRaises(oracle.OracleError):
            oracle.parse_memory_pressure_output(good.replace("SWAPPINESS=10", "SWAPPINESS=abc"))

    def test_export_reimport_parser_pass_and_fail_closed(self) -> None:
        good = "\n".join(
            [
                "EXPORTED_RPOOL_ABSENT=1",
                "EXPORTED_AGENTS_ABSENT=1",
                "REIMPORT_RPOOL_STATE=ONLINE",
                "REIMPORT_AGENTS_STATE=ONLINE",
                "RPOOL_CANARY_MATCH=1",
                "AGENTS_CANARY_MATCH=1",
                "RPOOL_KEYSTATUS=available",
                "AGENTS_CODA_KEYSTATUS=available",
                "EXPORT_REIMPORT_STATUS=PASS",
            ]
        )
        parsed = oracle.parse_export_reimport_output(good)
        self.assertEqual(parsed["status"], "pass")

        with self.assertRaises(oracle.OracleError):
            oracle.parse_export_reimport_output(good.replace("RPOOL_CANARY_MATCH=1", "RPOOL_CANARY_MATCH=0"))
        with self.assertRaises(oracle.OracleError):
            oracle.parse_export_reimport_output(good.replace("EXPORTED_AGENTS_ABSENT=1", "EXPORTED_AGENTS_ABSENT=0"))
        with self.assertRaises(oracle.OracleError):
            oracle.parse_export_reimport_output(good.replace("RPOOL_KEYSTATUS=available", "RPOOL_KEYSTATUS=unavailable"))
        with self.assertRaises(oracle.OracleError):
            oracle.parse_export_reimport_output("EXPORT_REIMPORT_STATUS=PASS\n")

    def test_target_boot_parser_pass_and_fail_closed(self) -> None:
        good = "\n".join(
            [
                "TARGET_EFI_BOOT=1",
                "TARGET_RPOOL_STATE=ONLINE",
                "TARGET_ZSWAP_ENABLED=Y",
                "TARGET_ZVOL_SWAP_COUNT=0",
                "TARGET_BOOT_STATUS=PASS",
            ]
        )
        self.assertEqual(oracle.parse_target_boot_output(good)["status"], "pass")
        with self.assertRaises(oracle.OracleError):
            oracle.parse_target_boot_output(good.replace("TARGET_EFI_BOOT=1", "TARGET_EFI_BOOT=0"))
        with self.assertRaises(oracle.OracleError):
            oracle.parse_target_boot_output(good.replace("TARGET_ZVOL_SWAP_COUNT=0", "TARGET_ZVOL_SWAP_COUNT=1"))

    def test_plan_mode_end_to_end_with_real_provisioner(self) -> None:
        if shutil.which("cyrene-zfs-provision") is None:
            self.skipTest("cyrene-zfs-provision not on PATH")
        report_path = self.tmp / "report.json"
        rc, report = oracle.run_oracle(
            [
                "--mode",
                "plan",
                "--disk-bus",
                "nvme",
                "--swap-backend",
                "mdadm-raid1",
                "--swap-encryption",
                "dm-crypt",
                "--report-out",
                str(report_path),
            ]
        )
        self.assertEqual(rc, 0, msg=json.dumps(report, indent=2))
        self.assertEqual(report["status"], "pass")
        self.assertTrue(report_path.is_file())
        names = {c["name"] for c in report["checks"]}
        self.assertTrue(
            {
                "key_file_hygiene",
                "qemu_ovmf_argv",
                "zvol_swap_refusal",
                "provisioner_plan",
                "hardware_storage_nix",
            }.issubset(names)
        )
        self.assertTrue(report["unverified"])

    def test_install_mode_fails_closed_without_iso(self) -> None:
        rc, report = oracle.run_oracle(["--mode", "install"])
        self.assertEqual(rc, 1)
        self.assertEqual(report["status"], "fail")
        self.assertTrue(any("--iso" in e for e in report["errors"]))


if __name__ == "__main__":
    unittest.main()
