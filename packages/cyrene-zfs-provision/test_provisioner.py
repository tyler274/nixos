"""Offline unit tests for cyrene-zfs-provision (M6.9b / M6.9c)."""

from __future__ import annotations

import copy
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

import provisioner  # noqa: E402


class TestCyreneProfile(unittest.TestCase):
    def test_cyrene_profile_plan_and_nix(self) -> None:
        spec = provisioner.build_cyrene_profile()
        plan = provisioner.build_plan(spec)

        self.assertEqual(plan["mode"], "dry-run")
        self.assertEqual(plan["profile"], "cyrene")
        self.assertEqual(plan["warnings"], [])

        # Pools: rpool mirror + agents single post-boot pool.
        pools = {p["name"]: p for p in plan["pools"]}
        self.assertEqual(set(pools.keys()), {"rpool", "agents"})
        self.assertEqual(pools["rpool"]["topology"], "mirror")
        self.assertEqual(len(pools["rpool"]["disks"]), 2)
        self.assertTrue(pools["rpool"]["boot"])
        self.assertEqual(pools["rpool"]["ashift"], 12)
        self.assertEqual(pools["rpool"]["encryption"]["algorithm"], "aes-256-gcm")
        self.assertEqual(pools["rpool"]["encryption"]["keyformat"], "passphrase")
        self.assertEqual(pools["rpool"]["encryption"]["keylocation"], "prompt")

        self.assertEqual(pools["agents"]["topology"], "single")
        self.assertTrue(pools["agents"]["post_boot_import"])
        self.assertIsNone(pools["agents"]["encryption"])
        agents_ds = {d["name"]: d for d in pools["agents"]["datasets"]}
        self.assertIn("agents/ccache", agents_ds)
        self.assertEqual(agents_ds["agents/coda"]["encryption"]["algorithm"], "aes-256-gcm")
        self.assertEqual(agents_ds["agents/coda"]["encryption"]["keyformat"], "raw")
        self.assertEqual(
            agents_ds["agents/coda"]["encryption"]["keylocation"],
            "file:///etc/zfs/keys/agents-coda.key",
        )
        for sub in ("src", "build", "ci", "host"):
            self.assertIn(f"agents/coda/{sub}", agents_ds)

        # Cyrene root dataset hierarchy & legacy datasets.
        rpool_ds = {d["name"]: d for d in pools["rpool"]["datasets"]}
        self.assertEqual(rpool_ds["rpool/nixos/root"]["mountpoint"], "/")
        self.assertEqual(rpool_ds["rpool/nixos/root"]["canmount"], "noauto")
        self.assertEqual(rpool_ds["rpool/nixos/home"]["canmount"], "off")
        self.assertEqual(rpool_ds["rpool/nixos/var"]["canmount"], "off")
        self.assertEqual(rpool_ds["rpool/nixos/tmp"]["mountpoint"], "legacy")
        self.assertEqual(rpool_ds["rpool/nixos/tmp"]["canmount"], "on")
        self.assertEqual(rpool_ds["rpool/docker"]["mountpoint"], "legacy")
        self.assertEqual(
            rpool_ds["rpool/nixos/home/luluco/steam"]["properties"]["com.sun:auto-snapshot"],
            "false",
        )

        # Mirrored FAT32 ESPs with Sprout Stage-1 paths.
        self.assertEqual(len(plan["esps"]), 2)
        self.assertEqual([e["label"] for e in plan["esps"]], ["EFI", "EFI2"])
        for esp in plan["esps"]:
            self.assertEqual(esp["size_mib"], 1024)
            self.assertEqual(esp["fs_type"], "vfat")
            self.assertIn("EFI/sprout/sproutx64.efi", esp["sprout_stage1_paths"])

        # Deadlock-free swap & XFS scratch.
        self.assertTrue(plan["swap"]["zswap"]["enable"])
        self.assertEqual(plan["swap"]["zswap"]["compressor"], "zstd")
        self.assertEqual(plan["swap"]["zswap"]["zpool"], "zsmalloc")
        self.assertEqual(plan["swap"]["zswap"]["maxPoolPercent"], 25)
        self.assertEqual(plan["swap"]["sysctl"]["vm.swappiness"], 10)
        self.assertIsNotNone(plan["scratch"])
        self.assertEqual(plan["scratch"]["fs_type"], "xfs")
        self.assertEqual(plan["scratch"]["mountpoint"], "/nix/var/nix/builds")

        # Every command is an argv list, never a shell string.
        for cmd in plan["commands"]:
            self.assertIsInstance(cmd["argv"], list)
            self.assertTrue(all(isinstance(a, str) for a in cmd["argv"]))

        # Plan is deterministic across repeated calls.
        self.assertEqual(
            json.dumps(plan, sort_keys=True),
            json.dumps(provisioner.build_plan(spec), sort_keys=True),
        )

        # Generated hardware-storage.nix contains required sections and options.
        nix_text = provisioner.generate_nix_config(plan)
        self.assertIn("boot.zswap = {", nix_text)
        self.assertIn('compressor = "zstd";', nix_text)
        self.assertIn('zpool = "zsmalloc";', nix_text)
        self.assertIn("maxPoolPercent = 25;", nix_text)
        self.assertIn('"vm.swappiness" = 10;', nix_text)
        self.assertIn('"vm.min_free_kbytes" = 2097152;', nix_text)
        self.assertIn("options zfs zfs_arc_max=17179869184", nix_text)
        self.assertIn('fileSystems."/" = {', nix_text)
        self.assertIn('fileSystems."/boot" = {', nix_text)
        self.assertIn('fileSystems."/tmp" = {', nix_text)
        self.assertIn('fileSystems."/var/lib/docker" = {', nix_text)
        self.assertIn('fileSystems."/nix/var/nix/builds" = {', nix_text)
        self.assertIn("swapDevices = [", nix_text)
        self.assertIn('device = "/dev/mapper/swap";', nix_text)
        self.assertIn("x-systemd.requires=systemd-cryptsetup@swap.service", nix_text)
        self.assertIn("aes-xts-plain64", nix_text)
        self.assertIn("sector-size=4096", nix_text)
        # Legacy datasets must NOT have zfsutil.
        tmp_block = nix_text.split('fileSystems."/tmp" = {', 1)[1].split("};", 1)[0]
        self.assertNotIn("zfsutil", tmp_block)
        docker_block = nix_text.split('fileSystems."/var/lib/docker" = {', 1)[1].split("};", 1)[0]
        self.assertNotIn("zfsutil", docker_block)


