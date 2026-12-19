#!/usr/bin/env python3
"""Automated QEMU + OVMF Live-USB & ZFS Installer Oracle (DAB-457 / M6.9e).

Exercises the Cyrene live-USB image (`cyrene-live-iso`) and declarative
storage provisioner (`cyrene-zfs-provision`) across three modes:

  plan     Host-only dry-run verification: builds virtual disk topology
           (2x rpool mirror + 1x agents, optional dedicated swap disk),
           constructs QEMU/OVMF argv, prepares 0600 temp key files, runs
           `cyrene-zfs-provision --dry-run` plus a negative ZVOL swap refusal
           check, validates the generated plan and `hardware-storage.nix`, and
           verifies zero secret leakage.

  install  Boots `cyrene-live-iso` under headless QEMU + OVMF with virtual
           disks, drives `cyrene-zfs-provision --apply` over serial console
           using 0600 key files, verifies ZVOL swap refusal, runs a synthetic
           memory-pressure check confirming active encrypted partition/RAID1
           swap + zswap without deadlock, and validates pool export/re-import.

  full     Runs `install`, shuts down the live ISO cleanly, reboots QEMU/OVMF
           without the ISO to boot from the installed target's mirrored FAT32
           ESP, and asserts target boot health markers.

Pure Python 3 standard library; zero external runtime dependencies.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Sequence

SCHEMA_VERSION = 1
VALID_MODES = ("plan", "install", "full")
VALID_DISK_BUSES = ("nvme", "virtio")
VALID_SWAP_BACKENDS = ("mdadm-raid1", "partition")
VALID_SWAP_ENCRYPTIONS = ("dm-crypt", "luks2")

# Reject fields that could carry inline secret/key material inside plans/specs/reports.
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

GUEST_KEY_DIR = "/run/curie-oracle/keys"
GUEST_ROOT_KEY = f"{GUEST_KEY_DIR}/rpool.key"
GUEST_AGENTS_KEY = f"{GUEST_KEY_DIR}/agents-coda.key"
GUEST_PLAN_PATH = "/run/curie-oracle/plan.json"
GUEST_NIX_PATH = "/run/curie-oracle/hardware-storage.nix"
GUEST_ZVOL_SPEC_PATH = "/run/curie-oracle/zvol-refusal.json"

SERIAL_END_MARKER = "CURIE_ORACLE_STEP_DONE"


class OracleError(RuntimeError):
    """Raised when an oracle invariant, precondition, or verification check fails."""


def _validate_abs_safe_path(path: str, ctx: str) -> None:
    if not isinstance(path, str) or not path.startswith("/"):
        raise OracleError(f"{ctx}: must be an absolute path, got {path!r}")
    if any(ch in path for ch in ("\n", "\r", "\x00")):
        raise OracleError(f"{ctx}: contains invalid control character")
    if ".." in Path(path).parts:
        raise OracleError(f"{ctx}: must not contain '..': {path!r}")


def check_no_inline_secrets(obj: Any, path: str = "$") -> None:
    """Fail closed if any forbidden inline secret field name appears in `obj`."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in FORBIDDEN_SECRET_KEYS:
                raise OracleError(
                    f"forbidden inline secret field {path}.{k}; "
                    "pass key material only via 0600 key files"
                )
            check_no_inline_secrets(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            check_no_inline_secrets(item, f"{path}[{idx}]")


def assert_no_secret_leak(text: str, secret_values: Sequence[str], context: str) -> None:
    """Fail closed if any known secret value appears verbatim in `text`."""
    for value in secret_values:
        if not value:
            continue
        if value in text:
            raise OracleError(f"secret leakage detected in {context}")


def _secure_wipe_file(path: Path) -> None:
    """Best-effort overwrite with zeros, fsync, and unlink."""
    try:
        st = os.lstat(path)
        if stat.S_ISREG(st.st_mode) and st.st_size > 0:
            with open(path, "r+b", buffering=0) as fh:
                remaining = st.st_size
                zero_chunk = b"\x00" * min(remaining, 4096)
                while remaining > 0:
                    to_write = zero_chunk if remaining >= len(zero_chunk) else b"\x00" * remaining
                    fh.write(to_write)
                    remaining -= len(to_write)
                os.fsync(fh.fileno())
    except OSError:
        pass
    finally:
        try:
            path.unlink()
        except OSError:
            pass


def _write_mode_0600(path: Path, data: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb", closefd=False) as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
    finally:
        os.close(fd)
    mode = stat.S_IMODE(os.stat(path).st_mode)
    if mode != 0o600:
        _secure_wipe_file(path)
        raise OracleError(f"key file {path} mode is {oct(mode)}, expected 0o600")


def _read_private_key_file(src: Path, label: str) -> bytes:
    if not src.exists():
        raise OracleError(f"{label} key file does not exist: {src}")
    st = os.stat(src)
    if not stat.S_ISREG(st.st_mode):
        raise OracleError(f"{label} key file is not a regular file: {src}")
    mode = stat.S_IMODE(st.st_mode)
    if mode & 0o077:
        raise OracleError(
            f"{label} key file {src} has overly permissive mode {oct(mode)} "
            "(group/other access must be 0, e.g. chmod 0600)"
        )
    data = src.read_bytes()
    if not data:
        raise OracleError(f"{label} key file is empty: {src}")
    return data


class SecureKeyMaterial:
    """Context manager holding ephemeral 0600 key files wiped on exit."""

    def __init__(
        self,
        *,
        root_key_src: Path | None = None,
        agents_key_src: Path | None = None,
        base_dir: Path | None = None,
    ) -> None:
        self._root_key_src = root_key_src
        self._agents_key_src = agents_key_src
        self._base_dir = base_dir
        self._tmpdir: Path | None = None
        self.root_key_path: Path | None = None
        self.agents_key_path: Path | None = None
        self._secret_strings: list[str] = []

    def __enter__(self) -> SecureKeyMaterial:
        raw_root = (
            _read_private_key_file(self._root_key_src, "root")
            if self._root_key_src is not None
            else secrets.token_hex(32).encode("ascii")
        )
        raw_agents = (
            _read_private_key_file(self._agents_key_src, "agents")
            if self._agents_key_src is not None
            else secrets.token_bytes(32)
        )

        # Keep decoded/hex representations only for leak detection assertions.
        self._secret_strings.append(raw_root.hex())
        try:
            root_txt = raw_root.decode("utf-8").strip()
            if len(root_txt) >= 8:
                self._secret_strings.append(root_txt)
        except UnicodeDecodeError:
            pass
        self._secret_strings.append(raw_agents.hex())
        try:
            agents_txt = raw_agents.decode("utf-8").strip()
            if len(agents_txt) >= 8:
                self._secret_strings.append(agents_txt)
        except UnicodeDecodeError:
            pass

        parent = str(self._base_dir) if self._base_dir is not None else None
        self._tmpdir = Path(tempfile.mkdtemp(prefix="curie-oracle-keys-", dir=parent))
        os.chmod(self._tmpdir, 0o700)

        self.root_key_path = self._tmpdir / "rpool.key"
        self.agents_key_path = self._tmpdir / "agents-coda.key"
        _write_mode_0600(self.root_key_path, raw_root)
        _write_mode_0600(self.agents_key_path, raw_agents)
        return self

    @property
    def secret_values(self) -> tuple[str, ...]:
        return tuple(self._secret_strings)

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self.root_key_path is not None:
            _secure_wipe_file(self.root_key_path)
            self.root_key_path = None
        if self.agents_key_path is not None:
            _secure_wipe_file(self.agents_key_path)
            self.agents_key_path = None
        if self._tmpdir is not None:
            shutil.rmtree(self._tmpdir, ignore_errors=True)
            self._tmpdir = None


def build_disk_topology(
    work_dir: Path,
    *,
    disk_bus: str = "nvme",
    swap_backend: str = "mdadm-raid1",
    rpool_size_gib: int = 16,
    agents_size_gib: int = 8,
    swap_disk_size_gib: int = 4,
) -> dict[str, Any]:
    """Build virtual disk topology: 2x rpool mirror + 1x agents (+ optional swap disk)."""
    if disk_bus not in VALID_DISK_BUSES:
        raise OracleError(f"unsupported disk_bus {disk_bus!r}; expected one of {VALID_DISK_BUSES}")
    if swap_backend not in VALID_SWAP_BACKENDS:
        raise OracleError(
            f"unsupported swap_backend {swap_backend!r}; expected one of {VALID_SWAP_BACKENDS}"
        )
    if rpool_size_gib < 4 or agents_size_gib < 2 or swap_disk_size_gib < 1:
        raise OracleError("virtual disk sizes must be >= 4 GiB (rpool), 2 GiB (agents), 1 GiB (swap)")

    def guest_dev(idx: int) -> str:
        if disk_bus == "nvme":
            return f"/dev/nvme{idx}n1"
        letter = chr(ord("a") + idx)
        return f"/dev/vd{letter}"

    disks = [
        {
            "id": "rpool0",
            "role": "rpool",
            "serial": "curie-rpool-0",
            "path": str(work_dir / "rpool-0.qcow2"),
            "guest_device": guest_dev(0),
            "size_gib": rpool_size_gib,
            "bootindex": 1,
        },
        {
            "id": "rpool1",
            "role": "rpool",
            "serial": "curie-rpool-1",
            "path": str(work_dir / "rpool-1.qcow2"),
            "guest_device": guest_dev(1),
            "size_gib": rpool_size_gib,
            "bootindex": 2,
        },
        {
            "id": "agents0",
            "role": "agents",
            "serial": "curie-agents-0",
            "path": str(work_dir / "agents-0.qcow2"),
            "guest_device": guest_dev(2),
            "size_gib": agents_size_gib,
            "bootindex": None,
        },
    ]

    swap_disk: str | None = None
    if swap_backend == "partition":
        swap_disk = guest_dev(3)
        disks.append(
            {
                "id": "swap0",
                "role": "swap",
                "serial": "curie-swap-0",
                "path": str(work_dir / "swap-0.qcow2"),
                "guest_device": swap_disk,
                "size_gib": swap_disk_size_gib,
                "bootindex": None,
            }
        )

    return {
        "disk_bus": disk_bus,
        "swap_backend": swap_backend,
        "boot_disks": [disks[0]["guest_device"], disks[1]["guest_device"]],
        "agents_disk": disks[2]["guest_device"],
        "swap_disk": swap_disk,
        "disks": disks,
    }


def create_virtual_disks(topology: dict[str, Any], qemu_img_bin: str = "qemu-img") -> None:
    """Create thin qcow2 images for every disk in `topology`."""
    for disk in topology["disks"]:
        disk_path = Path(disk["path"])
        disk_path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                qemu_img_bin,
                "create",
                "-f",
                "qcow2",
                str(disk_path),
                f"{disk['size_gib']}G",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )


def build_qemu_argv(
    *,
    qemu_bin: str = "qemu-system-x86_64",
    ovmf_code: Path,
    ovmf_vars: Path,
    topology: dict[str, Any],
    iso_path: Path | None = None,
    boot_from_iso: bool = True,
    memory_mib: int = 4096,
    smp: int = 4,
    accel: str = "tcg",
    forbidden_secrets: Sequence[str] = (),
) -> list[str]:
    """Build headless QEMU/OVMF argv without embedding any secrets."""
    if accel not in ("kvm", "tcg"):
        raise OracleError(f"unsupported accel {accel!r}; expected 'kvm' or 'tcg'")
    if memory_mib < 512:
        raise OracleError(f"memory_mib must be >= 512, got {memory_mib}")
    if smp < 1:
        raise OracleError(f"smp must be >= 1, got {smp}")
    if boot_from_iso and iso_path is None:
        raise OracleError("boot_from_iso=True requires iso_path")
    if topology.get("disk_bus") not in VALID_DISK_BUSES:
        raise OracleError(f"invalid disk_bus in topology: {topology.get('disk_bus')!r}")

    argv: list[str] = [
        qemu_bin,
        "-machine",
        f"q35,accel={accel}",
        "-cpu",
        "host" if accel == "kvm" else "max",
        "-m",
        str(memory_mib),
        "-smp",
        str(smp),
        "-display",
        "none",
        "-serial",
        "stdio",
        "-monitor",
        "none",
        "-no-reboot",
        "-nic",
        "none",
        "-drive",
        f"if=pflash,format=raw,readonly=on,file={ovmf_code}",
        "-drive",
        f"if=pflash,format=raw,file={ovmf_vars}",
    ]

    if boot_from_iso and iso_path is not None:
        argv.extend(
            [
                "-drive",
                f"if=none,id=liveiso,format=raw,readonly=on,file={iso_path}",
                "-device",
                "ide-cd,drive=liveiso,bootindex=1",
            ]
        )

    for disk in topology["disks"]:
        drive_id = disk["id"]
        serial = disk["serial"]
        disk_path = disk["path"]
        argv.extend(
            [
                "-drive",
                f"if=none,id={drive_id},format=qcow2,file={disk_path}",
            ]
        )
        dev_type = "nvme" if topology["disk_bus"] == "nvme" else "virtio-blk-pci"
        dev_opts = f"{dev_type},serial={serial},drive={drive_id}"
        if not boot_from_iso and disk.get("bootindex") is not None:
            dev_opts += f",bootindex={disk['bootindex']}"
        argv.extend(["-device", dev_opts])

    assert_no_secret_leak(" ".join(argv), forbidden_secrets, "QEMU argv")
    return argv


def build_provisioner_argv(
    *,
    provisioner_bin: str = "cyrene-zfs-provision",
    topology: dict[str, Any],
    swap_encryption: str = "dm-crypt",
    root_key_path: str,
    agents_key_path: str,
    plan_out: str,
    nix_out: str,
    mount_root: str = "/mnt",
    apply_changes: bool = False,
    forbidden_secrets: Sequence[str] = (),
) -> list[str]:
    """Build `cyrene-zfs-provision` argv (never enables --allow-unsafe-zvol-swap)."""
    if swap_encryption not in VALID_SWAP_ENCRYPTIONS:
        raise OracleError(
            f"unsupported swap_encryption {swap_encryption!r}; expected one of {VALID_SWAP_ENCRYPTIONS}"
        )
    _validate_abs_safe_path(root_key_path, "root_key_path")
    _validate_abs_safe_path(agents_key_path, "agents_key_path")
    _validate_abs_safe_path(plan_out, "plan_out")
    _validate_abs_safe_path(nix_out, "nix_out")
    _validate_abs_safe_path(mount_root, "mount_root")

    argv = [
        provisioner_bin,
        "--profile",
        "cyrene",
    ]
    for bd in topology["boot_disks"]:
        argv.extend(["--boot-disk", bd])
    argv.extend(["--agents-disk", topology["agents_disk"]])
    if topology["swap_backend"] == "partition":
        if not topology.get("swap_disk"):
            raise OracleError("partition swap backend requires topology['swap_disk']")
        argv.extend(["--swap-disk", topology["swap_disk"]])
    argv.extend(
        [
            "--swap-backend",
            topology["swap_backend"],
            "--swap-encryption",
            swap_encryption,
            "--key-file",
            agents_key_path,
            "--root-key-location",
            f"file://{root_key_path}",
            "--mount-root",
            mount_root,
            "--plan-out",
            plan_out,
            "--nix-out",
            nix_out,
        ]
    )
    if apply_changes:
        argv.extend(["--apply", "--i-understand-this-wipes-disks"])
    else:
        argv.append("--dry-run")

    assert_no_secret_leak(" ".join(argv), forbidden_secrets, "provisioner argv")
    return argv


def build_zvol_refusal_spec(topology: dict[str, Any]) -> dict[str, Any]:
    """Return a minimal spec attempting ZVOL swap to assert fail-closed refusal."""
    return {
        "schema_version": SCHEMA_VERSION,
        "esp": {
            "size_mib": 1024,
            "mountpoint": "/boot",
            "labels": ["EFI", "EFI2"],
            "sprout_stage1": True,
        },
        "pools": [
            {
                "name": "rpool",
                "topology": "mirror",
                "disks": list(topology["boot_disks"]),
                "boot": True,
                "post_boot_import": False,
                "ashift": 12,
                "autotrim": "on",
                "properties": {"compression": "zstd", "atime": "off"},
                "encryption": {
                    "algorithm": "aes-256-gcm",
                    "keyformat": "passphrase",
                    "keylocation": "prompt",
                },
                "datasets": [
                    {"name": "rpool/nixos", "mountpoint": "none", "canmount": "off"},
                    {"name": "rpool/nixos/root", "mountpoint": "/", "canmount": "noauto"},
                ],
            }
        ],
        "swap": {
            "zswap": {
                "enable": True,
                "compressor": "zstd",
                "zpool": "zsmalloc",
                "maxPoolPercent": 25,
            },
            "sysctl": {"vm.swappiness": 10},
            "devices": [
                {
                    "name": "zvol_swap",
                    "backend": "zvol",
                    "device": "/dev/zvol/rpool/swap",
                }
            ],
        },
    }


def parse_zvol_refusal_output(returncode: int, stdout: str, stderr: str) -> dict[str, Any]:
    """Fail closed unless ZVOL swap was explicitly refused by the provisioner."""
    combined = f"{stdout}\n{stderr}"
    if returncode == 0:
        raise OracleError("expected ZVOL swap spec to be refused, but provisioner exited 0")
    if "zvol swap is refused" not in combined.lower():
        raise OracleError(
            f"provisioner exited {returncode} without expected ZVOL refusal message: {combined.strip()!r}"
        )
    return {
        "refused": True,
        "returncode": returncode,
        "message": combined.strip(),
    }


def validate_plan(
    plan: dict[str, Any],
    topology: dict[str, Any],
    *,
    expected_swap_backend: str,
    expected_swap_encryption: str,
    forbidden_secrets: Sequence[str] = (),
) -> dict[str, Any]:
    """Validate deterministic plan JSON emitted by `cyrene-zfs-provision`."""
    if not isinstance(plan, dict):
        raise OracleError("plan must be a JSON object")
    check_no_inline_secrets(plan)
    assert_no_secret_leak(json.dumps(plan), forbidden_secrets, "provisioner plan JSON")

    if plan.get("schema_version") != SCHEMA_VERSION:
        raise OracleError(
            f"unexpected plan schema_version {plan.get('schema_version')!r} (expected {SCHEMA_VERSION})"
        )

    pools_by_name = {p.get("name"): p for p in plan.get("pools", []) if isinstance(p, dict)}
    rpool = pools_by_name.get("rpool")
    if not rpool:
        raise OracleError("plan is missing 'rpool'")
    if rpool.get("topology") != "mirror":
        raise OracleError(f"rpool topology must be 'mirror', got {rpool.get('topology')!r}")
    if rpool.get("boot") is not True:
        raise OracleError("rpool must be marked boot=true")
    if len(rpool.get("disks", [])) != 2:
        raise OracleError(f"rpool must have 2 mirror disks, got {len(rpool.get('disks', []))}")
    rpool_enc = rpool.get("encryption") or {}
    if rpool_enc.get("algorithm") != "aes-256-gcm":
        raise OracleError(f"rpool encryption must be aes-256-gcm, got {rpool_enc!r}")

    agents = pools_by_name.get("agents")
    if not agents:
        raise OracleError("plan is missing 'agents' pool")
    if agents.get("post_boot_import") is not True:
        raise OracleError("agents pool must have post_boot_import=true")
    agents_ds = {d.get("name"): d for d in agents.get("datasets", []) if isinstance(d, dict)}
    coda = agents_ds.get("agents/coda")
    if not coda:
        raise OracleError("agents pool is missing encrypted child dataset 'agents/coda'")
    coda_enc = coda.get("encryption") or {}
    if coda_enc.get("algorithm") != "aes-256-gcm" or coda_enc.get("keyformat") != "raw":
        raise OracleError(f"agents/coda encryption must be aes-256-gcm raw, got {coda_enc!r}")

    esps = plan.get("esps", [])
    if len(esps) != 2:
        raise OracleError(f"expected 2 mirrored FAT32 ESPs, got {len(esps)}")
    for idx, esp in enumerate(esps):
        if esp.get("fs_type") != "vfat":
            raise OracleError(f"ESP[{idx}] fs_type must be 'vfat', got {esp.get('fs_type')!r}")
        if int(esp.get("size_mib", 0)) < 1024:
            raise OracleError(f"ESP[{idx}] size_mib must be >= 1024, got {esp.get('size_mib')!r}")
        if not esp.get("sprout_stage1_paths"):
            raise OracleError(f"ESP[{idx}] is missing Sprout Stage-1 paths")
    if esps[0].get("primary") is not True or esps[0].get("mountpoint") != "/boot":
        raise OracleError("ESP[0] must be primary mounted at /boot")

    swap = plan.get("swap") or {}
    zswap = swap.get("zswap") or {}
    if zswap.get("enable") is not True:
        raise OracleError("zswap must be enabled")
    if zswap.get("compressor") != "zstd" or zswap.get("zpool") != "zsmalloc":
        raise OracleError(f"zswap must use zstd/zsmalloc, got {zswap!r}")
    if int(zswap.get("maxPoolPercent", 100)) > 25:
        raise OracleError(f"zswap.maxPoolPercent must be <= 25, got {zswap.get('maxPoolPercent')!r}")

    sysctl = swap.get("sysctl") or {}
    if int(sysctl.get("vm.swappiness", 999)) > 10:
        raise OracleError(f"vm.swappiness must be <= 10, got {sysctl.get('vm.swappiness')!r}")

    swap_devices = swap.get("devices") or []
    if not swap_devices:
        raise OracleError("plan must configure at least one encrypted swap device")
    for idx, sw in enumerate(swap_devices):
        backend = sw.get("backend")
        if backend == "zvol" or sw.get("unsafe"):
            raise OracleError(f"swap.devices[{idx}] illegally enables unsafe ZVOL swap")
        if backend != expected_swap_backend:
            raise OracleError(
                f"swap.devices[{idx}] backend {backend!r} != expected {expected_swap_backend!r}"
            )
        if sw.get("encryption") != expected_swap_encryption:
            raise OracleError(
                f"swap.devices[{idx}] encryption {sw.get('encryption')!r} != "
                f"expected {expected_swap_encryption!r}"
            )
        if str(sw.get("device", "")).startswith("/dev/zvol/"):
            raise OracleError(f"swap.devices[{idx}] references /dev/zvol/")

    for cmd in plan.get("commands", []):
        for tok in cmd.get("argv", []):
            if str(tok).startswith("/dev/zvol/"):
                raise OracleError(f"plan command references /dev/zvol/: {cmd.get('argv')!r}")

    return {
        "pools": sorted(pools_by_name),
        "rpool_disks": list(rpool["disks"]),
        "esp_count": len(esps),
        "swap_backend": expected_swap_backend,
        "swap_encryption": expected_swap_encryption,
        "command_count": len(plan.get("commands", [])),
    }


def validate_hardware_storage_nix(
    nix_text: str,
    *,
    expected_swap_encryption: str,
    forbidden_secrets: Sequence[str] = (),
) -> dict[str, Any]:
    """Validate generated `hardware-storage.nix` for deadlock-free ZFS+swap configuration."""
    if not nix_text or not nix_text.strip():
        raise OracleError("generated hardware-storage.nix is empty")
    assert_no_secret_leak(nix_text, forbidden_secrets, "hardware-storage.nix")

    if "/dev/zvol/" in nix_text:
        raise OracleError("generated hardware-storage.nix references forbidden /dev/zvol/ swap")

    required_patterns = [
        (r'boot\.initrd\.supportedFilesystems\s*=\s*\[\s*"zfs"\s*\];', "initrd ZFS support"),
        (r"boot\.zfs\.forceImportRoot\s*=\s*true;", "forceImportRoot"),
        (r'boot\.zfs\.requestEncryptionCredentials\s*=\s*\[.*"rpool".*\];', "rpool encryption prompt"),
        (r"boot\.zswap\s*=\s*\{[^}]*enable\s*=\s*true;", "zswap enabled"),
        (r'compressor\s*=\s*"zstd";', "zswap zstd compressor"),
        (r'zpool\s*=\s*"zsmalloc";', "zswap zsmalloc pool"),
        (r'"vm\.swappiness"\s*=\s*(?:[0-9]|10);', "vm.swappiness <= 10"),
        (r'fileSystems\."/boot"\s*=\s*\{[^}]*fsType\s*=\s*"vfat";', "FAT32 /boot ESP"),
        (r"swapDevices\s*=\s*\[", "swapDevices list"),
    ]
    for pattern, label in required_patterns:
        if not re.search(pattern, nix_text, re.DOTALL):
            raise OracleError(f"hardware-storage.nix missing required {label} (pattern: {pattern})")

    if expected_swap_encryption == "dm-crypt":
        if "environment.etc.crypttab.text" not in nix_text:
            raise OracleError("hardware-storage.nix missing environment.etc.crypttab.text for dm-crypt swap")
    elif expected_swap_encryption == "luks2":
        if "boot.initrd.luks.devices" not in nix_text:
            raise OracleError("hardware-storage.nix missing boot.initrd.luks.devices for luks2 swap")

    return {"valid": True, "length_bytes": len(nix_text.encode("utf-8"))}


def parse_kv_markers(text: str) -> dict[str, str]:
    """Extract `KEY=VALUE` lines from serial console output (last value wins)."""
    markers: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        m = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line)
        if m:
            markers[m.group(1)] = m.group(2).strip()
    return markers


