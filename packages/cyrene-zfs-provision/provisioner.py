#!/usr/bin/env python3
"""Declarative, plan-first ZFS & multi-pool storage provisioner.

Implements M6.9b (multi-pool ZFS, native encryption, mirrored FAT32 ESPs) and
M6.9c (deadlock-free zswap + encrypted raw/RAID1 swap + optional XFS build
scratch) with dry-run as the default mode.

Pure Python 3 standard library; zero external runtime dependencies.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
VALID_TOPOLOGIES = ("single", "mirror", "raidz1", "raidz2", "raidz3")
MIN_DISKS = {
    "single": 1,
    "mirror": 2,
    "raidz1": 3,
    "raidz2": 4,
    "raidz3": 5,
}
VALID_CANMOUNT = ("on", "noauto", "off")
VALID_KEYFORMATS = ("passphrase", "raw")
VALID_SWAP_BACKENDS = ("partition", "mdadm-raid1", "zvol")
VALID_SWAP_ENCRYPTIONS = ("dm-crypt", "luks2")

# Reject fields that could carry inline secret/key material inside specs.
FORBIDDEN_SECRET_KEYS = frozenset(
    {
        "passphrase",
        "password",
        "key",
        "raw_key",
        "key_material",
        "key_bytes",
        "key_hex",
        "key_b64",
        "secret",
        "luks_passphrase",
    }
)

DATASET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]*$")
POOL_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]*$")
MAPPER_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
LABEL_RE = re.compile(r"^[A-Za-z0-9_.-]{1,16}$")

# Sprout Stage-1 layout paths placed on every mirrored FAT32 ESP.
SPROUT_STAGE1_PATHS = [
    "EFI/sprout/sproutx64.efi",
    "EFI/BOOT/BOOTX64.EFI",
]


class ProvisionerError(ValueError):
    """Raised when a storage specification or execution precondition fails."""


def partition_path(disk: str, part_num: int) -> str:
    """Return the kernel/udev partition path for `disk` and 1-based `part_num`."""
    if not disk.startswith("/dev/"):
        raise ProvisionerError(f"disk path must start with /dev/: {disk!r}")
    if part_num < 1:
        raise ProvisionerError(f"partition number must be >= 1, got {part_num}")
    if disk.startswith("/dev/disk/"):
        return f"{disk}-part{part_num}"
    base = os.path.basename(disk)
    if base[-1].isdigit():
        return f"{disk}p{part_num}"
    return f"{disk}{part_num}"


def _validate_no_inline_secrets(obj: Any, path: str = "$") -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            lowered = str(k).lower()
            if lowered in FORBIDDEN_SECRET_KEYS:
                raise ProvisionerError(
                    f"forbidden inline secret field {path}.{k}: "
                    "pass key material only via keylocation (prompt or file:///path)"
                )
            _validate_no_inline_secrets(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _validate_no_inline_secrets(item, f"{path}[{idx}]")


def _validate_keylocation(loc: str, ctx: str) -> None:
    if not isinstance(loc, str) or not loc:
        raise ProvisionerError(f"{ctx}: keylocation must be a non-empty string")
    if any(ch in loc for ch in ("\n", "\r", "\x00")):
        raise ProvisionerError(f"{ctx}: keylocation contains invalid control character")
    if loc == "prompt":
        return
    if loc.startswith("file:///"):
        file_path = loc[len("file://") :]
        if not file_path.startswith("/") or len(file_path) < 2:
            raise ProvisionerError(f"{ctx}: invalid keylocation file path: {loc!r}")
        if ".." in Path(file_path).parts:
            raise ProvisionerError(f"{ctx}: keylocation must not contain '..': {loc!r}")
        return
    raise ProvisionerError(
        f"{ctx}: keylocation must be 'prompt' or 'file:///absolute/path', got {loc!r}"
    )


def _validate_encryption(enc: dict[str, Any] | None, ctx: str) -> dict[str, Any] | None:
    if enc is None:
        return None
    if not isinstance(enc, dict):
        raise ProvisionerError(f"{ctx}: encryption must be an object")
    cipher = enc.get("algorithm", "aes-256-gcm")
    if cipher != "aes-256-gcm":
        raise ProvisionerError(
            f"{ctx}: unsupported encryption algorithm {cipher!r} (expected 'aes-256-gcm')"
        )
    keyformat = enc.get("keyformat")
    if keyformat not in VALID_KEYFORMATS:
        raise ProvisionerError(
            f"{ctx}: keyformat must be one of {VALID_KEYFORMATS}, got {keyformat!r}"
        )
    keylocation = enc.get("keylocation")
    if keyformat == "raw" and keylocation == "prompt":
        raise ProvisionerError(f"{ctx}: keyformat='raw' requires keylocation='file:///...'")
    _validate_keylocation(keylocation, ctx)
    return {
        "algorithm": cipher,
        "keyformat": keyformat,
        "keylocation": keylocation,
    }


def _validate_pool_name(name: str) -> None:
    if not isinstance(name, str) or not POOL_NAME_RE.match(name):
        raise ProvisionerError(f"invalid ZFS pool name: {name!r}")


def _validate_dataset_name(pool_name: str, ds_name: str) -> None:
    if not isinstance(ds_name, str) or not DATASET_NAME_RE.match(ds_name):
        raise ProvisionerError(f"invalid ZFS dataset name: {ds_name!r}")
    if ".." in ds_name or "//" in ds_name:
        raise ProvisionerError(f"invalid ZFS dataset name: {ds_name!r}")
    if ds_name != pool_name and not ds_name.startswith(f"{pool_name}/"):
        raise ProvisionerError(
            f"dataset {ds_name!r} does not belong to pool {pool_name!r}"
        )


def _validate_mapper_name(name: str, ctx: str) -> None:
    if not isinstance(name, str) or not MAPPER_NAME_RE.match(name):
        raise ProvisionerError(
            f"{ctx}: invalid dm-crypt mapper name {name!r} (use ASCII alnum/underscore without dashes)"
        )


def build_cyrene_profile(
    boot_disks: list[str] | None = None,
    agents_disk: str | None = None,
    swap_disk: str | None = None,
    swap_backend: str | None = None,
    swap_encryption: str | None = None,
    key_file: str | None = None,
    root_key_location: str | None = None,
) -> dict[str, Any]:
    """Return Cyrene's reference declarative storage specification."""
    rpool_disks = boot_disks or [
        "/dev/disk/by-id/nvme-CT4000P310SSD8-LEG1",
        "/dev/disk/by-id/nvme-CT4000P310SSD8-LEG2",
    ]
    agents_dev = agents_disk or "/dev/disk/by-id/nvme-Samsung_SSD_980_PRO_2TB_S6B0NL0TA08502B"
    swap_dev = swap_disk or "/dev/disk/by-id/nvme-Samsung_SSD_990_PRO_2TB_S73WNJ0TA08364H"
    coda_key = key_file or "/etc/zfs/keys/agents-coda.key"
    root_key_loc = root_key_location or "prompt"
    root_keyformat = "raw" if root_key_loc.startswith("file:///") else "passphrase"
    backend = swap_backend or "partition"
    enc_mode = swap_encryption or "dm-crypt"

    swap_spec: dict[str, Any] = {
        "zswap": {
            "enable": True,
            "compressor": "zstd",
            "zpool": "zsmalloc",
            "maxPoolPercent": 25,
        },
        "sysctl": {
            "vm.swappiness": 10,
            "vm.min_free_kbytes": 2097152,
        },
        "zfs_arc_max_bytes": 17179869184,  # 16 GiB cap on workstation class
        "oom": {
            "earlyoom": {
                "enable": False,
                "freeMemThreshold": 5,
                "freeSwapThreshold": 10,
            },
            "systemdOomd": {
                "enable": True,
            },
        },
        "devices": [
            {
                "name": "swap",
                "backend": backend,
                "encryption": enc_mode,
                "device": swap_dev if backend == "partition" else None,
                "disks": rpool_disks if backend == "mdadm-raid1" else None,
                "size_gib": 512 if backend == "partition" else 64,
                "sector_size": 4096,
                "cipher": "aes-xts-plain64",
                "key_size": 512,
                "discard": True,
                "keylocation": "prompt" if enc_mode == "luks2" else "/dev/urandom",
            }
        ],
    }

    scratch_spec: dict[str, Any] | None = None
    if backend == "partition":
        scratch_spec = {
            "name": "scratch",
            "device": swap_dev,
            "mountpoint": "/nix/var/nix/builds",
            "fs_type": "xfs",
            "cipher": "aes-xts-plain64",
            "key_size": 512,
            "sector_size": 4096,
            "discard": True,
            "mount_options": [
                "noatime",
                "nodev",
                "nosuid",
                "logbsize=256k",
                "x-systemd.requires=systemd-cryptsetup@scratch.service",
                "X-mount.mkdir",
            ],
        }

    return {
        "schema_version": SCHEMA_VERSION,
        "profile": "cyrene",
        "host_id": "69e5e3ea",
        "esp": {
            "size_mib": 1024,
            "mountpoint": "/boot",
            "labels": [f"EFI{'' if i == 0 else i + 1}" for i in range(len(rpool_disks))],
            "sprout_stage1": True,
        },
        "pools": [
            {
                "name": "rpool",
                "topology": "mirror" if len(rpool_disks) >= 2 else "single",
                "disks": rpool_disks,
                "boot": True,
                "post_boot_import": False,
                "ashift": 12,
                "autotrim": "on",
                "cachefile": None,
                "properties": {
                    "compression": "zstd",
                    "atime": "off",
                    "xattr": "sa",
                    "acltype": "posix",
                },
                "encryption": {
                    "algorithm": "aes-256-gcm",
                    "keyformat": root_keyformat,
                    "keylocation": root_key_loc,
                },
                "datasets": [
                    {
                        "name": "rpool/nixos",
                        "mountpoint": "none",
                        "canmount": "off",
                    },
                    {
                        "name": "rpool/nixos/root",
                        "mountpoint": "/",
                        "canmount": "noauto",
                        "mount_options": ["zfsutil", "X-mount.mkdir"],
                    },
                    {
                        "name": "rpool/nixos/home",
                        "mountpoint": "/home",
                        "canmount": "off",
                    },
                    {
                        "name": "rpool/nixos/home/luluco",
                        "mountpoint": "/home/luluco",
                        "canmount": "noauto",
                        "mount_options": ["zfsutil", "X-mount.mkdir"],
                    },
                    {
                        "name": "rpool/nixos/home/luluco/steam",
                        "mountpoint": "/home/luluco/.local/share/Steam",
                        "canmount": "noauto",
                        "properties": {"com.sun:auto-snapshot": "false"},
                        "mount_options": ["zfsutil", "X-mount.mkdir", "nofail"],
                    },
                    {
                        "name": "rpool/nixos/home/luluco/anime-game-launcher",
                        "mountpoint": "/home/luluco/.local/share/anime-game-launcher",
                        "canmount": "noauto",
                        "properties": {"com.sun:auto-snapshot": "false"},
                        "mount_options": ["zfsutil", "X-mount.mkdir", "nofail"],
                    },
                    {
                        "name": "rpool/nixos/home/luluco/honkers-railway-launcher",
                        "mountpoint": "/home/luluco/.local/share/honkers-railway-launcher",
                        "canmount": "noauto",
                        "properties": {"com.sun:auto-snapshot": "false"},
                        "mount_options": ["zfsutil", "X-mount.mkdir", "nofail"],
                    },
                    {
                        "name": "rpool/nixos/home/luluco/sleepy-launcher",
                        "mountpoint": "/home/luluco/.local/share/sleepy-launcher",
                        "canmount": "noauto",
                        "properties": {"com.sun:auto-snapshot": "false"},
                        "mount_options": ["zfsutil", "X-mount.mkdir", "nofail"],
                    },
                    {
                        "name": "rpool/nixos/home/luluco/wavey-launcher",
                        "mountpoint": "/home/luluco/.local/share/wavey-launcher",
                        "canmount": "noauto",
                        "properties": {"com.sun:auto-snapshot": "false"},
                        "mount_options": ["zfsutil", "X-mount.mkdir", "nofail"],
                    },
                    {
                        "name": "rpool/nixos/var",
                        "mountpoint": "/var",
                        "canmount": "off",
                    },
                    {
                        "name": "rpool/nixos/var/lib",
                        "mountpoint": "/var/lib",
                        "canmount": "noauto",
                        "mount_options": ["zfsutil", "X-mount.mkdir"],
                    },
                    {
                        "name": "rpool/nixos/var/log",
                        "mountpoint": "/var/log",
                        "canmount": "noauto",
                        "mount_options": ["zfsutil", "X-mount.mkdir"],
                    },
                    {
                        "name": "rpool/nixos/tmp",
                        "mountpoint": "legacy",
                        "legacy_mountpoint": "/tmp",
                        "canmount": "on",
                        "properties": {
                            "com.sun:auto-snapshot": "false",
                            "sync": "disabled",
                        },
                        "mount_options": ["X-mount.mkdir", "noatime", "nodev", "nosuid"],
                        "chmod": "1777",
                    },
                    {
                        "name": "rpool/docker",
                        "mountpoint": "legacy",
                        "legacy_mountpoint": "/var/lib/docker",
                        "canmount": "on",
                        "properties": {"com.sun:auto-snapshot": "false"},
                        "mount_options": ["X-mount.mkdir", "noatime"],
                    },
                ],
            },
            {
                "name": "agents",
                "topology": "single",
                "disks": [agents_dev],
                "boot": False,
                "post_boot_import": True,
                "ashift": 12,
                "autotrim": "on",
                "cachefile": "none",
                "properties": {
                    "compression": "zstd",
                    "atime": "off",
                    "xattr": "sa",
                    "acltype": "posix",
                },
                "encryption": None,
                "datasets": [
                    {
                        "name": "agents/ccache",
                        "mountpoint": "/var/cache/ccache",
                        "canmount": "on",
                    },
                    {
                        "name": "agents/coda",
                        "mountpoint": "none",
                        "canmount": "off",
                        "encryption": {
                            "algorithm": "aes-256-gcm",
                            "keyformat": "raw",
                            "keylocation": f"file://{coda_key}",
                        },
                    },
                    {
                        "name": "agents/coda/src",
                        "mountpoint": "/agents/coda/src",
                        "canmount": "on",
                    },
                    {
                        "name": "agents/coda/build",
                        "mountpoint": "/agents/coda/build",
                        "canmount": "on",
                    },
                    {
                        "name": "agents/coda/ci",
                        "mountpoint": "/agents/coda/ci",
                        "canmount": "on",
                    },
                    {
                        "name": "agents/coda/host",
                        "mountpoint": "/agents/coda/host",
                        "canmount": "on",
                    },
                ],
            },
        ],
        "swap": swap_spec,
        "scratch": scratch_spec,
    }


