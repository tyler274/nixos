r"""Opt-in Firecracker integration test for offline Moss directory imports.

From the repo root with a tyler274/moss-kernel checkout at $MOSS:

    work=$(mktemp -d)
    git -C "$MOSS" archive d83757a4ccd075d2b70f3e9c12e3f462c62efc93 \
        crates/moss-zfs{,-cli,-ioctl,-simd} | tar -x -C "$work"
    cargo +nightly build --manifest-path "$work/crates/moss-zfs-cli/Cargo.toml"
    CURIE_ZFS_ORACLE=$(nix build --no-link --print-out-paths .#curie-zfs-oracle)/bin/curie-zfs-oracle \
    MOSS_ZFS_BIN="$work/crates/moss-zfs-cli/target/debug/moss-zfs" \
    nix shell nixpkgs#python3 -c python3 packages/curie-sandbox/test_zfs_import_selectors.py
"""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


@unittest.skipUnless(os.environ.get("CURIE_ZFS_ORACLE"), "requires Firecracker and the ZFS oracle")
class ImportSelectors(unittest.TestCase):
    def test_directory_import(self):
        oracle = os.environ["CURIE_ZFS_ORACLE"]
        moss = os.environ["MOSS_ZFS_BIN"]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            images = root / "images"
            images.mkdir()

            def generate(suite):
                out = root / suite
                subprocess.run([oracle, "generate", "--suite", suite, "--out", out], check=True)
                manifest = json.loads((out / "manifest.json").read_text())
                return {p["name"]: p["labels"] for p in manifest["pools"]}

            def stage(suite, labels, name, filename):
                self.assertEqual(labels[name]["pool_name"], name)
                guid = labels[name]["pool_guid"]
                self.assertIsInstance(guid, int)
                self.assertGreater(guid, 0)
                image = images / filename
                image.hardlink_to(root / suite / f"{name}.img")
                return name, guid, [str(image)]

            def run(*selectors):
                return subprocess.run(
                    [moss, "zpool", "import", "-N", "--json", "-d", images, *selectors],
                    capture_output=True, text=True, timeout=30,
                )

            def selected(expected, *selectors):
                result = run(*selectors)
                self.assertEqual(result.returncode, 0, result.stderr)
                pools = json.loads(result.stdout)["pools"]
                self.assertCountEqual([(p["name"], p["id"], p["devices"]) for p in pools], expected)
                for pool in pools:
                    self.assertIs(pool["nomount"], True)

            def rejected(selector, diagnostic):
                result = run(selector)
                self.assertGreater(result.returncode, 0)
                self.assertEqual(result.stdout, "")
                self.assertIn(diagnostic, result.stderr)

            # Exclude corrupt copies and encrypted fixtures from the scan.
            labels = generate("all")
            plain = stage("all", labels, "plain", "a.img")
            compressed = stage("all", labels, "compressed", "b.img")
            selected([plain, compressed])
            selected([compressed], "compressed")
            selected([plain], str(plain[1]))
            rejected("missing", "no such pool available")

            # A copy would share the GUID and collapse into the first pool.
            other = stage("m1", generate("m1"), "plain", "c.img")
            self.assertNotEqual(plain[1], other[1])
            rejected("plain", "multiple pools named `plain`")
            for pool in (plain, other):
                selected([pool], str(pool[1]))


if __name__ == "__main__":
    unittest.main()
