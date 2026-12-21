#!/usr/bin/env python3
"""Read-only Cyrene Stage 1 readiness preflight (`.#cyrene-stage1-preflight`).

Inspired by `edera-dev/edera-check` (Apache-2.0). Tracks `DAB-215`, `DAB-457`,
and `DAB-632`.

Strictly read-only: never modifies `/boot`, `/var/lib/sbctl`, UEFI NVRAM,
block devices, or kernel sysctls. Checks:
  - `cyrene_use_sprout_default` (must stay `false` until explicit switchover)
  - `kvm_amd_svm` (`/dev/kvm` API v12 + `svm` flag)
  - `iommu_amd_vi` (`/sys/class/iommu` presence)
  - `cpu_mitigations_and_features` (Zen 5 / security CPU flags + sysctl values)
  - `storage_nvme_inventory` (read-only `/sys/block/nvme*` enumeration)
  - `pcie_hardware_ids` (read-only Cyrene PCIe VID:PID matching)
  - `tpm2_presence` (read-only `stat` of `/dev/tpmrm0` / `/dev/tpm0`)
  - `secure_boot_state` (read-only `SecureBoot-*` efivar inspection)
  - `zswap_state` (read-only `/sys/module/zswap/parameters/*`)
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import struct
import sys
from typing import Any, Sequence

SCHEMA = "cyrene-stage1-preflight/v1"
EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCOMPLETE = 2

KVM_GET_API_VERSION = 0xAE00
KVM_API_VERSION = 12

CYRENE_PCI_IDS: dict[str, str] = {
    "1022:43f4": "AMD Promontory21 PCIe switch upstream",
    "1022:43f5": "AMD Promontory21 PCIe switch downstream",
    "1b21:2421": "ASMedia ASM4242 USB4/PCIe upstream",
    "1b21:2423": "ASMedia ASM4242 USB4/PCIe downstream",
    "10ec:8126": "Realtek RTL8126 5GbE NIC",
    "10de:2684": "NVIDIA GeForce RTX 4090 (AD102)",
    "1002:13c0": "AMD Radeon Graphics (Granite Ridge iGPU)",
    "1022:43fd": "AMD Promontory21 xHCI",
    "1b21:2426": "ASMedia ASM4242 xHCI",
    "1022:15b6": "AMD Zen 5 xHCI #0",
    "1022:15b7": "AMD Zen 5 xHCI #1",
    "1022:15b8": "AMD Zen 5 xHCI #2",
}


def _read_first(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
        return text.splitlines()[0] if text else None
    except OSError:
        return None


def _read_cpu_flags(cpuinfo: Path = Path("/proc/cpuinfo")) -> set[str]:
    try:
        for line in cpuinfo.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("flags"):
                return set(line.split(":", 1)[-1].split())
    except OSError:
        pass
    return set()


def check_use_sprout_default(raw: str | None) -> dict[str, Any]:
    if raw is None or raw == "":
        return {"check": "cyrene_use_sprout_default", "status": "skipped:not-provided", "detail": "useSprout default not passed"}
    if raw.lower() == "false":
        return {"check": "cyrene_use_sprout_default", "status": "pass", "detail": "cyrene.boot.useSprout == false"}
    return {
        "check": "cyrene_use_sprout_default",
        "status": "fail",
        "detail": f"cyrene.boot.useSprout must stay false during Stage 1 preflight (got {raw!r})",
    }


def check_kvm_svm(kvm_path: str = "/dev/kvm", cpuinfo: Path = Path("/proc/cpuinfo")) -> dict[str, Any]:
    flags = _read_cpu_flags(cpuinfo)
    has_svm = "svm" in flags
    kvm_ok = False
    try:
        fd = os.open(kvm_path, os.O_RDWR | os.O_CLOEXEC)
    except OSError:
        kvm_ok = False
    else:
        try:
            kvm_ok = fcntl.ioctl(fd, KVM_GET_API_VERSION) == KVM_API_VERSION
        except OSError:
            kvm_ok = False
        finally:
            os.close(fd)
    if kvm_ok and has_svm:
        return {"check": "kvm_amd_svm", "status": "pass", "detail": "KVM API v12 + AMD SVM present"}
    if not kvm_ok:
        return {"check": "kvm_amd_svm", "status": "skipped:no-kvm", "detail": f"/dev/kvm unavailable (svm={has_svm})"}
    return {"check": "kvm_amd_svm", "status": "skipped:no-svm-flag", "detail": "KVM available without AMD SVM flag"}


def check_iommu(sys_iommu: Path = Path("/sys/class/iommu")) -> dict[str, Any]:
    if not sys_iommu.is_dir():
        return {"check": "iommu_amd_vi", "status": "skipped:no-iommu-sysfs", "detail": f"{sys_iommu} absent"}
    entries = sorted(p.name for p in sys_iommu.iterdir())
    if entries:
        return {"check": "iommu_amd_vi", "status": "pass", "detail": f"iommu instances={entries}"}
    return {"check": "iommu_amd_vi", "status": "skipped:no-iommu-entries", "detail": "no active IOMMU groups visible"}


def check_cpu_mitigations(cpuinfo: Path = Path("/proc/cpuinfo")) -> dict[str, Any]:
    flags = _read_cpu_flags(cpuinfo)
    interesting = ("avx512f", "aes", "pclmulqdq", "pku", "ospke", "shstk", "ibt")
    present = {f: (f in flags) for f in interesting}
    sysctls = {
        "kptr_restrict": _read_first(Path("/proc/sys/kernel/kptr_restrict")),
        "unprivileged_bpf_disabled": _read_first(Path("/proc/sys/kernel/unprivileged_bpf_disabled")),
        "randomize_va_space": _read_first(Path("/proc/sys/kernel/randomize_va_space")),
    }
    return {
        "check": "cpu_mitigations_and_features",
        "status": "pass" if bool(flags) else "skipped:no-cpuinfo",
        "detail": f"flags={present} sysctls={sysctls}",
        "data": {"flags": present, "sysctls": sysctls},
    }


def check_nvme_inventory(sys_block: Path = Path("/sys/block")) -> dict[str, Any]:
    if not sys_block.is_dir():
        return {"check": "storage_nvme_inventory", "status": "skipped:no-sys-block", "data": {"devices": []}}
    devices: list[dict[str, Any]] = []
    for entry in sorted(sys_block.glob("nvme*")):
        if "p" in entry.name.removeprefix("nvme"):
            continue
        size_raw = _read_first(entry / "size")
        size_sectors = int(size_raw) if (size_raw and size_raw.isdigit()) else None
        model = _read_first(entry / "device" / "model")
        devices.append({"name": entry.name, "model": model, "size_sectors": size_sectors})
    if devices:
        return {
            "check": "storage_nvme_inventory",
            "status": "pass",
            "detail": f"found {len(devices)} NVMe namespace(s)",
            "data": {"devices": devices},
        }
    return {
        "check": "storage_nvme_inventory",
        "status": "skipped:no-nvme-visible",
        "detail": "no /sys/block/nvme* devices visible",
        "data": {"devices": []},
    }


def match_cyrene_pci_ids(observed_ids: set[str]) -> dict[str, list[str]]:
    matched = sorted(pid for pid in CYRENE_PCI_IDS if pid in observed_ids)
    missing = sorted(pid for pid in CYRENE_PCI_IDS if pid not in observed_ids)
    return {"matched": matched, "missing": missing}


def check_pcie_ids(sys_pci: Path = Path("/sys/bus/pci/devices")) -> dict[str, Any]:
    if not sys_pci.is_dir():
        return {"check": "pcie_hardware_ids", "status": "skipped:no-pci-sysfs", "data": {"matched": [], "missing": sorted(CYRENE_PCI_IDS)}}
    observed: set[str] = set()
    for dev in sys_pci.iterdir():
        ven = _read_first(dev / "vendor")
        did = _read_first(dev / "device")
        if ven and did and ven.startswith("0x") and did.startswith("0x"):
            observed.add(f"{ven[2:].lower()}:{did[2:].lower()}")
    summary = match_cyrene_pci_ids(observed)
    status = "pass" if summary["matched"] else "skipped:no-cyrene-pci-ids"
    return {
        "check": "pcie_hardware_ids",
        "status": status,
        "detail": f"matched {len(summary['matched'])}/{len(CYRENE_PCI_IDS)} Cyrene PCIe IDs",
        "data": summary,
    }


def check_tpm2() -> dict[str, Any]:
    for node in ("/dev/tpmrm0", "/dev/tpm0"):
        if Path(node).exists():
            return {"check": "tpm2_presence", "status": "pass", "detail": f"present: {node} (stat-only)"}
    return {"check": "tpm2_presence", "status": "skipped:no-tpm2-node", "detail": "no /dev/tpmrm0 or /dev/tpm0 node"}


def check_secure_boot(efivars: Path = Path("/sys/firmware/efi/efivars")) -> dict[str, Any]:
    if not efivars.is_dir():
        return {"check": "secure_boot_state", "status": "skipped:no-efivars", "detail": f"{efivars} absent"}
    matches = sorted(efivars.glob("SecureBoot-*"))
    if not matches:
        return {"check": "secure_boot_state", "status": "skipped:no-secureboot-var", "detail": "SecureBoot efivar absent"}
    try:
        raw = matches[0].read_bytes()
        if len(raw) >= 5:
            enabled = struct.unpack("<B", raw[4:5])[0] == 1
            return {
                "check": "secure_boot_state",
                "status": "pass",
                "detail": f"SecureBoot={'enabled' if enabled else 'disabled'} (read-only)",
                "data": {"enabled": enabled},
            }
    except OSError as err:
        return {"check": "secure_boot_state", "status": "skipped:efivar-unreadable", "detail": str(err)}
    return {"check": "secure_boot_state", "status": "skipped:efivar-short", "detail": "unexpected SecureBoot efivar length"}


def check_zswap() -> dict[str, Any]:
    base = Path("/sys/module/zswap/parameters")
    if not base.is_dir():
        return {"check": "zswap_state", "status": "skipped:no-zswap-sysfs", "detail": "zswap sysfs absent"}
    data = {
        "enabled": _read_first(base / "enabled"),
        "compressor": _read_first(base / "compressor"),
        "max_pool_percent": _read_first(base / "max_pool_percent"),
    }
    return {"check": "zswap_state", "status": "pass", "detail": f"zswap={data}", "data": data}


def build_report(use_sprout_default: str | None) -> tuple[dict[str, Any], int]:
    checks = [
        check_use_sprout_default(use_sprout_default),
        check_kvm_svm(),
        check_iommu(),
        check_cpu_mitigations(),
        check_nvme_inventory(),
        check_pcie_ids(),
        check_tpm2(),
        check_secure_boot(),
        check_zswap(),
    ]
    counts = {"pass": 0, "fail": 0, "skipped": 0}
    for item in checks:
        counts[item["status"].split(":", 1)[0]] += 1
    if counts["fail"] > 0:
        verdict, rc = "fail", EXIT_FAIL
    elif counts["skipped"] > 0:
        verdict, rc = "incomplete", EXIT_INCOMPLETE
    else:
        verdict, rc = "pass", EXIT_PASS
    return {
        "schema": SCHEMA,
        "read_only": True,
        "telemetry_source": "host",
        "checks": checks,
        "overall": {"verdict": verdict, "exit_code": rc, "counts": counts, "total": len(checks)},
    }, rc


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="cyrene-stage1-preflight", description=__doc__.splitlines()[0])
    ap.add_argument("--use-sprout-default", default=os.environ.get("CYRENE_USE_SPROUT_DEFAULT"))
    ap.add_argument("--json-out", "--out", dest="json_out", default=None)
    ap.add_argument("--quiet", action="store_true")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    report, rc = build_report(args.use_sprout_default)
    rendered = json.dumps(report, indent=2) + "\n"
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    if not (args.quiet and args.json_out):
        print(rendered, end="")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