def _validate_and_normalize_spec(
    raw_spec: dict[str, Any], allow_unsafe_zvol_swap: bool
) -> tuple[dict[str, Any], list[str]]:
    if not isinstance(raw_spec, dict):
        raise ProvisionerError("spec must be a JSON object")
    _validate_no_inline_secrets(raw_spec)

    spec = copy.deepcopy(raw_spec)
    warnings: list[str] = []

    version = spec.get("schema_version", SCHEMA_VERSION)
    if version != SCHEMA_VERSION:
        raise ProvisionerError(
            f"unsupported schema_version {version!r} (expected {SCHEMA_VERSION})"
        )

    pools = spec.get("pools")
    if not isinstance(pools, list) or not pools:
        raise ProvisionerError("spec.pools must be a non-empty list")

    seen_pools: set[str] = set()
    boot_pools: list[dict[str, Any]] = []
    pool_disks_seen: set[str] = set()

    for idx, pool in enumerate(pools):
        ctx = f"pools[{idx}]"
        if not isinstance(pool, dict):
            raise ProvisionerError(f"{ctx}: must be an object")
        name = pool.get("name")
        _validate_pool_name(name)
        if name in seen_pools:
            raise ProvisionerError(f"{ctx}: duplicate pool name {name!r}")
        seen_pools.add(name)

        topology = pool.get("topology")
        if topology not in VALID_TOPOLOGIES:
            raise ProvisionerError(
                f"{ctx} ({name}): topology must be one of {VALID_TOPOLOGIES}, got {topology!r}"
            )

        disks = pool.get("disks")
        if not isinstance(disks, list) or not all(isinstance(d, str) and d for d in disks):
            raise ProvisionerError(f"{ctx} ({name}): disks must be a non-empty list of paths")
        for d in disks:
            if not d.startswith("/dev/"):
                raise ProvisionerError(f"{ctx} ({name}): disk path must start with /dev/: {d!r}")
        if len(set(disks)) != len(disks):
            raise ProvisionerError(f"{ctx} ({name}): duplicate disk in pool")
        overlap = pool_disks_seen.intersection(disks)
        if overlap:
            raise ProvisionerError(
                f"{ctx} ({name}): disk(s) already assigned to another pool: {sorted(overlap)}"
            )
        pool_disks_seen.update(disks)

        min_req = MIN_DISKS[topology]
        if topology == "single" and len(disks) != 1:
            raise ProvisionerError(
                f"{ctx} ({name}): topology 'single' requires exactly 1 disk, got {len(disks)}"
            )
        if len(disks) < min_req:
            raise ProvisionerError(
                f"{ctx} ({name}): topology {topology!r} requires at least {min_req} disks, "
                f"got {len(disks)}"
            )

        ashift = pool.get("ashift", 12)
        if not isinstance(ashift, int) or ashift < 9 or ashift > 16:
            raise ProvisionerError(f"{ctx} ({name}): ashift must be an int in [9, 16]")
        pool["ashift"] = ashift
        pool["boot"] = bool(pool.get("boot", False))
        pool["post_boot_import"] = bool(pool.get("post_boot_import", False))
        pool["autotrim"] = pool.get("autotrim", "on")
        pool["properties"] = dict(pool.get("properties") or {})
        pool["encryption"] = _validate_encryption(pool.get("encryption"), f"{ctx}.encryption")

        datasets = pool.get("datasets", [])
        if not isinstance(datasets, list):
            raise ProvisionerError(f"{ctx} ({name}): datasets must be a list")
        seen_ds: set[str] = set()
        for d_idx, ds in enumerate(datasets):
            d_ctx = f"{ctx}.datasets[{d_idx}]"
            if not isinstance(ds, dict):
                raise ProvisionerError(f"{d_ctx}: must be an object")
            ds_name = ds.get("name")
            _validate_dataset_name(name, ds_name)
            if ds_name == name:
                raise ProvisionerError(
                    f"{d_ctx}: root dataset {name!r} is created implicitly by zpool create"
                )
            if ds_name in seen_ds:
                raise ProvisionerError(f"{d_ctx}: duplicate dataset {ds_name!r}")
            seen_ds.add(ds_name)

            canmount = ds.get("canmount", "on")
            if canmount not in VALID_CANMOUNT:
                raise ProvisionerError(
                    f"{d_ctx} ({ds_name}): canmount must be one of {VALID_CANMOUNT}, got {canmount!r}"
                )
            ds["canmount"] = canmount
            volsize = ds.get("volsize")
            if volsize is not None:
                ds["mountpoint"] = "none"
            else:
                mp = ds.get("mountpoint", "none")
                if not isinstance(mp, str) or not mp:
                    raise ProvisionerError(
                        f"{d_ctx} ({ds_name}): mountpoint must be a non-empty string"
                    )
                if mp == "legacy" and not ds.get("legacy_mountpoint"):
                    raise ProvisionerError(
                        f"{d_ctx} ({ds_name}): mountpoint='legacy' requires legacy_mountpoint"
                    )
            ds["properties"] = dict(ds.get("properties") or {})
            ds["encryption"] = _validate_encryption(ds.get("encryption"), f"{d_ctx}.encryption")

            # Fail closed on ZVOL swap definitions embedded as datasets.
            if ds.get("volsize") is not None and (
                ds.get("swap") or "swap" in ds_name.lower().split("/")[-1]
            ):
                if not allow_unsafe_zvol_swap:
                    raise ProvisionerError(
                        f"{d_ctx} ({ds_name}): ZVOL swap is refused by default because "
                        "OpenZFS allocation during reclaim can deadlock under high memory "
                        "pressure (pass --allow-unsafe-zvol-swap to override)"
                    )
                warnings.append(
                    f"UNSAFE ZVOL SWAP enabled for dataset {ds_name} via --allow-unsafe-zvol-swap; "
                    "ARC/TXG allocation during reclaim may deadlock under memory pressure"
                )

        if pool["boot"]:
            boot_pools.append(pool)

    if len(boot_pools) != 1:
        raise ProvisionerError(
            f"exactly one pool must have boot=true, found {len(boot_pools)}"
        )
    boot_pool = boot_pools[0]

    # ESP validation (mirrored FAT32 Stage-1 across all boot pool disks).
    esp = spec.get("esp") or {}
    size_mib = esp.get("size_mib", 1024)
    if not isinstance(size_mib, int) or size_mib < 512 or size_mib > 1024:
        raise ProvisionerError(
            f"esp.size_mib must be an integer between 512 and 1024 MiB (FAT32 Stage-1 spec), "
            f"got {size_mib!r}"
        )
    esp_mountpoint = esp.get("mountpoint", "/boot")
    labels = esp.get("labels")
    if labels is None:
        labels = [f"EFI{'' if i == 0 else i + 1}" for i in range(len(boot_pool["disks"]))]
    if len(labels) != len(boot_pool["disks"]):
        raise ProvisionerError(
            f"esp.labels length ({len(labels)}) must match boot pool disk count "
            f"({len(boot_pool['disks'])})"
        )
    for lbl in labels:
        if not isinstance(lbl, str) or not LABEL_RE.match(lbl):
            raise ProvisionerError(f"invalid FAT32 ESP label: {lbl!r}")
    spec["esp"] = {
        "size_mib": size_mib,
        "mountpoint": esp_mountpoint,
        "labels": labels,
        "sprout_stage1": bool(esp.get("sprout_stage1", True)),
    }

    # Swap validation (M6.9c).
    swap = spec.get("swap") or {}
    zswap = dict(swap.get("zswap") or {})
    zswap.setdefault("enable", True)
    zswap.setdefault("compressor", "zstd")
    zswap.setdefault("zpool", "zsmalloc")
    zswap.setdefault("maxPoolPercent", 25)
    if not (1 <= int(zswap["maxPoolPercent"]) <= 80):
        raise ProvisionerError("swap.zswap.maxPoolPercent must be in [1, 80]")

    sysctl = dict(swap.get("sysctl") or {})
    sysctl.setdefault("vm.swappiness", 10)
    sysctl.setdefault("vm.min_free_kbytes", 2097152)

    zfs_arc_max_bytes = swap.get("zfs_arc_max_bytes")
    if zfs_arc_max_bytes is not None and (
        not isinstance(zfs_arc_max_bytes, int) or zfs_arc_max_bytes <= 0
    ):
        raise ProvisionerError("swap.zfs_arc_max_bytes must be a positive integer")

    swap_devices = swap.get("devices", [])
    if not isinstance(swap_devices, list):
        raise ProvisionerError("swap.devices must be a list")

    seen_mappers: set[str] = set()
    for s_idx, dev in enumerate(swap_devices):
        s_ctx = f"swap.devices[{s_idx}]"
        if not isinstance(dev, dict):
            raise ProvisionerError(f"{s_ctx}: must be an object")

        backend = dev.get("backend") or dev.get("type")
        if backend not in VALID_SWAP_BACKENDS:
            raise ProvisionerError(
                f"{s_ctx}: backend must be one of {VALID_SWAP_BACKENDS}, got {backend!r}"
            )
        dev["backend"] = backend

        target_dev = dev.get("device") or ""
        is_zvol = backend == "zvol" or (
            isinstance(target_dev, str) and target_dev.startswith("/dev/zvol/")
        )
        if is_zvol:
            if not allow_unsafe_zvol_swap:
                raise ProvisionerError(
                    f"{s_ctx}: ZVOL swap is refused by default because OpenZFS allocation "
                    "during page reclaim can deadlock under high memory pressure "
                    "(pass --allow-unsafe-zvol-swap to override)"
                )
            warnings.append(
                f"UNSAFE ZVOL SWAP enabled ({dev.get('name', s_idx)}) via --allow-unsafe-zvol-swap; "
                "ARC/TXG allocation during reclaim may deadlock under memory pressure"
            )
            if not target_dev:
                raise ProvisionerError(f"{s_ctx}: zvol swap requires 'device' (e.g. /dev/zvol/rpool/swap)")
            continue

        mapper_name = dev.get("name", f"swap{'' if s_idx == 0 else s_idx}")
        _validate_mapper_name(mapper_name, s_ctx)
        if mapper_name in seen_mappers:
            raise ProvisionerError(f"{s_ctx}: duplicate mapper name {mapper_name!r}")
        seen_mappers.add(mapper_name)
        dev["name"] = mapper_name

        enc_mode = dev.get("encryption", "dm-crypt")
        if enc_mode not in VALID_SWAP_ENCRYPTIONS:
            raise ProvisionerError(
                f"{s_ctx}: encryption must be one of {VALID_SWAP_ENCRYPTIONS}, got {enc_mode!r}"
            )
        dev["encryption"] = enc_mode

        sector_size = dev.get("sector_size", 4096)
        if sector_size not in (512, 4096):
            raise ProvisionerError(f"{s_ctx}: sector_size must be 512 or 4096")
        dev["sector_size"] = sector_size
        dev["cipher"] = dev.get("cipher", "aes-xts-plain64")
        dev["key_size"] = int(dev.get("key_size", 512))
        dev["discard"] = bool(dev.get("discard", True))

        size_gib = dev.get("size_gib", 32)
        if not isinstance(size_gib, int) or size_gib < 1:
            raise ProvisionerError(f"{s_ctx}: size_gib must be an integer >= 1")
        dev["size_gib"] = size_gib

        if enc_mode == "luks2":
            kl = dev.get("keylocation", "prompt")
            _validate_keylocation(kl, f"{s_ctx}.keylocation")
            dev["keylocation"] = kl
        else:
            dev["keylocation"] = "/dev/urandom"

        if backend == "partition":
            disk = dev.get("device")
            if not isinstance(disk, str) or not disk.startswith("/dev/"):
                raise ProvisionerError(f"{s_ctx}: partition swap requires a /dev/... device")
            if disk in pool_disks_seen:
                raise ProvisionerError(
                    f"{s_ctx}: dedicated swap disk {disk!r} must not overlap with a ZFS pool disk"
                )
        elif backend == "mdadm-raid1":
            md_disks = dev.get("disks") or boot_pool["disks"]
            if not isinstance(md_disks, list) or len(md_disks) < 2:
                raise ProvisionerError(
                    f"{s_ctx}: mdadm-raid1 swap requires at least 2 disks"
                )
            for d in md_disks:
                if not isinstance(d, str) or not d.startswith("/dev/"):
                    raise ProvisionerError(f"{s_ctx}: invalid disk path {d!r}")
            if len(set(md_disks)) != len(md_disks):
                raise ProvisionerError(f"{s_ctx}: duplicate disk in mdadm-raid1 swap")
            dev["disks"] = md_disks

    spec["swap"] = {
        "zswap": zswap,
        "sysctl": sysctl,
        "zfs_arc_max_bytes": zfs_arc_max_bytes,
        "oom": dict(swap.get("oom") or {}),
        "devices": swap_devices,
    }

    # Scratch validation (optional encrypted XFS /nix/var/nix/builds).
    scratch = spec.get("scratch")
    if scratch is None:
        spec["scratch"] = None
    else:
        if not isinstance(scratch, dict):
            raise ProvisionerError("scratch must be an object or null")
        s_name = scratch.get("name", "scratch")
        _validate_mapper_name(s_name, "scratch")
        if s_name in seen_mappers:
            raise ProvisionerError(f"scratch mapper name {s_name!r} collides with swap mapper")
        s_dev = scratch.get("device")
        if not isinstance(s_dev, str) or not s_dev.startswith("/dev/"):
            raise ProvisionerError("scratch.device must be a /dev/... path")
        if s_dev in pool_disks_seen:
            raise ProvisionerError(
                f"scratch disk {s_dev!r} must not overlap with a ZFS pool disk"
            )
        fs_type = scratch.get("fs_type", "xfs")
        if fs_type != "xfs":
            raise ProvisionerError(f"scratch.fs_type must be 'xfs', got {fs_type!r}")
        sector_size = scratch.get("sector_size", 4096)
        if sector_size not in (512, 4096):
            raise ProvisionerError("scratch.sector_size must be 512 or 4096")
        spec["scratch"] = {
            "name": s_name,
            "device": s_dev,
            "mountpoint": scratch.get("mountpoint", "/nix/var/nix/builds"),
            "fs_type": fs_type,
            "cipher": scratch.get("cipher", "aes-xts-plain64"),
            "key_size": int(scratch.get("key_size", 512)),
            "sector_size": sector_size,
            "discard": bool(scratch.get("discard", True)),
            "mount_options": list(
                scratch.get(
                    "mount_options",
                    [
                        "noatime",
                        "nodev",
                        "nosuid",
                        "logbsize=256k",
                        f"x-systemd.requires=systemd-cryptsetup@{s_name}.service",
                        "X-mount.mkdir",
                    ],
                )
            ),
        }

    return spec, warnings


