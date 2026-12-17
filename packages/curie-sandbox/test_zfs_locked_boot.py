r"""Opt-in Firecracker comparison of locked OpenZFS and offline Moss metadata.

Use the build instructions in test_zfs_import_selectors.py with Moss revision
2da69d0abd980544c615b687a4b4578b6c2cbc44 and run this file instead.
"""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


@unittest.skipUnless(os.environ.get("CURIE_ZFS_ORACLE"), "requires Firecracker and the ZFS oracle")
class LockedBoot(unittest.TestCase):
    def test_locked_boot_properties(self):
        oracle = os.environ["CURIE_ZFS_ORACLE"]
        moss = os.environ["MOSS_ZFS_BIN"]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            subprocess.run([oracle, "generate", "--suite", "bootfs", "--out", root], check=True)
            pools = json.loads((root / "manifest.json").read_text())["pools"]
            self.assertCountEqual([p["name"] for p in pools], ["encboot", "encskip"])
            for pool in pools:
                name = pool["name"]
                with self.subTest(pool=name):
                    self.assertEqual(pool["keystatus"], "unavailable")
                    self.assertEqual(pool["mounted"], "no")
                    self.assertEqual(pool["canmount"], "on" if name == "encboot" else "noauto")
                    self.assertEqual(pool["bootfs"], f"{name}/child")
                    self.assertEqual(pool["encryptionroot"], name)
                    image = root / f"{name}.img"
                    image.chmod(0o400)

                    def get(tool, prop, *dataset):
                        return subprocess.run(
                            [moss, tool, "get", "-H", "-o", "value", prop, image, *dataset],
                            text=True, capture_output=True, timeout=30,
                        )

                    boot = get("zpool", "bootfs")
                    self.assertEqual(boot.returncode, 0, boot.stderr)
                    self.assertEqual(boot.stdout, pool["bootfs"] + "\n")
                    owner = get("zfs", "encryptionroot", boot.stdout.rstrip("\n"))
                    self.assertEqual(owner.returncode, 0, owner.stderr)
                    self.assertEqual(owner.stdout, pool["encryptionroot"] + "\n")
                    missing = get("zfs", "encryptionroot", f"{name}/missing")
                    self.assertGreater(missing.returncode, 0)
                    self.assertEqual(missing.stdout, "")


if __name__ == "__main__":
    unittest.main()
