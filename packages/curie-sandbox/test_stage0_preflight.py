#!/usr/bin/env python3
"""Offline unit tests for `.#cyrene-stage0-preflight`."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import stat
import tempfile
import unittest

import cyrene_stage0_preflight as preflight


class Stage0PreflightTests(unittest.TestCase):
    def test_happy_path_dry_run_and_honest_miss_pink_elf_skip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            static_json = root / "sprout-nixos-static.json"
            static_json.write_text(
                json.dumps(
                    {
                        "arch": "x86_64",
                        "configuration_limit": 20,
                        "extra_profiles": [{"id": "moss", "title": "Moss"}],
                    }
                ),
                encoding="utf-8",
            )
            elyld = root / "elyld-comment"
            elyld.write_text("String dump of section '.comment':\n  [0] Linker: ElyLD 0.1\n", encoding="utf-8")
            sprout_src = root / "sprout"
            smoke = sprout_src / "hack" / "dev" / "run" / "stage0-visual-smoke.sh"
            smoke.parent.mkdir(parents=True)
            smoke.write_text("#!/bin/sh\n", encoding="utf-8")
            philia = sprout_src / "crates" / "philia093" / "src" / "lib.rs"
            philia.parent.mkdir(parents=True)
            philia.write_text(
                f'pub const G: &str = "{preflight.EXPECTED_PHILIA_GUID}";\n'
                f'pub const M: &[u8] = b"{preflight.EXPECTED_PHILIA_MAGIC}";\n',
                encoding="utf-8",
            )
            ovmf = root / "ovmf-mock"
            ovmf.write_text(
                '#!/bin/sh\necho \'{"dry_run": true, "manifest": {"configuration_limit": 20}}\'\n',
                encoding="utf-8",
            )
            ovmf.chmod(ovmf.stat().st_mode | stat.S_IXUSR)
            out = root / "out" / "stage0-preflight.json"

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = preflight.main(
                    [
                        "--static-json",
                        str(static_json),
                        "--elyld-check",
                        str(elyld),
                        "--sprout-src",
                        str(sprout_src),
                        "--ovmf-bin",
                        str(ovmf),
                        "--use-sprout-default",
                        "false",
                        "--json-out",
                        str(out),
                    ]
                )
            self.assertEqual(rc, 0)
            rep = json.loads(out.read_text(encoding="utf-8"))
            by_name = {c["check"]: c["status"] for c in rep["checks"]}
            self.assertEqual(by_name["cyrene_use_sprout_default"], "pass")
            self.assertEqual(by_name["cyrene_sprout_eval"], "pass")
            self.assertEqual(by_name["sprout_nixos_tool_elyld"], "pass")
            self.assertEqual(by_name["love_elf_logo_dab127"], "pass")
            self.assertEqual(by_name["philia093_efi_abi"], "pass")
            self.assertEqual(by_name["cyrene_sprout_ovmf_test"], "pass")
            self.assertEqual(by_name["miss_pink_elf_theme_dab130"], "skipped:not-wired-in-repo")

    def test_refuses_use_sprout_true_and_missing_elyld_marker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bad_elyld = root / "bad-comment"
            bad_elyld.write_text("GCC: (GNU) 14.0\n", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()):
                rc = preflight.main(
                    [
                        "--use-sprout-default",
                        "true",
                        "--elyld-check",
                        str(bad_elyld),
                    ]
                )
            self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