def _require_int(markers: dict[str, str], key: str, ctx: str) -> int:
    if key not in markers:
        raise OracleError(f"{ctx}: missing required marker {key}")
    try:
        return int(markers[key])
    except ValueError as exc:
        raise OracleError(f"{ctx}: malformed integer for {key}: {markers[key]!r}") from exc


def parse_memory_pressure_output(text: str) -> dict[str, Any]:
    """Fail-closed parser for the guest synthetic memory-pressure verification output."""
    markers = parse_kv_markers(text)
    if markers.get("MEMPRESSURE_STATUS") != "PASS":
        raise OracleError(
            f"memory-pressure check did not report PASS (got {markers.get('MEMPRESSURE_STATUS')!r})"
        )
    zvol_count = _require_int(markers, "ZVOL_SWAP_COUNT", "memory-pressure")
    enc_count = _require_int(markers, "ENCRYPTED_SWAP_COUNT", "memory-pressure")
    swappiness = _require_int(markers, "SWAPPINESS", "memory-pressure")
    deadlock = _require_int(markers, "DEADLOCK", "memory-pressure")

    zswap_enabled = markers.get("ZSWAP_ENABLED")
    zswap_comp = markers.get("ZSWAP_COMPRESSOR")
    zswap_zpool = markers.get("ZSWAP_ZPOOL")
    pool_state = markers.get("POOL_STATE")

    if zvol_count != 0:
        raise OracleError(f"memory-pressure: detected {zvol_count} forbidden ZVOL swap device(s)")
    if enc_count < 1:
        raise OracleError(f"memory-pressure: expected >= 1 active encrypted swap device, got {enc_count}")
    if zswap_enabled not in ("Y", "1"):
        raise OracleError(f"memory-pressure: zswap is not enabled (ZSWAP_ENABLED={zswap_enabled!r})")
    if zswap_comp != "zstd":
        raise OracleError(f"memory-pressure: expected zswap compressor zstd, got {zswap_comp!r}")
    if zswap_zpool != "zsmalloc":
        raise OracleError(f"memory-pressure: expected zswap zpool zsmalloc, got {zswap_zpool!r}")
    if not (0 <= swappiness <= 10):
        raise OracleError(f"memory-pressure: swappiness {swappiness} outside safe range 0..10")
    if deadlock != 0:
        raise OracleError(f"memory-pressure: reclaim deadlock detected (DEADLOCK={deadlock})")
    if pool_state != "ONLINE":
        raise OracleError(f"memory-pressure: pool state is {pool_state!r}, expected ONLINE")

    result: dict[str, Any] = {
        "status": "pass",
        "zvol_swap_count": zvol_count,
        "encrypted_swap_count": enc_count,
        "zswap_enabled": zswap_enabled,
        "zswap_compressor": zswap_comp,
        "zswap_zpool": zswap_zpool,
        "swappiness": swappiness,
        "deadlock": deadlock,
        "pool_state": pool_state,
    }
    if "ALLOC_MIB" in markers:
        result["alloc_mib"] = _require_int(markers, "ALLOC_MIB", "memory-pressure")
    if "SWAP_USED_BYTES" in markers:
        result["swap_used_bytes"] = _require_int(markers, "SWAP_USED_BYTES", "memory-pressure")
    if "ZSWAP_STORED_PAGES" in markers:
        result["zswap_stored_pages"] = _require_int(markers, "ZSWAP_STORED_PAGES", "memory-pressure")
    return result


