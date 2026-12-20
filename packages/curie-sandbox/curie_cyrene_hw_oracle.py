#!/usr/bin/env python3
"""Cyrene hardware matrix & source-coverage oracle (`.#curie-cyrene-hw-oracle`, DAB-215).

Checks Cyrene's pinned PCIe, USB, HID, audio, media, wireless, GPU, storage, and
platform hardware matrix (`M6.8a`–`M6.8f`) directly against a `moss-kernel`
source tree, optionally inspects local `qemu-system-x86_64 -M q35` device
emulation support, and emits structured JSON for `.#curie-assurance-gate`.

Verification tiers are strictly separated and never conflated:
  static_source_matrix   VID:PID / ACPI ID / quirk token checks in `moss-kernel`
  emulated_qemu_q35      local QEMU q35 topology/device-model probe (no HW claims)
  emulated_qemu_q35_boot headless QEMU q35 Moss guest boot + serial marker check
  bare_metal_cyrene      sysfs inventory & driver binding check (`unverified` if omitted)
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Sequence

SCHEMA = "curie-cyrene-hw-oracle/v1"
EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCOMPLETE = 2


@dataclass(frozen=True)
class HardwareEntry:
    id: str
    milestone: str
    bus: str
    device_id: str
    name: str
    source_files: tuple[str, ...]
    required_tokens: tuple[str, ...]
    required_quirks: tuple[str, ...] = ()
    expected_instances: int = 1
    required_in_source: bool = True
    any_source_file: bool = False
    expected_gap: bool = False
    gap_reason: str = ""
    qemu_model: str | None = None


CYRENE_HARDWARE_MATRIX: tuple[HardwareEntry, ...] = (
    # M6.8a — PCIe switches
    HardwareEntry(
        id="promontory21-upstream",
        milestone="M6.8a",
        bus="pcie",
        device_id="1022:43f4",
        name="AMD Promontory21 PCIe Switch Upstream Port",
        source_files=("crates/libkernel-pci/src/switch.rs", "src/drivers/pci/switch.rs"),
        required_tokens=("0x1022", "0x43F4"),
        any_source_file=True,
        qemu_model="pcie-root-port",
    ),
    HardwareEntry(
        id="promontory21-downstream",
        milestone="M6.8a",
        bus="pcie",
        device_id="1022:43f5",
        name="AMD Promontory21 PCIe Switch Downstream Port",
        source_files=("crates/libkernel-pci/src/switch.rs", "src/drivers/pci/switch.rs"),
        required_tokens=("0x1022", "0x43F5"),
        any_source_file=True,
        qemu_model="pcie-root-port",
    ),
    HardwareEntry(
        id="asm4242-upstream",
        milestone="M6.8a",
        bus="pcie",
        device_id="1b21:2421",
        name="ASMedia ASM4242 USB4/PCIe Switch Upstream Port",
        source_files=("crates/libkernel-pci/src/switch.rs", "src/drivers/pci/switch.rs"),
        required_tokens=("0x1B21", "0x2421"),
        any_source_file=True,
        qemu_model="x3130-upstream",
    ),
    HardwareEntry(
        id="asm4242-downstream",
        milestone="M6.8a",
        bus="pcie",
        device_id="1b21:2423",
        name="ASMedia ASM4242 USB4/PCIe Switch Downstream Port",
        source_files=("crates/libkernel-pci/src/switch.rs", "src/drivers/pci/switch.rs"),
        required_tokens=("0x1B21", "0x2423"),
        any_source_file=True,
        qemu_model="xio3130-downstream",
    ),
    # M6.8b — Platform security, SMBus, hwmon
    HardwareEntry(
        id="ftpm-crb",
        milestone="M6.8b",
        bus="acpi",
        device_id="MSFT0101",
        name="AMD fTPM 2.0 CRB",
        source_files=("crates/libkernel-platform/src/ftpm_crb.rs", "crates/libkernel-platform/src/profiles.rs"),
        required_tokens=("MSFT0101",),
        qemu_model="tpm-crb",
    ),
    HardwareEntry(
        id="amd-psp-ccp",
        milestone="M6.8b",
        bus="pcie",
        device_id="1022:1649",
        name="AMD Zen 5 PSP/CCP",
        source_files=("crates/libkernel-platform/src/psp_ccp.rs", "crates/libkernel-platform/src/profiles.rs"),
        required_tokens=("0x1649",),
    ),
    HardwareEntry(
        id="amd-fch-smbus",
        milestone="M6.8b",
        bus="pcie",
        device_id="1022:790b",
        name="AMD FCH SMBus (i2c_piix4 / sp5100_tco)",
        source_files=("crates/libkernel-platform/src/smbus_tco.rs", "crates/libkernel-platform/src/profiles.rs"),
        required_tokens=("0x790b",),
    ),
    HardwareEntry(
        id="amd-k10temp",
        milestone="M6.8b",
        bus="pcie",
        device_id="1022:14e3",
        name="AMD Zen 5 k10temp thermal sensor",
        source_files=("crates/libkernel-platform/src/hwmon.rs", "crates/libkernel-platform/src/profiles.rs"),
        required_tokens=("0x14e3",),
    ),
    # M6.8c — Networking
    HardwareEntry(
        id="rtl8126-5gbe",
        milestone="M6.8c",
        bus="pcie",
        device_id="10ec:8126",
        name="Realtek RTL8126 5GbE NIC (ASRock subsys 1849:8126)",
        source_files=("crates/libkernel-rtl8126/src/lib.rs", "src/net/rtl8126.rs"),
        required_tokens=("0x8126", "0x1849"),
        any_source_file=True,
    ),
    # M6.8d — USB xHCI, USB4 router marker, and HID peripherals
    HardwareEntry(
        id="xhci-promontory21",
        milestone="M6.8d",
        bus="pcie",
        device_id="1022:43fd",
        name="AMD Promontory21 xHCI (dual chipset A/B)",
        source_files=("crates/libkernel-usb/src/quirks.rs",),
        required_tokens=("0x1022", "0x43fd"),
        required_quirks=("RESET_ON_RESUME", "LINK_TRB_QUIRK", "SLOW_RESET"),
        expected_instances=2,
        qemu_model="qemu-xhci",
    ),
    HardwareEntry(
        id="xhci-asm4242",
        milestone="M6.8d",
        bus="pcie",
        device_id="1b21:2426",
        name="ASMedia ASM4242 USB 3.2 xHCI",
        source_files=("crates/libkernel-usb/src/quirks.rs",),
        required_tokens=("0x1b21", "0x2426"),
        required_quirks=("RESET_ON_RESUME", "SLOW_RESET", "REQUIRE_IOMMU_DMA_GUARD"),
        qemu_model="qemu-xhci",
    ),
    HardwareEntry(
        id="usb4-asm4242-router",
        milestone="M6.8d",
        bus="pcie",
        device_id="1b21:2425",
        name="ASMedia ASM4242 USB4 Host Router marker",
        source_files=("crates/libkernel-usb/src/quirks.rs",),
        required_tokens=("0x1b21", "0x2425"),
        required_quirks=("USB4_HOST_ROUTER", "REQUIRE_IOMMU_DMA_GUARD"),
    ),
    HardwareEntry(
        id="xhci-zen5-0",
        milestone="M6.8d",
        bus="pcie",
        device_id="1022:15b6",
        name="AMD Zen 5 Raphael/Granite Ridge xHCI #0",
        source_files=("crates/libkernel-usb/src/quirks.rs",),
        required_tokens=("0x1022", "0x15b6"),
        required_quirks=("AVOID_BEI", "MISSING_CAS"),
        qemu_model="qemu-xhci",
    ),
    HardwareEntry(
        id="xhci-zen5-1",
        milestone="M6.8d",
        bus="pcie",
        device_id="1022:15b7",
        name="AMD Zen 5 Raphael/Granite Ridge xHCI #1",
        source_files=("crates/libkernel-usb/src/quirks.rs",),
        required_tokens=("0x1022", "0x15b7"),
        required_quirks=("AVOID_BEI", "MISSING_CAS"),
        qemu_model="qemu-xhci",
    ),
    HardwareEntry(
        id="xhci-zen5-2",
        milestone="M6.8d",
        bus="pcie",
        device_id="1022:15b8",
        name="AMD Zen 5 Raphael/Granite Ridge xHCI #2",
        source_files=("crates/libkernel-usb/src/quirks.rs",),
        required_tokens=("0x1022", "0x15b8"),
        required_quirks=("AVOID_BEI", "MISSING_CAS"),
        qemu_model="qemu-xhci",
    ),
    HardwareEntry(
        id="hid-keychron-q6-he",
        milestone="M6.8d",
        bus="usb",
        device_id="3434:0b60",
        name="Keychron Q6 HE keyboard",
        source_files=("crates/libkernel-usb/src/hid.rs",),
        required_tokens=("0x3434", "0x0b60"),
        qemu_model="usb-kbd",
    ),
    HardwareEntry(
        id="hid-nulea-m504",
        milestone="M6.8d",
        bus="usb",
        device_id="093a:2533",
        name="Nulea M504 mouse",
        source_files=("crates/libkernel-usb/src/hid.rs",),
        required_tokens=("0x093a", "0x2533"),
        qemu_model="usb-mouse",
    ),
    HardwareEntry(
        id="hid-asrock-led",
        milestone="M6.8d",
        bus="usb",
        device_id="26ce:01a2",
        name="ASRock LED controller HID",
        source_files=("crates/libkernel-usb/src/hid.rs",),
        required_tokens=("0x26ce", "0x01a2"),
    ),
    HardwareEntry(
        id="hid-8bitdo-gamepad",
        milestone="M6.8d",
        bus="usb",
        device_id="2dc8:3109",
        name="8BitDo gamepad HID",
        source_files=("crates/libkernel-usb/src/hid.rs",),
        required_tokens=("0x2dc8", "0x3109"),
    ),
    HardwareEntry(
        id="hid-cyberpower-ups",
        milestone="M6.8d",
        bus="usb",
        device_id="0764:0601",
        name="CyberPower UPS HID",
        source_files=("crates/libkernel-usb/src/hid.rs",),
        required_tokens=("0x0764", "0x0601"),
    ),
    # M6.8e — USB Audio, HD Audio, and UVC webcam
    HardwareEntry(
        id="uac-scarlett-4i4",
        milestone="M6.8e",
        bus="usb",
        device_id="1235:821a",
        name="Focusrite Scarlett 4i4 USB Audio",
        source_files=("crates/libkernel-media/src/uac.rs",),
        required_tokens=("0x1235", "0x821a"),
    ),
    HardwareEntry(
        id="uac-alc408x",
        milestone="M6.8e",
        bus="usb",
        device_id="26ce:0a0b",
        name="Realtek/ASRock ALC408x USB Audio",
        source_files=("crates/libkernel-media/src/uac.rs",),
        required_tokens=("0x26ce", "0x0a0b"),
    ),
    HardwareEntry(
        id="hda-nvidia-ad102",
        milestone="M6.8e",
        bus="pcie",
        device_id="10de:22ba",
        name="NVIDIA RTX 4090 HDMI/DP HD Audio",
        source_files=("crates/libkernel-media/src/hda.rs",),
        required_tokens=("0x10de", "0x22ba"),
        qemu_model="ich9-intel-hda",
    ),
    HardwareEntry(
        id="hda-amd-radeon-610m",
        milestone="M6.8e",
        bus="pcie",
        device_id="1002:1640",
        name="AMD Radeon 610M HDMI/DP HD Audio",
        source_files=("crates/libkernel-media/src/hda.rs",),
        required_tokens=("0x1002", "0x1640"),
        qemu_model="ich9-intel-hda",
    ),
    HardwareEntry(
        id="hda-amd-fch",
        milestone="M6.8e",
        bus="pcie",
        device_id="1022:15e3",
        name="AMD FCH HD Audio",
        source_files=("crates/libkernel-media/src/hda.rs",),
        required_tokens=("0x1022", "0x15e3"),
        qemu_model="ich9-intel-hda",
    ),
    HardwareEntry(
        id="uvc-emeet-c960",
        milestone="M6.8e",
        bus="usb",
        device_id="328f:00e2",
        name="EMEET SmartCam C960 UVC webcam",
        source_files=("crates/libkernel-media/src/uvc.rs",),
        required_tokens=("0x328f", "0x00e2"),
    ),
    # M6.8f — Wireless (Wi-Fi 7 + Bluetooth)
    HardwareEntry(
        id="mt7925-wifi",
        milestone="M6.8f",
        bus="pcie",
        device_id="14c3:0717",
        name="MediaTek MT7925 Wi-Fi 7",
        source_files=("crates/libkernel-wireless/src/mt7925.rs",),
        required_tokens=("0x14c3", "0x0717"),
    ),
    HardwareEntry(
        id="mt7925-bt",
        milestone="M6.8f",
        bus="usb",
        device_id="0e8d:0717",
        name="MediaTek MT7925 Bluetooth USB",
        source_files=("crates/libkernel-wireless/src/btmtk.rs",),
        required_tokens=("0x0e8d", "0x0717"),
    ),
    # GPUs
    HardwareEntry(
        id="gpu-rtx-4090",
        milestone="M6.8",
        bus="pcie",
        device_id="10de:2684",
        name="NVIDIA GeForce RTX 4090 (AD102, GSP-RM)",
        source_files=("crates/libkernel-pci/src/nvidia.rs",),
        required_tokens=("0x2684",),
    ),
    HardwareEntry(
        id="gpu-radeon-610m-igpu",
        milestone="M6.8",
        bus="pcie",
        device_id="1002:13c0",
        name="AMD Granite Ridge Radeon 610M iGPU",
        source_files=("crates/libkernel-pci/src/amd.rs",),
        required_tokens=("0x1002", "0x13c0"),
        required_in_source=True,
        expected_gap=False,
    ),
    # Storage — generic PCIe NVMe class driver serving 4x Cyrene NVMe namespaces
    HardwareEntry(
        id="nvme-storage-4x",
        milestone="M6.8",
        bus="pcie-class",
        device_id="0108:02",
        name="4x NVMe PCIe controllers (nvme0n1..nvme3n1)",
        source_files=("src/drivers/nvme.rs",),
        required_tokens=("nvme0n1", "nvme3n1"),
        expected_instances=4,
        qemu_model="nvme",
    ),
)

QEMU_REQUIRED_MODELS: tuple[str, ...] = tuple(
    sorted({entry.qemu_model for entry in CYRENE_HARDWARE_MATRIX if entry.qemu_model})
)


def _contains_token(text: str, token: str) -> bool:
    """Case-insensitive token check with word boundary protection for hex IDs."""
    pattern = r"(?<![0-9A-Za-z_])" + re.escape(token) + r"(?![0-9A-Za-z_])"
    return re.search(pattern, text, re.IGNORECASE) is not None


def check_entry_against_source(entry: HardwareEntry, moss_root: Path) -> dict:
    existing_files: list[str] = []
    missing_files: list[str] = []
    combined_parts: list[str] = []

    for rel in entry.source_files:
        path = moss_root / rel
        if path.is_file():
            existing_files.append(rel)
            combined_parts.append(path.read_text(encoding="utf-8", errors="replace"))
        else:
            missing_files.append(rel)

    combined = "\n".join(combined_parts)
    missing_tokens = [tok for tok in entry.required_tokens if not _contains_token(combined, tok)]
    missing_quirks = [q for q in entry.required_quirks if not _contains_token(combined, q)]

    # For required entries, every listed source file must exist unless `any_source_file` is set
    # (used for extracted crate + facade pairs where either path satisfies the driver check).
    if entry.required_in_source and not entry.any_source_file:
        covered = not missing_files and not missing_tokens and not missing_quirks
    else:
        covered = bool(existing_files) and not missing_tokens and not missing_quirks

    if covered:
        status = "pass"
    elif entry.expected_gap:
        status = "expected_gap"
    else:
        status = "fail"

    result: dict = {
        "id": entry.id,
        "milestone": entry.milestone,
        "bus": entry.bus,
        "device_id": entry.device_id,
        "name": entry.name,
        "expected_instances": entry.expected_instances,
        "source_files": list(entry.source_files),
        "found_files": existing_files,
        "status": status,
        "tier": "static_source_matrix",
        "bare_metal_status": "unverified",
    }
    if missing_files and status != "pass":
        result["missing_files"] = missing_files
    if missing_tokens:
        result["missing_tokens"] = missing_tokens
    if missing_quirks:
        result["missing_quirks"] = missing_quirks
    if entry.gap_reason and status == "expected_gap":
        result["gap_reason"] = entry.gap_reason
    if entry.qemu_model:
        result["qemu_model"] = entry.qemu_model
    return result


def check_matrix(
    moss_root: Path,
    matrix: Sequence[HardwareEntry] = CYRENE_HARDWARE_MATRIX,
    *,
    strict_gaps: bool = False,
) -> dict:
    if not moss_root.is_dir():
        raise FileNotFoundError(f"moss-kernel directory does not exist: {moss_root}")

    results = [check_entry_against_source(entry, moss_root) for entry in matrix]
    counts = {"pass": 0, "expected_gap": 0, "fail": 0}
    gaps: list[dict] = []
    for item in results:
        counts[item["status"]] += 1
        if item["status"] in ("expected_gap", "fail"):
            gaps.append(
                {
                    "id": item["id"],
                    "device_id": item["device_id"],
                    "status": item["status"],
                    "reason": item.get("gap_reason") or "missing required driver file, ID, or quirk",
                }
            )

    if counts["fail"] > 0 or (strict_gaps and counts["expected_gap"] > 0):
        verdict = "fail"
    else:
        verdict = "pass"

    return {
        "verdict": verdict,
        "moss_kernel_path": str(moss_root),
        "counts": counts,
        "total": len(results),
        "devices": results,
        "gaps": gaps,
    }


def probe_qemu_q35_topology(
    *,
    qemu_bin: str | None = None,
    runner=subprocess.run,
) -> dict:
    resolved = qemu_bin or shutil.which("qemu-system-x86_64")
    if not resolved:
        return {
            "status": "skipped:no-qemu",
            "models_checked": list(QEMU_REQUIRED_MODELS),
            "present_models": [],
            "missing_models": [],
            "note": "qemu-system-x86_64 not on PATH; run inside nix develop to execute emulated q35 probe",
        }

    try:
        proc = runner(
            [resolved, "-M", "q35", "-device", "?"],
            capture_output=True,
            text=True,
            timeout=30,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as err:
        return {
            "status": "fail",
            "qemu_bin": resolved,
            "error": str(err),
            "models_checked": list(QEMU_REQUIRED_MODELS),
            "present_models": [],
            "missing_models": list(QEMU_REQUIRED_MODELS),
        }

    if proc.returncode != 0:
        return {
            "status": "fail",
            "qemu_bin": resolved,
            "error": f"qemu exited {proc.returncode}",
            "stderr_tail": proc.stderr.splitlines()[-5:],
            "models_checked": list(QEMU_REQUIRED_MODELS),
            "present_models": [],
            "missing_models": list(QEMU_REQUIRED_MODELS),
        }

    catalog = proc.stdout + "\n" + proc.stderr
    present = []
    missing = []
    for model in QEMU_REQUIRED_MODELS:
        if re.search(r'name\s+"' + re.escape(model) + r'"', catalog):
            present.append(model)
        else:
            missing.append(model)

    return {
        "status": "pass" if not missing else "fail",
        "qemu_bin": resolved,
        "models_checked": list(QEMU_REQUIRED_MODELS),
        "present_models": present,
        "missing_models": missing,
        "note": "emulated q35 device-model inventory only; does not validate bare-metal Cyrene silicon",
    }


QEMU_BOOT_MARKER_PATTERNS: tuple[tuple[str, str], ...] = (
    ("pcie", r"pcie:\s+[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]\s+"),
    ("nvme", r"nvme:\s+attached\s+nvme\d+n\d+"),
    ("xhci", r"pcie:\s+\S+\s+\S+\s+class=0c\.03\.30\b"),
    ("hda", r"pcie:\s+\S+\s+\S+\s+class=04\.03\.[0-9a-f]{2}\b"),
    ("kernel_boot", r"MOSS_NVME_GPU_SMOKE_PASS"),
)

QEMU_BOOT_DISK_BYTES = 64 * 1024 * 1024
_KVM_GET_API_VERSION = 0xAE00


def _kvm_usable(path: str = "/dev/kvm") -> bool:
    try:
        fd = os.open(path, os.O_RDWR | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        return fcntl.ioctl(fd, _KVM_GET_API_VERSION) == 12
    except OSError:
        return False
    finally:
        os.close(fd)


def build_qemu_boot_cmd(
    qemu_bin: str,
    kernel_path: Path,
    nvme_disk: Path,
    *,
    tpm_sock: Path | None = None,
    append: str = "--nvme-gpu-smoke",
    use_kvm: bool = False,
) -> list[str]:
    cmd = [
        qemu_bin,
        "-machine",
        "q35",
        "-smp",
        "2",
        "-m",
        "512",
        "-no-reboot",
        "-nodefaults",
        "-display",
        "none",
        "-serial",
        "stdio",
        "-kernel",
        str(kernel_path.resolve()),
        "-append",
        append,
    ]
    if use_kvm:
        cmd.extend(["-enable-kvm", "-cpu", "host"])
    else:
        cmd.extend(["-accel", "tcg", "-cpu", "max"])
    cmd.extend(
        [
            "-device",
            "pcie-root-port,id=rp0,chassis=0,slot=0",
            "-drive",
            f"id=nvme0,file={nvme_disk.resolve()},format=raw,if=none",
            "-device",
            "nvme,drive=nvme0,serial=CURIEZFS0,bus=rp0",
            "-device",
            "pcie-root-port,id=rp1,chassis=1,slot=1",
            "-device",
            "qemu-xhci,id=xhci,bus=rp1",
            "-device",
            "usb-kbd,bus=xhci.0",
            "-device",
            "pcie-root-port,id=rp2,chassis=2,slot=2",
            "-device",
            "virtio-gpu-pci,bus=rp2",
            "-device",
            "pcie-root-port,id=rp3,chassis=3,slot=3",
            "-device",
            "ich9-intel-hda,bus=rp3",
        ]
    )
    if tpm_sock is not None:
        cmd.extend(
            [
                "-chardev",
                f"socket,id=chrtpm,path={tpm_sock}",
                "-tpmdev",
                "emulator,id=tpm0,chardev=chrtpm",
                "-device",
                "tpm-crb,tpmdev=tpm0",
            ]
        )
    return cmd


def parse_qemu_boot_markers(serial_log: str) -> dict:
    markers: dict[str, bool] = {}
    missing: list[str] = []
    for name, pattern in QEMU_BOOT_MARKER_PATTERNS:
        found = re.search(pattern, serial_log, re.IGNORECASE) is not None
        markers[name] = found
        if not found:
            missing.append(name)
    return {"markers": markers, "missing_markers": missing}


def _start_ephemeral_swtpm(tpm_dir: Path) -> tuple[subprocess.Popen, Path]:
    swtpm_bin = shutil.which("swtpm")
    if not swtpm_bin:
        raise FileNotFoundError("swtpm not found on PATH")
    tpm_dir.mkdir(parents=True, exist_ok=True)
    sock = tpm_dir / "swtpm.sock"
    proc = subprocess.Popen(
        [
            swtpm_bin,
            "socket",
            "--tpm2",
            "--tpmstate",
            f"dir={tpm_dir}",
            "--ctrl",
            f"type=unixio,path={sock}",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if sock.exists():
            return proc, sock
        if proc.poll() is not None:
            raise RuntimeError(f"swtpm exited early with code {proc.returncode}")
        time.sleep(0.05)
    proc.terminate()
    proc.wait(timeout=3)
    raise TimeoutError("timed out waiting for swtpm socket")


def probe_qemu_q35_boot(
    kernel_path: Path,
    *,
    qemu_bin: str | None = None,
    timeout: float = 45.0,
    use_swtpm: bool = False,
    use_kvm: bool | None = None,
    popen=subprocess.Popen,
) -> dict:
    if not kernel_path.is_file():
        return {
            "status": "fail",
            "kernel_path": str(kernel_path),
            "error": f"kernel image does not exist: {kernel_path}",
            "markers": {name: False for name, _ in QEMU_BOOT_MARKER_PATTERNS},
            "missing_markers": [name for name, _ in QEMU_BOOT_MARKER_PATTERNS],
        }

    resolved_qemu = qemu_bin or shutil.which("qemu-system-x86_64")
    if not resolved_qemu:
        return {
            "status": "skipped:no-qemu",
            "kernel_path": str(kernel_path),
            "markers": {name: False for name, _ in QEMU_BOOT_MARKER_PATTERNS},
            "missing_markers": [name for name, _ in QEMU_BOOT_MARKER_PATTERNS],
            "note": "qemu-system-x86_64 not on PATH; run inside nix develop for live q35 guest boot",
        }

    kvm_enabled = _kvm_usable() if use_kvm is None else use_kvm
    start = time.monotonic()
    swtpm_proc: subprocess.Popen | None = None
    swtpm_status = "skipped:not-requested"
    serial_text = ""
    timed_out = False
    rc: int | None = None
    cmd: list[str] = []

    with tempfile.TemporaryDirectory(prefix="curie-hw-q35-boot.") as td:
        td_path = Path(td)
        nvme_disk = td_path / "nvme.img"
        with nvme_disk.open("wb") as fh:
            fh.truncate(QEMU_BOOT_DISK_BYTES)

        tpm_sock: Path | None = None
        if use_swtpm:
            try:
                swtpm_proc, tpm_sock = _start_ephemeral_swtpm(td_path / "tpm")
                swtpm_status = "enabled"
            except FileNotFoundError:
                swtpm_status = "skipped:no-swtpm"
            except (OSError, RuntimeError, TimeoutError) as err:
                return {
                    "status": "fail",
                    "kernel_path": str(kernel_path),
                    "swtpm": "fail",
                    "error": f"swtpm startup failed: {err}",
                    "markers": {name: False for name, _ in QEMU_BOOT_MARKER_PATTERNS},
                    "missing_markers": [name for name, _ in QEMU_BOOT_MARKER_PATTERNS],
                }

        cmd = build_qemu_boot_cmd(
            resolved_qemu,
            kernel_path,
            nvme_disk,
            tpm_sock=tpm_sock,
            use_kvm=kvm_enabled,
        )
        serial_file = td_path / "serial.log"
        qemu_proc: subprocess.Popen | None = None
        try:
            with serial_file.open("wb") as log_out:
                qemu_proc = popen(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=log_out,
                    stderr=subprocess.STDOUT,
                )
                deadline = start + timeout
                while qemu_proc.poll() is None:
                    if time.monotonic() >= deadline:
                        timed_out = True
                        break
                    try:
                        chunk = serial_file.read_text(encoding="utf-8", errors="replace")
                        if "MOSS_NVME_GPU_SMOKE_PASS" in chunk:
                            break
                    except OSError:
                        pass
                    time.sleep(0.2)
                if qemu_proc.poll() is None:
                    qemu_proc.terminate()
                    try:
                        qemu_proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        qemu_proc.kill()
                        qemu_proc.wait(timeout=3)
                rc = qemu_proc.returncode
        except OSError as err:
            return {
                "status": "fail",
                "kernel_path": str(kernel_path),
                "qemu_bin": resolved_qemu,
                "error": str(err),
                "markers": {name: False for name, _ in QEMU_BOOT_MARKER_PATTERNS},
                "missing_markers": [name for name, _ in QEMU_BOOT_MARKER_PATTERNS],
            }
        finally:
            if swtpm_proc is not None and swtpm_proc.poll() is None:
                swtpm_proc.terminate()
                try:
                    swtpm_proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    swtpm_proc.kill()
                    swtpm_proc.wait(timeout=3)

        if serial_file.is_file():
            serial_text = serial_file.read_text(encoding="utf-8", errors="replace")

    parsed = parse_qemu_boot_markers(serial_text)
    passed = (not timed_out) and (not parsed["missing_markers"])
    result: dict = {
        "status": "pass" if passed else "fail",
        "kernel_path": str(kernel_path),
        "qemu_bin": resolved_qemu,
        "kvm": kvm_enabled,
        "swtpm": swtpm_status,
        "timed_out": timed_out,
        "rc": rc,
        "duration_s": round(time.monotonic() - start, 2),
        "command": cmd,
        "markers": parsed["markers"],
        "missing_markers": parsed["missing_markers"],
        "note": "headless QEMU q35 guest boot only; does not validate bare-metal Cyrene silicon",
    }
    if not passed:
        result["serial_tail"] = serial_text.splitlines()[-20:]
    return result


def _read_trimmed(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _read_driver_name(dev_dir: Path) -> str | None:
    driver = dev_dir / "driver"
    if not driver.exists() and not driver.is_symlink():
        return None
    try:
        return Path(os.readlink(driver)).name
    except OSError:
        return driver.name


def _normalize_hex4(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = raw.lower().removeprefix("0x")
    if not re.fullmatch(r"[0-9a-f]{1,4}", cleaned):
        return None
    return cleaned.zfill(4)


def _normalize_pci_class(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = raw.lower().removeprefix("0x")
    if not re.fullmatch(r"[0-9a-f]{6}", cleaned):
        return None
    return f"{cleaned[:4]}:{cleaned[4:]}"


def scan_sysfs_inventory(sysfs_root: Path) -> dict[str, list[dict]]:
    if not sysfs_root.is_dir():
        raise FileNotFoundError(f"sysfs directory does not exist: {sysfs_root}")

    pci_devs: list[dict] = []
    pci_dir = sysfs_root / "bus" / "pci" / "devices"
    if pci_dir.is_dir():
        for dev in sorted(pci_dir.iterdir()):
            vendor = _normalize_hex4(_read_trimmed(dev / "vendor"))
            device = _normalize_hex4(_read_trimmed(dev / "device"))
            if not vendor or not device:
                continue
            pci_devs.append(
                {
                    "slot": dev.name,
                    "device_id": f"{vendor}:{device}",
                    "pci_class": _normalize_pci_class(_read_trimmed(dev / "class")),
                    "driver": _read_driver_name(dev),
                }
            )

    usb_devs: list[dict] = []
    usb_dir = sysfs_root / "bus" / "usb" / "devices"
    if usb_dir.is_dir():
        all_usb_entries = sorted(usb_dir.iterdir())
        iface_drivers: dict[str, list[str]] = {}
        for entry in all_usb_entries:
            if ":" not in entry.name:
                continue
            parent_name = entry.name.split(":", 1)[0]
            drv = _read_driver_name(entry)
            if drv:
                iface_drivers.setdefault(parent_name, []).append(drv)
        for dev in all_usb_entries:
            if ":" in dev.name:
                continue
            vendor = _normalize_hex4(_read_trimmed(dev / "idVendor"))
            product = _normalize_hex4(_read_trimmed(dev / "idProduct"))
            if not vendor or not product:
                continue
            drivers = list(dict.fromkeys(iface_drivers.get(dev.name, [])))
            if not drivers:
                dev_drv = _read_driver_name(dev)
                if dev_drv:
                    drivers.append(dev_drv)
            usb_devs.append(
                {
                    "slot": dev.name,
                    "device_id": f"{vendor}:{product}",
                    "driver": drivers[0] if drivers else None,
                    "drivers": drivers,
                }
            )

    acpi_devs: list[dict] = []
    acpi_dir = sysfs_root / "bus" / "acpi" / "devices"
    if acpi_dir.is_dir():
        for dev in sorted(acpi_dir.iterdir()):
            hid = _read_trimmed(dev / "hid") or dev.name.split(":", 1)[0]
            if not hid:
                continue
            acpi_devs.append(
                {
                    "slot": dev.name,
                    "device_id": hid.upper(),
                    "driver": _read_driver_name(dev) or _read_driver_name(dev / "physical_node"),
                }
            )

    return {"pcie": pci_devs, "usb": usb_devs, "acpi": acpi_devs}


def compare_sysfs(
    sysfs_root: Path,
    matrix: Sequence[HardwareEntry] = CYRENE_HARDWARE_MATRIX,
) -> dict:
    inventory = scan_sysfs_inventory(sysfs_root)
    results: list[dict] = []
    counts = {"pass": 0, "fail": 0}
    gaps: list[dict] = []

    for entry in matrix:
        target_id = entry.device_id.lower()
        if entry.bus == "pcie":
            matches = [d for d in inventory["pcie"] if d["device_id"] == target_id]
        elif entry.bus == "pcie-class":
            matches = [d for d in inventory["pcie"] if d["pci_class"] == target_id]
        elif entry.bus == "usb":
            matches = [d for d in inventory["usb"] if d["device_id"] == target_id]
        elif entry.bus == "acpi":
            matches = [d for d in inventory["acpi"] if d["device_id"].lower() == target_id]
        else:
            matches = []

        unbound = [m["slot"] for m in matches if not m.get("driver")]
        drivers = sorted({d for m in matches for d in (m.get("drivers") or ([m["driver"]] if m.get("driver") else []))})
        if len(matches) < entry.expected_instances:
            status = "fail"
            reason = f"found {len(matches)}/{entry.expected_instances} matching sysfs devices"
        elif unbound:
            status = "fail"
            reason = f"unbound driver on sysfs device(s): {', '.join(unbound)}"
        else:
            status = "pass"
            reason = ""

        counts[status] += 1
        item: dict = {
            "id": entry.id,
            "milestone": entry.milestone,
            "bus": entry.bus,
            "device_id": entry.device_id,
            "expected_instances": entry.expected_instances,
            "matched_instances": len(matches),
            "matched_slots": [m["slot"] for m in matches],
            "drivers": drivers,
            "status": status,
        }
        if unbound:
            item["unbound_slots"] = unbound
        if reason:
            item["reason"] = reason
            gaps.append(
                {
                    "id": entry.id,
                    "device_id": entry.device_id,
                    "status": status,
                    "reason": reason,
                }
            )
        results.append(item)

    return {
        "verdict": "pass" if counts["fail"] == 0 else "fail",
        "sysfs_root": str(sysfs_root),
        "counts": counts,
        "total": len(results),
        "scanned": {bus: len(items) for bus, items in inventory.items()},
        "devices": results,
        "gaps": gaps,
    }


def build_report(
    *,
    matrix_result: dict | None,
    qemu_result: dict | None,
    qemu_boot_result: dict | None = None,
    sysfs_result: dict | None = None,
    strict_gaps: bool,
) -> dict:
    tiers = {
        "static_source_matrix": matrix_result["verdict"] if matrix_result else "skipped:not-requested",
        "emulated_qemu_q35": qemu_result["status"] if qemu_result else "skipped:not-requested",
        "emulated_qemu_q35_boot": qemu_boot_result["status"] if qemu_boot_result else "skipped:not-requested",
        "bare_metal_cyrene": sysfs_result["verdict"] if sysfs_result else "unverified",
    }

    has_fail = (
        (matrix_result is not None and matrix_result["verdict"] == "fail")
        or (qemu_result is not None and qemu_result["status"] == "fail")
        or (qemu_boot_result is not None and qemu_boot_result["status"] == "fail")
        or (sysfs_result is not None and sysfs_result["verdict"] == "fail")
    )
    has_incomplete = (
        (matrix_result is None and sysfs_result is None and qemu_boot_result is None)
        or (qemu_result is not None and qemu_result["status"].startswith("skipped:"))
        or (qemu_boot_result is not None and qemu_boot_result["status"].startswith("skipped:"))
    )
    if has_fail:
        overall_verdict = "fail"
    elif has_incomplete:
        overall_verdict = "incomplete"
    else:
        overall_verdict = "pass"

    primary_counts = (
        matrix_result["counts"]
        if matrix_result is not None
        else (
            {"pass": sysfs_result["counts"]["pass"], "expected_gap": 0, "fail": sysfs_result["counts"]["fail"]}
            if sysfs_result is not None
            else {"pass": 0, "expected_gap": 0, "fail": 0}
        )
    )
    primary_total = (
        matrix_result["total"]
        if matrix_result is not None
        else (sysfs_result["total"] if sysfs_result is not None else len(CYRENE_HARDWARE_MATRIX))
    )

    report: dict = {
        "schema": SCHEMA,
        "strict_gaps": strict_gaps,
        "tiers": tiers,
        "overall": {
            "verdict": overall_verdict,
            "counts": primary_counts,
            "total": primary_total,
        },
        "gaps": matrix_result["gaps"] if matrix_result is not None else (sysfs_result["gaps"] if sysfs_result is not None else []),
        "devices": matrix_result["devices"] if matrix_result is not None else [],
    }
    if matrix_result is not None:
        report["moss_kernel_path"] = matrix_result["moss_kernel_path"]
    if qemu_result is not None:
        report["qemu_q35_probe"] = qemu_result
    if qemu_boot_result is not None:
        report["qemu_q35_boot"] = qemu_boot_result
    if sysfs_result is not None:
        report["sysfs_inventory"] = sysfs_result
    return report


def exit_code_for_verdict(verdict: str) -> int:
    if verdict == "pass":
        return EXIT_PASS
    if verdict == "fail":
        return EXIT_FAIL
    return EXIT_INCOMPLETE


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="curie-cyrene-hw-oracle",
        description=__doc__.splitlines()[0],
    )
    ap.add_argument(
        "--check-matrix",
        action="store_true",
        help="Verify pinned Cyrene VID:PID, ACPI ID, and quirk coverage against --moss-kernel.",
    )
    ap.add_argument(
        "--moss-kernel",
        default=os.environ.get("CURIE_MOSS_KERNEL_DIR"),
        help="Path to moss-kernel source tree (or CURIE_MOSS_KERNEL_DIR).",
    )
    ap.add_argument(
        "--qemu-topology-check",
        action="store_true",
        help="Probe local qemu-system-x86_64 -M q35 for modeled Cyrene device types.",
    )
    ap.add_argument(
        "--qemu-boot-kernel",
        default=None,
        help="Boot a Moss x86_64 kernel image under headless QEMU q35 and verify serial boot markers.",
    )
    ap.add_argument(
        "--qemu-boot-timeout",
        type=float,
        default=45.0,
        help="Timeout in seconds for --qemu-boot-kernel (default: 45).",
    )
    ap.add_argument(
        "--qemu-boot-swtpm",
        action="store_true",
        help="Attach an ephemeral swtpm CRB device during --qemu-boot-kernel if swtpm is available.",
    )
    ap.add_argument(
        "--compare-sysfs",
        default=None,
        help="Compare Cyrene matrix against a sysfs root (e.g. /sys) for bare-metal inventory and driver binding.",
    )
    ap.add_argument(
        "--emit-json",
        default=None,
        help="Write the structured cyrene-hw-oracle.json report to this path.",
    )
    ap.add_argument(
        "--strict-gaps",
        action="store_true",
        help="Treat expected source gaps (e.g. 1002:13c0) as failures.",
    )
    ap.add_argument(
        "--list",
        action="store_true",
        help="Print the pinned Cyrene hardware matrix as JSON and exit 0.",
    )
    ap.add_argument(
        "--quiet",
        action="store_true",
        help="Suppress human-readable summary output on stdout.",
    )
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.list:
        payload = {
            "schema": SCHEMA,
            "total": len(CYRENE_HARDWARE_MATRIX),
            "devices": [
                {
                    "id": e.id,
                    "milestone": e.milestone,
                    "bus": e.bus,
                    "device_id": e.device_id,
                    "name": e.name,
                    "source_files": list(e.source_files),
                    "required_quirks": list(e.required_quirks),
                    "expected_instances": e.expected_instances,
                    "required_in_source": e.required_in_source,
                    "expected_gap": e.expected_gap,
                    "gap_reason": e.gap_reason,
                    "qemu_model": e.qemu_model,
                }
                for e in CYRENE_HARDWARE_MATRIX
            ],
        }
        print(json.dumps(payload, indent=2))
        return EXIT_PASS

    if (
        not args.check_matrix
        and not args.qemu_topology_check
        and not args.qemu_boot_kernel
        and not args.compare_sysfs
    ):
        print(
            "ERROR: specify --check-matrix, --qemu-topology-check, --qemu-boot-kernel, --compare-sysfs, or --list",
            file=sys.stderr,
        )
        return EXIT_FAIL

    matrix_result: dict | None = None
    if args.check_matrix:
        if not args.moss_kernel:
            print("ERROR: --check-matrix requires --moss-kernel PATH (or CURIE_MOSS_KERNEL_DIR)", file=sys.stderr)
            return EXIT_FAIL
        try:
            matrix_result = check_matrix(Path(args.moss_kernel), strict_gaps=args.strict_gaps)
        except FileNotFoundError as err:
            print(f"ERROR: {err}", file=sys.stderr)
            return EXIT_FAIL

    qemu_result: dict | None = None
    if args.qemu_topology_check:
        qemu_result = probe_qemu_q35_topology()

    qemu_boot_result: dict | None = None
    if args.qemu_boot_kernel:
        qemu_boot_result = probe_qemu_q35_boot(
            Path(args.qemu_boot_kernel),
            timeout=args.qemu_boot_timeout,
            use_swtpm=args.qemu_boot_swtpm,
        )

    sysfs_result: dict | None = None
    if args.compare_sysfs:
        try:
            sysfs_result = compare_sysfs(Path(args.compare_sysfs))
        except FileNotFoundError as err:
            print(f"ERROR: {err}", file=sys.stderr)
            return EXIT_FAIL

    report = build_report(
        matrix_result=matrix_result,
        qemu_result=qemu_result,
        qemu_boot_result=qemu_boot_result,
        sysfs_result=sysfs_result,
        strict_gaps=args.strict_gaps,
    )
    rendered = json.dumps(report, indent=2) + "\n"
    if args.emit_json:
        out_path = Path(args.emit_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")

    if not args.quiet:
        c = report["overall"]["counts"]
        print(
            f"curie-cyrene-hw-oracle: verdict={report['overall']['verdict']} "
            f"pass={c['pass']} expected_gap={c['expected_gap']} fail={c['fail']} "
            f"total={report['overall']['total']} "
            f"qemu={report['tiers']['emulated_qemu_q35']} "
            f"qemu_boot={report['tiers']['emulated_qemu_q35_boot']} "
            f"bare_metal={report['tiers']['bare_metal_cyrene']}"
        )

    return exit_code_for_verdict(report["overall"]["verdict"])


if __name__ == "__main__":
    raise SystemExit(main())
