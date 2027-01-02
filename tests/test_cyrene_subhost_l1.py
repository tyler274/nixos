"""Unit and offline Nix evaluation checks for Cyrene L1 sub-host activation (DAB-1531)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CYRENE_DEFAULT = REPO_ROOT / "hosts" / "cyrene" / "default.nix"
CYRENE_SUBHOST = REPO_ROOT / "hosts" / "cyrene" / "subhost-l1.nix"
CYRENE_RUNNERS = REPO_ROOT / "hosts" / "cyrene" / "github-runners.nix"
CYRENE_VM_CI = REPO_ROOT / "tests" / "cyrene-vm-ci.nix"

EXPECTED_RUNNERS = {
    "elysia": "https://github.com/tyler274/Elysia",
    "elysia-2": "https://github.com/tyler274/Elysia",
    "elysia-3": "https://github.com/tyler274/Elysia",
    "elysian-realm": "https://github.com/tyler274/elysian-realm",
    "elysian-realm-2": "https://github.com/tyler274/elysian-realm",
    "nixos": "https://github.com/tyler274/nixos",
    "nixos-2": "https://github.com/tyler274/nixos",
}


def _nix_eval_json(expr: str) -> object:
    env = dict(os.environ)
    if Path("/agents/elysian/host/tmp").is_dir():
        env.setdefault("TMPDIR", "/agents/elysian/host/tmp")
    proc = subprocess.run(
        ["nix", "eval", "--no-write-lock-file", "--impure", "--json", "--expr", expr],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


class TestCyreneSubhostL1(unittest.TestCase):
    def test_cyrene_default_imports_subhost_l1_and_keeps_all_7_runners(self) -> None:
        default_text = CYRENE_DEFAULT.read_text(encoding="utf-8")
        self.assertIn("./subhost-l1.nix", default_text)
        self.assertIn("./github-runners.nix", default_text)

        subhost_text = CYRENE_SUBHOST.read_text(encoding="utf-8")
        self.assertIn("inputs.elysian-realm.nixosModules.elysianDevEnv", subhost_text)

        runners_text = CYRENE_RUNNERS.read_text(encoding="utf-8")
        repos_match = re.search(r"repos\s*=\s*\{(.*?)\};", runners_text, re.DOTALL)
        self.assertIsNotNone(repos_match)
        entries = dict(re.findall(r'([a-z0-9-]+)\s*=\s*"([^"]+)"\s*;', repos_match.group(1)))
        self.assertEqual(entries, EXPECTED_RUNNERS)
        self.assertEqual(len(entries), 7)

        vm_ci_text = CYRENE_VM_CI.read_text(encoding="utf-8")
        self.assertIn("services.elysianSubhostVm.enable = lib.mkForce false;", vm_ci_text)

    def test_subhost_l1_config_has_no_secrets_or_serials(self) -> None:
        lines = [
            ln
            for ln in CYRENE_SUBHOST.read_text(encoding="utf-8").splitlines()
            if not ln.lstrip().startswith("#")
        ]
        code_text = "\n".join(lines)
        for forbidden in ("/tmp", "/var/lib/sbctl", "/etc/zfs/keys", "pat.token", "/dev/disk/by-id"):
            self.assertNotIn(forbidden, code_text)

    def test_cyrene_subhost_eval_and_assertions(self) -> None:
        expr = f"""
        let
          flake = builtins.getFlake "path:{REPO_ROOT}";
          c = flake.nixosConfigurations.Cyrene.config;
          vm = c.services.elysianSubhostVm;
          svcs = c.systemd.services;
          failed = map (a: a.message) (builtins.filter (a: !a.assertion) c.assertions);
        in {{
          inherit failed;
          enable = vm.enable;
          autoStart = vm.autoStart;
          vcpus = vm.vcpus;
          memoryMiB = vm.memoryMiB;
          vsockCid = vm.vsockCid;
          requireNestedVirt = vm.requireNestedVirt;
          requireTpm2 = vm.requireTpm2;
          secureBoot = vm.secureBoot;
          vmDir = vm.vmDir;
          tmpDir = vm.tmpDir;
          zfsDatasetRoot = vm.zfsDatasetRoot;
          activeDataset = vm.activeDataset;
          baseDataset = vm.baseDataset;
          runnerCount = builtins.length (builtins.attrNames c.services.elyosGithubRunners.repos);
          hasPrepare = svcs ? elysian-subhost-prepare;
          hasSwtpm = svcs ? elysian-subhost-swtpm;
          hasVirtiofsd = svcs ? elysian-subhost-virtiofsd;
          hasVm = svcs ? elysian-subhost-vm;
          vmWantedBy = svcs.elysian-subhost-vm.wantedBy;
          vmExecStart = svcs.elysian-subhost-vm.serviceConfig.ExecStart;
          prepareScript = svcs.elysian-subhost-prepare.script;
          virtiofsExecStart = svcs.elysian-subhost-virtiofsd.serviceConfig.ExecStart;
          hasBaseImagePackage = vm.baseImagePackage != null;
          baseImageName = if vm.baseImagePackage != null then vm.baseImagePackage.name else null;
          authorizedKeys = vm.authorizedKeys;
          moleAuthorizedKeys = c.services.mole-sandbox.authorizedKeys;
          pkgNames = map (p: p.name) c.environment.systemPackages;
          sshForwardPort = vm.sshForwardPort;
          authorizedKeysFile = vm.authorizedKeysFile;
          sharedCacheReadOnlyDir = vm.sharedCacheReadOnlyDir;
          hasNestedModprobe = builtins.match ".*options kvm_amd nested=1.*" c.boot.extraModprobeConfig != null;
          logAclRules = builtins.filter (r: builtins.match ".*u:luluco:.*" r != null && builtins.match ".*agents/elysian/vms.*" r != null) c.systemd.tmpfiles.rules;
        }}
        """
        data = _nix_eval_json(expr)
        assert isinstance(data, dict)
        self.assertEqual(data["failed"], [])
        self.assertEqual(data["enable"], True)
        self.assertEqual(data["autoStart"], False)
        self.assertEqual(data["vcpus"], 8)
        self.assertEqual(data["memoryMiB"], 32768)
        self.assertEqual(data["vsockCid"], 3)
        self.assertEqual(data["requireNestedVirt"], True)
        self.assertEqual(data["requireTpm2"], True)
        self.assertEqual(data["secureBoot"], True)
        self.assertTrue(data["vmDir"].startswith("/agents/elysian/vms/"))
        self.assertTrue(data["tmpDir"].startswith("/agents/elysian/vms/"))
        self.assertEqual(data["zfsDatasetRoot"], "agents/elysian/vms")
        self.assertTrue(data["activeDataset"].startswith("agents/elysian/vms/"))
        self.assertTrue(data["baseDataset"].startswith("agents/elysian/vms/"))
        self.assertEqual(data["runnerCount"], 7)
        self.assertEqual(data["hasPrepare"], True)
        self.assertEqual(data["hasSwtpm"], True)
        self.assertEqual(data["hasVirtiofsd"], True)
        self.assertEqual(data["hasVm"], True)
        self.assertEqual(data["vmWantedBy"], [])
        self.assertEqual(data["hasBaseImagePackage"], True)
        self.assertEqual(data["baseImageName"], "elysian-subhost-l1-image")
        cyrene_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGrRFYG3kN1QpM3wReZrLNlOxxD8xAfkJghEBAzU6iym luluco@cyrene"
        self.assertTrue(len(data["authorizedKeys"]) >= 2)
        self.assertEqual(data["authorizedKeys"], data["moleAuthorizedKeys"] + [cyrene_key])
        self.assertIn(cyrene_key, data["authorizedKeys"])
        self.assertIn("if [ -L /agents/elysian/vms/subhost-l1/l1-root.raw ]; then", data["prepareScript"])
        self.assertIn("refusing symlink disk image", data["prepareScript"])
        self.assertIn("chown elysian-subhost:elysian-subhost /agents/elysian/vms/subhost-l1/l1-root.raw", data["prepareScript"])
        self.assertIn("chmod 0640 /agents/elysian/vms/subhost-l1/l1-root.raw", data["prepareScript"])
        self.assertIn("elysian-subhost-ssh", data["pkgNames"])
        self.assertIn("elysian-subhost-reset", data["pkgNames"])
        self.assertIn("cp --reflink=auto", data["prepareScript"])
        self.assertIn("sha256sum", data["prepareScript"])
        self.assertIn("org.elysian:image-path=", data["prepareScript"])
        self.assertEqual(data["sshForwardPort"], 2222)
        self.assertEqual(data["authorizedKeysFile"], "/agents/elysian/vms/authorized_keys")
        self.assertEqual(data["sharedCacheReadOnlyDir"], "/agents/elysian/cache")
        self.assertIn("hostfwd=tcp:127.0.0.1:2222-:22", data["vmExecStart"])
        self.assertNotIn("0.0.0.0", data["vmExecStart"])
        self.assertIn("fat:ro:/run/elysian-subhost/seed", data["vmExecStart"])
        self.assertIn("vhost-user-fs-pci,chardev=chrcache,tag=elysian-cache", data["vmExecStart"])
        self.assertIn("--readonly", data["virtiofsExecStart"])
        self.assertIn("--shared-dir=/agents/elysian/cache", data["virtiofsExecStart"])
        self.assertEqual(data["hasNestedModprobe"], True)
        self.assertEqual(
            data["logAclRules"],
            [
                "a+ /agents/elysian/vms - - - - u:luluco:--x",
                "a+ /agents/elysian/vms/logs - - - - d:u:luluco:r-x",
                "A+ /agents/elysian/vms/logs - - - - u:luluco:r-X",
            ],
        )

    def test_cyrene_vm_ci_disables_subhost_l1(self) -> None:
        expr = f"""
        let
          vm = import {REPO_ROOT}/tests/cyrene-vm-ci.nix;
        in {{
          subhostEnable = vm.config.services.elysianSubhostVm.enable;
          runnerEnable = vm.config.services.elyosGithubRunners.enable;
        }}
        """
        data = _nix_eval_json(expr)
        assert isinstance(data, dict)
        self.assertEqual(data["subhostEnable"], False)
        self.assertEqual(data["runnerEnable"], False)


if __name__ == "__main__":
    unittest.main()