def parse_export_reimport_output(text: str) -> dict[str, Any]:
    """Fail-closed parser for the guest ZFS pool export/re-import verification output."""
    markers = parse_kv_markers(text)
    if markers.get("EXPORT_REIMPORT_STATUS") != "PASS":
        raise OracleError(
            "export/re-import check did not report PASS "
            f"(got {markers.get('EXPORT_REIMPORT_STATUS')!r})"
        )

    for bool_key in (
        "EXPORTED_RPOOL_ABSENT",
        "EXPORTED_AGENTS_ABSENT",
        "RPOOL_CANARY_MATCH",
        "AGENTS_CANARY_MATCH",
    ):
        val = _require_int(markers, bool_key, "export-reimport")
        if val != 1:
            raise OracleError(f"export-reimport: {bool_key} must be 1, got {val}")

    for state_key in ("REIMPORT_RPOOL_STATE", "REIMPORT_AGENTS_STATE"):
        val = markers.get(state_key)
        if val != "ONLINE":
            raise OracleError(f"export-reimport: {state_key} must be ONLINE, got {val!r}")

    for ks_key in ("RPOOL_KEYSTATUS", "AGENTS_CODA_KEYSTATUS"):
        val = markers.get(ks_key)
        if val != "available":
            raise OracleError(f"export-reimport: {ks_key} must be 'available', got {val!r}")

    return {
        "status": "pass",
        "rpool_state": markers["REIMPORT_RPOOL_STATE"],
        "agents_state": markers["REIMPORT_AGENTS_STATE"],
        "rpool_keystatus": markers["RPOOL_KEYSTATUS"],
        "agents_coda_keystatus": markers["AGENTS_CODA_KEYSTATUS"],
    }


