"""Offline NixOS evaluation checks for Wave 23H PhiLia093 adoption."""

from __future__ import annotations

import json
import pathlib
import subprocess
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _nix_eval(expr: str) -> object:
    proc = subprocess.run(
        ["nix", "eval", "--offline", "--impure", "--json", "--expr", expr],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(proc.stdout)


class TestPhiLia093Nixos(unittest.TestCase):
    def test_cyrene_defaults_keep_lanzaboote_and_disable_both_opt_ins(self) -> None:
        expr = f"""
        let
          flake = builtins.getFlake "path:{REPO_ROOT}";
          cfg = flake.nixosConfigurations.Cyrene.config.cyrene.boot;
        in {{
          useSprout = cfg.useSprout;
          usePhiLia093 = cfg.usePhiLia093;
          menuTheme = cfg.philia093.menuTheme;
          highContrast = cfg.philia093.highContrast;
          lanzabooteEnabled = flake.nixosConfigurations.Cyrene.config.boot.lanzaboote.enable;
        }}
        """
        data = _nix_eval(expr)
        self.assertEqual(data["useSprout"], False)
        self.assertEqual(data["usePhiLia093"], False)
        self.assertEqual(data["menuTheme"], "elysia-crystalline")
        self.assertEqual(data["highContrast"], False)
        self.assertEqual(data["lanzabooteEnabled"], True)

    def test_dual_enable_fails_closed_assertion(self) -> None:
        expr = f"""
        let
          flake = builtins.getFlake "path:{REPO_ROOT}";
          lib = flake.inputs.nixpkgs.lib;
          eval = lib.evalModules {{
            modules = [
              ./hosts/cyrene/zfs/sprout.nix
              {{
                options.assertions = lib.mkOption {{ type = lib.types.listOf lib.types.attrs; default = []; }};
                options.boot.lanzaboote.enable = lib.mkOption {{ type = lib.types.bool; default = true; }};
                options.boot.sprout = lib.mkOption {{ type = lib.types.attrs; default = {{}}; }};
                config.cyrene.boot.useSprout = true;
                config.cyrene.boot.usePhiLia093 = true;
              }}
            ];
          }};
        in map (a: a.message) (builtins.filter (a: !(a.assertion)) eval.config.assertions)
        """
        msgs = _nix_eval(expr)
        self.assertEqual(len(msgs), 1)
        self.assertIn("usePhiLia093", msgs[0])

    def test_live_usb_stages_philia093_menu_toml(self) -> None:
        expr = f"""
        let
          flake = builtins.getFlake "path:{REPO_ROOT}";
          live = flake.nixosConfigurations.cyrene-live-usb.config;
          targets = map (c: c.target) live.isoImage.contents;
        in {{
          menuEnabled = live.cyrene.liveUsb.philia093MenuEnabled;
          menuTheme = live.cyrene.liveUsb.philia093MenuTheme;
          highContrast = live.cyrene.liveUsb.philia093HighContrast;
          eacReadOnly = live.cyrene.liveUsb.philia093EacReadOnlyCmdline;
          hasMenuToml = builtins.elem "/EFI/philia093/menu.toml" targets;
        }}
        """
        data = _nix_eval(expr)
        self.assertTrue(data["menuEnabled"])
        self.assertEqual(data["menuTheme"], "elysia-crystalline")
        self.assertFalse(data["highContrast"])
        self.assertTrue(data["eacReadOnly"])
        self.assertTrue(data["hasMenuToml"])


if __name__ == "__main__":
    unittest.main()
