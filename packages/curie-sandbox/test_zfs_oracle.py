"""Offline unit tests for curie_zfs_oracle zdb parsers, bit-flip helpers, and CLI dry-run."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest.mock import patch

import curie_zfs_oracle as czo
import zfs_oracle_guest as guest


SAMPLE_ZDB_L = """
------------------------------------
LABEL 0
------------------------------------
    version: 5000
    name: 'plain'
    state: 0
    txg: 4
    pool_guid: 1234567890123456789
    vdev_tree:
        type: 'disk'
        id: 0
        guid: 9876543210987654321
        ashift: 12
    labels = 0 1 2 3
------------------------------------
Uberblock[0]
    magic = 0000000000bab10c
    version = 5000
    txg = 4
    guid_sum = 1111111111111111111
    timestamp = 1765800000
    rootbp = DVA[0]=<0:1000:200> [L0 DMU objset] fletcher4 uncompressed
------------------------------------
Uberblock[5]
    magic = 0000000000bab10c
    version = 5000
    txg = 9
    guid_sum = 1111111111111111111
    timestamp = 1765800042 UTC = Tue Dec 15 15:13:05 2026
    bp = DVA[0]=<0:4000:200> [L0 DMU objset] fletcher4 uncompressed
    labels = 0 1 2 3
------------------------------------
LABEL 1
------------------------------------
    version: 5000
    name: 'plain'