def build_plan(
    raw_spec: dict[str, Any],
    *,
    allow_unsafe_zvol_swap: bool = False,
    mount_root: str = "/mnt",
    mode: str = "dry-run",
) -> dict[str, Any]:
    """Validate `raw_spec` and construct a deterministic execution plan."""
    spec, warnings = _validate_and_normalize_spec(raw_spec, allow_unsafe_zvol_swap)

    # Track per-disk partition tables so every disk is zapped and partitioned once.
    disk_order: list[str] = []
    disk_parts: dict[str, list[dict[str, Any]]] = {}

    def ensure_disk(disk: str) -> list[dict[str, Any]]:
        if disk not in disk_parts:
            disk_order.append(disk)
            disk_parts[disk] = []
        return disk_parts[disk]

    def add_part(disk: str, type_code: str, label: str, size_spec: str, role: str) -> str:
        parts = ensure_disk(disk)
        num = len(parts) + 1
        part_dev = partition_path(disk, num)
        parts.append(
            {
                "number": num,
                "path": part_dev,
                "type_code": type_code,
                "label": label,
                "size": size_spec,
                "role": role,
            }
        )
        return part_dev

    boot_pool = next(p for p in spec["pools"] if p["boot"])
    esp_spec = spec["esp"]

    # 1. Assign mirrored FAT32 ESPs on every boot pool disk.
    esps: list[dict[str, Any]] = []
    for idx, disk in enumerate(boot_pool["disks"]):
        lbl = esp_spec["labels"][idx]
        part = add_part(disk, "EF00", lbl, f"+{esp_spec['size_mib']}M", "esp")
        esps.append(
            {
                "label": lbl,
                "disk": disk,
                "partition": part,
                "size_mib": esp_spec["size_mib"],
                "fs_type": "vfat",
                "mountpoint": esp_spec["mountpoint"] if idx == 0 else None,
                "primary": idx == 0,
                "sprout_stage1_paths": SPROUT_STAGE1_PATHS if esp_spec["sprout_stage1"] else [],
            }
        )

    # 2. Assign swap partitions (raw partition or mdadm RAID1 members).
    planned_swap_devices: list[dict[str, Any]] = []
    for s_dev in spec["swap"]["devices"]:
        backend = s_dev["backend"]
        if backend == "zvol":
            planned_swap_devices.append(
                {
                    "name": s_dev.get("name", "zvol-swap"),
                    "backend": "zvol",
                    "device": s_dev["device"],
                    "mapper": None,
                    "unsafe": True,
                }
            )
            continue

        if backend == "partition":
            part = add_part(
                s_dev["device"],
                "8200",
                s_dev["name"],
                f"+{s_dev['size_gib']}G",
                "swap",
            )
            planned_swap_devices.append(
                {
                    "name": s_dev["name"],
                    "backend": "partition",
                    "backing_device": part,
                    "members": [part],
                    "mapper": f"/dev/mapper/{s_dev['name']}",
                    "encryption": s_dev["encryption"],
                    "cipher": s_dev["cipher"],
                    "key_size": s_dev["key_size"],
                    "sector_size": s_dev["sector_size"],
                    "discard": s_dev["discard"],
                    "keylocation": s_dev["keylocation"],
                    "size_gib": s_dev["size_gib"],
                    "unsafe": False,
                }
            )
        elif backend == "mdadm-raid1":
            members: list[str] = []
            for m_idx, disk in enumerate(s_dev["disks"]):
                part = add_part(
                    disk,
                    "FD00",
                    f"{s_dev['name']}{m_idx + 1}"[:16],
                    f"+{s_dev['size_gib']}G",
                    "swap-raid1",
                )
                members.append(part)
            md_device = f"/dev/md/{s_dev['name']}"
            planned_swap_devices.append(
                {
                    "name": s_dev["name"],
                    "backend": "mdadm-raid1",
                    "backing_device": md_device,
                    "members": members,
                    "mapper": f"/dev/mapper/{s_dev['name']}",
                    "encryption": s_dev["encryption"],
                    "cipher": s_dev["cipher"],
                    "key_size": s_dev["key_size"],
                    "sector_size": s_dev["sector_size"],
                    "discard": s_dev["discard"],
                    "keylocation": s_dev["keylocation"],
                    "size_gib": s_dev["size_gib"],
                    "unsafe": False,
                }
            )

    # 3. Assign optional encrypted XFS build scratch partition (fills remaining space).
    planned_scratch: dict[str, Any] | None = None
    if spec["scratch"] is not None:
        sc = spec["scratch"]
        part = add_part(sc["device"], "8300", sc["name"], "0", "scratch")
        planned_scratch = {
            **sc,
            "backing_device": part,
            "mapper": f"/dev/mapper/{sc['name']}",
        }

    # 4. Assign ZFS pool partitions (fills remaining space on each pool disk).
    planned_pools: list[dict[str, Any]] = []
    for pool in spec["pools"]:
        pool_parts: list[str] = []
        for p_idx, disk in enumerate(pool["disks"]):
            lbl = f"{pool['name']}-{p_idx + 1}"[:16]
            part = add_part(disk, "BF00", lbl, "0", f"zfs:{pool['name']}")
            pool_parts.append(part)
        planned_pools.append(
            {
                "name": pool["name"],
                "topology": pool["topology"],
                "disks": list(pool["disks"]),
                "partitions": pool_parts,
                "boot": pool["boot"],
                "post_boot_import": pool["post_boot_import"],
                "ashift": pool["ashift"],
                "autotrim": pool["autotrim"],
                "cachefile": pool.get("cachefile"),
                "properties": dict(pool["properties"]),
                "encryption": pool["encryption"],
                "datasets": copy.deepcopy(pool["datasets"]),
            }
        )

    # 5. Build deterministic argv-only command sequence.
    commands: list[dict[str, Any]] = []

    def emit(step: str, phase: str, argv: list[str], note: str = "", **extra: Any) -> None:
        entry: dict[str, Any] = {
            "step": step,
            "phase": phase,
            "argv": argv,
        }
        if note:
            entry["note"] = note
        entry.update(extra)
        commands.append(entry)

    # Partition commands (align-end on every partition for 4K dm-crypt compatibility).
    for disk in disk_order:
        emit("zap-disk", "partition", ["sgdisk", "--zap-all", disk])
        for part in disk_parts[disk]:
            emit(
                f"partition-{part['role']}",
                "partition",
                [
                    "sgdisk",
                    "--align-end",
                    f"-n{part['number']}:0:{part['size']}",
                    f"-t{part['number']}:{part['type_code']}",
                    f"-c{part['number']}:{part['label']}",
                    disk,
                ],
            )
        emit("partprobe", "partition", ["partprobe", disk])
    emit("udevadm-settle", "partition", ["udevadm", "settle"])

    # Format mirrored FAT32 ESPs.
    for esp in esps:
        emit(
            "format-esp",
            "esp",
            ["mkfs.vfat", "-F", "32", "-n", esp["label"], esp["partition"]],
            note=(
                "Primary ESP mounted at /boot; replicate Sprout Stage-1 binaries to all ESPs"
                if esp["primary"]
                else "Mirror ESP for Sprout Stage-1 UEFI failover"
            ),
        )

    # Swap setup (Tier-1 encrypted raw partition or mdadm RAID1).
    for sw in planned_swap_devices:
        if sw["backend"] == "zvol":
            continue
        if sw["backend"] == "mdadm-raid1":
            emit(
                "create-swap-raid1",
                "swap",
                [
                    "mdadm",
                    "--create",
                    "--verbose",
                    "--level=1",
                    f"--raid-devices={len(sw['members'])}",
                    "--metadata=1.2",
                    f"--name={sw['name']}",
                    sw["backing_device"],
                    *sw["members"],
                ],
            )
        if sw["encryption"] == "dm-crypt":
            open_argv = [
                "cryptsetup",
                "open",
                "--type",
                "plain",
                "--cipher",
                sw["cipher"],
                "--key-size",
                str(sw["key_size"]),
                "--sector-size",
                str(sw["sector_size"]),
            ]
            if sw["discard"]:
                open_argv.append("--allow-discards")
            open_argv.extend(["--key-file", "/dev/urandom", sw["backing_device"], sw["name"]])
            emit("open-swap-dmcrypt", "swap", open_argv)
            emit("format-swap", "swap", ["mkswap", "-L", sw["name"], sw["mapper"]])
        elif sw["encryption"] == "luks2":
            luks_argv = [
                "cryptsetup",
                "luksFormat",
                "--batch-mode",
                "--type",
                "luks2",
                "--cipher",
                sw["cipher"],
                "--key-size",
                str(sw["key_size"]),
                "--sector-size",
                str(sw["sector_size"]),
                "--label",
                sw["name"],
            ]
            if sw["keylocation"].startswith("file:///"):
                luks_key = sw["keylocation"][len("file://") :]
                luks_argv.extend(["--key-file", luks_key])
            luks_argv.append(sw["backing_device"])
            emit(
                "luks-format-swap",
                "swap",
                luks_argv,
                note=(
                    "Passphrase read interactively from stdin/tty"
                    if sw["keylocation"] == "prompt"
                    else f"Key read from file {sw['keylocation']}"
                ),
            )
            open_argv = ["cryptsetup", "open", "--type", "luks2"]
            if sw["discard"]:
                open_argv.append("--allow-discards")
            if sw["keylocation"].startswith("file:///"):
                open_argv.extend(["--key-file", sw["keylocation"][len("file://") :]])
            open_argv.extend([sw["backing_device"], sw["name"]])
            emit("open-swap-luks2", "swap", open_argv)
            emit("format-swap", "swap", ["mkswap", "-L", sw["name"], sw["mapper"]])

    # Build scratch setup (encrypted XFS).
    if planned_scratch is not None:
        sc = planned_scratch
        open_argv = [
            "cryptsetup",
            "open",
            "--type",
            "plain",
            "--cipher",
            sc["cipher"],
            "--key-size",
            str(sc["key_size"]),
            "--sector-size",
            str(sc["sector_size"]),
        ]
        if sc["discard"]:
            open_argv.append("--allow-discards")
        open_argv.extend(["--key-file", "/dev/urandom", sc["backing_device"], sc["name"]])
        emit("open-scratch-dmcrypt", "scratch", open_argv)
        emit("format-scratch-xfs", "scratch", ["mkfs.xfs", "-f", "-L", sc["name"], sc["mapper"]])

    # Ensure raw keyfiles exist on target root (or host path) before creating encrypted datasets.
    def maybe_emit_raw_key(enc: dict[str, Any] | None, target_prefix: str = "") -> None:
        if not enc or enc["keyformat"] != "raw":
            return
        key_path = enc["keylocation"][len("file://") :]
        effective_path = (
            os.path.join(target_prefix, key_path.lstrip("/")) if target_prefix else key_path
        )
        parent = os.path.dirname(effective_path)
        emit(
            "ensure-key-dir",
            "keys",
            ["install", "-d", "-m", "0700", parent],
            key_path=effective_path,
        )
        emit(
            "ensure-raw-key",
            "keys",
            ["dd", "if=/dev/urandom", f"of={effective_path}", "bs=32", "count=1"],
            note="Skipped if keyfile already exists; key bytes are never printed or logged",
            condition="if-missing",
            key_path=effective_path,
        )
        emit("chmod-raw-key", "keys", ["chmod", "0400", effective_path], key_path=effective_path)

    # Create ZFS pools and datasets.
    for pool in planned_pools:
        maybe_emit_raw_key(pool["encryption"])
        argv = [
            "zpool",
            "create",
            "-o",
            f"ashift={pool['ashift']}",
            "-o",
            f"autotrim={pool['autotrim']}",
        ]
        if pool["cachefile"]:
            argv.extend(["-o", f"cachefile={pool['cachefile']}"])
        if pool["boot"]:
            argv.extend(["-R", mount_root])
        argv.extend(["-O", "mountpoint=none", "-O", "canmount=off"])
        for k in sorted(pool["properties"]):
            argv.extend(["-O", f"{k}={pool['properties'][k]}"])
        if pool["encryption"]:
            enc = pool["encryption"]
            argv.extend(
                [
                    "-O",
                    f"encryption={enc['algorithm']}",
                    "-O",
                    f"keyformat={enc['keyformat']}",
                    "-O",
                    f"keylocation={enc['keylocation']}",
                ]
            )
        argv.append(pool["name"])
        if pool["topology"] == "single":
            argv.extend(pool["partitions"])
        else:
            argv.append(pool["topology"])
            argv.extend(pool["partitions"])
        emit(f"create-pool-{pool['name']}", "zpool", argv)

    # Create datasets in declaration order (parents before children).
    for pool in planned_pools:
        for ds in pool["datasets"]:
            enc = ds.get("encryption")
            if enc:
                key_prefix = mount_root if pool["post_boot_import"] else ""
                maybe_emit_raw_key(enc, target_prefix=key_prefix)
            argv = ["zfs", "create"]
            if enc:
                # For post-boot pools, the keyfile is written into the target root
                # during install, while ZFS remembers the runtime path (/etc/zfs/keys/...).
                if pool["post_boot_import"] and enc["keyformat"] == "raw":
                    runtime_key = enc["keylocation"][len("file://") :]
                    install_key = os.path.join(mount_root, runtime_key.lstrip("/"))
                    argv.extend(
                        [
                            "-o",
                            f"encryption={enc['algorithm']}",
                            "-o",
                            f"keyformat={enc['keyformat']}",
                            "-o",
                            f"keylocation=file://{install_key}",
                        ]
                    )
                else:
                    argv.extend(
                        [
                            "-o",
                            f"encryption={enc['algorithm']}",
                            "-o",
                            f"keyformat={enc['keyformat']}",
                            "-o",
                            f"keylocation={enc['keylocation']}",
                        ]
                    )
            if ds.get("volsize") is not None:
                argv.extend(["-V", str(ds["volsize"])])
            else:
                argv.extend(["-o", f"canmount={ds['canmount']}"])
                argv.extend(["-o", f"mountpoint={ds['mountpoint']}"])
            for k in sorted(ds.get("properties", {})):
                argv.extend(["-o", f"{k}={ds['properties'][k]}"])
            argv.append(ds["name"])
            emit(f"create-dataset-{ds['name']}", "zfs-dataset", argv)
            if pool["post_boot_import"] and enc and enc["keyformat"] == "raw":
                emit(
                    f"set-keylocation-{ds['name']}",
                    "zfs-dataset",
                    [
                        "zfs",
                        "set",
                        f"keylocation={enc['keylocation']}",
                        ds["name"],
                    ],
                    note="Switch stored keylocation from install root to runtime path",
                )

    # Mount boot pool datasets under mount_root for nixos-install.
    for ds in boot_pool["datasets"]:
        mp = ds["mountpoint"]
        if ds["canmount"] == "noauto" and mp not in ("none", "legacy"):
            emit(f"mount-{ds['name']}", "mount", ["zfs", "mount", ds["name"]])
        elif mp == "legacy":
            target = os.path.join(mount_root, ds["legacy_mountpoint"].lstrip("/"))
            emit("mkdir-mountpoint", "mount", ["mkdir", "-p", target])
            emit(
                f"mount-legacy-{ds['name']}",
                "mount",
                ["mount", "-t", "zfs", ds["name"], target],
            )
            if ds.get("chmod"):
                emit(f"chmod-{ds['name']}", "mount", ["chmod", ds["chmod"], target])

    # Mount primary ESP at <mount_root><esp.mountpoint>.
    primary_esp = esps[0]
    esp_target = os.path.join(mount_root, primary_esp["mountpoint"].lstrip("/"))
    emit("mkdir-esp", "mount", ["mkdir", "-p", esp_target])
    emit(
        "mount-esp",
        "mount",
        ["mount", "-o", "umask=0077", primary_esp["partition"], esp_target],
    )

    # Build a flat list of nixos fileSystems entries for the plan & Nix generator.
    return {
        "schema_version": SCHEMA_VERSION,
        "mode": mode,
        "profile": spec.get("profile"),
        "host_id": spec.get("host_id"),
        "mount_root": mount_root,
        "allow_unsafe_zvol_swap": allow_unsafe_zvol_swap,
        "warnings": warnings,
        "disks": {d: disk_parts[d] for d in disk_order},
        "esps": esps,
        "pools": planned_pools,
        "swap": {
            "zswap": spec["swap"]["zswap"],
            "sysctl": spec["swap"]["sysctl"],
            "zfs_arc_max_bytes": spec["swap"]["zfs_arc_max_bytes"],
            "oom": spec["swap"]["oom"],
            "devices": planned_swap_devices,
        },
        "scratch": planned_scratch,
        "commands": commands,
    }