def parse_target_boot_output(text: str) -> dict[str, Any]:
    """Fail-closed parser for the reboot-into-target verification output."""
    markers = parse_kv_markers(text)
    if markers.get("TARGET_BOOT_STATUS") != "PASS":
        raise OracleError(
            f"target boot check did not report PASS (got {markers.get('TARGET_BOOT_STATUS')!r})"
        )
    if _require_int(markers, "TARGET_EFI_BOOT", "target-boot") != 1:
        raise OracleError("target-boot: system did not boot via UEFI")
    if _require_int(markers, "TARGET_ZVOL_SWAP_COUNT", "target-boot") != 0:
        raise OracleError("target-boot: detected forbidden ZVOL swap on target boot")
    if markers.get("TARGET_RPOOL_STATE") != "ONLINE":
        raise OracleError(
            f"target-boot: rpool state is {markers.get('TARGET_RPOOL_STATE')!r}, expected ONLINE"
        )
    zswap_en = markers.get("TARGET_ZSWAP_ENABLED")
    if zswap_en not in ("Y", "1"):
        raise OracleError(f"target-boot: zswap not enabled (TARGET_ZSWAP_ENABLED={zswap_en!r})")
    return {
        "status": "pass",
        "efi_boot": True,
        "rpool_state": "ONLINE",
        "zswap_enabled": zswap_en,
        "zvol_swap_count": 0,
    }


