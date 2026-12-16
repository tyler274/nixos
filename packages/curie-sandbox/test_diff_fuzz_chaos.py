"""Offline unit tests for curie_diff_fuzz and curie_chaos_monkey."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest

import curie_chaos_monkey as ccm
import curie_diff_fuzz as cdf


class DiffFuzzTests(unittest.TestCase):
    def test_parse_and_diff_reports_and_ddmin_shrink(self):
        sample = 'noise\nCURIE_DIFF_FUZZ_JSON={"seed":7,"ops_executed":2,"workspace_hash":"00000000000000ab","read_hash":"0000000000000011","trace":[{"i":0,"op":0,"ret":0,"err":0},{"i":1,"op":1,"ret":5,"err":0}]}\n'
        rep = cdf.parse_diff_fuzz_json(sample)
        self.assertIsNotNone(rep)
        assert rep is not None
        self.assertEqual(cdf.diff_fuzz_reports(0, rep, 0, rep)["matched"], True)

        bad_rep = {
            "seed": 7,
            "ops_executed": 2,
            "workspace_hash": "00000000000000cd",
            "read_hash": "0000000000000022",
            "trace": [{"i": 0, "op": 0, "ret": 0, "err": 0}, {"i": 1, "op": 1, "ret": -1, "err": 22}],
        }
        diff = cdf.diff_fuzz_reports(0, rep, 0, bad_rep)
        self.assertFalse(diff["matched"])
        self.assertEqual(diff["mismatches"][0]["kind"], "op_divergence")
        self.assertEqual(diff["mismatches"][1]["kind"], "workspace_hash")
        self.assertEqual(diff["mismatches"][2]["kind"], "read_hash")

        with self.assertRaises(SystemExit):
            cdf.main(["--diff", "--dry-run"])

        # ddmin_shrink reduces 16 ops down to {3, 11}
        shrunk = cdf.ddmin_shrink(list(range(16)), lambda sub: 3 in sub and 11 in sub)
        self.assertEqual(shrunk, [3, 11])

    def test_diff_fuzz_dry_run(self):
        with tempfile.TemporaryDirectory() as td:
            guest = Path(td) / "guest"
            guest.mkdir()
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cdf.main(
                    [
                        "--guest-dir",
                        str(guest),
                        "--moss-rootfs",
                        str(Path(td) / "rootfs.ext4"),
                        "--kernel",
                        str(Path(td) / "moss.elf"),
                        "--diff",
                        "--shrink",
                        "--seed",
                        "42",
                        "--ops",
                        "24",
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc, 0)
            plan = json.loads(buf.getvalue())
            self.assertTrue(plan["dry_run"])
            self.assertEqual(plan["seed"], 42)
            self.assertEqual(plan["ops"], 24)
            self.assertIn("linux_cmd", plan)
            self.assertIn("moss_cmd", plan)

            zfs_guest = Path(td) / "zfs-guest"
            zfs_guest.mkdir()
            buf_z = io.StringIO()
            with redirect_stdout(buf_z):
                rc_z = cdf.main(
                    [
                        "--zfs",
                        "--diff",
                        "--zfs-guest-dir",
                        str(zfs_guest),
                        "--zfs-oracle-rootfs",
                        str(Path(td) / "rootfs.squashfs"),
                        "--moss-rootfs",
                        str(Path(td) / "moss.ext4"),
                        "--kernel",
                        str(Path(td) / "moss.elf"),
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc_z, 0)
            zplan = json.loads(buf_z.getvalue())
            self.assertEqual(zplan["mode"], "zfs")
            self.assertIn("linux_zfs_cmd", zplan)
            self.assertIn("moss_zfs_cmd", zplan)
            self.assertIn("verify_image_cmd", zplan)


class ChaosMonkeyTests(unittest.TestCase):
    def test_fault_injectors_and_rt_json_parser(self):
        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "plain.img"
            img.write_bytes(b"\xAA" * (5 * 1024 * 1024))
            off1 = ccm.inject_l0_nvlist_corrupt(img, seed=11)
            self.assertGreaterEqual(off1, 0x4000 + 256)
            self.assertEqual(img.read_bytes()[off1], 0x55)

            off2 = ccm.inject_sector_bitflip(img, seed=11)
            self.assertGreaterEqual(off2, 4 * 1024 * 1024)

            disks = [Path(td) / f"d{i}.img" for i in range(3)]
            for d in disks:
                d.write_bytes(b"\x11" * (1024 * 1024))
            victim = ccm.inject_raidz1_disk_loss(disks, seed=9)
            self.assertEqual(victim.read_bytes()[:16], b"\x00" * 16)

        rt_sample = 'CURIE_CHAOS_RT_JSON={"mode":"rt-faults","seed":5,"moss_fault_policy_supported":false,"rounds_completed":8,"rounds_failed":0,"max_jitter_us":120,"status":"pass"}\n'
        parsed = ccm.parse_chaos_rt_json(rt_sample)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["status"], "pass")

    def test_chaos_monkey_dry_run_modes(self):
        buf1 = io.StringIO()
        with redirect_stdout(buf1):
            rc1 = ccm.main(["--mode", "storage", "--target", "raidz1", "--seed", "7", "--dry-run"])
        self.assertEqual(rc1, 0)
        p1 = json.loads(buf1.getvalue())
        self.assertEqual(p1["mode"], "storage")
        self.assertEqual(p1["target"], "raidz1")

        with tempfile.TemporaryDirectory() as td:
            guest = Path(td) / "guest"
            guest.mkdir()
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = ccm.main(["--mode", "rt-faults", "--guest-dir", str(guest), "--seed", "7", "--dry-run"])
            self.assertEqual(rc2, 0)
            p2 = json.loads(buf2.getvalue())
            self.assertEqual(p2["mode"], "rt-faults")
            self.assertIn("command", p2)

            bundle_df = Path(td) / "repro-df"
            ns_df = cdf.build_parser().parse_args(["--diff", "--seed", "9", "--ops", "16", "--repro-bundle", str(bundle_df), "--archive-always"])
            cdf._write_repro_bundle(bundle_df, ns_df, {"matched": False, "shrunk_indices": [2, 7]}, False)
            self.assertTrue((bundle_df / "manifest.json").is_file())
            self.assertTrue((bundle_df / "report.json").is_file())
            self.assertTrue((bundle_df / "replay.sh").is_file())
            m_df = json.loads((bundle_df / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(m_df["shrunk_indices"], [2, 7])
            self.assertIn("--only-indices", m_df["replay_command"])

            with self.assertRaises(SystemExit):
                cdf.main(["--only-indices", "foo", "--dry-run"])
            with self.assertRaises(SystemExit):
                cdf.main(["--ops", "8", "--only-indices", "99", "--dry-run"])

            zfs_guest = Path(td) / "zfs-guest"
            zfs_guest.mkdir()
            buf_zo = io.StringIO()
            with redirect_stdout(buf_zo):
                rc_zo = cdf.main(
                    [
                        "--zfs",
                        "--diff",
                        "--ops",
                        "8",
                        "--only-indices",
                        "0,2",
                        "--zfs-guest-dir",
                        str(zfs_guest),
                        "--zfs-oracle-rootfs",
                        str(Path(td) / "rootfs.squashfs"),
                        "--moss-rootfs",
                        str(Path(td) / "moss.ext4"),
                        "--kernel",
                        str(Path(td) / "moss.elf"),
                        "--dry-run",
                    ]
                )
            self.assertEqual(rc_zo, 0)
            zo_plan = json.loads(buf_zo.getvalue())
            self.assertIn("curie_fuzz_only=0,2", " ".join(zo_plan["linux_zfs_cmd"]))
            self.assertIn("curie_fuzz_only=0,2", " ".join(zo_plan["moss_zfs_cmd"]))

            bundle_cm = Path(td) / "repro-cm"
            ns_cm = ccm.build_parser().parse_args(["--mode", "storage", "--target", "raidz1", "--seed", "5", "--repro-bundle", str(bundle_cm), "--archive-always"])
            ccm._write_repro_bundle(bundle_cm, ns_cm, {"mode": "storage", "passed": True}, True)
            self.assertTrue((bundle_cm / "manifest.json").is_file())
            self.assertTrue((bundle_cm / "replay.sh").is_file())

            buf_zr = io.StringIO()
            with redirect_stdout(buf_zr):
                rc_zr = ccm.main(["--mode", "zfs-raidz", "--seed", "11", "--fault", "sector-flip", "--dry-run"])
            self.assertEqual(rc_zr, 0)
            p_zr = json.loads(buf_zr.getvalue())
            self.assertEqual(p_zr["mode"], "zfs-raidz")
            self.assertEqual(p_zr["fault"], "sector-flip")

            bundle_zr = Path(td) / "repro-zr"
            ns_zr = ccm.build_parser().parse_args(["--mode", "zfs-raidz", "--seed", "11", "--repro-bundle", str(bundle_zr), "--archive-always"])
            ccm._write_repro_bundle(bundle_zr, ns_zr, {"mode": "zfs-raidz", "passed": True}, True)
            m_zr = json.loads((bundle_zr / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(m_zr["mode"], "zfs-raidz")


if __name__ == "__main__":
    unittest.main()