def _nix_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("${", "\\${")
    return f'"{escaped}"'


def _nix_list(values: list[str], indent: str = "    ") -> str:
    if not values:
        return "[ ]"
    inner = "\n".join(f"{indent}  {_nix_str(v)}" for v in values)
    return f"[\n{inner}\n{indent}]"


def generate_nix_config(plan: dict[str, Any]) -> str:
    """Render a NixOS `hardware-storage.nix` module from a validated plan."""
    lines: list[str] = [
        "# Generated by cyrene-zfs-provision.",
        "# Review before committing into a NixOS host configuration.",
    ]
    for warn in plan["warnings"]:
        lines.append(f"# WARNING: {warn}")

    supported_fs = ["zfs"]
    if plan["scratch"] is not None:
        supported_fs.append(plan["scratch"]["fs_type"])

    encrypted_boot_pools = [
        p["name"] for p in plan["pools"] if p["boot"] and p["encryption"] is not None
    ]
    zswap = plan["swap"]["zswap"]
    sysctl = plan["swap"]["sysctl"]
    arc_max = plan["swap"]["zfs_arc_max_bytes"]
    oom = plan["swap"].get("oom") or {}

    lines.extend(
        [
            "{ config, lib, pkgs, ... }:",
            "{",
            f"  boot.supportedFilesystems = {_nix_list(supported_fs, '  ')};",
            '  boot.initrd.supportedFilesystems = [ "zfs" ];',
            "  boot.zfs.forceImportRoot = true;",
        ]
    )
    if encrypted_boot_pools:
        lines.append(
            f"  boot.zfs.requestEncryptionCredentials = {_nix_list(encrypted_boot_pools, '  ')};"
        )
    if plan.get("host_id"):
        lines.append(f"  networking.hostId = {_nix_str(plan['host_id'])};")

    lines.extend(
        [
            "",
            "  boot.loader.efi = {",
            f"    efiSysMountPoint = {_nix_str(plan['esps'][0]['mountpoint'])};",
            "    canTouchEfiVariables = true;",
            "  };",
            "",
            "  # Tier-0 swap: compressed in-RAM zswap before touching backing swap.",
            "  boot.zswap = {",
            f"    enable = {'true' if zswap['enable'] else 'false'};",
            f"    compressor = {_nix_str(zswap['compressor'])};",
            f"    zpool = {_nix_str(zswap['zpool'])};",
            f"    maxPoolPercent = {int(zswap['maxPoolPercent'])};",
            "  };",
            "",
            "  boot.kernel.sysctl = {",
        ]
    )
    for k in sorted(sysctl):
        lines.append(f"    {_nix_str(k)} = {int(sysctl[k])};")
    lines.append("  };")

    if arc_max is not None:
        lines.extend(
            [
                "",
                "  boot.extraModprobeConfig = ''",
                f"    options zfs zfs_arc_max={int(arc_max)}",
                "  '';",
            ]
        )

    earlyoom = oom.get("earlyoom")
    if isinstance(earlyoom, dict):
        lines.extend(
            [
                "",
                "  services.earlyoom = {",
                f"    enable = {'true' if earlyoom.get('enable', False) else 'false'};",
                f"    freeMemThreshold = {int(earlyoom.get('freeMemThreshold', 5))};",
                f"    freeSwapThreshold = {int(earlyoom.get('freeSwapThreshold', 10))};",
                "  };",
            ]
        )
    systemd_oomd = oom.get("systemdOomd")
    if isinstance(systemd_oomd, dict):
        lines.append(
            f"\n  systemd.oomd.enable = {'true' if systemd_oomd.get('enable', False) else 'false'};"
        )

    # crypttab entries for dm-crypt plain swap and scratch (avoids randomEncryption deadlock).
    crypttab_lines: list[str] = []
    luks_entries: list[dict[str, Any]] = []
    for sw in plan["swap"]["devices"]:
        if sw["backend"] == "zvol":
            continue
        if sw["encryption"] == "dm-crypt":
            opts = [
                "plain",
                f"cipher={sw['cipher']}",
                f"size={sw['key_size']}",
                f"sector-size={sw['sector_size']}",
            ]
            if sw["discard"]:
                opts.append("discard")
            opts.append("swap")
            crypttab_lines.append(
                f"{sw['name']} {sw['backing_device']} /dev/urandom {','.join(opts)}"
            )
        elif sw["encryption"] == "luks2":
            luks_entries.append(sw)

    if plan["scratch"] is not None:
        sc = plan["scratch"]
        opts = [
            "plain",
            f"cipher={sc['cipher']}",
            f"size={sc['key_size']}",
            f"sector-size={sc['sector_size']}",
        ]
        if sc["discard"]:
            opts.append("discard")
        opts.append(f"tmp={sc['fs_type']}")
        crypttab_lines.append(
            f"{sc['name']} {sc['backing_device']} /dev/urandom {','.join(opts)}"
        )

    if crypttab_lines:
        lines.extend(["", "  environment.etc.crypttab.text = ''"])
        for ct in crypttab_lines:
            lines.append(f"    {ct}")
        lines.append("  '';")

    if luks_entries:
        lines.extend(["", "  boot.initrd.luks.devices = {"])
        for sw in luks_entries:
            lines.append(f"    {sw['name']} = {{")
            lines.append(f"      device = {_nix_str(sw['backing_device'])};")
            if sw["keylocation"].startswith("file:///"):
                key_path = sw["keylocation"][len("file://") :]
                lines.append(f"      keyFile = {_nix_str(key_path)};")
            if sw["discard"]:
                lines.append("      allowDiscards = true;")
            lines.append("    };")
        lines.append("  };")

    # Mirrored ESP comment summary.
    mirror_esps = [e for e in plan["esps"] if not e["primary"]]
    if mirror_esps:
        labels = ", ".join(f"{e['label']} ({e['partition']})" for e in mirror_esps)
        lines.append("")
        lines.append(f"  # Mirror Sprout Stage-1 ESP binaries to: {labels}")

    # fileSystems entries.
    primary_esp = plan["esps"][0]
    lines.extend(
        [
            "",
            f"  fileSystems.{_nix_str(primary_esp['mountpoint'])} = {{",
            f"    device = {_nix_str(primary_esp['partition'])};",
            '    fsType = "vfat";',
            '    options = [ "umask=0077" ];',
            "  };",
        ]
    )

    for pool in plan["pools"]:
        if pool["post_boot_import"]:
            lines.append("")
            lines.append(
                f"  # Pool {pool['name']!r} is configured for post-boot import (not in extraPools)."
            )
            for ds in pool["datasets"]:
                if ds.get("encryption") and ds["encryption"]["keyformat"] == "raw":
                    lines.append(
                        f"  # Child encryption root {ds['name']}: keylocation={ds['encryption']['keylocation']}"
                    )
            continue
        for ds in pool["datasets"]:
            mp = ds["mountpoint"]
            if mp == "none":
                continue
            if mp == "legacy":
                target = ds["legacy_mountpoint"]
                opts = ds.get("mount_options") or ["X-mount.mkdir", "noatime"]
                lines.extend(
                    [
                        "",
                        f"  fileSystems.{_nix_str(target)} = {{",
                        f"    device = {_nix_str(ds['name'])};",
                        '    fsType = "zfs";',
                        f"    options = {_nix_list(opts, '    ')};",
                        "  };",
                    ]
                )
            elif ds["canmount"] == "noauto":
                opts = ds.get("mount_options") or ["zfsutil", "X-mount.mkdir"]
                lines.extend(
                    [
                        "",
                        f"  fileSystems.{_nix_str(mp)} = {{",
                        f"    device = {_nix_str(ds['name'])};",
                        '    fsType = "zfs";',
                        f"    options = {_nix_list(opts, '    ')};",
                        "  };",
                    ]
                )

    if plan["scratch"] is not None:
        sc = plan["scratch"]
        lines.extend(
            [
                "",
                f"  fileSystems.{_nix_str(sc['mountpoint'])} = {{",
                f"    device = {_nix_str(sc['mapper'])};",
                f"    fsType = {_nix_str(sc['fs_type'])};",
                f"    options = {_nix_list(sc['mount_options'], '    ')};",
                "  };",
            ]
        )

    # swapDevices entries.
    if not plan["swap"]["devices"]:
        lines.append("\n  swapDevices = [ ];")
    else:
        lines.extend(["", "  swapDevices = ["])
        for sw in plan["swap"]["devices"]:
            if sw["backend"] == "zvol":
                lines.append("    {")
                lines.append("      # UNSAFE: ZVOL swap opted in explicitly.")
                lines.append(f"      device = {_nix_str(sw['device'])};")
                lines.append("    }")
            elif sw["encryption"] == "dm-crypt":
                lines.append("    {")
                lines.append(f"      device = {_nix_str(sw['mapper'])};")
                lines.append(
                    f'      options = [ "x-systemd.requires=systemd-cryptsetup@{sw["name"]}.service" ];'
                )
                lines.append("    }")
            else:
                lines.append("    {")
                lines.append(f"      device = {_nix_str(sw['mapper'])};")
                lines.append("    }")
        lines.append("  ];")

    lines.append("}")
    return "\n".join(lines) + "\n"


