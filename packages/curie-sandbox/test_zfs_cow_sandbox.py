"""Offline unit tests for zfs_cow_sandbox fail-closed safety and CoW planning."""

from datetime import datetime, timezone
import io
import json
from contextlib import redirect_stdout
import unittest

import zfs_cow_sandbox as zcs


class ZfsCowSandboxTests(unittest.TestCase):
    def test_rejects_system_pools_and_protected_datasets(self):
        bad_roots = [
            "",
            "agents",
            "rpool/nixos/root",
            "rpool/curie",
            "bpool/curie",
            "agents/coda",
            "agents/coda/src",
            "agents/coda/build",
            "agents/coda/ci",
            "agents/coda/host",
            "agents/coda/curie@snap",
            "agents/coda/../rpool",
        ]
        for bad in bad_roots:
            with self.subTest(bad=bad):
                with self.assertRaises(zcs.SandboxSafetyError):
                    zcs.validate_root_dataset(bad)

    def test_rejects_unsafe_mount_roots(self):
        for bad in ("/", "/boot", "/efi", "/etc/curie", "/home/luluco", "/var/lib/sbctl", "/agents/coda/src", "relative/path"):
            with self.subTest(bad=bad):
                with self.assertRaises(zcs.SandboxSafetyError):
                    zcs.validate_mount_root(bad)

    def test_rejects_bad_run_ids_and_quotas(self):
        for bad_id in ("", "..", "a/b", "run@snap", "RunUpper", "-dash", "a;rm"):
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(zcs.SandboxSafetyError):
                    zcs.validate_identifier(bad_id, "run-id")
        for bad_quota in ("", "0", "-5G", "16GiB", "16G;id"):
            with self.subTest(bad_quota=bad_quota):
                with self.assertRaises(zcs.SandboxSafetyError):
                    zcs.validate_quota(bad_quota)

    def test_plan_init_base_skips_existing(self):
        cmds = zcs.plan_init_base(
            "agents/coda/curie",
            "/agents/coda/curie",
            base_quota="64g",
            existing={"agents/coda/curie"},
        )
        self.assertEqual(len(cmds), 2)
        self.assertIn("quota=64G", cmds[0])
        self.assertEqual(cmds[0][-1], "agents/coda/curie/base")
        self.assertEqual(cmds[1][-1], "agents/coda/curie/runs")

    def test_plan_clone_sets_quota_compression_and_marker(self):
        fixed = datetime(2026, 12, 15, 18, 0, 0, tzinfo=timezone.utc)
        cmds = zcs.plan_clone(
            "agents/coda/curie",
            "/agents/coda/curie",
            run_id="moss-pr-42",
            snapshot_tag="base-v1",
            quota="12g",
            create_snapshot=True,
            now=fixed,
        )
        self.assertEqual(len(cmds), 2)
        self.assertEqual(cmds[0], ["zfs", "snapshot", "-o", "curie:sandbox=snapshot", "agents/coda/curie/base@curie-base-v1"])
        clone_cmd = cmds[1]
        self.assertEqual(clone_cmd[:2], ["zfs", "clone"])
        self.assertIn("quota=12G", clone_cmd)
        self.assertIn("refquota=12G", clone_cmd)
        self.assertIn("compression=zstd", clone_cmd)
        self.assertIn("atime=off", clone_cmd)
        self.assertIn("curie:sandbox=true", clone_cmd)
        self.assertIn("curie:created_at=2026-12-15T18:00:00Z", clone_cmd)
        self.assertEqual(
            clone_cmd[-2:],
            ["agents/coda/curie/base@curie-base-v1", "agents/coda/curie/runs/moss-pr-42"],
        )

    def test_plan_destroy_requires_marker_and_no_children(self):
        raw = "\n".join(
            [
                "agents/coda/curie/runs/good\t4096\t1048576\t/agents/coda/curie/runs/good\tagents/coda/curie/base@curie-1\ttrue\t2026-12-15T10:00:00Z",
                "agents/coda/curie/runs/unmarked\t4096\t1048576\t/agents/coda/curie/runs/unmarked\tagents/coda/curie/base@curie-1\t-\t2026-12-15T10:00:00Z",
                "agents/coda/curie/runs/has-child\t4096\t1048576\t/agents/coda/curie/runs/has-child\tagents/coda/curie/base@curie-1\ttrue\t2026-12-15T10:00:00Z",
                "agents/coda/curie/runs/has-child/sub\t4096\t4096\t/agents/coda/curie/runs/has-child/sub\t-\ttrue\t2026-12-15T10:00:00Z",
            ]
        )
        inv = zcs.parse_dataset_inventory(raw, "agents/coda/curie")
        self.assertEqual(
            zcs.plan_destroy("agents/coda/curie", "good", inv),
            [["zfs", "destroy", "agents/coda/curie/runs/good"]],
        )
        with self.assertRaises(zcs.SandboxSafetyError):
            zcs.plan_destroy("agents/coda/curie", "unmarked", inv)
        with self.assertRaises(zcs.SandboxSafetyError):
            zcs.plan_destroy("agents/coda/curie", "has-child", inv)

    def test_plan_gc_destroys_expired_clones_then_unreferenced_snapshots(self):
        raw = "\n".join(
            [
                "agents/coda/curie/runs/old-1\t4096\t1048576\t/agents/coda/curie/runs/old-1\tagents/coda/curie/base@curie-old\ttrue\t2026-12-14T00:00:00Z",
                "agents/coda/curie/runs/fresh-1\t4096\t1048576\t/agents/coda/curie/runs/fresh-1\tagents/coda/curie/base@curie-live\ttrue\t2026-12-15T17:00:00Z",
                "agents/coda/curie/runs/manual\t4096\t1048576\t/agents/coda/curie/runs/manual\tagents/coda/curie/base@curie-manual\t-\t2020-01-01T00:00:00Z",
            ]
        )
        inv = zcs.parse_dataset_inventory(raw, "agents/coda/curie")
        snaps = [
            "agents/coda/curie/base@curie-old",
            "agents/coda/curie/base@curie-live",
            "agents/coda/curie/base@curie-manual",
            "agents/coda/curie/base@user-keep",
        ]
        now = datetime(2026, 12, 15, 18, 0, 0, tzinfo=timezone.utc)
        cmds = zcs.plan_gc("agents/coda/curie", inv, snaps, max_age_hours=24, now=now)
        self.assertEqual(
            cmds,
            [
                ["zfs", "destroy", "agents/coda/curie/runs/old-1"],
                ["zfs", "destroy", "agents/coda/curie/base@curie-old"],
            ],
        )

    def test_cli_dry_run_json(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = zcs.main(
                [
                    "--dry-run",
                    "--json",
                    "clone",
                    "--run-id",
                    "smoke-1",
                    "--snapshot",
                    "s1",
                    "--quota",
                    "8G",
                ]
            )
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["dry_run"])
        self.assertEqual(payload["commands"][0][-1], "agents/coda/curie/runs/smoke-1")


if __name__ == "__main__":
    unittest.main()