class TestTopologiesAndRaidz(unittest.TestCase):
    def _make_raid_spec(self, topology: str, num_disks: int) -> dict:
        disks = [f"/dev/nvme{i}n1" for i in range(num_disks)]
        return {
            "schema_version": 1,
            "esp": {"size_mib": 512, "mountpoint": "/boot"},
            "pools": [
                {
                    "name": "rpool",
                    "topology": topology,
                    "disks": disks,
                    "boot": True,
                    "ashift": 12,
                    "encryption": {
                        "algorithm": "aes-256-gcm",
                        "keyformat": "passphrase",
                        "keylocation": "prompt",
                    },
                    "datasets": [
                        {"name": "rpool/nixos", "mountpoint": "none", "canmount": "off"},
                        {"name": "rpool/nixos/root", "mountpoint": "/", "canmount": "noauto"},
                    ],
                }
            ],
            "swap": {"devices": []},
        }

    def test_raidz_min_disk_validation(self) -> None:
        cases = [
            ("single", 2, False),
            ("mirror", 1, False),
            ("mirror", 2, True),
            ("raidz1", 2, False),
            ("raidz1", 3, True),
            ("raidz2", 3, False),
            ("raidz2", 4, True),
            ("raidz3", 4, False),
            ("raidz3", 5, True),
        ]
        for topology, count, should_pass in cases:
            spec = self._make_raid_spec(topology, count)
            if should_pass:
                plan = provisioner.build_plan(spec)
                zpool_cmd = next(
                    c["argv"] for c in plan["commands"] if c["step"] == "create-pool-rpool"
                )
                self.assertIn(topology, zpool_cmd)
                self.assertEqual(len(plan["esps"]), count)
            else:
                with self.assertRaises(provisioner.ProvisionerError):
                    provisioner.build_plan(spec)

    def test_esp_size_bounds(self) -> None:
        too_small = self._make_raid_spec("mirror", 2)
        too_small["esp"]["size_mib"] = 256
        with self.assertRaises(provisioner.ProvisionerError):
            provisioner.build_plan(too_small)

        too_large = self._make_raid_spec("mirror", 2)
        too_large["esp"]["size_mib"] = 2048
        with self.assertRaises(provisioner.ProvisionerError):
            provisioner.build_plan(too_large)