def _read_mounted_devices() -> set[str]:
    """Return resolved realpaths of currently mounted block devices."""
    mounted: set[str] = set()
    try:
        with open("/proc/mounts", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if parts and parts[0].startswith("/dev/"):
                    mounted.add(parts[0])
                    mounted.add(os.path.realpath(parts[0]))
    except OSError:
        pass
    return mounted


def validate_target_disks_for_apply(plan: dict[str, Any]) -> None:
    """Verify every target disk exists as a block device and is not mounted."""
    mounted = _read_mounted_devices()
    for disk in plan["disks"]:
        try:
            st = os.stat(disk)
        except OSError as exc:
            raise ProvisionerError(f"target disk {disk!r} does not exist: {exc}") from exc
        if not stat.S_ISBLK(st.st_mode):
            raise ProvisionerError(f"target disk {disk!r} is not a block device")
        real_disk = os.path.realpath(disk)
        for m in mounted:
            if m == disk or m == real_disk:
                raise ProvisionerError(
                    f"target disk {disk!r} (or a partition on it) is currently mounted: {m}"
                )
            if m.startswith(real_disk):
                suffix = m[len(real_disk) :]
                if re.match(r"^(p\d+|\d+|-part\d+)$", suffix):
                    raise ProvisionerError(
                        f"target disk {disk!r} (or a partition on it) is currently mounted: {m}"
                    )


def apply_plan(plan: dict[str, Any]) -> None:
    """Execute a validated plan. Never invokes a shell."""
    validate_target_disks_for_apply(plan)
    for cmd in plan["commands"]:
        if cmd.get("condition") == "if-missing":
            key_path = cmd.get("key_path")
            if key_path and os.path.exists(key_path):
                continue
        subprocess.run(cmd["argv"], check=True, shell=False)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="cyrene-zfs-provision",
        description="Declarative, plan-first ZFS & multi-pool storage provisioner (M6.9b/M6.9c).",
    )
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--spec", type=Path, help="Path to JSON storage specification.")
    src.add_argument("--profile", choices=("cyrene",), help="Built-in reference profile.")

    parser.add_argument(
        "--boot-disk",
        action="append",
        dest="boot_disks",
        help="Override boot pool disk(s) for --profile cyrene (repeatable).",
    )
    parser.add_argument(
        "--agents-disk",
        help="Override secondary agents pool disk for --profile cyrene.",
    )
    parser.add_argument(
        "--swap-disk",
        help="Override dedicated swap/scratch disk for --profile cyrene.",
    )
    parser.add_argument(
        "--swap-backend",
        choices=("partition", "mdadm-raid1"),
        help="Override swap backend for --profile cyrene.",
    )
    parser.add_argument(
        "--swap-encryption",
        choices=("dm-crypt", "luks2"),
        help="Override swap encryption mode for --profile cyrene.",
    )
    parser.add_argument(
        "--key-file",
        help="Override raw keyfile path for agents/coda in --profile cyrene.",
    )
    parser.add_argument(
        "--root-key-location",
        help="Override root pool keylocation ('prompt' or 'file:///path') in --profile cyrene.",
    )
    parser.add_argument(
        "--mount-root",
        default="/mnt",
        help="Target mount root for pool creation and mounts (default: /mnt).",
    )
    parser.add_argument(
        "--allow-unsafe-zvol-swap",
        action="store_true",
        help="Explicitly allow ZVOL swap despite reclaim deadlock risk.",
    )
    parser.add_argument(
        "--nix-out",
        type=Path,
        help="Write generated NixOS hardware-storage.nix snippet to this path.",
    )
    parser.add_argument(
        "--plan-out",
        type=Path,
        help="Write deterministic JSON execution plan to this path (default: stdout).",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Emit execution plan without touching disks (default).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Execute the plan destructively (requires --i-understand-this-wipes-disks).",
    )
    parser.add_argument(
        "--i-understand-this-wipes-disks",
        action="store_true",
        dest="confirm_wipe",
        help="Explicit confirmation required when passing --apply.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if args.apply and not args.confirm_wipe:
        print(
            "error: --apply requires --i-understand-this-wipes-disks",
            file=sys.stderr,
        )
        return 2

    try:
        if args.spec is not None:
            raw_spec = json.loads(args.spec.read_text(encoding="utf-8"))
        else:
            raw_spec = build_cyrene_profile(
                boot_disks=args.boot_disks,
                agents_disk=args.agents_disk,
                swap_disk=args.swap_disk,
                swap_backend=args.swap_backend,
                swap_encryption=args.swap_encryption,
                key_file=args.key_file,
                root_key_location=args.root_key_location,
            )

        plan = build_plan(
            raw_spec,
            allow_unsafe_zvol_swap=args.allow_unsafe_zvol_swap,
            mount_root=args.mount_root,
            mode="apply" if args.apply else "dry-run",
        )
        nix_text = generate_nix_config(plan)
    except (OSError, json.JSONDecodeError, ProvisionerError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    for warn in plan["warnings"]:
        print(f"warning: {warn}", file=sys.stderr)

    plan_json = json.dumps(plan, indent=2, sort_keys=True) + "\n"
    if args.plan_out is not None:
        args.plan_out.parent.mkdir(parents=True, exist_ok=True)
        args.plan_out.write_text(plan_json, encoding="utf-8")
    else:
        sys.stdout.write(plan_json)

    if args.nix_out is not None:
        args.nix_out.parent.mkdir(parents=True, exist_ok=True)
        args.nix_out.write_text(nix_text, encoding="utf-8")

    if args.apply:
        try:
            apply_plan(plan)
        except (OSError, subprocess.CalledProcessError, ProvisionerError) as exc:
            print(f"error: apply failed: {exc}", file=sys.stderr)
            return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