"""


class ZfsOracleTests(unittest.TestCase):
    def test_parse_zdb_labels_extracts_active_highest_txg_uberblock(self):
        parsed = czo.parse_zdb_labels(SAMPLE_ZDB_L)
        self.assertEqual(parsed["pool_name"], "plain")
        self.assertEqual(parsed["pool_guid"], 1234567890123456789)
        self.assertEqual(parsed["version"], 5000)
        self.assertEqual(parsed["ashift"], 12)
        self.assertEqual(parsed["labels_unpacked"], [0, 1, 2, 3])
        self.assertEqual(parsed["uberblock_count"], 2)
        ub = parsed["active_uberblock"]
        self.assertIsNotNone(ub)
        self.assertEqual(ub["slot"], 5)
        self.assertEqual(ub["txg"], 9)
        self.assertEqual(ub["magic"], 0x00BAB10C)
        self.assertEqual(ub["timestamp"], 1765800042)
        self.assertIn("DVA[0]=<0:4000:200>", ub["rootbp"])
        self.assertEqual(ub["labels"], [0, 1, 2, 3])

    def test_parse_zdb_bbcc_clean_and_corrupt(self):
        clean = "Traversing all blocks to verify checksums and verify nothing leaked ...\n\n\tNo leaks (block sum matches space maps exactly)\n"
        res = czo.parse_zdb_bbcc(clean)
        self.assertTrue(res["verified_clean"])
        self.assertEqual(res["checksum_errors"], 0)
        self.assertEqual(res["leaked_bytes"], 0)

        bad = "Error counts:\n\terrno  count\n\t   52  3\n\nleaked space: 4096\n"
        bad_res = czo.parse_zdb_bbcc(bad)
        self.assertFalse(bad_res["verified_clean"])
        self.assertEqual(bad_res["checksum_errors"], 3)
        self.assertEqual(bad_res["leaked_bytes"], 4096)

    def test_label_offsets_and_flip_bytes_copy(self):
        size = 64 * 1024 * 1024
        offs = czo.label_offsets(size)
        self.assertEqual(offs, [0, 262144, size - 524288, size - 262144])
        self.assertEqual(czo.uberblock_slot_size(9), 1024)
        self.assertEqual(czo.uberblock_slot_size(12), 4096)

        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src.bin"
            dst = Path(td) / "dst.bin"
            src.write_bytes(b"\x00\xAA\x55\xFF")
            czo.flip_bytes_copy(src, dst, [1, 3])
            self.assertEqual(dst.read_bytes(), b"\x00\x55\x55\x00")

    def test_keyed_verify_requires_mounted_root_even_with_clean_pool(self):
        for auth in ({"has_raw_key": True}, {"passphrase": "fixture"}):
            for mount_rc, mounted in ((1, "no"), (1, "yes"), (0, "no"), (0, "yes")):
                with self.subTest(auth=auth, mount_rc=mount_rc, mounted=mounted), tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    (root / "pool.img").touch()
                    (root / "verify.key").write_bytes(bytes(32))
                    commands = []

                    def fake_run(cmd, **kwargs):
                        commands.append(cmd)
                        output = {
                            ("losetup", "-f"): "/dev/fixture",
                            ("zpool", "get"): "-\n",
                            ("zfs", "get"): "enc\n" if cmd[-2] == "encryptionroot" else mounted + "\n",
                            ("zfs", "list"): "enc\tenc\tavailable\n",
                            ("zpool", "status"): "No known data errors",
                            ("zdb", "-e"): "No leaks (block sum matches space maps exactly)",
                        }.get(tuple(cmd[:2]), "")
                        rc = mount_rc if cmd == ["zfs", "mount", "-a"] else 0
                        return CompletedProcess(cmd, rc, output, "")

                    with patch.multiple(guest, EXCHANGE=root, MNT_ROOT=root, run=fake_run):
                        rc = guest.handle_verify({"pool_name": "enc", "readonly": True, **auth})
                    report = json.loads((root / "verify-report.json").read_text())
                    expected = mount_rc == 0 and mounted == "yes"
                    self.assertEqual(rc, 0 if expected else 1)
                    self.assertIs(report["verified"], expected)
                    self.assertIn(["zfs", "get", "-H", "-o", "value", "mounted", "enc"], commands)
                    self.assertIn(["zpool", "export", "enc"], commands)
                    self.assertEqual(commands[-1], ["losetup", "-d", "/dev/fixture"])

    def test_bootfs_selects_mount_and_inherited_key(self):
        bootfs = "enc/ROOT/system"
        for key_root, mounted, expected in (("enc", "no", False), ("enc/ROOT", "yes", True), ("-", "yes", False)):
            with self.subTest(key_root=key_root), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                (root / "pool.img").touch()
                commands = []

                def fake_run(cmd, **kwargs):
                    commands.append(cmd)
                    output = {
                        ("losetup", "-f"): "/dev/fixture",
                        ("zpool", "get"): bootfs,
                        ("zfs", "list"): "enc\tenc\tavailable\n",
                        ("zpool", "status"): "No known data errors",
                        ("zdb", "-e"): "No leaks (block sum matches space maps exactly)",
                    }.get(tuple(cmd[:2]), "")
                    if cmd[:2] == ["zfs", "get"]:
                        output = key_root if cmd[-2] == "encryptionroot" else (mounted if cmd[-1] == bootfs else "yes")
                    return CompletedProcess(cmd, 0, output + "\n", "")

                with patch.multiple(guest, EXCHANGE=root, MNT_ROOT=root, run=fake_run):
                    rc = guest.handle_verify({"pool_name": "enc", "readonly": True, "passphrase": "fixture"})
                report = json.loads((root / "verify-report.json").read_text())
                self.assertEqual(rc, 0 if expected else 1)
                self.assertIs(report["verified"], expected)
                if key_root != "-":
                    self.assertIn(["zfs", "load-key", key_root], commands)
                    self.assertIn(["zfs", "get", "-H", "-o", "value", "mounted", bootfs], commands)
                self.assertIn(["zpool", "export", "enc"], commands)
                self.assertEqual(commands[-1], ["losetup", "-d", "/dev/fixture"])

    def test_bootfs_suite_generates_inherited_key_mount_pair(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            plan = io.StringIO()
            with redirect_stdout(plan):
                rc = czo.main(["--guest-dir", td, "--dry-run", "generate", "--out", td, "--suite", "bootfs"])
            self.assertEqual(rc, 0)
            request = json.loads(plan.getvalue())["request"]
            self.assertEqual(request["suite"], "bootfs")
            commands = []

            def fake_run(cmd, **kwargs):
                commands.append(cmd)
                value = "zfs-fixture"
                if cmd[1] == "get":
                    name = cmd[-1].split("/")[0]
                    value = {"bootfs": f"{name}/child", "encryptionroot": name,
                             "keystatus": "unavailable", "mounted": "no",
                             "canmount": "on" if name == "encboot" else "noauto"}[cmd[-2]]
                return CompletedProcess(cmd, 0, value + "\n", "")

            def fake_build(name, pool_size_mb, create_opts, populate_fn):
                self.assertIn("keyformat=raw", create_opts)
                self.assertIn(f"keylocation=file://{root}/encrypted-raw.key", create_opts)
                (root / name / "child").mkdir(parents=True)
                return {"name": name, "datasets": populate_fn(name, root)}

            with patch.multiple(guest, EXCHANGE=root, run=fake_run, build_pool_fixture=fake_build):
                self.assertEqual(guest.handle_generate(request), 0)
                guest.build_raw_fixture("encraw", 64, root / "encrypted-raw.key")
            manifest = json.loads((root / "manifest.json").read_text())
            self.assertEqual(manifest["keys"], {"encboot": "encrypted-raw.key", "encskip": "encrypted-raw.key"})
            self.assertEqual((root / "encrypted-raw.key").stat().st_size, 32)
            self.assertEqual(manifest["corrupt_fixtures"], [])
            self.assertEqual([p["name"] for p in manifest["pools"]], ["encboot", "encskip"])
            for pool, mode in zip(manifest["pools"], ("on", "noauto")):
                name = pool["name"]
                child = f"{name}/child"
                self.assertIn(["zfs", "get", "-H", "-o", "value", "encryptionroot", child], commands)
                self.assertEqual(pool["encryptionroot"], name)
                self.assertEqual(pool["bootfs"], child)
                self.assertEqual(pool["canmount"], mode)
                self.assertIs(pool["expected_keyed_verify"], mode == "on")
                self.assertIn(["zfs", "create", child], commands)
                self.assertIn(["zpool", "set", f"bootfs={child}", name], commands)
                self.assertIn(["zfs", "set", f"canmount={mode}", child], commands)
            self.assertFalse(any(cmd[1] == "set" and cmd[-1].startswith("encraw") for cmd in commands))

    def test_cli_dry_run_generate_and_verify(self):
        with tempfile.TemporaryDirectory() as td:
            guest = Path(td) / "guest"
            guest.mkdir()
            out_dir = Path(td) / "fixtures"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = czo.main(
                    [
                        "--guest-dir",
                        str(guest),
                        "--dry-run",
                        "generate",
                        "--out",
                        str(out_dir),
                        "--suite",
                        "all",
                    ]
                )
            self.assertEqual(rc, 0)
            gen_plan = json.loads(buf.getvalue())
            self.assertTrue(gen_plan["dry_run"])
            self.assertEqual(gen_plan["request"]["mode"], "generate")
            self.assertGreaterEqual(gen_plan["exchange_mb"], 320)

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc = czo.main(
                    [
                        "--guest-dir",
                        str(guest),
                        "--dry-run",
                        "verify",
                        str(Path(td) / "pool.img"),
                        "--passphrase",
                        "supersecret",
                    ]
                )
            self.assertEqual(rc, 0)
            ver_plan = json.loads(buf2.getvalue())
            self.assertEqual(ver_plan["request"]["passphrase"], "<redacted>")

            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc3 = czo.main(
                    [
                        "--guest-dir",
                        str(guest),
                        "--dry-run",
                        "generate",
                        "--suite",
                        "m5b",
                        "--out",
                        str(Path(td) / "out_m5b"),
                    ]
                )
            self.assertEqual(rc3, 0)
            m5b_plan = json.loads(buf3.getvalue())
            self.assertEqual(m5b_plan["request"]["suite"], "m5b")

            buf4 = io.StringIO()
            with redirect_stdout(buf4):
                rc4 = czo.main(
                    [
                        "--guest-dir",
                        str(guest),
                        "--dry-run",
                        "verify-image",
                        str(Path(td) / "pool.img"),
                    ]
                )
            self.assertEqual(rc4, 0)
            vi_plan = json.loads(buf4.getvalue())
            self.assertTrue(vi_plan["request"]["readonly"])

            buf_rt = io.StringIO()
            with redirect_stdout(buf_rt):
                rc_rt = czo.main(["--dry-run", "redteam-audit", "--moss-zfs-bin", "/tmp/moss-zfs"])
            self.assertEqual(rc_rt, 0)
            rt_plan = json.loads(buf_rt.getvalue())
            self.assertEqual(rt_plan["mode"], "redteam-audit")
            self.assertIn("redteam-audit", rt_plan["command"])

            buf5 = io.StringIO()
            with redirect_stdout(buf5):
                rc5 = czo.main(
                    [
                        "--guest-dir",
                        str(guest),
                        "--dry-run",
                        "verify-image",
                        str(Path(td) / "d0.img"),
                        "--extra-disk",
                        str(Path(td) / "d1.img"),
                        "--extra-disk",
                        str(Path(td) / "d2.img"),
                        "--raw-key-file",
                        str(Path(td) / "raw.key"),
                    ]
                )
            self.assertEqual(rc5, 0)
            multi_plan = json.loads(buf5.getvalue())
            self.assertEqual(multi_plan["request"]["disk_count"], 3)
            self.assertTrue(multi_plan["request"]["has_raw_key"])
            self.assertEqual(len(multi_plan["pool_imgs"]), 3)
            self.assertGreaterEqual(multi_plan["exchange_mb"], 256)

            child_key = Path(td) / "child.key"
            child_key.write_bytes(bytes(32))
            buf6 = io.StringIO()
            with redirect_stdout(buf6):
                rc6 = czo.main(
                    [
                        "--guest-dir",
                        str(guest),
                        "--dry-run",
                        "verify",
                        str(Path(td) / "pool.img"),
                        "--raw-key-file",
                        str(Path(td) / "raw.key"),
                        "--child-key",
                        f"encraw/child={child_key}",
                    ]
                )
            self.assertEqual(rc6, 0)
            child_plan = json.loads(buf6.getvalue())
            self.assertEqual(
                child_plan["request"]["child_keys"],
                [{"dataset": "encraw/child", "key_file": "child-key-0.key"}],
            )
            self.assertNotIn(str(child_key), json.dumps(child_plan["request"]))

            rc_bad = czo.main(
                [
                    "--guest-dir",
                    str(guest),
                    "--dry-run",
                    "verify",
                    str(Path(td) / "pool.img"),
                    "--child-key",
                    "encraw/child",
                ]
            )
            self.assertEqual(rc_bad, 2)

    def test_child_key_loads_and_mounts_independent_encryption_root(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pool.img").touch()
            (root / "verify.key").write_bytes(bytes(32))
            (root / "child-key-0.key").write_bytes(bytes([1]) * 32)
            commands = []

            def fake_run(cmd, **kwargs):
                commands.append(cmd)
                output = {
                    ("losetup", "-f"): "/dev/fixture",
                    ("zpool", "get"): "-\n",
                    ("zfs", "list"): "enc\tenc\tavailable\nenc/child\tenc/child\tavailable\n",
                    ("zpool", "status"): "No known data errors",
                    ("zdb", "-e"): "No leaks (block sum matches space maps exactly)",
                }.get(tuple(cmd[:2]), "")
                if cmd[:2] == ["zfs", "get"]:
                    if cmd[-2] == "encryptionroot":
                        output = "enc\n"
                    elif cmd[-1] == "enc/child":
                        output = "yes\n"
                    else:
                        output = "yes\n"
                return CompletedProcess(cmd, 0, output, "")

            with patch.multiple(guest, EXCHANGE=root, MNT_ROOT=root, run=fake_run):
                rc = guest.handle_verify(
                    {
                        "pool_name": "enc",
                        "readonly": True,
                        "has_raw_key": True,
                        "child_keys": [{"dataset": "enc/child", "key_file": "child-key-0.key"}],
                    }
                )
            report = json.loads((root / "verify-report.json").read_text())
            self.assertEqual(rc, 0)
            self.assertTrue(report["verified"])
            load_child = ["zfs", "load-key", "-L", f"file://{root / 'child-key-0.key'}", "enc/child"]
            self.assertIn(load_child, commands)
            self.assertIn(["zfs", "mount", "enc/child"], commands)
            self.assertIn(["zfs", "get", "-H", "-o", "value", "mounted", "enc/child"], commands)
            self.assertLess(commands.index(load_child), commands.index(["zfs", "mount", "-a"]))
            self.assertTrue(all("child-key-0.key" not in " ".join(cmd) or cmd[0] == "zfs" for cmd in commands))

    def test_child_key_mount_failure_fails_verify(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pool.img").touch()
            (root / "verify.key").write_bytes(bytes(32))
            (root / "child-key-0.key").write_bytes(bytes([1]) * 32)

            def fake_run(cmd, **kwargs):
                output = {
                    ("losetup", "-f"): "/dev/fixture",
                    ("zpool", "get"): "-\n",
                    ("zfs", "list"): "enc\tenc\tavailable\nenc/child\tenc/child\tunavailable\n",
                    ("zpool", "status"): "No known data errors",
                    ("zdb", "-e"): "No leaks (block sum matches space maps exactly)",
                }.get(tuple(cmd[:2]), "")
                if cmd[:2] == ["zfs", "get"]:
                    output = "enc\n" if cmd[-2] == "encryptionroot" else "yes\n"
                    if cmd[-1] == "enc/child" and cmd[-2] == "mounted":
                        output = "no\n"
                rc = 1 if cmd == ["zfs", "mount", "enc/child"] else 0
                return CompletedProcess(cmd, rc, output, "")

            with patch.multiple(guest, EXCHANGE=root, MNT_ROOT=root, run=fake_run):
                rc = guest.handle_verify(
                    {
                        "pool_name": "enc",
                        "readonly": True,
                        "has_raw_key": True,
                        "child_keys": [{"dataset": "enc/child", "key_file": "child-key-0.key"}],
                    }
                )
            report = json.loads((root / "verify-report.json").read_text())
            self.assertEqual(rc, 1)
            self.assertFalse(report["verified"])
            self.assertEqual(report["error"], "Child encryption key load or mount failed")

    def test_locked_child_encryption_root_fails_verify(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pool.img").touch()
            (root / "verify.key").write_bytes(bytes(32))

            def fake_run(cmd, **kwargs):
                output = {
                    ("losetup", "-f"): "/dev/fixture",
                    ("zpool", "get"): "-\n",
                    ("zfs", "list"): "enc\tenc\tavailable\nenc/child\tenc/child\tunavailable\n",
                    ("zpool", "status"): "No known data errors",
                    ("zdb", "-e"): "No leaks (block sum matches space maps exactly)",
                }.get(tuple(cmd[:2]), "")
                if cmd[:2] == ["zfs", "get"]:
                    output = "enc\n" if cmd[-2] == "encryptionroot" else "yes\n"
                return CompletedProcess(cmd, 0, output, "")

            with patch.multiple(guest, EXCHANGE=root, MNT_ROOT=root, run=fake_run):
                rc = guest.handle_verify({"pool_name": "enc", "readonly": True, "has_raw_key": True})
            report = json.loads((root / "verify-report.json").read_text())
            self.assertEqual(rc, 1)
            self.assertFalse(report["verified"])
            self.assertEqual(report["error"], "Locked child encryption root")
            self.assertEqual(report["child_dataset"], "enc/child")

    def test_malformed_encryption_root_line_fails_verify(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pool.img").touch()
            (root / "verify.key").write_bytes(bytes(32))

            def fake_run(cmd, **kwargs):
                output = {
                    ("losetup", "-f"): "/dev/fixture",
                    ("zpool", "get"): "-\n",
                    ("zfs", "list"): "enc\tenc\tavailable\nenc/bad-line-only-two-fields\tenc\n",
                    ("zpool", "status"): "No known data errors",
                    ("zdb", "-e"): "No leaks (block sum matches space maps exactly)",
                }.get(tuple(cmd[:2]), "")
                if cmd[:2] == ["zfs", "get"]:
                    output = "enc\n" if cmd[-2] == "encryptionroot" else "yes\n"
                return CompletedProcess(cmd, 0, output, "")

            with patch.multiple(guest, EXCHANGE=root, MNT_ROOT=root, run=fake_run):
                rc = guest.handle_verify({"pool_name": "enc", "readonly": True, "has_raw_key": True})
            report = json.loads((root / "verify-report.json").read_text())
            self.assertEqual(rc, 1)
            self.assertFalse(report["verified"])
            self.assertEqual(report["error"], "Malformed zfs list encryption-root output")
            self.assertEqual(report["line"], "enc/bad-line-only-two-fields\tenc")

    def test_list_zfs_datasets_fails_closed_on_malformed_line(self):
        good = CompletedProcess(
            ["zfs", "list"],
            0,
            "tank\tfilesystem\t100\t50\t-\ntank/vol\tvolume\t200\t200\t-\n",
            "",
        )
        with patch.object(guest, "run", return_value=good):
            rows = guest.list_zfs_datasets_and_snapshots("tank")
        self.assertEqual(len(rows), 2)
        self.assertIsNone(rows[1]["origin"])
        self.assertEqual(rows[1]["type"], "volume")

        bad = CompletedProcess(["zfs", "list"], 0, "tank\tfilesystem\t100\n", "")
        with patch.object(guest, "run", return_value=bad):
            with self.assertRaisesRegex(RuntimeError, "Malformed zfs list output line"):
                guest.list_zfs_datasets_and_snapshots("tank")

    def test_passphrase_file_cli_strips_newline_redacts_and_rejects_conflicts(self):
        with tempfile.TemporaryDirectory() as td:
            guest_dir = Path(td) / "guest"
            guest_dir.mkdir()
            pool_img = Path(td) / "pool.img"
            pool_img.write_bytes(b"img")
            pass_file = Path(td) / "pass.txt"
            secret = "fixture-secret-passphrase"
            pass_file.write_text(secret + "\r\n", encoding="utf-8")

            # Direct helper strips trailing CR/LF and preserves interior spaces.
            spaced = Path(td) / "spaced.txt"
            spaced.write_text("leading and trailing \n", encoding="utf-8")
            self.assertEqual(czo.read_passphrase_file(pass_file), secret)
            self.assertEqual(czo.read_passphrase_file(spaced), "leading and trailing ")

            # Dry-run redacts passphrase and never prints file path contents.
            out = io.StringIO()
            err = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                rc = czo.main(
                    [
                        "--guest-dir",
                        str(guest_dir),
                        "--dry-run",
                        "verify",
                        str(pool_img),
                        "--passphrase-file",
                        str(pass_file),
                    ]
                )
            self.assertEqual(rc, 0)
            plan = json.loads(out.getvalue())
            self.assertEqual(plan["request"]["passphrase"], "<redacted>")
            self.assertNotIn(secret, out.getvalue())
            self.assertNotIn(secret, err.getvalue())

            # Mutual exclusion with --passphrase (including empty string).
            for inline in (secret, ""):
                err = io.StringIO()
                with redirect_stderr(err):
                    rc = czo.main(
                        [
                            "--guest-dir",
                            str(guest_dir),
                            "--dry-run",
                            "verify",
                            str(pool_img),
                            "--passphrase",
                            inline,
                            "--passphrase-file",
                            str(pass_file),
                        ]
                    )
                self.assertEqual(rc, 2)
                self.assertIn("cannot specify both --passphrase and --passphrase-file", err.getvalue())
                self.assertNotIn(secret, err.getvalue())

            # Non-dry-run stages stripped passphrase into request.json without logging it.
            captured: dict = {}

            def fake_make_ext4(stage_dir, _img_path, _size_mb):
                captured["request"] = json.loads((stage_dir / "request.json").read_text(encoding="utf-8"))

            def fake_extract(_img_path, out_dir):
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / "verify-report.json").write_text('{"verified": true}\n', encoding="utf-8")

            out = io.StringIO()
            err = io.StringIO()
            with (
                redirect_stdout(out),
                redirect_stderr(err),
                patch.object(czo, "make_exchange_ext4", side_effect=fake_make_ext4),
                patch.object(czo.subprocess, "call", return_value=0),
                patch.object(czo, "extract_exchange_ext4", side_effect=fake_extract),
            ):
                rc = czo.main(
                    [
                        "--guest-dir",
                        str(guest_dir),
                        "verify",
                        str(pool_img),
                        "--passphrase-file",
                        str(pass_file),
                    ]
                )
            self.assertEqual(rc, 0)
            self.assertEqual(captured["request"]["passphrase"], secret)
            self.assertNotIn(secret, out.getvalue())
            self.assertNotIn(secret, err.getvalue())

            # Missing, empty, and invalid-UTF-8 passphrase files fail closed with exit 2.
            empty_file = Path(td) / "empty.txt"
            empty_file.write_text("\r\n", encoding="utf-8")
            bad_utf8 = Path(td) / "bad.bin"
            bad_utf8.write_bytes(b"\xff\xfe\xfd")
            for bad_path, expected in (
                (Path(td) / "missing.txt", "missing passphrase file"),
                (empty_file, "empty passphrase file"),
                (bad_utf8, "invalid UTF-8 in passphrase file"),
            ):
                err = io.StringIO()
                with redirect_stderr(err):
                    rc = czo.main(
                        [
                            "--guest-dir",
                            str(guest_dir),
                            "verify",
                            str(pool_img),
                            "--passphrase-file",
                            str(bad_path),
                        ]
                    )
                self.assertEqual(rc, 2)
                self.assertIn(expected, err.getvalue())


if __name__ == "__main__":
    unittest.main()