class TestSwapAndScratch(unittest.TestCase):
    def test_mdadm_raid1_encrypted_swap(self) -> None:
        spec = provisioner.build_cyrene_profile(
            boot_disks=["/dev/nvme0n1", "/dev/nvme1n1"],
            swap_backend="mdadm-raid1",
            swap_encryption="dm-crypt",
        )
        plan = provisioner.build_plan(spec)

        # Each boot disk should be zapped exactly once and have [ESP, swap-raid1, zfs:rpool].
        zap_cmds = [c["argv"] for c in plan["commands"] if c["step"] == "zap-disk"]
        self.assertEqual(len(zap_cmds), 3)  # nvme0n1, nvme1n1, agents disk
        self.assertEqual(
            [p["role"] for p in plan["disks"]["/dev/nvme0n1"]],
            ["esp", "swap-raid1", "zfs:rpool"],
        )
        self.assertEqual(
            [p["role"] for p in plan["disks"]["/dev/nvme1n1"]],
            ["esp", "swap-raid1", "zfs:rpool"],
        )

        mdadm_cmd = next(
            c["argv"] for c in plan["commands"] if c["step"] == "create-swap-raid1"
        )
        self.assertIn("--level=1", mdadm_cmd)
        self.assertIn("--raid-devices=2", mdadm_cmd)
        self.assertIn("/dev/md/swap", mdadm_cmd)
        self.assertIn("/dev/nvme0n1p2", mdadm_cmd)
        self.assertIn("/dev/nvme1n1p2", mdadm_cmd)

        open_cmd = next(
            c["argv"] for c in plan["commands"] if c["step"] == "open-swap-dmcrypt"
        )
        self.assertIn("/dev/md/swap", open_cmd)
        self.assertIn("aes-xts-plain64", open_cmd)
        self.assertIn("4096", open_cmd)

        nix_text = provisioner.generate_nix_config(plan)
        self.assertIn("swap /dev/md/swap /dev/urandom plain", nix_text)

    def test_luks2_swap_plan_and_nix(self) -> None:
        spec = provisioner.build_cyrene_profile(
            swap_backend="partition",
            swap_encryption="luks2",
        )
        plan = provisioner.build_plan(spec)
        luks_cmd = next(c["argv"] for c in plan["commands"] if c["step"] == "luks-format-swap")
        self.assertIn("luks2", luks_cmd)
        self.assertIn("--sector-size", luks_cmd)
        nix_text = provisioner.generate_nix_config(plan)
        self.assertIn("boot.initrd.luks.devices = {", nix_text)
        self.assertIn("swapDevices = [", nix_text)

    def test_zvol_swap_fails_closed_by_default(self) -> None:
        spec = provisioner.build_cyrene_profile()
        spec["swap"]["devices"] = [
            {"name": "swap", "backend": "zvol", "device": "/dev/zvol/rpool/swap"}
        ]
        with self.assertRaises(provisioner.ProvisionerError) as ctx:
            provisioner.build_plan(spec)
        self.assertIn("--allow-unsafe-zvol-swap", str(ctx.exception))

        # Explicit opt-in succeeds with warning in plan and Nix output.
        plan = provisioner.build_plan(spec, allow_unsafe_zvol_swap=True)
        self.assertTrue(any("UNSAFE ZVOL SWAP" in w for w in plan["warnings"]))
        nix_text = provisioner.generate_nix_config(plan)
        self.assertIn("# WARNING: UNSAFE ZVOL SWAP", nix_text)
        self.assertIn('device = "/dev/zvol/rpool/swap";', nix_text)

    def test_zvol_dataset_swap_fails_closed(self) -> None:
        spec = provisioner.build_cyrene_profile()
        spec["pools"][0]["datasets"].append(
            {"name": "rpool/swap", "volsize": "32G", "swap": True}
        )
        with self.assertRaises(provisioner.ProvisionerError):
            provisioner.build_plan(spec)
        plan = provisioner.build_plan(spec, allow_unsafe_zvol_swap=True)
        self.assertTrue(any("rpool/swap" in w for w in plan["warnings"]))