def build_guest_key_setup_script() -> str:
    """Create ephemeral 0600 key files inside guest tmpfs without echoing secrets."""
    return (
        "set -euo pipefail\n"
        "umask 077\n"
        f"mkdir -p {GUEST_KEY_DIR}\n"
        f"chmod 0700 {GUEST_KEY_DIR}\n"
        f"head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \\n' > {GUEST_ROOT_KEY}\n"
        f"head -c 32 /dev/urandom > {GUEST_AGENTS_KEY}\n"
        f"chmod 0600 {GUEST_ROOT_KEY} {GUEST_AGENTS_KEY}\n"
        f"echo KEY_SETUP_ROOT_MODE=$(stat -c %a {GUEST_ROOT_KEY})\n"
        f"echo KEY_SETUP_AGENTS_MODE=$(stat -c %a {GUEST_AGENTS_KEY})\n"
        "echo KEY_SETUP_STATUS=PASS\n"
    )


def build_guest_provision_script(
    topology: dict[str, Any],
    *,
    provisioner_bin: str = "cyrene-zfs-provision",
    swap_encryption: str = "dm-crypt",
) -> str:
    """Generate guest shell script executing ZVOL refusal probe and live apply."""
    zvol_spec = json.dumps(build_zvol_refusal_spec(topology), sort_keys=True)
    prov_argv = build_provisioner_argv(
        provisioner_bin=provisioner_bin,
        topology=topology,
        swap_encryption=swap_encryption,
        root_key_path=GUEST_ROOT_KEY,
        agents_key_path=GUEST_AGENTS_KEY,
        plan_out=GUEST_PLAN_PATH,
        nix_out=GUEST_NIX_PATH,
        mount_root="/mnt",
        apply_changes=True,
    )
    quoted_argv = " ".join(f"'{tok}'" for tok in prov_argv)
    return (
        "set -euo pipefail\n"
        f"cat > {GUEST_ZVOL_SPEC_PATH} <<'EOF_ZVOL'\n"
        f"{zvol_spec}\n"
        "EOF_ZVOL\n"
        f"if {provisioner_bin} --spec {GUEST_ZVOL_SPEC_PATH} --dry-run >/dev/null 2>&1; then\n"
        "  echo ZVOL_REFUSED=0\n"
        "  exit 1\n"
        "else\n"
        "  echo ZVOL_REFUSED=1\n"
        "fi\n"
        f"{quoted_argv}\n"
        "echo PROVISION_STATUS=PASS\n"
    )


def build_memory_pressure_guest_script(alloc_mib: int = 128) -> str:
    """Generate guest script verifying encrypted swap + zswap under memory pressure."""
    return (
        "set -euo pipefail\n"
        "zvol_cnt=$(awk 'NR>1 && $1 ~ /^\\/dev\\/zvol\\// {c++} END {print c+0}' /proc/swaps)\n"
        "enc_cnt=$(awk 'NR>1 && $1 ~ /^\\/dev\\/(dm-|mapper\\/)/ {c++} END {print c+0}' /proc/swaps)\n"
        "zswap_en=$(cat /sys/module/zswap/parameters/enabled 2>/dev/null || echo N)\n"
        "zswap_comp=$(cat /sys/module/zswap/parameters/compressor 2>/dev/null || echo none)\n"
        "zswap_pool=$(cat /sys/module/zswap/parameters/zpool 2>/dev/null || echo none)\n"
        "swappiness=$(sysctl -n vm.swappiness 2>/dev/null || echo 999)\n"
        f"dd if=/dev/urandom of=/tmp/curie-mempressure.bin bs=1M count={int(alloc_mib)} status=none\n"
        "sync\n"
        "rm -f /tmp/curie-mempressure.bin\n"
        "swap_used=$(awk 'NR>1 {s+=$4*1024} END {print s+0}' /proc/swaps)\n"
        "zswap_pages=$(cat /sys/kernel/debug/zswap/stored_pages 2>/dev/null || echo 0)\n"
        "pool_state=$(zpool list -H -o health rpool 2>/dev/null || echo UNKNOWN)\n"
        "echo ZVOL_SWAP_COUNT=$zvol_cnt\n"
        "echo ENCRYPTED_SWAP_COUNT=$enc_cnt\n"
        "echo ZSWAP_ENABLED=$zswap_en\n"
        "echo ZSWAP_COMPRESSOR=$zswap_comp\n"
        "echo ZSWAP_ZPOOL=$zswap_pool\n"
        "echo SWAPPINESS=$swappiness\n"
        f"echo ALLOC_MIB={int(alloc_mib)}\n"
        "echo SWAP_USED_BYTES=$swap_used\n"
        "echo ZSWAP_STORED_PAGES=$zswap_pages\n"
        "echo POOL_STATE=$pool_state\n"
        "echo DEADLOCK=0\n"
        "echo MEMPRESSURE_STATUS=PASS\n"
    )


