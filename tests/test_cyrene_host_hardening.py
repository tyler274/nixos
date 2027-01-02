"""Unit and offline Nix evaluation checks for Cyrene host hardening and CI coverage."""

from __future__ import annotations

import json
import os
import subprocess
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DESKTOP_COMMON = REPO_ROOT / "modules" / "nixos" / "desktop-common.nix"
HARDENING = REPO_ROOT / "modules" / "nixos" / "hardening.nix"
COMMON = REPO_ROOT / "modules" / "nixos" / "common.nix"
NIX_CI = REPO_ROOT / ".github" / "workflows" / "nix-ci.yml"

CVE_2026_157642_FIXED_FLOORS: dict[tuple[int, int], tuple[int, int, int]] = {
    (6, 6): (6, 6, 166),
    (6, 12): (6, 12, 123),
    (6, 18): (6, 18, 69),
    (7, 3): (7, 3, 10),
}


def _parse_version(raw: str) -> tuple[int, int, int]:
    parts = [int(p) for p in raw.split(".")[:3]]
    while len(parts) < 3:
        parts.append(0)
    return (parts[0], parts[1], parts[2])


def is_kernel_patched_cve_2026_157642(raw: str) -> bool:
    """Checks Linux kernel version against known CVE-2026-157642 fixed releases."""
    ver = _parse_version(raw)
    if ver >= (7, 4, 0):
        return True
    floor = CVE_2026_157642_FIXED_FLOORS.get((ver[0], ver[1]))
    if floor is None:
        return False
    return ver >= floor


def _nix_eval_json(expr: str) -> dict:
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
    data = json.loads(proc.stdout)
    assert isinstance(data, dict)
    return data


class TestCyreneHostHardening(unittest.TestCase):
    def test_cve_2026_157642_version_floor_comparator(self) -> None:
        for vulnerable in ("6.1.194", "6.6.164", "6.12.121", "6.18.67", "7.3.8"):
            self.assertFalse(is_kernel_patched_cve_2026_157642(vulnerable), vulnerable)
        for patched in ("6.6.166", "6.12.123", "6.18.69", "7.3.10", "7.4.0"):
            self.assertTrue(is_kernel_patched_cve_2026_157642(patched), patched)

    def test_static_hardening_and_ci_coverage(self) -> None:
        hardening_text = HARDENING.read_text(encoding="utf-8")
        for expected in (
            "security.protectKernelImage = true;",
            "security.sudo.execWheelOnly = true;",
            '"kernel.kptr_restrict" = "2";',
            '"kernel.dmesg_restrict" = "1";',
            '"kernel.unprivileged_bpf_disabled" = "1";',
            '"fs.protected_fifos" = "2";',
            '"fs.protected_regular" = "2";',
        ):
            self.assertIn(expected, hardening_text)

        common_text = COMMON.read_text(encoding="utf-8")
        for expected in (
            "services.logrotate.enable = true;",
            'UMask = "0077";',
            "KbdInteractiveAuthentication = false;",
        ):
            self.assertIn(expected, common_text)

        desktop_text = DESKTOP_COMMON.read_text(encoding="utf-8")
        for expected in (
            "restartIfChanged = false;",
            "stopIfChanged = false;",
            '"dbus.service"',
            '"fwupd.service"',
            '"polkit.service"',
            '"network-online.target"',
            'TimeoutStartSec = "2min";',
        ):
            self.assertIn(expected, desktop_text)

        ci_text = NIX_CI.read_text(encoding="utf-8")
        self.assertIn('Path("tests").glob("*.py")', ci_text)
        self.assertIn("unittest discover -s tests -p 'test_*.py' -v", ci_text)

    def test_cyrene_eval_fwupd_refresh_ordering_and_kernel_report(self) -> None:
        expr = f"""
        let
          flake = builtins.getFlake "path:{REPO_ROOT}";
          c = flake.nixosConfigurations.Cyrene.config;
          fw = c.systemd.services."fwupd-refresh";
        in {{
          restartIfChanged = fw.restartIfChanged;
          stopIfChanged = fw.stopIfChanged;
          after = fw.after;
          wants = fw.wants;
          timeoutStartSec = fw.serviceConfig.TimeoutStartSec or null;
          kernelVersion = c.boot.kernelPackages.kernel.version;
        }}
        """
        data = _nix_eval_json(expr)
        self.assertFalse(data["restartIfChanged"])
        self.assertFalse(data["stopIfChanged"])
        self.assertEqual(data["timeoutStartSec"], "2min")
        for unit in ("dbus.service", "fwupd.service", "polkit.service", "network-online.target"):
            self.assertIn(unit, data["after"])
            self.assertIn(unit, data["wants"])
        # Advisory report: flake.lock bump for CVE-2026-157642 is tracked separately.
        kver = str(data["kernelVersion"])
        status = "PATCHED" if is_kernel_patched_cve_2026_157642(kver) else "UNPATCHED"
        print(f"ADVISORY CVE-2026-157642: Cyrene kernel={kver} ({status})")


if __name__ == "__main__":
    unittest.main()
