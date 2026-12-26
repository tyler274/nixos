"""Unit tests for modules/nixos/elyos-forge.nix (DAB-1018, DAB-1012, DAB-1482)."""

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


class ElyosForgeModuleTests(unittest.TestCase):
    def test_module_static_sandboxing_mount_guard_and_hygiene(self) -> None:
        text = FORGE_NIX.read_text(encoding="utf-8")
        for expected in (
            "options.services.elyosForge",
            "enable = lib.mkEnableOption",
            'default = "/agents/elysian/forge";',
            "elyos-forge-dirs",
            "findmnt -n -o SOURCE --target",
            "agents/*",
            "shadowMode = lib.mkOption",
            "ELYOS_FORGE_SHADOW_MODE",
            'ProtectSystem = "strict";',
            "ProtectHome = true;",
            "PrivateTmp = true;",
            "PrivateDevices = true;",
            "NoNewPrivileges = true;",
            'CapabilityBoundingSet = "";',
            "RestrictSUIDSGID = true;",
            "RestrictNamespaces = true;",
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
            shadowMode = sys.config.services.elyosForge.shadowMode;
            stateDir = sys.config.services.elyosForge.stateDir;
            zfsEnable = sys.config.services.elyosForge.zfs.enable;
            zfsPool = sys.config.services.elyosForge.zfs.pool;
            hasDirs = builtins.hasAttr "elyos-forge-dirs" sys.config.systemd.services;
            hasGit = builtins.hasAttr "elyos-forge-git" sys.config.systemd.services;
            hasIrontomb = builtins.hasAttr "elyos-forge-irontomb" sys.config.systemd.services;
            hasCi = builtins.hasAttr "elyos-forge-ci" sys.config.systemd.services;
            hasMirror = builtins.hasAttr "elyos-forge-mirror" sys.config.systemd.services;
          }}
        """
        data = nix_eval_module(expr)
        assert isinstance(data, dict)
        self.assertFalse(data["enable"])
        self.assertTrue(data["shadowMode"])
        self.assertEqual(data["stateDir"], "/agents/elysian/forge")
        self.assertFalse(data["zfsEnable"])
        self.assertEqual(data["zfsPool"], "agents")
        for key in ("hasDirs", "hasGit", "hasIrontomb", "hasCi", "hasMirror"):
            self.assertFalse(data[key])

    def test_enabled_services_use_agents_forge_mount_guard_and_shadow_mode(self) -> None:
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
              requires = s.requires;
              cond = s.unitConfig.ConditionPathExists;
              shadowMode = s.environment.ELYOS_FORGE_SHADOW_MODE;
              tmpdir = s.environment.TMPDIR;
              protectSystem = s.serviceConfig.ProtectSystem;
              protectHome = s.serviceConfig.ProtectHome;
              privateTmp = s.serviceConfig.PrivateTmp;
              privateDevices = s.serviceConfig.PrivateDevices;
              noNewPrivs = s.serviceConfig.NoNewPrivileges;
              capBounding = s.serviceConfig.CapabilityBoundingSet;
              rw = s.serviceConfig.ReadWritePaths;
            }};
          in {{
            dirsAfter = sys.config.systemd.services.elyos-forge-dirs.after;
            dirsRequires = sys.config.systemd.services.elyos-forge-dirs.requires;
            dirsScript = sys.config.systemd.services.elyos-forge-dirs.script;
            git = pick "elyos-forge-git";
            irontomb = pick "elyos-forge-irontomb";
            ci = pick "elyos-forge-ci";
            mirror = pick "elyos-forge-mirror";
            gitZfsDataset = sys.config.systemd.services.elyos-forge-git.environment.ELYOS_FORGE_ZFS_REPOS_DATASET;
            gitSnapshot = sys.config.systemd.services.elyos-forge-git.environment.ELYOS_FORGE_ZFS_SNAPSHOT_ON_PUSH;
            dbZfsDataset = sys.config.systemd.services.elyos-forge-irontomb.environment.ELYOS_FORGE_ZFS_DB_DATASET;
            ciZfsDataset = sys.config.systemd.services.elyos-forge-ci.environment.ELYOS_FORGE_ZFS_ARTIFACTS_DATASET;
            failedForgeAssertions = map (a: a.message) (
              builtins.filter (a: !a.assertion && builtins.match ".*elyosForge.*" a.message != null) sys.config.assertions
            );
          }}
        """
        data = nix_eval_module(expr)
        assert isinstance(data, dict)
        self.assertEqual(data["failedForgeAssertions"], [])
        self.assertEqual(data["gitZfsDataset"], "agents/elysian/forge/repos")
        self.assertEqual(data["gitSnapshot"], "true")
        self.assertEqual(data["dbZfsDataset"], "agents/elysian/forge/irontomb")
        self.assertEqual(data["ciZfsDataset"], "agents/elysian/forge/ci-artifacts")
        self.assertIn("agents-pool.service", data["dirsAfter"])
        self.assertIn("agents-pool.service", data["dirsRequires"])
        self.assertIn("findmnt -n -o SOURCE --target", data["dirsScript"])
        self.assertIn("agents/*", data["dirsScript"])
        expected_rw = {
            "git": ["/agents/elysian/forge/repos", "/agents/elysian/forge/tmp-git"],
            "irontomb": [
                "/agents/elysian/forge/irontomb",
                "/agents/elysian/forge/tmp-irontomb",
            ],
            "ci": ["/agents/elysian/forge/ci", "/agents/elysian/forge/tmp-ci"],
            "mirror": [
                "/agents/elysian/forge/mirror",
                "/agents/elysian/forge/tmp-mirror",
            ],
        }
        for svc_name, rw in expected_rw.items():
            svc = data[svc_name]
            self.assertIn("elyos-forge-dirs.service", svc["after"])
            self.assertIn("elyos-forge-dirs.service", svc["requires"])
            self.assertIn("agents-pool.service", svc["requires"])
            self.assertEqual(svc["shadowMode"], "true")
            self.assertEqual(svc["tmpdir"], f"/agents/elysian/forge/tmp-{svc_name}")
            self.assertIn(svc["tmpdir"], svc["rw"])
            self.assertTrue(len(svc["cond"]) >= 2)
            self.assertEqual(svc["protectSystem"], "strict")
            self.assertTrue(svc["protectHome"])
            self.assertTrue(svc["privateTmp"])
            self.assertTrue(svc["privateDevices"])
            self.assertTrue(svc["noNewPrivs"])
            self.assertEqual(svc["capBounding"], "")
            self.assertEqual(svc["rw"], rw)
            self.assertNotIn("/agents/elysian/forge/secrets", svc["rw"])

    def test_mismatched_pool_under_agents_fails_assertion(self) -> None:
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
                  networking.hostName = "forge-bad";
                  system.stateVersion = "25.05";
                  services.elyosForge = {{
                    enable = true;
                    zfs = {{
                      enable = true;
                      pool = "rpool";
                      rootDataset = "rpool/elyos-forge";
                    }};
                  }};
                }}
              ];
            }};
          in map (a: a.message) (
            builtins.filter (a: !a.assertion && builtins.match ".*elyosForge.*" a.message != null) sys.config.assertions
          )
        """
        failed = nix_eval_module(expr)
        assert isinstance(failed, list)
        self.assertTrue(any("agents" in msg for msg in failed))


if __name__ == "__main__":
    unittest.main()
