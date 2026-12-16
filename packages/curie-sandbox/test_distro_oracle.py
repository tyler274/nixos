"""Offline unit tests for curie_distro_oracle parsers, safe tar extraction, and CLI dry-run."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest

import curie_distro_oracle as cdo


SAMPLE_SERIAL = (
    "[    0.240] EXT4-fs (vda): mounted filesystem\r\n"
    'CURIE_DISTRO_ORACLE_JSON={"boot_ok":true,"shell_ok":true,"tmp_rw_ok":true,'
    '"os_id":"debian","os_name":"Debian GNU/Linux 13 (trixie)","os_version":"13",'
    '"kernel":{"sysname":"Linux","release":"6.18.67","machine":"x86_64"},'
    '"dynamic_linker":"/lib64/ld-linux-x86-64.so.2","package_managers":["apt-get","dpkg"],'
    '"custom_cmd_ran":true,"custom_cmd_rc":0}\r\n'
    "CURIE_FC_EXIT=0\r\n"
)


class CurieDistroOracleTests(unittest.TestCase):
    def test_parse_os_release_and_probe_json(self):
        parsed = cdo.parse_os_release(
            '# comment\nNAME="CachyOS Linux"\nID=cachyos\nPRETTY_NAME="CachyOS"\n'
        )
        self.assertEqual(parsed["ID"], "cachyos")
        self.assertEqual(parsed["PRETTY_NAME"], "CachyOS")

        probe = cdo.parse_distro_oracle_json(SAMPLE_SERIAL)
        self.assertIsNotNone(probe)
        assert probe is not None
        self.assertTrue(probe["boot_ok"])
        self.assertEqual(probe["os_id"], "debian")
        self.assertEqual(probe["package_managers"], ["apt-get", "dpkg"])

    def test_safe_extract_tarball_valid_and_rejects_traversal(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            good_tar = root / "good.tar.gz"
            with tarfile.open(good_tar, "w:gz") as tf:
                data = b'ID=fedora\nPRETTY_NAME="Fedora 42"\n'
                ti = tarfile.TarInfo("etc/os-release")
                ti.size = len(data)
                tf.addfile(ti, io.BytesIO(data))

            out_good = root / "out_good"
            out_good.mkdir()
            cdo.safe_extract_tarball(good_tar, out_good)
            self.assertIn("Fedora 42", (out_good / "etc" / "os-release").read_text(encoding="utf-8"))

            bad_tar = root / "bad.tar"
            with tarfile.open(bad_tar, "w") as tf:
                ti = tarfile.TarInfo("../escape.txt")
                ti.size = 4
                tf.addfile(ti, io.BytesIO(b"evil"))

            out_bad = root / "out_bad"
            out_bad.mkdir()
            with self.assertRaises(ValueError):
                cdo.safe_extract_tarball(bad_tar, out_bad)

            # Reject hardlinks pointing outside destination (relative traversal & absolute path).
            for label, link_target in (("rel_hl.tar", "../secret.txt"), ("abs_hl.tar", "/etc/passwd")):
                hl_tar = root / label
                with tarfile.open(hl_tar, "w") as tf:
                    ti = tarfile.TarInfo("leak.txt")
                    ti.type = tarfile.LNKTYPE
                    ti.linkname = link_target
                    tf.addfile(ti)
                out_hl = root / f"out_{label}"
                out_hl.mkdir()
                with self.assertRaises(ValueError):
                    cdo.safe_extract_tarball(hl_tar, out_hl)

    def test_cli_dry_run_sample_linux_and_moss_kernel(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            guest = root / "guest"
            guest.mkdir()
            sample = root / "sample"
            sample.mkdir()

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cdo.main(
                    [
                        "--sample",
                        "--sample-rootfs",
                        str(sample),
                        "--guest-dir",
                        str(guest),
                        "--linux-oracle",
                        "--cmd",
                        "echo ok",
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc, 0)
            plan = json.loads(buf.getvalue())
            self.assertTrue(plan["dry_run"])
            self.assertEqual(plan["mode"], "linux-oracle")
            self.assertEqual(plan["custom_cmd"], "echo ok")
            self.assertIn("--rw-rootfs", plan["command"])

            moss = root / "moss.elf"
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc = cdo.main(
                    [
                        "--rootfs",
                        str(sample),
                        "--kernel",
                        str(moss),
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc, 0)
            plan2 = json.loads(buf2.getvalue())
            self.assertEqual(plan2["mode"], "custom-kernel")
            self.assertIn("init=/curie-distro-probe.sh", " ".join(plan2["command"]))

    def test_parse_profile_json_and_distro_matrix_dry_run(self):
        sample_prof = (
            "[    0.300] running profile\r\n"
            'CURIE_DISTRO_PROFILE_JSON={"profile":"cachyos","passed":true,"passed_checks":2,"total_checks":2,'
            '"checks":[{"name":"os_release","status":"pass","errno":0,"detail":"ok"},'
            '{"name":"avx512f_xsave_ctxswitch","status":"pass","errno":0,"detail":"ok"}]}\r\n'
        )
        parsed = cdo.parse_distro_profile_json(sample_prof)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["profile"], "cachyos")
        self.assertTrue(parsed["passed"])
        self.assertEqual(parsed["passed_checks"], 2)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            guest = root / "guest"
            guest.mkdir()
            sample = root / "sample"
            sample.mkdir()
            moss = root / "moss.elf"

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cdo.main(
                    [
                        "--distro-matrix",
                        "all",
                        "--diff",
                        "--kernel",
                        str(moss),
                        "--sample-rootfs",
                        str(sample),
                        "--guest-dir",
                        str(guest),
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc, 0)
            plan = json.loads(buf.getvalue())
            self.assertTrue(plan["dry_run"])
            self.assertEqual(plan["mode"], "distro-matrix-diff")
            self.assertEqual(plan["profiles"], ["debian", "fedora", "bazzite", "cachyos"])
            self.assertEqual(set(plan["linux_commands"].keys()), {"debian", "fedora", "bazzite", "cachyos"})
            self.assertEqual(set(plan["moss_commands"].keys()), {"debian", "fedora", "bazzite", "cachyos"})


if __name__ == "__main__":
    unittest.main()
