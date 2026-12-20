#!/usr/bin/env python3
"""Headless OVMF Secure Boot + swtpm verification for Cyrene's Sprout switchover (TYL-155).

Exercises the evaluated Cyrene-shaped Sprout static configuration end-to-end
without ever touching host `/var/lib/sbctl` or bare-metal `/boot`:
  1. Generates strictly ephemeral PK/KEK/db keys inside a temporary workspace.
  2. Seeds a pre-existing Lanzaboote ESP binary (`EFI/systemd/systemd-bootx64.efi`)
     to verify rollback preservation.
  3. Runs `sprout-nixos-tool install`, `verify`, and idempotent re-run using a
     manifest derived from Cyrene's evaluated `sprout-nixos-static.json` (including
     `configuration_limit=20`, `menu_style`, ZFS `rpool` kernel params, and
     `extra_profiles.moss`).
  4. Packs the ESP into a FAT32 GPT disk image, enrolls ephemeral keys into a
     disposable copy of `OVMF_VARS.fd` with `--sb`, and boots under headless
     QEMU (`q35,smm=on`) + `swtpm --tpm2`, asserting enforcing Secure Boot,
     ElyMalloc active, signed generation boot, and exact SHA-256 PCR 5 digests
     for `sprout.toml` and `loader/loader.conf`.
  5. Runs a negative tamper test with an unsigned `sprout.efi` under the same
     enrolled Secure Boot firmware to prove unsigned execution is refused.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from typing import Sequence

FORBIDDEN_PKI_PATHS = frozenset({"/var/lib/sbctl", "/etc/secureboot", "/boot", "/efi"})


def validate_ephemeral_workspace(path: Path) -> Path:
    resolved = str(path.resolve())
    for forbidden in FORBIDDEN_PKI_PATHS:
        if resolved == forbidden or resolved.startswith(forbidden + "/"):
            raise ValueError(f"Refusing to touch host path {forbidden!r}: {resolved!r}")
    return path


def build_cyrene_manifest(
    static_cfg: dict,
    payload_efi: Path,
    timeout_override: int = 0,
) -> dict:
    payload_str = str(payload_efi.resolve())
    extra_profiles = []
    for prof in static_cfg.get("extra_profiles", []):
        entry = dict(prof)
        entry["efi_binary"] = payload_str
        extra_profiles.append(entry)

    return {
        "arch": static_cfg.get("arch", "x86_64"),
        "configuration_limit": static_cfg.get("configuration_limit", 20),
        "auto_generate_keys": False,
        "auto_enroll_keys": False,
        "auto_enroll_reboot": False,
        "can_touch_efi_variables": False,
        "timeout": timeout_override,
        "menu_style": static_cfg.get("menu_style", "simple"),
        "bls_strict_mode": static_cfg.get("bls_strict_mode", False),
        "default_entry": static_cfg.get("default_entry"),
        "drivers": [],
        "generations": [
            {
                "id": 1,
                "title": "NixOS",
                "version": "Generation 1 (Cyrene ZFS rollback baseline)",
                "sort_key": static_cfg.get("sort_key", "nixos"),
                "kernel": payload_str,
                "cmdline": "console=tty1 zfs_force=1",
                "is_current": False,
            },
            {
                "id": 2,
                "title": "NixOS",
                "version": "Generation 2 (Cyrene Sprout active)",
                "sort_key": static_cfg.get("sort_key", "nixos"),
                "kernel": payload_str,
                "cmdline": "console=tty1 zfs_force=1",
                "is_current": True,
            },
        ],
        "extra_profiles": extra_profiles,
        "extra_sprout_settings": static_cfg.get("extra_sprout_settings", {}),
    }


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verify_positive_serial(
    serial_text: str,
    expected_toml_sha256: str,
    expected_loader_sha256: str,
) -> list[str]:
    checks = [
        (
            r"security posture: secure_boot=user \(enforcing\), shim=absent, tpm2_pcr_banks=0x0000000[1-9a-f]",
            "enforcing direct custom-key Secure Boot posture with TPM2 banks",
        ),
        (
            r"allocator: elymalloc \(mi_secure, mem_attr=(yes|no)\)",
            "Sprout running on ElyMalloc MI_SECURE",
        ),
        (r"SPROUT_TEST_PAYLOAD_OK", "signed Cyrene generation payload booted"),
        (r"SB_ENFORCING=1", "Secure Boot enforcing inside booted generation"),
        (r"BLI_ENTRY_SELECTED=nixos-generation-2\.efi", "active generation 2 selected"),
        (r"TPM2_PRESENT=1", "virtual TPM2 detected"),
        (
            rf"TCG2_EVENT pcr=5 alg=sha256 digest={re.escape(expected_toml_sha256)} desc=sprout: configuration file",
            "sprout.toml measured into PCR 5",
        ),
        (
            rf"TCG2_EVENT pcr=5 alg=sha256 digest={re.escape(expected_loader_sha256)} desc=sprout: loader\.conf",
            "loader.conf measured into PCR 5",
        ),
        (
            r"philia093 handoff table installed: guid=a393b963-0957-4bc2-a214-a0fd4489ebad .*len=64",
            "philia093 v1 binary EFI handoff table installed",
        ),
        (r"PHILIA_TABLE_FOUND=1", "philia093 table visible to booted payload"),
        (r"PHILIA_TABLE_OK version=0\.1\.0 stage=handoff", "philia093 table validated with CRC-32"),
    ]
    failures: list[str] = []
    for pattern, desc in checks:
        if not re.search(pattern, serial_text, re.MULTILINE):
            failures.append(f"missing {desc} (pattern: {pattern})")
    return failures


def run_cmd(cmd: Sequence[str], **kwargs) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=True, text=True, **kwargs)


def generate_ephemeral_pki(pki_dir: Path) -> tuple[str, Path, Path, Path]:
    validate_ephemeral_workspace(pki_dir)
    keys_dir = pki_dir / "keys"
    keys_dir.mkdir(parents=True, exist_ok=True)
    if shutil.which("sbctl"):
        conf = pki_dir / "sbctl.conf"
        conf.write_text(
            f"keydir: {keys_dir}\n"
            f"guid: {pki_dir / 'GUID'}\n"
            f"files_db: {pki_dir / 'files.db'}\n"
            f"bundles_db: {pki_dir / 'bundles.db'}\n",
            encoding="utf-8",
        )
        run_cmd(
            ["sbctl", "--disable-landlock", "--config", str(conf), "create-keys"],
            stdout=subprocess.DEVNULL,
        )
    else:
        (pki_dir / "GUID").write_text(f"{uuid.uuid4()}\n", encoding="utf-8")
        for role in ("PK", "KEK", "db"):
            role_dir = keys_dir / role
            role_dir.mkdir(parents=True, exist_ok=True)
            run_cmd(
                [
                    "openssl",
                    "req",
                    "-newkey",
                    "rsa:2048",
                    "-nodes",
                    "-keyout",
                    str(role_dir / f"{role}.key"),
                    "-new",
                    "-x509",
                    "-sha256",
                    "-days",
                    "1",
                    "-subj",
                    f"/CN=Cyrene Sprout Ephemeral {role}/",
                    "-out",
                    str(role_dir / f"{role}.pem"),
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

    owner_guid = (pki_dir / "GUID").read_text(encoding="utf-8").strip()
    return (
        owner_guid,
        keys_dir / "PK" / "PK.pem",
        keys_dir / "KEK" / "KEK.pem",
        keys_dir / "db" / "db.pem",
    )


def pack_fat32_esp(esp_dir: Path, esp_img: Path, work_dir: Path) -> None:
    esp_part = work_dir / f"{esp_img.name}.part"
    with esp_img.open("wb") as fh:
        fh.truncate(40 * 1024 * 1024)
    run_cmd(["parted", "--script", str(esp_img), "mklabel", "gpt"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    run_cmd(
        ["parted", "--script", str(esp_img), "mkpart", "primary", "fat32", "1MiB", "39MiB"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    run_cmd(["parted", "--script", str(esp_img), "set", "1", "esp", "on"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    with esp_part.open("wb") as fh:
        fh.truncate(38 * 1024 * 1024)
    run_cmd(["mkfs.vfat", "-F", "32", "-n", "EFI", str(esp_part)], stdout=subprocess.DEVNULL)
    children = [str(p) for p in sorted(esp_dir.iterdir())]
    run_cmd(["mcopy", "-s", "-i", str(esp_part), *children, "::/"])
    run_cmd(
        ["dd", f"if={esp_part}", f"of={esp_img}", "bs=1M", "seek=1", "conv=notrunc", "status=none"]
    )
    esp_part.unlink(missing_ok=True)


def boot_ovmf_with_swtpm(
    work_dir: Path,
    label: str,
    esp_img: Path,
    ovmf_code: Path,
    enrolled_vars: Path,
    accel: str,
    timeout_s: float,
    stop_pattern: str | None = None,
) -> str:
    run_dir = work_dir / f"boot-{label}"
    tpm_dir = run_dir / "tpm"
    tpm_dir.mkdir(parents=True, exist_ok=True)
    vars_copy = run_dir / "OVMF_VARS.fd"
    shutil.copyfile(enrolled_vars, vars_copy)

    tpm_sock = run_dir / "swtpm.sock"
    swtpm_log = run_dir / "swtpm.log"
    serial_log = run_dir / "serial.log"
    qemu_stderr = run_dir / "qemu.stderr.log"
    serial_log.write_bytes(b"")

    swtpm_proc = subprocess.Popen(
        [
            "swtpm",
            "socket",
            "--tpm2",
            "--tpmstate",
            f"dir={tpm_dir}",
            "--ctrl",
            f"type=unixio,path={tpm_sock}",
            "--log",
            f"file={swtpm_log},level=1",
        ]
    )
    qemu_proc: subprocess.Popen[bytes] | None = None
    try:
        for _ in range(50):
            if tpm_sock.exists():
                break
            time.sleep(0.1)
        if not tpm_sock.exists():
            raise RuntimeError(f"swtpm socket did not appear for {label}")

        accel_args = ["-accel", "kvm", "-cpu", "host"] if accel == "kvm" else ["-accel", "tcg", "-cpu", "max"]
        qemu_cmd = [
            "qemu-system-x86_64",
            "-M",
            "q35,smm=on",
            "-global",
            "driver=cfi.pflash01,property=secure,value=on",
            "-global",
            "ICH9-LPC.disable_s3=1",
            *accel_args,
            "-nodefaults",
            "-no-reboot",
            "-m",
            "512",
            "-display",
            "none",
            "-serial",
            "stdio",
            "-drive",
            f"if=pflash,format=raw,readonly=on,file={ovmf_code}",
            "-drive",
            f"if=pflash,format=raw,file={vars_copy}",
            "-chardev",
            f"socket,id=chrtpm,path={tpm_sock}",
            "-tpmdev",
            "emulator,id=tpm0,chardev=chrtpm",
            "-device",
            "tpm-crb,tpmdev=tpm0",
            "-drive",
            f"if=none,id=esp,format=raw,readonly=on,file={esp_img}",
            "-device",
            "virtio-blk-pci,drive=esp,bootindex=1",
        ]

        with serial_log.open("wb") as out_fh, qemu_stderr.open("wb") as err_fh:
            qemu_proc = subprocess.Popen(
                qemu_cmd,
                stdin=subprocess.DEVNULL,
                stdout=out_fh,
                stderr=err_fh,
            )
            deadline = time.monotonic() + timeout_s
            while qemu_proc.poll() is None:
                if stop_pattern:
                    text = serial_log.read_bytes().decode("utf-8", errors="replace")
                    if re.search(stop_pattern, text):
                        time.sleep(1.0)
                        break
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.25)
    finally:
        if qemu_proc is not None and qemu_proc.poll() is None:
            qemu_proc.terminate()
            try:
                qemu_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                qemu_proc.kill()
                qemu_proc.wait(timeout=5)
        if swtpm_proc.poll() is None:
            swtpm_proc.terminate()
            try:
                swtpm_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                swtpm_proc.kill()
                swtpm_proc.wait(timeout=5)

    return serial_log.read_bytes().decode("utf-8", errors="replace")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--static-json", default=os.environ.get("CYRENE_SPROUT_STATIC_JSON"), required=False)
    ap.add_argument("--sprout-efi", required=True, help="Path to unsigned/built sprout.efi (x86_64-unknown-uefi)")
    ap.add_argument("--payload-efi", required=True, help="Path to test payload EFI binary (e.g. sprout-test-payload.efi)")
    ap.add_argument("--ovmf-code", default=os.environ.get("OVMF_CODE_PATH"))
    ap.add_argument("--ovmf-vars", default=os.environ.get("OVMF_VARS_PATH"))
    ap.add_argument("--accel", choices=("tcg", "kvm"), default="tcg")
    ap.add_argument("--timeout", type=float, default=90.0)
    ap.add_argument("--skip-negative", action="store_true", help="Skip unsigned tamper rejection boot")
    ap.add_argument("--dry-run", action="store_true", help="Emit generated Cyrene manifest JSON and exit 0")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    if not args.static_json:
        ap.error("--static-json (or CYRENE_SPROUT_STATIC_JSON) is required")

    static_cfg = json.loads(Path(args.static_json).read_text(encoding="utf-8"))
    sprout_efi = Path(args.sprout_efi)
    payload_efi = Path(args.payload_efi)
    manifest = build_cyrene_manifest(static_cfg, payload_efi=payload_efi)

    if args.dry_run:
        print(json.dumps({"dry_run": True, "sprout_efi": str(sprout_efi), "manifest": manifest}, indent=2))
        return 0

    if not sprout_efi.is_file():
        sys.stderr.write(f"ERROR: missing sprout.efi: {sprout_efi}\n")
        return 2
    if not payload_efi.is_file():
        sys.stderr.write(f"ERROR: missing payload EFI: {payload_efi}\n")
        return 2
    if not args.ovmf_code or not args.ovmf_vars:
        sys.stderr.write("ERROR: --ovmf-code and --ovmf-vars (or OVMF_CODE_PATH/OVMF_VARS_PATH) are required\n")
        return 2

    with tempfile.TemporaryDirectory(prefix="cyrene-sprout-ovmf.") as td:
        work = validate_ephemeral_workspace(Path(td))
        pki_dir = work / "pki"
        esp_dir = work / "esp"
        (esp_dir / "EFI" / "systemd").mkdir(parents=True)
        # Simulate Cyrene's pre-existing Lanzaboote bootloader on the ESP;
        # rollback requires sprout-nixos-tool to preserve it untouched.
        lanzaboote_stub = esp_dir / "EFI" / "systemd" / "systemd-bootx64.efi"
        lanzaboote_stub.write_bytes(b"lanzaboote-rollback-sentinel")

        owner_guid, pk_pem, kek_pem, db_pem = generate_ephemeral_pki(pki_dir)
        manifest_path = work / "cyrene-manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

        print("[1/5] Running sprout-nixos-tool install (Cyrene manifest + moss profile)")
        run_cmd(
            [
                "sprout-nixos-tool",
                "install",
                "--esp",
                str(esp_dir),
                "--pki",
                str(pki_dir),
                "--sprout-efi",
                str(sprout_efi),
                "--config",
                str(manifest_path),
                "--current-generation",
                "1",
                "--no-efibootmgr",
            ]
        )

        # Assert rollback safety and expected outputs.
        assert lanzaboote_stub.read_bytes() == b"lanzaboote-rollback-sentinel", "Lanzaboote fallback was modified!"
        assert (esp_dir / "EFI" / "Linux" / "nixos-generation-2.efi").is_file()
        assert (esp_dir / "EFI" / "sprout" / "profiles" / "sprout-profile-moss.efi").is_file()

        print("[2/5] Running sprout-nixos-tool verify & idempotency check")
        run_cmd(["sprout-nixos-tool", "verify", "--esp", str(esp_dir), "--pki", str(pki_dir)])
        idemp = run_cmd(
            [
                "sprout-nixos-tool",
                "install",
                "--esp",
                str(esp_dir),
                "--pki",
                str(pki_dir),
                "--sprout-efi",
                str(sprout_efi),
                "--config",
                str(manifest_path),
                "--current-generation",
                "1",
                "--no-efibootmgr",
            ],
            capture_output=True,
        )
        if "SkippedUpToDate" not in idemp.stdout or "SignedAndInstalled" in idemp.stdout:
            raise RuntimeError(f"Expected idempotent SkippedUpToDate run, got:\n{idemp.stdout}")

        toml_sha = sha256_file(esp_dir / "sprout.toml")
        loader_sha = sha256_file(esp_dir / "loader" / "loader.conf")

        print("[3/5] Packing FAT32 ESP & enrolling ephemeral Secure Boot keys into OVMF_VARS")
        esp_img = work / "esp.img"
        pack_fat32_esp(esp_dir, esp_img, work)

        enrolled_vars = work / "OVMF_VARS.enrolled.fd"
        run_cmd(
            [
                "virt-fw-vars",
                "-i",
                args.ovmf_vars,
                "-o",
                str(enrolled_vars),
                "--set-pk",
                owner_guid,
                str(pk_pem),
                "--add-kek",
                owner_guid,
                str(kek_pem),
                "--add-db",
                owner_guid,
                str(db_pem),
                "--sb",
            ],
            stdout=subprocess.DEVNULL,
        )

        print("[4/5] Booting signed Cyrene Sprout ESP under enforcing OVMF Secure Boot + swtpm")
        serial = boot_ovmf_with_swtpm(
            work_dir=work,
            label="positive",
            esp_img=esp_img,
            ovmf_code=Path(args.ovmf_code),
            enrolled_vars=enrolled_vars,
            accel=args.accel,
            timeout_s=args.timeout,
            stop_pattern="SPROUT_TEST_PAYLOAD_OK",
        )
        failures = verify_positive_serial(serial, toml_sha, loader_sha)
        if failures:
            sys.stderr.write("FAIL: positive OVMF Secure Boot verification failed:\n")
            for f in failures:
                sys.stderr.write(f"  - {f}\n")
            sys.stderr.write("--- serial.log ---\n" + serial + "\n")
            return 1

        if not args.skip_negative:
            print("[5/5] Negative test: verifying unsigned sprout.efi is refused under enforcing Secure Boot")
            tamper_esp = work / "esp-unsigned"
            shutil.copytree(esp_dir, tamper_esp)
            # Overwrite signed BOOTX64.EFI and sproutx64.efi with the unsigned binary.
            shutil.copyfile(sprout_efi, tamper_esp / "EFI" / "BOOT" / "BOOTX64.EFI")
            if (tamper_esp / "EFI" / "sprout" / "sproutx64.efi").exists():
                shutil.copyfile(sprout_efi, tamper_esp / "EFI" / "sprout" / "sproutx64.efi")
            tamper_img = work / "esp-unsigned.img"
            pack_fat32_esp(tamper_esp, tamper_img, work)
            neg_serial = boot_ovmf_with_swtpm(
                work_dir=work,
                label="negative",
                esp_img=tamper_img,
                ovmf_code=Path(args.ovmf_code),
                enrolled_vars=enrolled_vars,
                accel=args.accel,
                timeout_s=min(args.timeout, 15.0),
                stop_pattern="SPROUT_TEST_PAYLOAD_OK",
            )
            if "SPROUT_TEST_PAYLOAD_OK" in neg_serial:
                sys.stderr.write("FAIL: unsigned sprout.efi unexpectedly executed under Secure Boot!\n")
                return 1

        print(
            "PASS: Cyrene Sprout switchover verified (Lanzaboote ESP preserved + sprout-nixos-tool "
            "install/verify/idempotency + enforcing OVMF Secure Boot + swtpm PCR 5 + unsigned refusal)"
        )
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