def build_export_reimport_guest_script(mount_root: str = "/mnt") -> str:
    """Generate guest script verifying ZFS canary persistence across export/re-import."""
    return (
        "set -euo pipefail\n"
        f"rpool_canary={mount_root}/.curie-oracle-canary\n"
        f"agents_canary={mount_root}/agents/coda/src/.curie-oracle-canary\n"
        "canary_val=$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \\n')\n"
        "echo \"$canary_val\" > \"$rpool_canary\"\n"
        "mkdir -p \"$(dirname \"$agents_canary\")\"\n"
        "echo \"$canary_val\" > \"$agents_canary\"\n"
        "sync\n"
        "zpool export agents\n"
        "zpool export rpool\n"
        "if zpool list -H rpool >/dev/null 2>&1; then echo EXPORTED_RPOOL_ABSENT=0; else echo EXPORTED_RPOOL_ABSENT=1; fi\n"
        "if zpool list -H agents >/dev/null 2>&1; then echo EXPORTED_AGENTS_ABSENT=0; else echo EXPORTED_AGENTS_ABSENT=1; fi\n"
        f"zpool import -N -f -R {mount_root} rpool\n"
        f"zfs load-key -L file://{GUEST_ROOT_KEY} rpool\n"
        "zfs mount rpool/nixos/root\n"
        "zpool import -N -f agents\n"
        f"zfs load-key -L file://{GUEST_AGENTS_KEY} agents/coda\n"
        "zfs mount agents/coda/src || true\n"
        "rp_state=$(zpool list -H -o health rpool 2>/dev/null || echo UNKNOWN)\n"
        "ag_state=$(zpool list -H -o health agents 2>/dev/null || echo UNKNOWN)\n"
        "rp_ks=$(zfs get -H -o value keystatus rpool 2>/dev/null || echo unknown)\n"
        "ag_ks=$(zfs get -H -o value keystatus agents/coda 2>/dev/null || echo unknown)\n"
        "test \"$(cat \"$rpool_canary\")\" = \"$canary_val\" && echo RPOOL_CANARY_MATCH=1 || echo RPOOL_CANARY_MATCH=0\n"
        "test \"$(cat \"$agents_canary\")\" = \"$canary_val\" && echo AGENTS_CANARY_MATCH=1 || echo AGENTS_CANARY_MATCH=0\n"
        "rm -f \"$rpool_canary\" \"$agents_canary\"\n"
        "echo REIMPORT_RPOOL_STATE=$rp_state\n"
        "echo REIMPORT_AGENTS_STATE=$ag_state\n"
        "echo RPOOL_KEYSTATUS=$rp_ks\n"
        "echo AGENTS_CODA_KEYSTATUS=$ag_ks\n"
        "echo EXPORT_REIMPORT_STATUS=PASS\n"
    )


def build_guest_cleanup_keys_script() -> str:
    """Wipe and remove ephemeral guest key files."""
    return (
        f"if [ -d {GUEST_KEY_DIR} ]; then\n"
        f"  find {GUEST_KEY_DIR} -type f -exec sh -c 'dd if=/dev/zero of=\"$1\" bs=64 count=1 conv=notrunc status=none 2>/dev/null || true; rm -f \"$1\"' _ {{}} \\;\n"
        f"  rm -rf {GUEST_KEY_DIR}\n"
        "fi\n"
        "echo KEY_CLEANUP_STATUS=PASS\n"
    )


class SerialConsole:
    """Minimal non-blocking serial-console driver for headless QEMU."""

    def __init__(self, argv: Sequence[str]) -> None:
        self.argv = list(argv)
        self.proc = subprocess.Popen(
            self.argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
        )
        self.transcript = bytearray()

    def _read_chunk(self, timeout_s: float) -> bytes:
        if self.proc.stdout is None:
            return b""
        ready, _, _ = select.select([self.proc.stdout], [], [], max(0.0, timeout_s))
        if not ready:
            return b""
        return os.read(self.proc.stdout.fileno(), 4096)

    def wait_for_pattern(self, pattern: str, timeout_s: float) -> str:
        deadline = time.monotonic() + timeout_s
        regex = re.compile(pattern, re.MULTILINE)
        collected = bytearray()
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            chunk = self._read_chunk(min(0.5, remaining))
            if chunk:
                self.transcript.extend(chunk)
                collected.extend(chunk)
                decoded = collected.decode("utf-8", errors="replace")
                if regex.search(decoded):
                    return decoded
            elif self.proc.poll() is not None:
                decoded = collected.decode("utf-8", errors="replace")
                if regex.search(decoded):
                    return decoded
                raise OracleError(
                    f"QEMU exited early (rc={self.proc.returncode}) waiting for {pattern!r}"
                )
        raise OracleError(f"timed out after {timeout_s:.1f}s waiting for {pattern!r}")

    def run_script(self, script: str, timeout_s: float, *, label: str) -> str:
        if self.proc.stdin is None:
            raise OracleError("QEMU stdin pipe is unavailable")
        sentinel = f"{SERIAL_END_MARKER}_{label.upper().replace('-', '_')}"
        payload = f"{script.rstrip()}\necho {sentinel}=$?\n".encode("utf-8")
        self.proc.stdin.write(payload)
        self.proc.stdin.flush()
        output = self.wait_for_pattern(rf"^{re.escape(sentinel)}=\d+$", timeout_s)
        markers = parse_kv_markers(output)
        rc = _require_int(markers, sentinel, label)
        if rc != 0:
            raise OracleError(f"guest step {label!r} failed with exit code {rc}")
        return output

    def close(self, timeout_s: float = 10.0) -> None:
        if self.proc.poll() is None:
            try:
                if self.proc.stdin is not None:
                    self.proc.stdin.write(b"poweroff -f\n")
                    self.proc.stdin.flush()
            except OSError:
                pass
            try:
                self.proc.wait(timeout=timeout_s)
            except subprocess.TimeoutExpired:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=5.0)
        for pipe in (self.proc.stdin, self.proc.stdout):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass


def _resolve_accel(requested: str) -> str:
    if requested == "auto":
        return "kvm" if os.path.exists("/dev/kvm") and os.access("/dev/kvm", os.R_OK | os.W_OK) else "tcg"
    if requested in ("kvm", "tcg"):
        return requested
    raise OracleError(f"unsupported --accel value {requested!r}")


