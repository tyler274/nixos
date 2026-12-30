"""Unit and offline nix eval tests for upstream elysian-realm elysianSubhostVm module (DAB-1475)."""

import json
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CYRENE_NIX = REPO_ROOT / "hosts" / "cyrene" / "default.nix"
SUBHOST_CFG_NIX = REPO_ROOT / "hosts" / "cyrene" / "subhost-l1.nix"
UPSTREAM_MOD_EXPR = "flake.inputs.elysian-realm.nixosModules.elysianSubhostVm"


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
    expr = f"""
      let
        flake = builtins.getFlake "{REPO_ROOT}";
        lib = flake.inputs.nixpkgs.lib;
        sys = lib.nixosSystem {{
          system = "x86_64-linux";
          modules = [
            {UPSTREAM_MOD_EXPR}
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
        hasVirtiofsd = builtins.hasAttr "elysian-subhost-virtiofsd" sys.config.systemd.services;
        hasVm = builtins.hasAttr "elysian-subhost-vm" sys.config.systemd.services;
        pkgNames = map (p: p.name) sys.config.environment.systemPackages;
        sshCliText = let m = builtins.filter (p: p.name == "elysian-subhost-ssh") sys.config.environment.systemPackages; in if m == [] then null else (builtins.head m).text;
        resetCliText = let m = builtins.filter (p: p.name == "elysian-subhost-reset") sys.config.environment.systemPackages; in if m == [] then null else (builtins.head m).text;
        failedAssertions = failed;
        virtiofsd = if builtins.hasAttr "elysian-subhost-virtiofsd" sys.config.systemd.services then
          let s = sys.config.systemd.services.elysian-subhost-virtiofsd; in {{
            execStart = s.serviceConfig.ExecStart;
            protectSystem = s.serviceConfig.ProtectSystem;
            protectHome = s.serviceConfig.ProtectHome;
            privateTmp = s.serviceConfig.PrivateTmp;
            privateDevices = s.serviceConfig.PrivateDevices;
            noNewPrivs = s.serviceConfig.NoNewPrivileges;
            capBounding = s.serviceConfig.CapabilityBoundingSet;
            restrictNamespaces = s.serviceConfig.RestrictNamespaces;
            bindRo = s.serviceConfig.BindReadOnlyPaths;
            rw = s.serviceConfig.ReadWritePaths;
          }} else null;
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
    def test_static_hygiene_and_cyrene_activation(self) -> None:
        import re

        cyrene_text = CYRENE_NIX.read_text(encoding="utf-8")
        subhost_cfg_text = SUBHOST_CFG_NIX.read_text(encoding="utf-8")
        self.assertNotIn("\u2014", subhost_cfg_text)
        for forbidden in ("ghp_", "lin_api_", "PRIVATE KEY"):
            self.assertNotIn(forbidden, subhost_cfg_text)
        self.assertIsNone(re.search(r"\bsk-[A-Za-z0-9]{20,}", subhost_cfg_text))
        self.assertIn("./subhost-l1.nix", cyrene_text)
        self.assertIn("inputs.elysian-realm.nixosModules.elysianDevEnv", subhost_cfg_text)
        self.assertIn("enable = true;", subhost_cfg_text)
        self.assertIn("autoStart = false;", subhost_cfg_text)
        self.assertIn("sshForwardPort = 2222;", subhost_cfg_text)
        self.assertIn('sharedCacheReadOnlyDir = "/agents/elysian/cache";', subhost_cfg_text)

    def test_default_disabled_creates_no_services(self) -> None:
        data = eval_subhost_attrs("")
        self.assertFalse(data["enable"])
        self.assertFalse(data["autoStart"])
        self.assertFalse(data["hasPrepare"])
        self.assertFalse(data["hasSwtpm"])
        self.assertFalse(data["hasVirtiofsd"])
        self.assertFalse(data["hasVm"])
        self.assertNotIn("kvm_amd nested=1", data["modprobe"])

    def test_enabled_module_sandboxing_and_agents_storage(self) -> None:
        fake_pub = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBeBvlXnNHWV5nhvbyvTG0xe+41dxNtX9l/QRPDqOD8s elysian-test"
        fake_sk = "sk-ssh-ed25519@openssh.com AAAAGnNrLXNzaC1lZDI1NTE5QG9wZW5zc2guY29tAAAAIBeBvlXnNHWV5nhvbyvTG0xe+41dxNtX9l/QRPDqOD8s test-sk"
        data = eval_subhost_attrs(
            f"""
            services.elysianSubhostVm = {{
              enable = true;
              sshForwardPort = 2222;
              baseImagePackage = {{
                type = "derivation";
                name = "fake-l1-image";
                outPath = "/nix/store/00000000000000000000000000000000-fake-l1-image";
              }};
              authorizedKeys = [
                "{fake_pub}"
                "{fake_sk}"
              ];
              authorizedKeysFile = "/agents/elysian/vms/authorized_keys";
              sharedCacheReadOnlyDir = "/agents/elysian/cache";
              philia093EfiPath = "/agents/elysian/base/philia093-x86_64.efi";
            }};
            """
        )
        self.assertEqual(data["failedAssertions"], [])
        self.assertIn("options kvm_amd nested=1", data["modprobe"])
        self.assertTrue(data["hasPrepare"])
        self.assertTrue(data["hasSwtpm"])
        self.assertTrue(data["hasVirtiofsd"])
        self.assertTrue(data["hasVm"])
        self.assertIn("elysian-subhost-ssh", data["pkgNames"])
        self.assertIn("elysian-subhost-reset", data["pkgNames"])
        self.assertIn("elysian@127.0.0.1", data["sshCliText"])
        self.assertIn("StrictHostKeyChecking=accept-new", data["sshCliText"])
        self.assertIn("-p 2222", data["sshCliText"])
        self.assertIn("findmnt -n -o SOURCE --target", data["resetCliText"])
        self.assertIn("--refresh-base", data["resetCliText"])
        self.assertIn("zfs destroy", data["resetCliText"])
        self.assertIn('zfs destroy -r "$active_ds"', data["resetCliText"])
        self.assertNotIn("zfs destroy -f", data["resetCliText"])

        vm = data["vm"]
        self.assertEqual(vm["wantedBy"], [])
        self.assertIn("elysian-subhost-prepare.service", vm["requires"])
        self.assertIn("elysian-subhost-swtpm.service", vm["requires"])
        self.assertIn("elysian-subhost-virtiofsd.service", vm["requires"])
        self.assertEqual(vm["tmpdir"], "/agents/elysian/vms/subhost-l1/.tmp")
        self.assertIn("/run/elysian-subhost/qmp.sock", vm["execStart"])
        self.assertIn("/run/elysian-subhost/swtpm.sock", vm["execStart"])
        self.assertIn("/agents/elysian/vms/subhost-l1/l1-root.raw", vm["execStart"])
        self.assertIn("vhost-vsock-pci", vm["execStart"])
        self.assertIn("hostfwd=tcp:127.0.0.1:2222-:22", vm["execStart"])
        self.assertNotIn("0.0.0.0", vm["execStart"])
        self.assertIn("virtio-net-pci,netdev=l1net", vm["execStart"])
        self.assertIn("fat:ro:/run/elysian-subhost/seed", vm["execStart"])
        self.assertIn("memory-backend-memfd,id=mem,size=32768M,share=on", vm["execStart"])
        self.assertIn("vhost-user-fs-pci,chardev=chrcache,tag=elysian-cache", vm["execStart"])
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

        vfs = data["virtiofsd"]
        self.assertIn("--readonly", vfs["execStart"])
        self.assertIn("--sandbox=none", vfs["execStart"])
        self.assertIn("--seccomp=kill", vfs["execStart"])
        self.assertIn("--shared-dir=/agents/elysian/cache", vfs["execStart"])
        self.assertEqual(vfs["protectSystem"], "strict")
        self.assertTrue(vfs["protectHome"])
        self.assertTrue(vfs["privateTmp"])
        self.assertTrue(vfs["privateDevices"])
        self.assertTrue(vfs["noNewPrivs"])
        self.assertEqual(vfs["capBounding"], "")
        self.assertTrue(vfs["restrictNamespaces"])
        self.assertEqual(vfs["bindRo"], ["/agents/elysian/cache"])
        for p in vfs["rw"]:
            self.assertNotEqual(p, "/agents/elysian/cache")

        prep = data["prepareScript"]
        self.assertIn("findmnt -n -o SOURCE --target", prep)
        self.assertIn("/sys/module/kvm_amd/parameters/nested", prep)
        self.assertIn("zfs create -o mountpoint=", prep)
        self.assertIn("cp --reflink=auto", prep)
        self.assertIn("sha256sum", prep)
        self.assertIn("trap 'rm -f \"$tmp_img\"' EXIT", prep)
        self.assertIn("org.elysian:image-path=", prep)
        self.assertIn("zfs clone", prep)
        self.assertIn("if [ -L /agents/elysian/vms/subhost-l1/l1-root.raw ]; then", prep)
        self.assertIn("refusing symlink disk image", prep)
        self.assertIn("chown elysian-subhost:elysian-subhost /agents/elysian/vms/subhost-l1/l1-root.raw", prep)
        self.assertIn("chmod 0640 /agents/elysian/vms/subhost-l1/l1-root.raw", prep)
        self.assertIn("BOOTX64.EFI", prep)
        self.assertIn("elif [ -f /agents/elysian/vms/authorized_keys ]; then", prep)
        self.assertIn("refusing symlink authorizedKeysFile", prep)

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
            ('services.elysianSubhostVm = { enable = true; sshForwardPort = 80; };', "sshForwardPort"),
            ('services.elysianSubhostVm = { enable = true; authorizedKeys = [ "command=\\"id\\" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBeBvlXnNHWV5nhvbyvTG0xe+41dxNtX9l/QRPDqOD8s x" ]; };', "authorizedKeys"),
            ('services.elysianSubhostVm = { enable = true; authorizedKeys = [ "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQ test" ]; };', "authorizedKeys"),
            ('services.elysianSubhostVm = { enable = true; authorizedKeys = [ "ssh-ed25519 short" ]; };', "authorizedKeys"),
            ('services.elysianSubhostVm = { enable = true; authorizedKeys = [ "-----BEGIN OPENSSH PRIVATE KEY-----" ]; };', "authorizedKeys"),
            ('services.elysianSubhostVm = { enable = true; authorizedKeys = [ "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBeBvlXnNHWV5nhvbyvTG0xe+41dxNtX9l/QRPDqOD8s\\nevil" ]; };', "authorizedKeys"),
            ('services.elysianSubhostVm = { enable = true; authorizedKeysFile = "/tmp/authorized_keys"; };', "authorizedKeysFile"),
            ('services.elysianSubhostVm = { enable = true; authorizedKeysFile = "/var/tmp/authorized_keys"; };', "authorizedKeysFile"),
            ('services.elysianSubhostVm = { enable = true; authorizedKeysFile = "/agents/elysian/vms/../authorized_keys"; };', "authorizedKeysFile"),
            ('services.elysianSubhostVm = { enable = true; authorizedKeysFile = "/agents/elysian/vms/.zfs/authorized_keys"; };', "authorizedKeysFile"),
            ('services.elysianSubhostVm = { enable = true; authorizedKeysFile = "/agents/elysian/vms/id_ed25519"; };', "authorizedKeysFile"),
            ('services.elysianSubhostVm = { enable = true; authorizedKeysFile = "/agents/elysian/vms/slicer_key.pem"; };', "authorizedKeysFile"),
            ('services.elysianSubhostVm = { enable = true; authorizedKeysFile = "/agents/elysian/vms/pat.token"; };', "authorizedKeysFile"),
            ('services.elysianSubhostVm = { enable = true; sharedCacheReadOnlyDir = "/tmp/cache"; };', "sharedCacheReadOnlyDir"),
            ('services.elysianSubhostVm = { enable = true; sharedCacheReadOnlyDir = "/rpool/cache"; };', "sharedCacheReadOnlyDir"),
            ('services.elysianSubhostVm = { enable = true; sharedCacheReadOnlyDir = "/agents/elysian/vms/cache"; };', "sharedCacheReadOnlyDir"),
            ('services.elysianSubhostVm = { enable = true; sharedCacheReadOnlyDir = "/agents/elysian/cache/../src"; };', "sharedCacheReadOnlyDir"),
            ('services.elysianSubhostVm = { enable = true; sharedCacheReadOnlyDir = "/agents/elysian/cache/.zfs/snap"; };', "sharedCacheReadOnlyDir"),
            ('services.elysianSubhostVm = { enable = true; sharedCacheReadOnlyDir = "/agents/elysian/cache,evil"; };', "sharedCacheReadOnlyDir"),
        ]
        nix_cases = "\n".join(
            f"{{ idx = {i}; msg = map (a: a.message) (builtins.filter (a: !a.assertion && builtins.match \".*elysianSubhostVm.*\" a.message != null) (evalCfg ({{ {cfg} }})).config.assertions); }}"
            for i, (cfg, _) in enumerate(cases)
        )
        expr = f"""
          let
            flake = builtins.getFlake "{REPO_ROOT}";
            lib = flake.inputs.nixpkgs.lib;
            pkgs = flake.inputs.nixpkgs.legacyPackages.x86_64-linux;
            stubs = {{
              options.assertions = lib.mkOption {{ type = lib.types.listOf lib.types.attrs; default = [ ]; }};
              options.boot = {{
                extraModprobeConfig = lib.mkOption {{ type = lib.types.lines; default = ""; }};
                zfs.package = lib.mkOption {{ type = lib.types.package; default = pkgs.hello; }};
              }};
              options.environment.systemPackages = lib.mkOption {{ type = lib.types.listOf lib.types.package; default = [ ]; }};
              options.systemd = {{
                tmpfiles.rules = lib.mkOption {{ type = lib.types.listOf lib.types.str; default = [ ]; }};
                services = lib.mkOption {{ type = lib.types.attrs; default = {{ }}; }};
              }};
              options.security.polkit = {{
                enable = lib.mkOption {{ type = lib.types.bool; default = false; }};
                extraConfig = lib.mkOption {{ type = lib.types.lines; default = ""; }};
              }};
              options.users = {{
                groups = lib.mkOption {{ type = lib.types.attrs; default = {{ }}; }};
                users = lib.mkOption {{ type = lib.types.attrs; default = {{ }}; }};
              }};
              config._module.args = {{ inherit pkgs; }};
            }};
            evalCfg = extra: lib.evalModules {{
              modules = [
                {UPSTREAM_MOD_EXPR}
                stubs
                extra
              ];
            }};
          in [
            {nix_cases}
          ]
        """
        results = nix_eval(expr)
        assert isinstance(results, list) and len(results) == len(cases)
        for (cfg, needle), row in zip(cases, results):
            with self.subTest(needle=needle, cfg=cfg):
                msgs = row["msg"]
                self.assertTrue(
                    any(needle in m for m in msgs),
                    f"Expected assertion mentioning {needle!r}, got {msgs}",
                )


if __name__ == "__main__":
    unittest.main()