class TestSecretNonLeakageAndApplyGuard(unittest.TestCase):
    def test_inline_secret_fields_rejected(self) -> None:
        secret = "SUPER-SECRET-DO-NOT-LEAK-9f8e7d"
        for field in ("passphrase", "password", "raw_key", "key_material", "secret"):
            spec = copy.deepcopy(provisioner.build_cyrene_profile())
            spec["pools"][0]["encryption"][field] = secret
            with self.assertRaises(provisioner.ProvisionerError) as ctx:
                provisioner.build_plan(spec)
            self.assertNotIn(secret, str(ctx.exception))

    def test_keyfile_contents_never_leak(self) -> None:
        secret = "TOP-SECRET-RAW-KEY-CONTENT-XYZ123"
        with tempfile.TemporaryDirectory() as td:
            key_path = Path(td) / "agents-coda.key"
            key_path.write_text(secret, encoding="utf-8")
            spec = provisioner.build_cyrene_profile(
                root_key_location=f"file://{key_path}",
                key_file=str(key_path),
            )
            plan = provisioner.build_plan(spec)
            plan_json = json.dumps(plan)
            nix_text = provisioner.generate_nix_config(plan)

            self.assertNotIn(secret, plan_json)
            self.assertNotIn(secret, nix_text)
            for cmd in plan["commands"]:
                self.assertNotIn(secret, " ".join(cmd["argv"]))
            # Only the file:// reference should appear.
            self.assertIn(f"keylocation=file://{key_path}", plan_json)

    def test_apply_requires_confirmation_flag(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            rc = provisioner.main(["--profile", "cyrene", "--apply"])
        self.assertEqual(rc, 2)
        self.assertIn("--i-understand-this-wipes-disks", stderr.getvalue())

    def test_cli_dry_run_writes_plan_and_nix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            plan_path = Path(td) / "plan.json"
            nix_path = Path(td) / "hardware-storage.nix"
            stdout = io.StringIO()
            stderr = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                rc = provisioner.main(
                    [
                        "--profile",
                        "cyrene",
                        "--plan-out",
                        str(plan_path),
                        "--nix-out",
                        str(nix_path),
                    ]
                )
            self.assertEqual(rc, 0, stderr.getvalue())
            loaded = json.loads(plan_path.read_text(encoding="utf-8"))
            self.assertEqual(loaded["mode"], "dry-run")
            self.assertIn("boot.zswap", nix_path.read_text(encoding="utf-8"))

    def test_apply_refuses_non_block_device(self) -> None:
        spec = provisioner.build_cyrene_profile(
            boot_disks=["/dev/nvme0n1", "/dev/nvme1n1"],
        )
        plan = provisioner.build_plan(spec, mode="apply")
        fake_stat = mock.MagicMock(st_mode=0o100644)  # S_IFREG (not a block device)
        with (
            mock.patch("os.stat", return_value=fake_stat),
            mock.patch("subprocess.run") as run_mock,
        ):
            with self.assertRaises(provisioner.ProvisionerError) as ctx:
                provisioner.apply_plan(plan)
            self.assertIn("not a block device", str(ctx.exception))
            run_mock.assert_not_called()

    def test_apply_refuses_mounted_partition_without_prefix_false_positive(self) -> None:
        fake_blk = mock.MagicMock(st_mode=0o060660)  # S_IFBLK
        plan = {"disks": {"/dev/nvme0n1": []}}
        # /dev/nvme0n10p1 must NOT match /dev/nvme0n1.
        with (
            mock.patch("os.stat", return_value=fake_blk),
            mock.patch("os.path.realpath", side_effect=lambda p: p),
            mock.patch.object(
                provisioner, "_read_mounted_devices", return_value={"/dev/nvme0n10p1"}
            ),
        ):
            provisioner.validate_target_disks_for_apply(plan)

        # /dev/nvme0n1p1 MUST match /dev/nvme0n1.
        with (
            mock.patch("os.stat", return_value=fake_blk),
            mock.patch("os.path.realpath", side_effect=lambda p: p),
            mock.patch.object(
                provisioner, "_read_mounted_devices", return_value={"/dev/nvme0n1p1"}
            ),
        ):
            with self.assertRaises(provisioner.ProvisionerError):
                provisioner.validate_target_disks_for_apply(plan)

    def test_partition_path_formatting(self) -> None:
        self.assertEqual(
            provisioner.partition_path("/dev/disk/by-id/nvme-FOO", 1),
            "/dev/disk/by-id/nvme-FOO-part1",
        )
        self.assertEqual(provisioner.partition_path("/dev/nvme0n1", 2), "/dev/nvme0n1p2")
        self.assertEqual(provisioner.partition_path("/dev/sda", 3), "/dev/sda3")


if __name__ == "__main__":
    unittest.main()