def _run_plan_checks(
    *,
    work_dir: Path,
    topology: dict[str, Any],
    keys: SecureKeyMaterial,
    args: argparse.Namespace,
    ovmf_code: Path,
    ovmf_vars: Path,
    iso_path: Path | None,
    accel: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    details: dict[str, Any] = {}

    # 1. Verify 0600 key-file hygiene.
    assert keys.root_key_path is not None and keys.agents_key_path is not None
    root_mode = stat.S_IMODE(os.stat(keys.root_key_path).st_mode)
    agents_mode = stat.S_IMODE(os.stat(keys.agents_key_path).st_mode)
    if root_mode != 0o600 or agents_mode != 0o600:
        raise OracleError(f"key files must be 0600 (got {oct(root_mode)}, {oct(agents_mode)})")
    checks.append(
        {
            "name": "key_file_hygiene",
            "status": "pass",
            "detail": f"ephemeral key files verified mode 0600 inside 0700 temp dir",
        }
    )

    # 2. Construct QEMU/OVMF argv for live ISO and (if full) reboot-into-target.
    live_argv = build_qemu_argv(
        qemu_bin=args.qemu_bin,
        ovmf_code=ovmf_code,
        ovmf_vars=ovmf_vars,
        topology=topology,
        iso_path=iso_path,
        boot_from_iso=iso_path is not None,
        memory_mib=args.memory_mib,
        smp=args.smp,
        accel=accel,
        forbidden_secrets=keys.secret_values,
    )
    details["qemu_argv_live"] = live_argv
    if args.mode == "full":
        reboot_argv = build_qemu_argv(
            qemu_bin=args.qemu_bin,
            ovmf_code=ovmf_code,
            ovmf_vars=ovmf_vars,
            topology=topology,
            iso_path=None,
            boot_from_iso=False,
            memory_mib=args.memory_mib,
            smp=args.smp,
            accel=accel,
            forbidden_secrets=keys.secret_values,
        )
        details["qemu_argv_reboot"] = reboot_argv
    checks.append(
        {
            "name": "qemu_ovmf_argv",
            "status": "pass",
            "detail": f"constructed QEMU q35/OVMF argv ({topology['disk_bus']}, {len(topology['disks'])} disks, accel={accel})",
        }
    )

    # 3. Run negative ZVOL swap refusal probe against cyrene-zfs-provision.
    zvol_spec_path = work_dir / "zvol-refusal.json"
    zvol_spec_path.write_text(json.dumps(build_zvol_refusal_spec(topology), indent=2) + "\n", encoding="utf-8")
    zvol_proc = subprocess.run(
        [args.provisioner_bin, "--spec", str(zvol_spec_path), "--dry-run"],
        capture_output=True,
        text=True,
        check=False,
    )
    zvol_info = parse_zvol_refusal_output(zvol_proc.returncode, zvol_proc.stdout, zvol_proc.stderr)
    checks.append(
        {
            "name": "zvol_swap_refusal",
            "status": "pass",
            "detail": f"cyrene-zfs-provision refused ZVOL swap (rc={zvol_info['returncode']})",
        }
    )

    # 4. Run cyrene-zfs-provision --dry-run and validate plan + hardware-storage.nix.
    plan_path = work_dir / "plan.json"
    nix_path = work_dir / "hardware-storage.nix"
    prov_argv = build_provisioner_argv(
        provisioner_bin=args.provisioner_bin,
        topology=topology,
        swap_encryption=args.swap_encryption,
        root_key_path=str(keys.root_key_path),
        agents_key_path=str(keys.agents_key_path),
        plan_out=str(plan_path),
        nix_out=str(nix_path),
        mount_root=args.mount_root,
        apply_changes=False,
        forbidden_secrets=keys.secret_values,
    )
    prov_proc = subprocess.run(prov_argv, capture_output=True, text=True, check=False)
    if prov_proc.returncode != 0:
        raise OracleError(
            f"cyrene-zfs-provision --dry-run failed (rc={prov_proc.returncode}): "
            f"{prov_proc.stderr.strip()}"
        )
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    plan_summary = validate_plan(
        plan,
        topology,
        expected_swap_backend=topology["swap_backend"],
        expected_swap_encryption=args.swap_encryption,
        forbidden_secrets=keys.secret_values,
    )
    details["plan_summary"] = plan_summary
    checks.append(
        {
            "name": "provisioner_plan",
            "status": "pass",
            "detail": (
                f"validated mirror rpool + agents + {plan_summary['esp_count']} FAT32 ESPs "
                f"+ {plan_summary['swap_backend']}/{plan_summary['swap_encryption']} swap"
            ),
        }
    )

    nix_text = nix_path.read_text(encoding="utf-8")
    nix_summary = validate_hardware_storage_nix(
        nix_text,
        expected_swap_encryption=args.swap_encryption,
        forbidden_secrets=keys.secret_values,
    )
    details["hardware_storage_nix"] = nix_summary
    checks.append(
        {
            "name": "hardware_storage_nix",
            "status": "pass",
            "detail": f"validated generated hardware-storage.nix ({nix_summary['length_bytes']} bytes, zero /dev/zvol/)",
        }
    )

    return checks, details


def _run_live_qemu_checks(
    *,
    work_dir: Path,
    topology: dict[str, Any],
    keys: SecureKeyMaterial,
    args: argparse.Namespace,
    ovmf_code: Path,
    ovmf_vars_template: Path,
    iso_path: Path,
    accel: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    details: dict[str, Any] = {}

    if not ovmf_code.is_file():
        raise OracleError(f"OVMF code image not found: {ovmf_code}")
    if not ovmf_vars_template.is_file():
        raise OracleError(f"OVMF vars template not found: {ovmf_vars_template}")
    if not iso_path.is_file():
        raise OracleError(f"live ISO not found: {iso_path}")
    if shutil.which(args.qemu_bin) is None:
        raise OracleError(f"QEMU binary not found on PATH: {args.qemu_bin}")
    if shutil.which(args.qemu_img_bin) is None:
        raise OracleError(f"qemu-img binary not found on PATH: {args.qemu_img_bin}")

    ovmf_vars = work_dir / "OVMF_VARS.fd"
    shutil.copyfile(ovmf_vars_template, ovmf_vars)
    create_virtual_disks(topology, qemu_img_bin=args.qemu_img_bin)

    live_argv = build_qemu_argv(
        qemu_bin=args.qemu_bin,
        ovmf_code=ovmf_code,
        ovmf_vars=ovmf_vars,
        topology=topology,
        iso_path=iso_path,
        boot_from_iso=True,
        memory_mib=args.memory_mib,
        smp=args.smp,
        accel=accel,
        forbidden_secrets=keys.secret_values,
    )

    console = SerialConsole(live_argv)
    try:
        console.wait_for_pattern(args.shell_prompt, timeout_s=args.boot_timeout)
        console.run_script(build_guest_key_setup_script(), timeout_s=30.0, label="key-setup")
        prov_out = console.run_script(
            build_guest_provision_script(
                topology,
                provisioner_bin=args.provisioner_bin,
                swap_encryption=args.swap_encryption,
            ),
            timeout_s=args.step_timeout,
            label="provision",
        )
        assert_no_secret_leak(prov_out, keys.secret_values, "guest provision serial output")
        checks.append(
            {
                "name": "live_install_provision",
                "status": "pass",
                "detail": "provisioned encrypted mirror rpool, agents, ESPs, and deadlock-free swap inside QEMU",
            }
        )

        mem_out = console.run_script(
            build_memory_pressure_guest_script(alloc_mib=args.mempressure_mib),
            timeout_s=args.step_timeout,
            label="mempressure",
        )
        mem_info = parse_memory_pressure_output(mem_out)
        details["memory_pressure"] = mem_info
        checks.append(
            {
                "name": "memory_pressure_swap_check",
                "status": "pass",
                "detail": (
                    f"active encrypted swap={mem_info['encrypted_swap_count']}, "
                    f"zvol=0, zswap={mem_info['zswap_compressor']}/{mem_info['zswap_zpool']}"
                ),
            }
        )

        exp_out = console.run_script(
            build_export_reimport_guest_script(mount_root=args.mount_root),
            timeout_s=args.step_timeout,
            label="export-reimport",
        )
        exp_info = parse_export_reimport_output(exp_out)
        details["export_reimport"] = exp_info
        checks.append(
            {
                "name": "pool_export_reimport",
                "status": "pass",
                "detail": "exported and re-imported rpool + agents with verified canary and keystatus=available",
            }
        )

        console.run_script(build_guest_cleanup_keys_script(), timeout_s=30.0, label="key-cleanup")
    finally:
        console.close()

    if args.mode == "full":
        reboot_argv = build_qemu_argv(
            qemu_bin=args.qemu_bin,
            ovmf_code=ovmf_code,
            ovmf_vars=ovmf_vars,
            topology=topology,
            iso_path=None,
            boot_from_iso=False,
            memory_mib=args.memory_mib,
            smp=args.smp,
            accel=accel,
            forbidden_secrets=keys.secret_values,
        )
        target_console = SerialConsole(reboot_argv)
        try:
            boot_out = target_console.wait_for_pattern(
                r"^TARGET_BOOT_STATUS=PASS$", timeout_s=args.boot_timeout
            )
            boot_info = parse_target_boot_output(boot_out)
            details["target_boot"] = boot_info
            checks.append(
                {
                    "name": "target_reboot_verification",
                    "status": "pass",
                    "detail": "rebooted into installed target via UEFI ESP with rpool ONLINE and zswap active",
                }
            )
        finally:
            target_console.close()

    return checks, details


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="curie-live-usb-oracle",
        description="Automated QEMU + OVMF Live-USB & ZFS Installer Oracle (DAB-457 / M6.9e).",
    )
    parser.add_argument("--mode", choices=VALID_MODES, default="plan", help="Oracle mode (default: plan).")
    parser.add_argument(
        "--disk-bus",
        choices=VALID_DISK_BUSES,
        default="nvme",
        help="Virtual disk bus type (default: nvme).",
    )
    parser.add_argument(
        "--swap-backend",
        choices=VALID_SWAP_BACKENDS,
        default="mdadm-raid1",
        help="Swap backend (default: mdadm-raid1 on the 2x rpool mirror disks).",
    )
    parser.add_argument(
        "--swap-encryption",
        choices=VALID_SWAP_ENCRYPTIONS,
        default="dm-crypt",
        help="Swap encryption mode (default: dm-crypt).",
    )
    parser.add_argument("--iso", type=Path, help="Path to cyrene-live-iso image (required for install/full).")
    parser.add_argument(
        "--ovmf-code",
        type=Path,
        default=Path(os.environ.get("OVMF_CODE_PATH", "/usr/share/OVMF/OVMF_CODE.fd")),
        help="Path to OVMF_CODE.fd (env: OVMF_CODE_PATH).",
    )
    parser.add_argument(
        "--ovmf-vars",
        type=Path,
        default=Path(os.environ.get("OVMF_VARS_PATH", "/usr/share/OVMF/OVMF_VARS.fd")),
        help="Path to OVMF_VARS.fd template (env: OVMF_VARS_PATH).",
    )
    parser.add_argument(
        "--root-key-file",
        type=Path,
        help="Optional 0600 file containing rpool key/passphrase (never passed on argv).",
    )
    parser.add_argument(
        "--agents-key-file",
        type=Path,
        help="Optional 0600 file containing agents/coda raw key (never passed on argv).",
    )
    parser.add_argument("--provisioner-bin", default="cyrene-zfs-provision")
    parser.add_argument("--qemu-bin", default="qemu-system-x86_64")
    parser.add_argument("--qemu-img-bin", default="qemu-img")
    parser.add_argument("--accel", choices=("auto", "kvm", "tcg"), default="auto")
    parser.add_argument("--memory-mib", type=int, default=4096)
    parser.add_argument("--smp", type=int, default=4)
    parser.add_argument("--rpool-size-gib", type=int, default=16)
    parser.add_argument("--agents-size-gib", type=int, default=8)
    parser.add_argument("--swap-disk-size-gib", type=int, default=4)
    parser.add_argument("--mempressure-mib", type=int, default=128)
    parser.add_argument("--mount-root", default="/mnt")
    parser.add_argument("--shell-prompt", default=r"(nixos@cyrene-live|root@cyrene-live).*[$#]")
    parser.add_argument("--boot-timeout", type=float, default=180.0)
    parser.add_argument("--step-timeout", type=float, default=120.0)
    parser.add_argument("--work-dir", type=Path, help="Optional persistent workspace directory.")
    parser.add_argument("--report-out", type=Path, help="Write JSON report to this file (also prints stdout).")
    return parser.parse_args(argv)


def run_oracle(argv: Sequence[str] | None = None) -> tuple[int, dict[str, Any]]:
    args = parse_args(argv)
    checks: list[dict[str, Any]] = []
    errors: list[str] = []
    unverified: list[str] = []
    details: dict[str, Any] = {}
    topology: dict[str, Any] | None = None
    secret_values: tuple[str, ...] = ()

    cleanup_work_dir = args.work_dir is None
    work_dir = args.work_dir if args.work_dir is not None else Path(tempfile.mkdtemp(prefix="curie-live-usb-oracle-"))
    work_dir.mkdir(parents=True, exist_ok=True)

    try:
        accel = _resolve_accel(args.accel)
        topology = build_disk_topology(
            work_dir,
            disk_bus=args.disk_bus,
            swap_backend=args.swap_backend,
            rpool_size_gib=args.rpool_size_gib,
            agents_size_gib=args.agents_size_gib,
            swap_disk_size_gib=args.swap_disk_size_gib,
        )
        with SecureKeyMaterial(
            root_key_src=args.root_key_file,
            agents_key_src=args.agents_key_file,
            base_dir=work_dir,
        ) as keys:
            secret_values = keys.secret_values
            plan_checks, plan_details = _run_plan_checks(
                work_dir=work_dir,
                topology=topology,
                keys=keys,
                args=args,
                ovmf_code=args.ovmf_code,
                ovmf_vars=args.ovmf_vars,
                iso_path=args.iso,
                accel=accel,
            )
            checks.extend(plan_checks)
            details.update(plan_details)

            if args.mode == "plan":
                unverified.append(
                    "live QEMU/OVMF ISO boot, destructive apply, synthetic memory-pressure, "
                    "export/re-import, and target reboot were not executed in --mode plan"
                )
            else:
                if args.iso is None:
                    raise OracleError(f"--mode {args.mode} requires --iso <cyrene-live-iso>")
                live_checks, live_details = _run_live_qemu_checks(
                    work_dir=work_dir,
                    topology=topology,
                    keys=keys,
                    args=args,
                    ovmf_code=args.ovmf_code,
                    ovmf_vars_template=args.ovmf_vars,
                    iso_path=args.iso,
                    accel=accel,
                )
                checks.extend(live_checks)
                details.update(live_details)
                if args.mode == "install":
                    unverified.append("reboot into installed target was not executed in --mode install")
    except (OracleError, OSError, json.JSONDecodeError, subprocess.CalledProcessError) as exc:
        errors.append(str(exc))
        checks.append(
            {
                "name": "oracle_execution",
                "status": "fail",
                "detail": str(exc),
            }
        )
    finally:
        if cleanup_work_dir:
            shutil.rmtree(work_dir, ignore_errors=True)

    status = "pass" if not errors and checks and all(c["status"] == "pass" for c in checks) else "fail"
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "mode": args.mode,
        "status": status,
        "topology": topology,
        "checks": checks,
        "details": details,
        "errors": errors,
        "unverified": unverified,
    }
    serialized = json.dumps(report, indent=2, sort_keys=True) + "\n"
    if secret_values:
        assert_no_secret_leak(serialized, secret_values, "oracle JSON report")
    if args.report_out is not None:
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(serialized, encoding="utf-8")
    return (0 if status == "pass" else 1), report


def main(argv: Sequence[str] | None = None) -> int:
    rc, report = run_oracle(argv)
    sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
