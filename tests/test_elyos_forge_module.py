"""Unit tests for modules/nixos/elyos-forge.nix (DAB-1018, DAB-1012)."""

import json
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
FORGE_NIX = REPO_ROOT / "modules" / "nixos" / "elyos-forge.nix"


def nix_eval_module(expr: str) -> object:
    """Evaluate a Nix expression against modules/nixos/elyos-forge.nix."""
    res = subprocess.run(
        [
            "nix",
            "eval",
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


class ElyosForgeModuleTests(unittest.TestCase):
    def test_module_static_sandboxing_and_hygiene(self) -> None:
        text = FORGE_NIX.read_text(encoding="utf-8")
        for expected in (
            "options.services.elyosForge",
            "enable = lib.mkEnableOption",
            'ProtectSystem = "strict";',
            "ProtectHome = true;",
            "PrivateTmp = true;",
            "PrivateDevices = true;",
            "NoNewPrivileges = true;",
            'CapabilityBoundingSet = "";',
            "RestrictSUIDSGID = true;",
            "RestrictNamespaces = true;",
            "systemd.tmpfiles.rules",
            '"systemd-tmpfiles-setup.service"',
            "unitConfig.ConditionPathExists",
            "elyos-forge-git",
            "elyos-forge-irontomb",
            "elyos-forge-ci",
            "elyos-forge-mirror",
        ):
            self.assertIn(expected, text)
        self.assertNotIn("\u2014", text)
        for forbidden in ("ghp_", "lin_api_", "sk-", "PRIVATE KEY"):
            self.assertNotIn(forbidden, text)

    def test_default_disabled_creates_no_services(self) -> None:
        mod_path = str(FORGE_NIX)
        expr = f"""
          let
            flake = builtins.getFlake "{REPO_ROOT}";
            lib = flake.inputs.nixpkgs.lib;
            sys = lib.nixosSystem {{
              system = "x86_64-linux";
              modules = [
                {mod_path}
                {{
                  networking.hostName = "forge-test";
                  system.stateVersion = "25.05";
                }}
              ];
            }};
          in {{
            enable = sys.config.services.elyosForge.enable;
            zfsEnable = sys.config.services.elyosForge.zfs.enable;
            hasGit = builtins.hasAttr "elyos-forge-git" sys.config.systemd.services;
            hasIrontomb = builtins.hasAttr "elyos-forge-irontomb" sys.config.systemd.services;
            hasCi = builtins.hasAttr "elyos-forge-ci" sys.config.systemd.services;
            hasMirror = builtins.hasAttr "elyos-forge-mirror" sys.config.systemd.services;
          }}
        """
        data = nix_eval_module(expr)
        assert isinstance(data, dict)
        self.assertFalse(data["enable"])
        self.assertFalse(data["zfsEnable"])
        self.assertFalse(data["hasGit"])
        self.assertFalse(data["hasIrontomb"])
        self.assertFalse(data["hasCi"])
        self.assertFalse(data["hasMirror"])

    def test_enabled_services_are_sandboxed_tmpfiles_ordered_and_secret_gated(self) -> None:
        mod_path = str(FORGE_NIX)
        expr = f"""
          let
            flake = builtins.getFlake "{REPO_ROOT}";
            lib = flake.inputs.nixpkgs.lib;
            sys = lib.nixosSystem {{
              system = "x86_64-linux";
              modules = [
                {mod_path}
                {{
                  networking.hostName = "forge-host";
                  system.stateVersion = "25.05";
                  services.elyosForge = {{
                    enable = true;
                    zfs.enable = true;
                  }};
                }}
              ];
            }};
            pick = name: let s = sys.config.systemd.services.${{name}}; in {{
              after = s.after;
              cond = s.unitConfig.ConditionPathExists;
              protectSystem = s.serviceConfig.ProtectSystem;
              protectHome = s.serviceConfig.ProtectHome;
              privateTmp = s.serviceConfig.PrivateTmp;
              privateDevices = s.serviceConfig.PrivateDevices;
              noNewPrivs = s.serviceConfig.NoNewPrivileges;
              capBounding = s.serviceConfig.CapabilityBoundingSet;
              rw = s.serviceConfig.ReadWritePaths;
            }};
          in {{
            tmpfiles = builtins.filter (r: builtins.match ".*elyos-forge.*" r != null) sys.config.systemd.tmpfiles.rules;
            git = pick "elyos-forge-git";
            irontomb = pick "elyos-forge-irontomb";
            ci = pick "elyos-forge-ci";
            mirror = pick "elyos-forge-mirror";
            gitZfsDataset = sys.config.systemd.services.elyos-forge-git.environment.ELYOS_FORGE_ZFS_REPOS_DATASET;
            failedForgeAssertions = map (a: a.message) (
              builtins.filter (a: !a.assertion && builtins.match ".*elyosForge.*" a.message != null) sys.config.assertions
            );
          }}
        """
        data = nix_eval_module(expr)
        assert isinstance(data, dict)
        self.assertEqual(data["failedForgeAssertions"], [])
        self.assertEqual(data["gitZfsDataset"], "rpool/elyos-forge/repos")
        expected_tmpfiles = [
            "d /var/lib/elyos-forge 0750 root elyos-forge -",
            "d /var/lib/elyos-forge/secrets 0750 root elyos-forge -",
            "d /var/lib/elyos-forge/repos 0750 elyos-forge elyos-forge -",
            "d /var/lib/elyos-forge/irontomb 0750 elyos-forge elyos-forge -",
            "d /var/lib/elyos-forge/ci 0750 elyos-forge elyos-forge -",
            "d /var/lib/elyos-forge/mirror 0750 elyos-forge elyos-forge -",
        ]
        for rule in expected_tmpfiles:
            self.assertIn(rule, data["tmpfiles"])
        for svc_name in ("git", "irontomb", "ci", "mirror"):
            svc = data[svc_name]
            self.assertIn("systemd-tmpfiles-setup.service", svc["after"])
            self.assertTrue(len(svc["cond"]) >= 2)
            self.assertEqual(svc["protectSystem"], "strict")
            self.assertTrue(svc["protectHome"])
            self.assertTrue(svc["privateTmp"])
            self.assertTrue(svc["privateDevices"])
            self.assertTrue(svc["noNewPrivs"])
            self.assertEqual(svc["capBounding"], "")
            self.assertTrue(len(svc["rw"]) == 1)


if __name__ == "__main__":
    unittest.main()
