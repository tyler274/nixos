"""Offline unit tests for Cyrene Sprout OVMF harness manifest and safety checks."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import importlib.util

spec = importlib.util.spec_from_file_location(
    "cyrene_sprout_ovmf", Path(__file__).resolve().with_name("cyrene-sprout-ovmf.py")
)
assert spec and spec.loader
cso = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cso)


class CyreneSproutOvmfTests(unittest.TestCase):
    def test_refuses_host_sbctl_and_esp_paths(self):
        for bad in ("/var/lib/sbctl", "/var/lib/sbctl/keys", "/etc/secureboot", "/boot", "/efi"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    cso.validate_ephemeral_workspace(Path(bad))

    def test_manifest_preserves_cyrene_static_config_and_moss_profile(self):
        static_cfg = {
            "arch": "x86_64",
            "configuration_limit": 20,
            "menu_style": "simple",
            "bls_strict_mode": False,
            "sort_key": "nixos",
            "extra_profiles": [
                {
                    "id": "moss",
                    "title": "Moss Kernel (x86_64)",
                    "sort_key": "moss",
                    "efi_binary": "/nix/store/dummy-moss",
                    "options": ["console=ttyS0"],
                }
            ],
            "extra_sprout_settings": {},
        }
        with tempfile.TemporaryDirectory() as td:
            payload = Path(td) / "payload.efi"
            payload.write_bytes(b"MZ")
            manifest = cso.build_cyrene_manifest(static_cfg, payload)
            self.assertEqual(manifest["configuration_limit"], 20)
            self.assertEqual(manifest["menu_style"], "simple")
            self.assertEqual(len(manifest["generations"]), 2)
            self.assertTrue(manifest["generations"][1]["is_current"])
            self.assertEqual(manifest["extra_profiles"][0]["id"], "moss")
            self.assertEqual(manifest["extra_profiles"][0]["efi_binary"], str(payload.resolve()))

    def test_verify_positive_serial(self):
        toml_sha = "a" * 64
        loader_sha = "b" * 64
        good_serial = "\n".join(
            [
                "security posture: secure_boot=user (enforcing), shim=absent, tpm2_pcr_banks=0x00000002",
                "allocator: elymalloc (mi_secure, mem_attr=yes)",
                "SPROUT_TEST_PAYLOAD_OK",
                "SB_ENFORCING=1",
                "BLI_ENTRY_SELECTED=nixos-generation-2.efi",
                "TPM2_PRESENT=1",
                f"TCG2_EVENT pcr=5 alg=sha256 digest={toml_sha} desc=sprout: configuration file",
                f"TCG2_EVENT pcr=5 alg=sha256 digest={loader_sha} desc=sprout: loader.conf",
                "philia093 handoff table installed: guid=a393b963-0957-4bc2-a214-a0fd4489ebad addr=0x1000 len=64 crc32=0x12345678",
                "PHILIA_TABLE_FOUND=1",
                "PHILIA_TABLE_OK version=0.1.0 stage=handoff",
            ]
        )
        self.assertEqual(cso.verify_positive_serial(good_serial, toml_sha, loader_sha), [])
        self.assertTrue(cso.verify_positive_serial("empty log", toml_sha, loader_sha))

    def test_cli_dry_run(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            static_json = root / "static.json"
            static_json.write_text(json.dumps({"arch": "x86_64", "configuration_limit": 20}), encoding="utf-8")
            sprout_efi = root / "sprout.efi"
            payload_efi = root / "payload.efi"
            sprout_efi.write_bytes(b"MZ")
            payload_efi.write_bytes(b"MZ")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cso.main(
                    [
                        "--static-json",
                        str(static_json),
                        "--sprout-efi",
                        str(sprout_efi),
                        "--payload-efi",
                        str(payload_efi),
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertTrue(out["dry_run"])
            self.assertEqual(out["manifest"]["configuration_limit"], 20)


if __name__ == "__main__":
    unittest.main()
