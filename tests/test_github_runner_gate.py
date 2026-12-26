"""Unit tests for the Cyrene self-hosted GitHub Actions pre-job security gate (DAB-810)."""

import json
import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _resolve_runner_nix() -> Path:
    override = os.environ.get("ELYOS_RUNNER_NIX")
    if override:
        return Path(override)
    flake_expr = f'(builtins.getFlake "{REPO_ROOT}").inputs.elysian-realm.outPath'
    res = subprocess.run(
        ["nix", "eval", "--offline", "--impure", "--raw", "--expr", flake_expr],
        check=True,
        capture_output=True,
        text=True,
    )
    return Path(res.stdout.strip()) / "nix" / "modules" / "elyos-github-runners.nix"


RUNNER_NIX = _resolve_runner_nix()

ALLOWED_REPOS = [
    "tyler274/Elysia",
    "tyler274/elysian-realm",
    "tyler274/PhiLia093",
    "tyler274/ElyLD",
    "tyler274/ElyMalloc",
    "tyler274/nixos",
]


def extract_gate_script() -> str:
    """Extract and instantiate the exact Python hook embedded in elyos-github-runners.nix."""
    nix_text = RUNNER_NIX.read_text(encoding="utf-8")
    match = re.search(
        r"preJobGateSource = ''\n(.*?)\n  '';",
        nix_text,
        re.DOTALL,
    )
    if not match:
        raise AssertionError(f"Could not locate preJobGateSource in {RUNNER_NIX}")
    body = textwrap.dedent(match.group(1))
    body = body.replace("#!${pkgs.python3}/bin/python3", "#!/usr/bin/env python3")
    body = body.replace("${builtins.toJSON allowedRepos}", json.dumps(ALLOWED_REPOS))
    body = body.replace("${builtins.toJSON cfg.allowedActor}", json.dumps("tyler274"))
    return body


class CyreneRunnerGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls.tmp = Path(cls._tmpdir.name)
        cls.script = cls.tmp / "gate.py"
        cls.script.write_text(extract_gate_script(), encoding="utf-8")
        cls.script.chmod(0o755)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmpdir.cleanup()

    def _run_gate(self, env_overrides: dict[str, str], payload: object | None = None, raw_event: str | None = None) -> subprocess.CompletedProcess[str]:
        event_file = self.tmp / "event.json"
        if event_file.exists():
            event_file.unlink()
        env = {"PATH": os.environ.get("PATH", "")}
        if raw_event is not None:
            event_file.write_text(raw_event, encoding="utf-8")
            env["GITHUB_EVENT_PATH"] = str(event_file)
        elif payload is not None:
            event_file.write_text(json.dumps(payload), encoding="utf-8")
            env["GITHUB_EVENT_PATH"] = str(event_file)
        env.update(env_overrides)
        return subprocess.run(
            ["python3", "-B", str(self.script)],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def _pr_payload(self, head_repo: str, author: str = "tyler274", sender: str = "tyler274") -> dict[str, object]:
        return {
            "pull_request": {
                "head": {"repo": {"full_name": head_repo}},
                "user": {"login": author},
            },
            "sender": {"login": sender},
        }

    # Allow cases
    def test_allow_same_repo_pr_by_owner(self) -> None:
        res = self._run_gate(
            {
                "GITHUB_REPOSITORY": "tyler274/Elysia",
                "GITHUB_ACTOR": "tyler274",
                "GITHUB_TRIGGERING_ACTOR": "tyler274",
                "GITHUB_EVENT_NAME": "pull_request",
            },
            payload=self._pr_payload("tyler274/Elysia"),
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("ALLOWED (allow_pull_request)", res.stderr)

    def test_allow_push_workflow_dispatch_and_repository_dispatch(self) -> None:
        for event in ("push", "workflow_dispatch", "repository_dispatch"):
            with self.subTest(event=event):
                res = self._run_gate(
                    {
                        "GITHUB_REPOSITORY": "tyler274/elysian-realm",
                        "GITHUB_ACTOR": "tyler274",
                        "GITHUB_EVENT_NAME": event,
                    },
                    payload={"sender": {"login": "tyler274"}},
                )
                self.assertEqual(res.returncode, 0, res.stderr)

    def test_allow_schedule_on_default_branches(self) -> None:
        for ref in ("refs/heads/master", "refs/heads/main", "refs/heads/main3"):
            with self.subTest(ref=ref):
                res = self._run_gate(
                    {
                        "GITHUB_REPOSITORY": "tyler274/ElyMalloc",
                        "GITHUB_ACTOR": "tyler274",
                        "GITHUB_EVENT_NAME": "schedule",
                        "GITHUB_REF": ref,
                    },
                    payload={},
                )
                self.assertEqual(res.returncode, 0, res.stderr)

    # Deny cases
    def test_deny_fork_pr_even_when_actor_spoofed(self) -> None:
        res = self._run_gate(
            {
                "GITHUB_REPOSITORY": "tyler274/Elysia",
                "GITHUB_ACTOR": "tyler274",
                "GITHUB_TRIGGERING_ACTOR": "tyler274",
                "GITHUB_EVENT_NAME": "pull_request",
            },
            payload=self._pr_payload("attacker/Elysia"),
        )
        self.assertEqual(res.returncode, 1)
        self.assertIn("fork_pr_denied", res.stderr)

    def test_deny_pr_authored_or_sent_by_non_owner(self) -> None:
        for author, sender in [("other", "tyler274"), ("tyler274", "other")]:
            with self.subTest(author=author, sender=sender):
                res = self._run_gate(
                    {
                        "GITHUB_REPOSITORY": "tyler274/Elysia",
                        "GITHUB_ACTOR": "tyler274",
                        "GITHUB_EVENT_NAME": "pull_request",
                    },
                    payload=self._pr_payload("tyler274/Elysia", author=author, sender=sender),
                )
                self.assertEqual(res.returncode, 1)

    def test_deny_disallowed_events(self) -> None:
        for event in ("pull_request_target", "issue_comment", "workflow_run", "fork"):
            with self.subTest(event=event):
                res = self._run_gate(
                    {
                        "GITHUB_REPOSITORY": "tyler274/Elysia",
                        "GITHUB_ACTOR": "tyler274",
                        "GITHUB_EVENT_NAME": event,
                    },
                    payload={"sender": {"login": "tyler274"}},
                )
                self.assertEqual(res.returncode, 1)
                self.assertIn("event_not_allowed", res.stderr)

    def test_deny_foreign_repo(self) -> None:
        res = self._run_gate(
            {
                "GITHUB_REPOSITORY": "tyler274/unrelated-repo",
                "GITHUB_ACTOR": "tyler274",
                "GITHUB_EVENT_NAME": "push",
            },
            payload={"sender": {"login": "tyler274"}},
        )
        self.assertEqual(res.returncode, 1)
        self.assertIn("repo_not_allowed", res.stderr)

    def test_deny_wrong_actor_and_wrong_triggering_actor(self) -> None:
        res1 = self._run_gate(
            {
                "GITHUB_REPOSITORY": "tyler274/Elysia",
                "GITHUB_ACTOR": "contributor",
                "GITHUB_EVENT_NAME": "push",
            },
            payload={"sender": {"login": "contributor"}},
        )
        self.assertEqual(res1.returncode, 1)
        self.assertIn("actor_not_allowed", res1.stderr)

        res2 = self._run_gate(
            {
                "GITHUB_REPOSITORY": "tyler274/Elysia",
                "GITHUB_ACTOR": "tyler274",
                "GITHUB_TRIGGERING_ACTOR": "contributor",
                "GITHUB_EVENT_NAME": "workflow_dispatch",
            },
            payload={"sender": {"login": "tyler274"}},
        )
        self.assertEqual(res2.returncode, 1)
        self.assertIn("triggering_actor_not_allowed", res2.stderr)

    def test_deny_missing_or_corrupt_event_path(self) -> None:
        res_missing = self._run_gate(
            {
                "GITHUB_REPOSITORY": "tyler274/Elysia",
                "GITHUB_ACTOR": "tyler274",
                "GITHUB_EVENT_NAME": "push",
            }
        )
        self.assertEqual(res_missing.returncode, 1)
        self.assertIn("event_path_missing", res_missing.stderr)

        res_corrupt = self._run_gate(
            {
                "GITHUB_REPOSITORY": "tyler274/Elysia",
                "GITHUB_ACTOR": "tyler274",
                "GITHUB_EVENT_NAME": "push",
            },
            raw_event="{not-json",
        )
        self.assertEqual(res_corrupt.returncode, 1)
        self.assertIn("event_json_invalid", res_corrupt.stderr)

    def test_deny_schedule_on_feature_branch(self) -> None:
        res = self._run_gate(
            {
                "GITHUB_REPOSITORY": "tyler274/Elysia",
                "GITHUB_ACTOR": "tyler274",
                "GITHUB_EVENT_NAME": "schedule",
                "GITHUB_REF": "refs/heads/feature/untrusted",
            },
            payload={},
        )
        self.assertEqual(res.returncode, 1)
        self.assertIn("schedule_ref_not_allowed", res.stderr)

    def test_deny_push_from_non_owner_sender(self) -> None:
        res = self._run_gate(
            {
                "GITHUB_REPOSITORY": "tyler274/Elysia",
                "GITHUB_ACTOR": "tyler274",
                "GITHUB_EVENT_NAME": "push",
            },
            payload={"sender": {"login": "bot"}},
        )
        self.assertEqual(res.returncode, 1)
        self.assertIn("sender_not_allowed", res.stderr)

    def test_hook_env_uses_shell_wrapper_invoking_python_gate(self) -> None:
        nix_text = RUNNER_NIX.read_text(encoding="utf-8")
        self.assertIn(
            'preJobGatePy = pkgs.writeScript "elyos-runner-pre-job-gate.py" preJobGateSource;',
            nix_text,
        )
        self.assertRegex(
            nix_text,
            r'preJobGateHook\s*=\s*pkgs\.writeShellScript\s+"elyos-runner-pre-job-gate\.sh"\s*\'\'\s*exec\s+\$\{pkgs\.python3\}/bin/python3\s+\$\{preJobGatePy\}\s+"\$@"\s*\'\';',
        )
        self.assertIn(
            'ACTIONS_RUNNER_HOOK_JOB_STARTED = "${preJobGateHook}";',
            nix_text,
        )

    def test_kvm_sandbox_and_runtime_env_configuration(self) -> None:
        nix_text = RUNNER_NIX.read_text(encoding="utf-8")
        for expected in (
            "PrivateDevices = lib.mkForce false;",
            "PrivateUsers = lib.mkForce false;",
            'DevicePolicy = "closed";',
            '"/dev/kvm rw"',
            "SSL_CERT_FILE",
            "NIX_LD_LIBRARY_PATH",
            "programs.nix-ld.enable = lib.mkDefault true;",
        ):
            self.assertIn(expected, nix_text)

    def test_gpu_access_is_opt_in_and_least_privilege(self) -> None:
        nix_text = RUNNER_NIX.read_text(encoding="utf-8")
        for expected in (
            "gpuAccess = lib.mkEnableOption",
            'DevicePolicy = "closed";',
            '"/dev/nvidia0 rw"',
            '"/dev/dri/renderD128 rw"',
            '"vulkan-hw"',
            'ELYSIAN_VULKAN_ICD_DIR = "/run/opengl-driver/share/vulkan/icd.d";',
        ):
            self.assertIn(expected, nix_text)
        self.assertNotIn("/dev/dri/card", nix_text)
        self.assertNotIn("VK_ICD_FILENAMES =", nix_text)

    def test_runner_restarts_always_with_bounded_burst(self) -> None:
        nix_text = RUNNER_NIX.read_text(encoding="utf-8")
        for expected in (
            'Restart = lib.mkForce "always";',
            'RestartSec = lib.mkForce "15s";',
            "StartLimitIntervalSec = 300;",
            "StartLimitBurst = 10;",
        ):
            self.assertIn(expected, nix_text)

    def test_cyrene_parallel_runner_slots_and_allowlist(self) -> None:
        cyrene_nix = (REPO_ROOT / "hosts" / "cyrene" / "github-runners.nix").read_text(
            encoding="utf-8"
        )
        repos_match = re.search(r"repos\s*=\s*\{(.*?)\};", cyrene_nix, re.DOTALL)
        self.assertIsNotNone(repos_match, "Expected explicit repos block in hosts/cyrene/github-runners.nix")
        entries = dict(
            re.findall(
                r'([a-z0-9-]+)\s*=\s*"([^"]+)"\s*;',
                repos_match.group(1),
            )
        )
        expected_slots = {
            "elysia": "https://github.com/tyler274/Elysia",
            "elysia-2": "https://github.com/tyler274/Elysia",
            "elysia-3": "https://github.com/tyler274/Elysia",
            "elysian-realm": "https://github.com/tyler274/elysian-realm",
            "elysian-realm-2": "https://github.com/tyler274/elysian-realm",
            "nixos": "https://github.com/tyler274/nixos",
            "nixos-2": "https://github.com/tyler274/nixos",
        }
        self.assertEqual(entries, expected_slots)
        # Preserve original unit names and enforce bounded per-runner resource caps.
        self.assertIn("elysia", entries)
        self.assertIn("elysian-realm", entries)
        self.assertIn('memoryMax = "12G";', cyrene_nix)
        self.assertIn('cpuQuota = "1000%";', cyrene_nix)
        # Every target URL must remain strictly within the owner allowlist.
        allowed_urls = {f"https://github.com/{repo}" for repo in ALLOWED_REPOS}
        for slot, url in entries.items():
            with self.subTest(slot=slot, url=url):
                self.assertIn(url, allowed_urls)
                self.assertRegex(slot, r"^[a-z0-9][a-z0-9-]*$")
        # Module must continue mapping each slot to an isolated workDir and unit.
        nix_text = RUNNER_NIX.read_text(encoding="utf-8")
        self.assertIn("findutils", nix_text)
        self.assertIn('"tyler274/nixos"', nix_text)
        self.assertIn('workDir = "${cfg.workDirRoot}/${name}";', nix_text)
        self.assertIn('lib.nameValuePair "${hostSlug}-${name}" (mkRunner name url)', nix_text)
        self.assertIn('lib.nameValuePair "github-runner-${hostSlug}-${name}"', nix_text)
        self.assertIn("lib.attrValues cfg.repos", nix_text)

    def test_persistent_shared_cache_preserves_sandbox(self) -> None:
        nix_text = RUNNER_NIX.read_text(encoding="utf-8")
        for expected in (
            "sccache",
            'default = "${cfg.workDirRoot}/shared-cache";',
            'default = "40G";',
            'CARGO_INCREMENTAL = "0";',
            'CARGO_HOME = "${cfg.cacheDirRoot}/cargo";',
            'RUSTUP_HOME = "${cfg.cacheDirRoot}/rustup-${name}";',
            'RUSTC_WRAPPER = "sccache";',
            'SCCACHE_DIR = "${cfg.cacheDirRoot}/sccache";',
            'SCCACHE_CACHE_SIZE = cfg.sccacheMaxSize;',
            'TMPDIR = "${cfg.cacheDirRoot}/tmp-${name}";',
            'SCCACHE_SERVER_UDS = "/tmp/sccache-${name}.sock";',
            'elyos-runner-post-job-stats.sh',
            'ACTIONS_RUNNER_HOOK_JOB_COMPLETED = "${postJobStatsHook}";',
            "sccache --show-stats || true",
            'du -sh "$SCCACHE_DIR" || true',
            "exit 0",
            "elyos-github-runners-dirs = {",
            "findmnt -n -o SOURCE --target",
            'requires = [ "elyos-github-runners-dirs.service" ] ++ cfg.requiredUnits;',
            'after = [ "elyos-github-runners-dirs.service" ] ++ cfg.requiredUnits;',
            '"${cfg.cacheDirRoot}/cargo"',
            '"${cfg.cacheDirRoot}/rustup-${name}"',
            '"${cfg.cacheDirRoot}/tmp-${name}"',
            '"${cfg.cacheDirRoot}/sccache"',
            'ProtectSystem = "strict";',
            "ProtectHome = true;",
            "PrivateTmp = true;",
            'DevicePolicy = "closed";',
            'ACTIONS_RUNNER_HOOK_JOB_STARTED = "${preJobGateHook}";',
        ):
            self.assertIn(expected, nix_text)
        # Ensure neither workDirRoot, cacheDirRoot, nor /var/lib/github-runners is writable.
        rw_match = re.search(r"ReadWritePaths\s*=\s*\[(.*?)\];", nix_text, re.DOTALL)
        self.assertIsNotNone(rw_match)
        rw_block = rw_match.group(1)
        self.assertIn('"${cfg.cacheDirRoot}/rustup-${name}"', rw_block)
        self.assertIn('"${cfg.cacheDirRoot}/tmp-${name}"', rw_block)
        self.assertNotIn('"${cfg.workDirRoot}"', rw_block)
        self.assertNotIn('"${cfg.cacheDirRoot}"', rw_block)
        self.assertNotIn("/var/lib/github-runners", rw_block)
        self.assertNotIn('"${cfg.cacheDirRoot}/rustup"', rw_block)
        self.assertNotIn('"${cfg.workDirRoot}/${name}/.tmp"', nix_text)

    def test_cyrene_agents_pool_runner_cutover(self) -> None:
        cyrene_nix = (REPO_ROOT / "hosts" / "cyrene" / "github-runners.nix").read_text(
            encoding="utf-8"
        )
        zfs_nix = (REPO_ROOT / "hosts" / "cyrene" / "zfs" / "default.nix").read_text(
            encoding="utf-8"
        )
        for expected in (
            "agentsPoolCreated",
            'sccacheMaxSize = "128G";',
            'tokenFile = "/var/lib/github-runners/pat.token";',
            'workDirRoot = "/agents/elysian/ci/github-runners";',
            'cacheDirRoot = "/agents/elysian/cache/github-runners";',
            'requiredUnits = [ "agents-pool.service" ];',
        ):
            self.assertIn(expected, cyrene_nix)
        mounts_match = re.search(r"mounts\s*=\s*\{(.*?)\};", zfs_nix, re.DOTALL)
        self.assertIsNotNone(mounts_match)
        mounts_block = mounts_match.group(1)
        self.assertIn('"agents/elysian/cache" = "/agents/elysian/cache";', mounts_block)
        self.assertIn('"agents/elysian/host" = "/agents/elysian/host";', mounts_block)


if __name__ == "__main__":
    unittest.main()
