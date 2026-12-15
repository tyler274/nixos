#!/usr/bin/env python3
"""Space-conserving ZFS CoW clone manager for Curie agent sandboxes (TYL-139).

Creates instant, quota-bounded copy-on-write clones under a dedicated sandbox
parent dataset (default: ``agents/coda/curie``) without ever touching root
pools, live host mounts, or Cyrene's protected Coda datasets.

All destructive operations fail closed unless:
1. The target dataset is a strict child of ``<root-dataset>/runs/<run-id>``
   (or an unreferenced ``@curie-*`` snapshot on ``<root-dataset>/base``).
2. The target dataset carries the user property ``curie:sandbox=true``.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import PurePosixPath
import re
import subprocess
import sys
from typing import Iterable, Sequence

DEFAULT_ROOT_DATASET = "agents/coda/curie"
DEFAULT_MOUNT_ROOT = "/agents/coda/curie"
DEFAULT_QUOTA = "16G"
SANDBOX_PROP = "curie:sandbox"
CREATED_PROP = "curie:created_at"
SNAPSHOT_PREFIX = "curie-"

FORBIDDEN_POOLS = frozenset({"rpool", "bpool", "zroot", "tank", "boot-pool"})
PROTECTED_DATASETS = frozenset(
    {
        "agents",
        "agents/ccache",
        "agents/coda",
        "agents/coda/src",
        "agents/coda/build",
        "agents/coda/ci",
        "agents/coda/host",
    }
)
FORBIDDEN_MOUNT_PREFIXES = (
    "/",
    "/boot",
    "/efi",
    "/etc",
    "/home",
    "/nix",
    "/root",
    "/run",
    "/usr",
    "/var",
)
PROTECTED_EXACT_MOUNTS = frozenset(
    {
        "/agents",
        "/agents/coda",
        "/agents/coda/src",
        "/agents/coda/build",
        "/agents/coda/ci",
        "/agents/coda/host",
    }
)

DATASET_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}\Z")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}\Z")
QUOTA_RE = re.compile(r"^(?:none|[1-9][0-9]*[KMGTkmgt]?)\Z")


class SandboxSafetyError(ValueError):
    """Raised when a requested ZFS operation violates fail-closed boundaries."""


@dataclass(frozen=True)
class DatasetInfo:
    name: str
    used: int
    referenced: int
    mountpoint: str
    origin: str
    sandbox_marker: str
    created_at: str


def validate_root_dataset(dataset: str) -> str:
    if not dataset or "@" in dataset or "#" in dataset or " " in dataset:
        raise SandboxSafetyError(f"Invalid root dataset name: {dataset!r}")
    parts = dataset.split("/")
    if len(parts) < 2:
        raise SandboxSafetyError(
            f"Root dataset must be a nested child dataset (not a top-level pool): {dataset!r}"
        )
    if parts[0] in FORBIDDEN_POOLS:
        raise SandboxSafetyError(
            f"Refusing to operate on forbidden system pool {parts[0]!r}: {dataset!r}"
        )
    for part in parts:
        if part in (".", "..") or not DATASET_SEGMENT_RE.fullmatch(part):
            raise SandboxSafetyError(f"Invalid dataset path component {part!r} in {dataset!r}")
    if dataset in PROTECTED_DATASETS:
        raise SandboxSafetyError(f"Refusing to use protected dataset as sandbox root: {dataset!r}")
    return dataset


def validate_identifier(value: str, label: str) -> str:
    if not value or not ID_RE.fullmatch(value) or value in (".", ".."):
        raise SandboxSafetyError(
            f"Invalid {label} {value!r}: must match {ID_RE.pattern}"
        )
    return value


def validate_quota(quota: str) -> str:
    if not QUOTA_RE.fullmatch(quota):
        raise SandboxSafetyError(
            f"Invalid ZFS quota {quota!r}: expected 'none' or positive integer with optional K/M/G/T suffix"
        )
    return quota.upper() if quota.lower() != "none" else "none"


def validate_mount_root(mount_root: str) -> str:
    if not mount_root or not mount_root.startswith("/"):
        raise SandboxSafetyError(f"Mount root must be an absolute path: {mount_root!r}")
    if ".." in PurePosixPath(mount_root).parts:
        raise SandboxSafetyError(f"Mount root must not contain '..': {mount_root!r}")
    normalized = str(PurePosixPath(mount_root))
    if normalized in PROTECTED_EXACT_MOUNTS:
        raise SandboxSafetyError(f"Refusing protected mount path: {normalized!r}")
    for prefix in FORBIDDEN_MOUNT_PREFIXES:
        if prefix == "/" and normalized == "/":
            raise SandboxSafetyError("Refusing root mount '/'")
        if prefix != "/" and (normalized == prefix or normalized.startswith(prefix + "/")):
            raise SandboxSafetyError(
                f"Refusing mount root inside system path {prefix!r}: {normalized!r}"
            )
    return normalized


def base_dataset(root: str) -> str:
    return f"{validate_root_dataset(root)}/base"


def runs_parent(root: str) -> str:
    return f"{validate_root_dataset(root)}/runs"


def run_dataset(root: str, run_id: str) -> str:
    return f"{runs_parent(root)}/{validate_identifier(run_id, 'run-id')}"


def snapshot_name(root: str, tag: str) -> str:
    clean_tag = validate_identifier(tag, "snapshot tag")
    if not clean_tag.startswith(SNAPSHOT_PREFIX):
        clean_tag = f"{SNAPSHOT_PREFIX}{clean_tag}"
    return f"{base_dataset(root)}@{clean_tag}"


def iso_now(now: datetime | None = None) -> str:
    dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def default_snapshot_tag(now: datetime | None = None) -> str:
    dt = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return f"{SNAPSHOT_PREFIX}{dt.strftime('%Y%m%d-%H%M%S')}"


def plan_init_base(
    root: str,
    mount_root: str,
    base_quota: str = "none",
    existing: set[str] | None = None,
) -> list[list[str]]:
    root = validate_root_dataset(root)
    mount_root = validate_mount_root(mount_root)
    quota = validate_quota(base_quota)
    existing = existing or set()
    cmds: list[list[str]] = []

    if root not in existing:
        cmds.append(
            [
                "zfs",
                "create",
                "-p",
                "-o",
                "canmount=off",
                "-o",
                "mountpoint=none",
                "-o",
                "compression=zstd",
                "-o",
                "atime=off",
                "-o",
                f"{SANDBOX_PROP}=root",
                root,
            ]
        )

    base = base_dataset(root)
    if base not in existing:
        cmd = [
            "zfs",
            "create",
            "-o",
            f"mountpoint={mount_root}/base",
            "-o",
            "compression=zstd",
            "-o",
            "atime=off",
            "-o",
            f"{SANDBOX_PROP}=base",
        ]
        if quota != "none":
            cmd.extend(["-o", f"quota={quota}"])
        cmd.append(base)
        cmds.append(cmd)

    runs = runs_parent(root)
    if runs not in existing:
        cmds.append(
            [
                "zfs",
                "create",
                "-o",
                "canmount=off",
                "-o",
                "mountpoint=none",
                "-o",
                "compression=zstd",
                "-o",
                "atime=off",
                "-o",
                f"{SANDBOX_PROP}=runs",
                runs,
            ]
        )
    return cmds


def plan_snapshot(root: str, tag: str) -> list[list[str]]:
    snap = snapshot_name(root, tag)
    return [["zfs", "snapshot", "-o", f"{SANDBOX_PROP}=snapshot", snap]]


def plan_clone(
    root: str,
    mount_root: str,
    run_id: str,
    snapshot_tag: str,
    quota: str = DEFAULT_QUOTA,
    create_snapshot: bool = False,
    now: datetime | None = None,
) -> list[list[str]]:
    root = validate_root_dataset(root)
    mount_root = validate_mount_root(mount_root)
    clean_run = validate_identifier(run_id, "run-id")
    clean_quota = validate_quota(quota)
    snap = snapshot_name(root, snapshot_tag)
    target = run_dataset(root, clean_run)
    mountpoint = f"{mount_root}/runs/{clean_run}"
    created = iso_now(now)

    cmds: list[list[str]] = []
    if create_snapshot:
        cmds.extend(plan_snapshot(root, snapshot_tag))

    clone_cmd = [
        "zfs",
        "clone",
        "-o",
        f"mountpoint={mountpoint}",
        "-o",
        "compression=zstd",
        "-o",
        "atime=off",
        "-o",
        f"{SANDBOX_PROP}=true",
        "-o",
        f"{CREATED_PROP}={created}",
    ]
    if clean_quota != "none":
        clone_cmd.extend(["-o", f"quota={clean_quota}", "-o", f"refquota={clean_quota}"])
    clone_cmd.extend([snap, target])
    cmds.append(clone_cmd)
    return cmds


def parse_dataset_inventory(text: str, root: str) -> dict[str, DatasetInfo]:
    root = validate_root_dataset(root)
    prefix = root + "/"
    rows: dict[str, DatasetInfo] = {}
    for raw in text.splitlines():
        if not raw.strip():
            continue
        parts = raw.split("\t")
        if len(parts) != 7:
            raise SandboxSafetyError(f"Malformed zfs list row: {raw!r}")
        name, used_s, ref_s, mountpoint, origin, marker, created = parts
        if name == root or name.startswith(prefix):
            rows[name] = DatasetInfo(
                name=name,
                used=int(used_s),
                referenced=int(ref_s),
                mountpoint=mountpoint,
                origin=origin,
                sandbox_marker=marker,
                created_at=created,
            )
    return rows


def plan_destroy(
    root: str,
    run_id: str,
    inventory: dict[str, DatasetInfo],
) -> list[list[str]]:
    target = run_dataset(root, run_id)
    if target not in inventory:
        raise SandboxSafetyError(f"Sandbox clone not found under {runs_parent(root)}: {target}")
    info = inventory[target]
    if info.sandbox_marker != "true":
        raise SandboxSafetyError(
            f"Refusing to destroy {target}: missing {SANDBOX_PROP}=true (found {info.sandbox_marker!r})"
        )
    prefix = target + "/"
    nested = [name for name in inventory if name.startswith(prefix)]
    if nested:
        raise SandboxSafetyError(
            f"Refusing to destroy {target}: unexpected nested datasets {sorted(nested)}"
        )
    return [["zfs", "destroy", target]]


def parse_iso_utc(raw: str) -> datetime | None:
    if not raw or raw == "-":
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def plan_gc(
    root: str,
    inventory: dict[str, DatasetInfo],
    snapshots: Iterable[str],
    max_age_hours: float,
    now: datetime | None = None,
    prune_snapshots: bool = True,
) -> list[list[str]]:
    if max_age_hours < 0:
        raise SandboxSafetyError("max_age_hours must be non-negative")
    root = validate_root_dataset(root)
    rparent = runs_parent(root) + "/"
    base_snap_prefix = f"{base_dataset(root)}@{SNAPSHOT_PREFIX}"
    cutoff = (now or datetime.now(timezone.utc)).astimezone(timezone.utc) - timedelta(
        hours=max_age_hours
    )

    to_destroy: list[str] = []
    remaining_origins: set[str] = set()

    for name, info in sorted(inventory.items()):
        if not name.startswith(rparent):
            continue
        remainder = name[len(rparent) :]
        if "/" in remainder:
            continue
        created = parse_iso_utc(info.created_at)
        expired = info.sandbox_marker == "true" and created is not None and created <= cutoff
        if expired:
            to_destroy.append(name)
        elif info.origin and info.origin != "-":
            remaining_origins.add(info.origin)

    cmds: list[list[str]] = [["zfs", "destroy", name] for name in to_destroy]

    if prune_snapshots:
        for snap in sorted(set(snapshots)):
            if not snap.startswith(base_snap_prefix):
                continue
            if snap not in remaining_origins:
                cmds.append(["zfs", "destroy", snap])

    return cmds


def run_zfs(args: Sequence[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, check=check, capture_output=True, text=True)


def live_inventory(root: str) -> dict[str, DatasetInfo]:
    proc = run_zfs(
        [
            "zfs",
            "list",
            "-H",
            "-p",
            "-r",
            "-t",
            "filesystem",
            "-o",
            f"name,used,referenced,mountpoint,origin,{SANDBOX_PROP},{CREATED_PROP}",
            root,
        ],
        check=False,
    )
    if proc.returncode != 0:
        return {}
    return parse_dataset_inventory(proc.stdout, root)


def live_base_snapshots(root: str) -> list[str]:
    proc = run_zfs(
        ["zfs", "list", "-H", "-t", "snapshot", "-o", "name", "-d", "1", base_dataset(root)],
        check=False,
    )
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def execute_plan(cmds: Sequence[Sequence[str]], dry_run: bool, as_json: bool) -> int:
    if dry_run:
        if as_json:
            print(json.dumps({"dry_run": True, "commands": [list(c) for c in cmds]}, indent=2))
        else:
            for cmd in cmds:
                print(" ".join(cmd))
        return 0
    for cmd in cmds:
        proc = run_zfs(cmd, check=False)
        if proc.returncode != 0:
            sys.stderr.write(f"Command failed ({proc.returncode}): {' '.join(cmd)}\n")
            if proc.stderr:
                sys.stderr.write(proc.stderr)
            return proc.returncode
    if as_json:
        print(json.dumps({"dry_run": False, "commands": [list(c) for c in cmds]}, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--root-dataset",
        default=os.environ.get("CURIE_ZFS_ROOT", DEFAULT_ROOT_DATASET),
        help=f"Sandbox ZFS parent dataset (default: {DEFAULT_ROOT_DATASET})",
    )
    ap.add_argument(
        "--mount-root",
        default=os.environ.get("CURIE_ZFS_MOUNT_ROOT", DEFAULT_MOUNT_ROOT),
        help=f"Sandbox mountpoint root (default: {DEFAULT_MOUNT_ROOT})",
    )
    ap.add_argument("--dry-run", action="store_true", help="Print ZFS commands without executing")
    ap.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")

    sub = ap.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init-base", help="Create sandbox root, base, and runs datasets")
    p_init.add_argument("--base-quota", default="none", help="Optional ZFS quota on base dataset")

    p_snap = sub.add_parser("snapshot", help="Create an immutable snapshot of <root>/base")
    p_snap.add_argument("--tag", default=None, help="Snapshot tag (default: UTC timestamp)")

    p_clone = sub.add_parser("clone", help="Create a quota-bounded CoW clone under <root>/runs")
    p_clone.add_argument("--run-id", required=True, help="Unique sandbox run identifier")
    p_clone.add_argument("--snapshot", default=None, help="Existing base snapshot tag to clone")
    p_clone.add_argument(
        "--auto-snapshot",
        action="store_true",
        help="Take a fresh snapshot of base before cloning",
    )
    p_clone.add_argument(
        "--quota",
        default=DEFAULT_QUOTA,
        help=f"Per-clone ZFS quota and refquota (default: {DEFAULT_QUOTA})",
    )

    p_destroy = sub.add_parser("destroy", help="Destroy a single sandbox run clone")
    p_destroy.add_argument("--run-id", required=True, help="Sandbox run identifier to destroy")

    sub.add_parser("list", help="List sandbox clones and space usage")

    p_gc = sub.add_parser("gc", help="Destroy expired sandbox clones and unreferenced snapshots")
    p_gc.add_argument("--max-age-hours", type=float, default=24.0, help="Expire clones older than N hours")
    p_gc.add_argument(
        "--keep-snapshots",
        action="store_true",
        help="Do not prune unreferenced @curie-* snapshots",
    )
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        root = validate_root_dataset(args.root_dataset)
        mount_root = validate_mount_root(args.mount_root)

        if args.command == "init-base":
            existing = set() if args.dry_run else set(live_inventory(root))
            cmds = plan_init_base(root, mount_root, base_quota=args.base_quota, existing=existing)
            return execute_plan(cmds, args.dry_run, args.as_json)

        if args.command == "snapshot":
            tag = args.tag or default_snapshot_tag()
            cmds = plan_snapshot(root, tag)
            return execute_plan(cmds, args.dry_run, args.as_json)

        if args.command == "clone":
            tag = args.snapshot or default_snapshot_tag()
            create_snap = args.auto_snapshot or args.snapshot is None
            cmds = plan_clone(
                root,
                mount_root,
                run_id=args.run_id,
                snapshot_tag=tag,
                quota=args.quota,
                create_snapshot=create_snap,
            )
            return execute_plan(cmds, args.dry_run, args.as_json)

        if args.command == "destroy":
            if args.dry_run:
                target = run_dataset(root, args.run_id)
                return execute_plan([["zfs", "destroy", target]], True, args.as_json)
            inv = live_inventory(root)
            cmds = plan_destroy(root, args.run_id, inv)
            return execute_plan(cmds, False, args.as_json)

        if args.command == "list":
            inv = live_inventory(root)
            rparent = runs_parent(root) + "/"
            runs = [
                {
                    "name": info.name,
                    "used_bytes": info.used,
                    "referenced_bytes": info.referenced,
                    "mountpoint": info.mountpoint,
                    "origin": info.origin,
                    "created_at": info.created_at,
                }
                for name, info in sorted(inv.items())
                if name.startswith(rparent)
            ]
            if args.as_json:
                print(json.dumps(runs, indent=2))
            else:
                for r in runs:
                    print(
                        f"{r['name']}\tused={r['used_bytes']}\tref={r['referenced_bytes']}\t"
                        f"origin={r['origin']}\tcreated={r['created_at']}\tmount={r['mountpoint']}"
                    )
            return 0

        if args.command == "gc":
            inv = live_inventory(root)
            snaps = live_base_snapshots(root)
            cmds = plan_gc(
                root,
                inv,
                snaps,
                max_age_hours=args.max_age_hours,
                prune_snapshots=not args.keep_snapshots,
            )
            return execute_plan(cmds, args.dry_run, args.as_json)

        ap.error(f"Unhandled command: {args.command}")
        return 2
    except SandboxSafetyError as err:
        sys.stderr.write(f"SAFETY ERROR: {err}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
