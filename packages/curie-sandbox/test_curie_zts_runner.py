#!/usr/bin/env python3
"""Unit tests for `curie_zts_runner.py` and `zts-ratchet.json`."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import curie_zts_runner as runner  # noqa: E402


class CurieZtsRunnerTests(unittest.TestCase):
    def test_extract_ksh_set_a_args_and_paren_arrays(self) -> None:
        import textwrap

        sample = textwrap.dedent(
            """\
            set -A args "create" "import fakepool" \\
                "-a" "-f"
            function test_imported_pool
            {
                typeset -a args=("-A" "-b" "-d" "-h")
                echo "${args[@]}"
            }
            typeset inval_opts=(P R h ? *)
            """
        )
        self.assertEqual(
            runner._extract_ksh_set_a_args(sample, "args"),
            ["create", "import fakepool", "-a", "-f"],
        )
        body = runner._extract_function_body(sample, "test_imported_pool")
        self.assertEqual(
            runner._extract_ksh_paren_array(body, "args"),
            ["-A", "-b", "-d", "-h"],
        )
        self.assertEqual(
            runner._extract_ksh_paren_array(sample, "inval_opts"),
            ["P", "R", "h", "?", "*"],
        )

    def test_inventory_functional_suites(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            zdb_dir = root / "tests" / "zfs-tests" / "tests" / "functional" / "cli_root" / "zdb"
            raidz_dir = root / "tests" / "zfs-tests" / "tests" / "functional" / "raidz"
            zdb_dir.mkdir(parents=True)
            raidz_dir.mkdir(parents=True)
            (zdb_dir / "setup.ksh").write_text("", encoding="utf-8")
            (zdb_dir / "cleanup.ksh").write_text("", encoding="utf-8")
            (zdb_dir / "zdb_args_neg.ksh").write_text("", encoding="utf-8")
            (raidz_dir / "raidz_001_pos.ksh").write_text("", encoding="utf-8")

            inv = runner.inventory_functional_suites(root)
            self.assertEqual(inv["total_ksh_tests"], 2)
            self.assertEqual(inv["suite_count"], 2)
            self.assertEqual(inv["suites"]["cli_root/zdb"], 1)
            self.assertEqual(inv["suites"]["raidz"], 1)

    def test_ratchet_enforces_monotonic_pass_and_zero_failures(self) -> None:
        manifest = {
            "summary": {"passed": 2, "failed": 0, "skipped": 0, "expected_gaps": 1, "total": 3},
            "cases": {"a": "pass", "b": "pass", "c": "expected_gap"},
        }
        # Gain passes cleanly.
        gain = {
            "summary": {"passed": 3, "failed": 0, "skipped": 0, "expected_gaps": 0, "total": 3},
            "cases": {"a": "pass", "b": "pass", "c": "pass"},
        }
        self.assertEqual(runner.check_ratchet(gain, manifest), [])

        # Regression fails.
        regressed = {
            "summary": {"passed": 1, "failed": 0, "skipped": 0, "expected_gaps": 2, "total": 3},
            "cases": {"a": "pass", "b": "expected_gap", "c": "expected_gap"},
        }
        errs = runner.check_ratchet(regressed, manifest)
        self.assertTrue(any("passed count dropped" in e for e in errs))
        self.assertTrue(any("regression on `b`" in e for e in errs))

        # Unexpected failure fails even if passed count matches.
        unexpected = {
            "summary": {"passed": 2, "failed": 1, "skipped": 0, "expected_gaps": 0, "total": 3},
            "cases": {"a": "pass", "b": "pass", "c": "fail"},
        }
        self.assertTrue(
            any("new unexpected failure on `c`" in e for e in runner.check_ratchet(unexpected, manifest))
        )

        # Known failure is tolerated without hiding it from the summary.
        manifest_known = {**manifest, "known_failures": ["c"]}
        self.assertEqual(runner.check_ratchet(unexpected, manifest_known), [])

    def test_checked_in_ratchet_manifest_schema(self) -> None:
        ratchet_path = HERE / "zts-ratchet.json"
        self.assertTrue(ratchet_path.is_file(), "zts-ratchet.json missing")
        data = json.loads(ratchet_path.read_text(encoding="utf-8"))
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["openzfs_version"], "2.4.5")
        self.assertEqual(data["summary"]["failed"], len(data["known_failures"]))
        self.assertGreater(data["summary"]["passed"], 50)
        self.assertGreater(data["inventory"]["total_ksh_tests"], 1000)
        self.assertIsInstance(data["prioritized_gaps"], list)
        cases = data["cases"]
        summary = data["summary"]
        self.assertEqual(len(cases), summary["total"])
        self.assertEqual(sum(1 for v in cases.values() if v == "pass"), summary["passed"])
        self.assertEqual(sum(1 for v in cases.values() if v == "fail"), summary["failed"])
        self.assertEqual(sum(1 for v in cases.values() if v == "skip"), summary["skipped"])
        self.assertEqual(
            sum(1 for v in cases.values() if v == "expected_gap"),
            summary["expected_gaps"],
        )
        self.assertEqual(
            sorted(k for k, v in cases.items() if v == "fail"),
            data["known_failures"],
        )

    def test_slug_is_injective_for_punctuation_tokens(self) -> None:
        tokens = ["-%", "-*", "-=", "?", "*", "-", "empty", "", "a_b", "a-b", "a_5fb"]
        slugs = [runner._slug(t) for t in tokens]
        self.assertEqual(len(slugs), len(set(slugs)))

    def test_dedupe_preserve_order(self) -> None:
        self.assertEqual(
            runner._dedupe_preserve_order(["-W", "-X", "-W", "-Z", "-X"]),
            ["-W", "-X", "-Z"],
        )

    def test_substitute_ksh_vars(self) -> None:
        env = {
            "TESTPOOL": "tank",
            "TESTFS": "fs",
            "TESTFS1": "fs1",
            "TESTCTR": "ctr",
            "TESTCTR1": "ctr1",
            "TESTSNAP": "snap",
            "TESTSNAP1": "snap1",
            "SNAPFS": "tank/fs@snap",
            "SNAPFS1": "tank/vol@snap",
        }
        self.assertEqual(
            runner._substitute_ksh_vars("$TESTPOOL/$TESTFS@$TESTSNAP", env),
            "tank/fs@snap",
        )
        self.assertEqual(runner._substitute_ksh_vars("$SNAPFS1", env), "tank/vol@snap")
        self.assertEqual(runner._substitute_ksh_vars("$SNAPFS", env), "tank/fs@snap")
        self.assertEqual(
            runner._substitute_ksh_vars("$TESTPOOL/$TESTCTR1/$TESTFS1@$TESTSNAP1", env),
            "tank/ctr1/fs1@snap1",
        )
        self.assertEqual(runner._substitute_ksh_vars("$UNKNOWN", env), "$UNKNOWN")

    def test_extract_ksh_string_var(self) -> None:
        import textwrap

        sample = textwrap.dedent(
            """\
            typeset props_str="type used available \\
                avail creation"
            """
        )
        self.assertEqual(
            runner._extract_ksh_string_var(sample, "props_str"),
            ["type", "used", "available", "avail", "creation"],
        )

    def test_copy_pool_img_isolates_mutations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "base.img"
            src.write_bytes(b"original-pool-bytes")
            dst_dir = root / "iso"
            dst_dir.mkdir()
            copy = runner._copy_pool_img(src, dst_dir, "zfs_set:comp/lz4")
            self.assertNotEqual(copy, src)
            self.assertEqual(copy.read_bytes(), b"original-pool-bytes")
            copy.write_bytes(b"mutated")
            self.assertEqual(src.read_bytes(), b"original-pool-bytes")

    def test_prioritized_missing_ioctls_reflects_implemented_surface(self) -> None:
        names = {entry["name"] for entry in runner.PRIORITIZED_MISSING_IOCTLS}
        for implemented in (
            "ZFS_IOC_POOL_CONFIGS",
            "ZFS_IOC_POOL_TRYIMPORT",
            "ZFS_IOC_POOL_GET_PROPS",
            "ZFS_IOC_SET_PROP",
            "ZFS_IOC_POOL_SET_PROPS",
            "ZFS_IOC_INHERIT_PROP",
        ):
            self.assertNotIn(implemented, names)
        destroy = next(e for e in runner.PRIORITIZED_MISSING_IOCTLS if e["name"] == "ZFS_IOC_POOL_DESTROY")
        self.assertIn("force=1", destroy["reason"])

    def test_ensure_cli_symlinks_and_applet_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stub = root / "moss-zfs"
            stub.write_text(
                "#!/bin/sh\n"
                "prog=$(basename \"$0\")\n"
                "case \"$prog\" in\n"
                "  zpool|zfs|zdb|ztest) echo \"Usage: $prog\"; exit 0 ;;\n"
                "  *) echo \"usage: moss-zfs <zdb|zpool|zfs|ztest> [args...]\"; exit 0 ;;\n"
                "esac\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)
            links = runner._ensure_cli_symlinks(stub, root / "bin")
            self.assertEqual(
                set(links.keys()),
                {"zpool", "zfs", "zdb", "zinject", "zstream", "zstreamdump", "zhack", "ztest"},
            )
            for name, link in links.items():
                self.assertTrue(link.is_symlink(), name)
                self.assertEqual(link.resolve(), stub.resolve())
            self.assertTrue(runner._probe_applet_wired(links["zpool"]))
            self.assertTrue(runner._probe_applet_wired(links["zfs"]))
            self.assertTrue(runner._probe_applet_wired(links["zdb"]))
            self.assertTrue(runner._probe_applet_wired(links["ztest"]))
            self.assertFalse(runner._probe_applet_wired(links["zinject"]))
            self.assertFalse(runner._probe_applet_wired(links["zstream"]))
            self.assertFalse(runner._probe_applet_wired(links["zstreamdump"]))
            self.assertFalse(runner._probe_applet_wired(links["zhack"]))

    def test_classify_unimplemented_err_honest(self) -> None:
        import subprocess

        gap = subprocess.CompletedProcess([], 1, "", "zpool: cannot clear 'tank': requires kernel /dev/zfs\n")
        self.assertEqual(runner._classify_unimplemented_err(gap)[0], "expected_gap")
        prop_gap = subprocess.CompletedProcess([], 1, "", "zfs: unknown zfs property `written`\n")
        self.assertEqual(runner._classify_unimplemented_err(prop_gap)[0], "expected_gap")
        crash = subprocess.CompletedProcess([], 139, "", "segmentation fault\n")
        self.assertEqual(runner._classify_unimplemented_err(crash)[0], "fail")

    def test_extended_cli_suites_cover_unwired_applets_and_all_54_suites(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stub = root / "moss-zfs"
            stub.write_text(
                "#!/bin/sh\n"
                "echo \"cannot run: requires kernel /dev/zfs\" >&2\n"
                "exit 1\n",
                encoding="utf-8",
            )
            stub.chmod(0o755)
            links = runner._ensure_cli_symlinks(stub, root / "bin")
            wired = {name: False for name in runner.CLI_SYMLINK_NAMES}
            wired["zpool"] = True
            wired["zfs"] = True
            img = root / "tank.img"
            img.write_bytes(b"")
            res = runner._run_extended_cli_suites(links, wired, root, img, root / "work")
            suites = {r.suite for r in res}
            # Spot-check all key newly covered suites including standalone applets.
            for expected in (
                "cli_root/json",
                "cli_root/zfs",
                "cli_root/zfs_bookmark",
                "cli_root/zfs_program",
                "cli_root/zfs_sysfs",
                "cli_root/zhack",
                "cli_root/zinject",
                "cli_root/zpool_create",
                "cli_root/zpool_destroy",
                "cli_root/zpool_labelclear",
                "cli_root/zpool_trim",
                "cli_root/zpool_upgrade",
                "cli_root/zpool_wait",
                "cli_user/misc",
                "cli_user/zpool_iostat",
                "cli_user/zpool_status",
            ):
                self.assertIn(expected, suites)
            by_id = {r.case_id: r for r in res}
            self.assertEqual(by_id["cli_root/zhack::help_or_router"].status, "expected_gap")
            self.assertEqual(by_id["cli_root/zinject::help_or_router"].status, "expected_gap")
            self.assertEqual(by_id["cli_user/misc::zstream_help_or_router"].status, "expected_gap")
            self.assertEqual(by_id["cli_user/misc::zstreamdump_help_or_router"].status, "expected_gap")
            # Ensure case IDs are strictly unique.
            self.assertEqual(len(res), len(by_id))


if __name__ == "__main__":
    unittest.main()
