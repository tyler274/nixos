"""Unit and offline nix eval tests for modules/services/elysian-subhost-vm.nix (DAB-1475)."""

import json
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SUBHOST_NIX = REPO_ROOT / "modules" / "services" / "elysian-subhost-vm.nix"
CYRENE_NIX = REPO_ROOT / "hosts" / "cyrene" / "default.nix"


def nix_eval(expr: str) -> object:
    """Evaluate a Nix expression offline and decode JSON output."""
    res = subprocess.run(
        ["nix", "eval", "--offline", "--impure", "--json", "--expr", expr],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        raise AssertionError(f"nix eval failed ({res.returncode}):\n{res.stderr}")
    return json.loads(res.stdout)


def eval_subhost_attrs(extra_cfg: str) -> dict:
    mod_path = str(SUBHOST_NIX)
    expr = f"""
      let
        flake = builtins.getFlake "{REPO_ROOT}";
        lib = flake.inputs.nixpkgs.lib;
        sys = lib.nixosSystem {{
          system = "x86_64-linux";
          modules = [
            {mod_path}
            {{
              networking.hostName = "subhost-test";
              system.stateVersion = "25.11";
              {extra_cfg}
            }}
          ];
        }};
        failed = map (a: a.message) (
          builtins.filter (a: !a.assertion && builtins.match ".*elysianSubhostVm.*" a.message != null) sys.config.assertions
        );
      in {{
        enable = sys.config.services.elysianSubhostVm.enable;
        autoStart = sys.config.services.elysianSubhostVm.autoStart;
        modprobe = sys.config.boot.extraModprobeConfig;
        hasPrepare = builtins.hasAttr "elysian-subhost-prepare" sys.config.systemd.services;
        hasSwtpm = builtins.hasAttr "elysian-subhost-swtpm" sys.config.systemd.services;
        hasVm = builtins.hasAttr "elysian-subhost-vm" sys.config.systemd.services;
        failedAssertions = failed;
        vm = if builtins.hasAttr "elysian-subhost-vm" sys.config.systemd.services then
          let s = sys.config.systemd.services.elysian-subhost-vm; in {{
            requires = s.requires;
            after = s.after;
            wantedBy = s.wantedBy;
            tmpdir = s.environment.TMPDIR;
            execStart = s.serviceConfig.ExecStart;
            protectSystem = s.serviceConfig.ProtectSystem;
            protectHome = s.serviceConfig.ProtectHome;
            privateTmp = s.serviceConfig.PrivateTmp;
            noNewPrivs = s.serviceConfig.NoNewPrivileges;
            capBounding = s.serviceConfig.CapabilityBoundingSet;
            devicePolicy = s.serviceConfig.DevicePolicy;
            rw = s.serviceConfig.ReadWritePaths;
          }} else null;
        swtpm = if builtins.hasAttr "elysian-subhost-swtpm" sys.config.systemd.services then
          let s = sys.config.systemd.services.elysian-subhost-swtpm; in {{
            tmpdir = s.environment.TMPDIR;
            protectSystem = s.serviceConfig.ProtectSystem;
            protectHome = s.serviceConfig.ProtectHome;
            privateTmp = s.serviceConfig.PrivateTmp;
            privateDevices = s.serviceConfig.PrivateDevices;
            noNewPrivs = s.serviceConfig.NoNewPrivileges;
            capBounding = s.serviceConfig.CapabilityBoundingSet;
            rw = s.serviceConfig.ReadWritePaths;
          }} else null;
        prepareScript = if builtins.hasAttr "elysian-subhost-prepare" sys.config.systemd.services
          then sys.config.systemd.services.elysian-subhost-prepare.script
          else null;
      }}
    """
    data = nix_eval(expr)
    assert isinstance(data, dict)
    return data


class ElysianSubhostVmModuleTests(unittest.TestCase):
    def test_static_hygiene_and_cyrene_opt_in_disabled(self) -> None:
        text = SUBHOST_NIX.read_text(encoding="utf-8")
        cyrene_text = CYRENE_NIX.read_text(encoding="utf-8")
        self.assertNotIn("\u2014", text)
        for forbidden in ("ghp_", "lin_api_", "sk-", "PRIVATE KEY"):
            self.assertNotIn(forbidden, text)
        self.assertIn("../../modules/services/elysian-subhost-vm.nix", cyrene_text)
        self.assertIn("services.elysianSubhostVm = {", cyrene_text)
        self.assertIn("enable = false;", cyrene_text)

    def test_default_disabled_creates_no_services(self) -> None:
        data = eval_subhost_attrs("")
        self.assertFalse(data["enable"])
        self.assertFalse(data["autoStart"])
        self.assertFalse(data["hasPrepare"])
        self.assertFalse(data["hasSwtpm"])
        self.assertFalse(data["hasVm"])
        self.assertNotIn("kvm_amd nested=1", data["modprobe"])

    def test_enabled_module_sandboxing_and_agents_storage(self) -> None:
        data = eval_subhost_attrs(
            """
            services.elysianSubhostVm = {
              enable = true;
              philia093EfiPath = "/agents/elysian/base/philia093-x86_64.efi";
            };
            """
        )
        self.assertEqual(data["failedAssertions"], [])
        self.assertIn("options kvm_amd nested=1", data["modprobe"])
        self.assertTrue(data["hasPrepare"])
        self.assertTrue(data["hasSwtpm"])
        self.assertTrue(data["hasVm"])

        vm = data["vm"]
        self.assertEqual(vm["wantedBy"], [])
        self.assertIn("elysian-subhost-prepare.service", vm["requires"])
        self.assertIn("elysian-subhost-swtpm.service", vm["requires"])
        self.assertEqual(vm["tmpdir"], "/agents/elysian/vms/subhost-l1/.tmp")
        self.assertIn("/run/elysian-subhost/qmp.sock", vm["execStart"])
        self.assertIn("/run/elysian-subhost/swtpm.sock", vm["execStart"])
        self.assertIn("/agents/elysian/vms/subhost-l1/l1-root.raw", vm["execStart"])
        self.assertIn("vhost-vsock-pci", vm["execStart"])
        self.assertIn("fat:ro:/agents/elysian/vms/subhost-l1/efi", vm["execStart"])
        self.assertNotIn("/tmp", vm["tmpdir"])
        self.assertNotIn("rpool", vm["execStart"])
        self.assertEqual(vm["protectSystem"], "strict")
        self.assertTrue(vm["protectHome"])
        self.assertTrue(vm["privateTmp"])
        self.assertTrue(vm["noNewPrivs"])
        self.assertEqual(vm["capBounding"], "")
        self.assertEqual(vm["devicePolicy"], "closed")
        for p in vm["rw"]:
            self.assertFalse(p.startswith("/tmp"))
            self.assertFalse(p.startswith("/rpool"))

        swtpm = data["swtpm"]
        self.assertEqual(swtpm["tmpdir"], "/agents/elysian/vms/subhost-l1/.tmp")
        self.assertEqual(swtpm["protectSystem"], "strict")
        self.assertTrue(swtpm["privateDevices"])
        self.assertTrue(swtpm["noNewPrivs"])
        self.assertEqual(swtpm["capBounding"], "")

        prep = data["prepareScript"]
        self.assertIn("findmnt -n -o SOURCE --target", prep)
        self.assertIn("/sys/module/kvm_amd/parameters/nested", prep)
        self.assertIn("zfs clone", prep)
        self.assertIn("BOOTX64.EFI", prep)

    def test_fail_closed_assertions_reject_unsafe_paths_and_posture(self) -> None:
        cases = [
            ('services.elysianSubhostVm = { enable = true; zfsDatasetRoot = "rpool/vms"; };', "zfsDatasetRoot"),
            ('services.elysianSubhostVm = { enable = true; vmDir = "/tmp/subhost"; };', "vmDir"),
            ('services.elysianSubhostVm = { enable = true; tmpDir = "/tmp/subhost-tmp"; };', "tmpDir"),
            ('services.elysianSubhostVm = { enable = true; vmDir = "/agents/elysian/vms/../escape"; };', "vmDir"),
            ('services.elysianSubhostVm = { enable = true; vmDir = "/agents/elysian/vms/.zfs/snapshot/s"; };', "vmDir"),
            ('services.elysianSubhostVm = { enable = true; runtimeDir = "/tmp/qmp"; };', "runtimeDir"),
            ('services.elysianSubhostVm = { enable = true; secureBoot = true; requireTpm2 = false; };', "secureBoot"),
            ('services.elysianSubhostVm = { enable = true; vsockCid = 2; };', "vsockCid"),
            ('services.elysianSubhostVm = { enable = true; activeDataset = "agents/elysian/vms/base"; };', "activeDataset"),
        ]
        for cfg, needle in cases:
            with self.subTest(needle=needle, cfg=cfg):
                data = eval_subhost_attrs(cfg)
                self.assertTrue(
                    any(needle in msg for msg in data["failedAssertions"]),
                    f"Expected assertion mentioning {needle!r}, got {data['failedAssertions']}",
                )


if __name__ == "__main__":
    unittest.main()
