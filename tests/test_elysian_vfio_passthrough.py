"""Unit tests for modules/hardware/elysian-vfio-passthrough.nix (DAB-1480)."""

import json
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
VFIO_NIX = REPO_ROOT / "modules" / "hardware" / "elysian-vfio-passthrough.nix"


def nix_eval_json(expr: str) -> object:
    """Evaluate a Nix expression offline and decode its JSON output."""
    res = subprocess.run(
        [
            "nix",
            "eval",
            "--offline",
            "--impure",
            "--json",
            "--expr",
            expr,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise AssertionError(f"nix eval failed ({res.returncode}):\n{res.stderr}")
    return json.loads(res.stdout)


def eval_module_snippet(extra_config_nix: str, projection_nix: str) -> object:
    expr = f"""
      let
        flake = builtins.getFlake "{REPO_ROOT}";
        lib = flake.inputs.nixpkgs.lib;
        sys = lib.nixosSystem {{
          system = "x86_64-linux";
          modules = [
            {VFIO_NIX}
            {{
              networking.hostName = "vfio-test";
              system.stateVersion = "25.05";
              boot.loader.grub.enable = false;
              fileSystems."/" = {{ device = "none"; fsType = "tmpfs"; }};
              {extra_config_nix}
            }}
          ];
        }};
        failedAssertions = map (a: a.message) (builtins.filter (a: !a.assertion) sys.config.assertions);
      in {projection_nix}
    """
    return nix_eval_json(expr)


class ElysianVfioPassthroughTests(unittest.TestCase):
    def test_static_hygiene_and_denylist_constants(self) -> None:
        text = VFIO_NIX.read_text(encoding="utf-8")
        for expected in (
            "options.hardware.elysianVfioPassthrough",
            "144d:a80a",
            "144d:a80c",
            "0bda:9210",
            "1235:821a",
            "2972:0047",
            "328f:00e2",
            "0764:0601",
            "0e8d:0717",
            "093a:2533",
            "3434:0b60",
            "10de:2684",
            "10de:22ba",
            "safeRestoreTrap",
            "elysian-vfio-gpu-restore",
        ):
            self.assertIn(expected, text)
        self.assertNotIn("\u2014", text)
        self.assertNotIn("\u2013", text)
        for forbidden in ("serial", "wwn", "PRIVATE KEY", "ghp_", "lin_api_"):
            self.assertNotIn(forbidden.lower(), text.replace("serials", "").lower())

    def test_default_disabled_emits_no_vfio_config(self) -> None:
        data = eval_module_snippet(
            "",
            """{
              enable = sys.config.hardware.elysianVfioPassthrough.enable;
              hasPolicy = builtins.hasAttr "elysian-vfio/policy.json" sys.config.environment.etc;
              hasVfioMod = builtins.elem "vfio_pci" sys.config.boot.kernelModules;
              failedAssertions = failedAssertions;
            }""",
        )
        assert isinstance(data, dict)
        self.assertFalse(data["enable"])
        self.assertFalse(data["hasPolicy"])
        self.assertFalse(data["hasVfioMod"])
        self.assertEqual(data["failedAssertions"], [])

    def test_enabled_cyrene_opt_in_and_gpu_restore_trap(self) -> None:
        data = eval_module_snippet(
            """
              hardware.elysianVfioPassthrough = {
                enable = true;
                iommuVendor = "amd";
                hostBackingBdfs = [ "0000:02:00.0" "0000:03:00.0" ];
                gpuVfio = {
                  enable = true;
                  pciBdfs = [ "0000:01:00.0" "0000:01:00.1" ];
                  safeRestoreTrap = true;
                  hostRestoreDriver = "nvidia";
                };
                usbPassthrough = {
                  rtl9210.enable = true;
                  scarlett4i4 = true;
                  usbAudioAlt = true;
                  webcamC960 = true;
                  upsCyberPower = true;
                  wifiBtMt7925 = true;
                  hidMouse = true;
                  hidKeyboard = true;
                };
              };
            """,
            """{
              failedAssertions = failedAssertions;
              kernelModules = sys.config.boot.kernelModules;
              kernelParams = sys.config.boot.kernelParams;
              modprobe = sys.config.boot.extraModprobeConfig;
              policy = builtins.fromJSON sys.config.environment.etc."elysian-vfio/policy.json".text;
            }""",
        )
        assert isinstance(data, dict)
        self.assertEqual(data["failedAssertions"], [])
        self.assertIn("vfio_pci", data["kernelModules"])
        self.assertIn("amd_iommu=on", data["kernelParams"])
        self.assertIn("options vfio-pci ids=10de:2684,10de:22ba", data["modprobe"])
        policy = data["policy"]
        self.assertEqual(policy["deniedHostStorageIds"], ["144d:a80a", "144d:a80c"])
        self.assertEqual(len(policy["enabledUsbPassthrough"]), 8)
        self.assertTrue(policy["gpuVfio"]["safeRestoreTrap"])
        # Ensure lib.escapeShellArg is not wrapped in double quotes (regression for #5100).
        text = VFIO_NIX.read_text(encoding="utf-8")
        self.assertIn("DRIVER=${lib.escapeShellArg cfg.gpuVfio.hostRestoreDriver}", text)
        self.assertNotIn('DRIVER="${lib.escapeShellArg', text)

    def test_denylisted_storage_and_missing_restore_trap_fail_assertions(self) -> None:
        cases = [
            (
                'hardware.elysianVfioPassthrough = { enable = true; extraVfioPciIds = [ "144d:a80a" ]; };',
                "permanently denylisted",
            ),
            (
                'hardware.elysianVfioPassthrough = { enable = true; extraVfioPciIds = [ "144d:a80c" ]; };',
                "permanently denylisted",
            ),
            (
                'hardware.elysianVfioPassthrough = { enable = true; usbPassthrough.rtl9210 = { enable = true; backingProtectedStorage = true; }; };',
                "backing protected host storage",
            ),
            (
                'hardware.elysianVfioPassthrough = { enable = true; gpuVfio = { enable = true; pciBdfs = [ "0000:01:00.0" "0000:01:00.1" ]; safeRestoreTrap = false; }; };',
                "safeRestoreTrap must be true",
            ),
            (
                'hardware.elysianVfioPassthrough = { enable = true; gpuVfio = { enable = true; pciBdfs = [ "0000:01:00.0" "0000:01:00.1" ]; hostRestoreDriver = "../bad"; }; };',
                "hostRestoreDriver must match",
            ),
            (
                'hardware.elysianVfioPassthrough = { enable = true; gpuVfio = { enable = true; pciBdfs = [ ]; }; };',
                "pciBdfs must be non-empty",
            ),
            (
                'hardware.elysianVfioPassthrough = { enable = true; hostBackingBdfs = [ "0000:01:00.0" ]; gpuVfio = { enable = true; pciBdfs = [ "0000:01:00.0" "0000:01:00.1" ]; }; };',
                "cannot overlap hostBackingBdfs",
            ),
            (
                'hardware.elysianVfioPassthrough = { enable = true; hostBackingBdfs = [ "0000:01:20.0" ]; };',
                "DDDD:BB:DD.F format",
            ),
        ]
        for snippet, expected_msg in cases:
            data = eval_module_snippet(snippet, "{ failedAssertions = failedAssertions; }")
            assert isinstance(data, dict)
            joined = " | ".join(data["failedAssertions"])
            self.assertIn(expected_msg, joined, f"missing '{expected_msg}' in {joined}")


if __name__ == "__main__":
    unittest.main()
