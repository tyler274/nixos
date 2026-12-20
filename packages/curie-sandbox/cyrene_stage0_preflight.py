#!/usr/bin/env python3
"""Cyrene Boot Stage 0 preflight verifier (`.#cyrene-stage0-preflight`).

Validates Stage 0 readiness without modifying host `/var/lib/sbctl`, `/boot`,
or bare-metal UEFI NVRAM:
  - `cyrene_use_sprout_default`: confirms `cyrene.boot.useSprout = false`.
  - `cyrene_sprout_eval`: checks evaluated `sprout-nixos-static.json`
    (`arch == x86_64`, `configuration_limit == 20`, `extra_profiles.moss`).
  - `sprout_nixos_tool_elyld`: checks `.comment` artifact carries `Linker: ElyLD `.
  - `cyrene_sprout_ovmf_test`: runs `--dry-run` manifest verification, and runs
    live enforcing OVMF + swtpm when both `CYRENE_SPROUT_EFI` and
    `CYRENE_PAYLOAD_EFI` are supplied.
  - `love_elf_logo_dab127`: verifies `stage0-visual-smoke.sh` is present in
    the pinned Sprout source tree (live PPM run requires built EFI binaries).
  - `miss_pink_elf_theme_dab130`: honestly reports skipped until theme assets
    are wired in `nixos` or `sprout`.
  - `philia093_efi_abi`: checks the pinned `philia093` GUID and wire magic in
    the Sprout source tree when available.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Sequence

SCHEMA = "cyrene-stage0-preflight/v1"
EXPECTED_PHILIA_GUID = "a393b963-0957-4bc2-a214-a0fd4489ebad"
EXPECTED_PHILIA_MAGIC = "PL093HND"


def check_use_sprout_default(raw: str | None) -> dict:
    if raw is None or raw == "":
        return {"check": "cyrene_use_sprout_default", "status": "skipped:not-provided"}
    if raw.lower() == "false":
        return {"check": "cyrene_use_sprout_default", "status": "pass", "detail": "cyrene.boot.useSprout == false"}
    return {
        "check": "cyrene_use_sprout_default",
        "status": "fail",
        "detail": f"cyrene.boot.useSprout must stay false during Stage 0 preflight (got {raw!r})",
    }


def check_sprout_static_json(path: Path | None) -> dict:
    if path is None or not path.is_file():
        return {"check": "cyrene_sprout_eval", "status": "skipped:no-static-json"}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as err:
        return {"check": "cyrene_sprout_eval", "status": "fail", "detail": f"invalid static json: {err}"}
    errors: list[str] = []
    if data.get("arch") != "x86_64":
        errors.append(f"arch={data.get('arch')!r}")
    if data.get("configuration_limit") != 20:
        errors.append(f"configuration_limit={data.get('configuration_limit')!r}")
    profiles = {p.get("id") for p in data.get("extra_profiles", []) if isinstance(p, dict)}
    if "moss" not in profiles:
        errors.append("missing extra_profiles.moss")
    if errors:
        return {"check": "cyrene_sprout_eval", "status": "fail", "detail": "; ".join(errors)}
    return {
        "check": "cyrene_sprout_eval",
        "status": "pass",
        "detail": f"arch=x86_64 configuration_limit=20 profiles={sorted(p for p in profiles if p)}",
    }


def check_elyld_comment(path: Path | None) -> dict:
    if path is None or not path.is_file():
        return {"check": "sprout_nixos_tool_elyld", "status": "skipped:no-elyld-check"}
    text = path.read_text(encoding="utf-8", errors="replace")
    if "Linker: ElyLD " in text:
        return {"check": "sprout_nixos_tool_elyld", "status": "pass", "detail": "readelf .comment contains Linker: ElyLD "}
    return {"check": "sprout_nixos_tool_elyld", "status": "fail", "detail": "missing Linker: ElyLD in .comment"}


def check_sprout_source_contracts(sprout_src: Path | None) -> list[dict]:
    if sprout_src is None or not sprout_src.is_dir():
        return [
            {"check": "love_elf_logo_dab127", "status": "skipped:no-sprout-src"},
            {"check": "philia093_efi_abi", "status": "skipped:no-sprout-src"},
        ]
    results: list[dict] = []
    smoke = sprout_src / "hack" / "dev" / "run" / "stage0-visual-smoke.sh"
    if smoke.is_file():
        results.append(
            {
                "check": "love_elf_logo_dab127",
                "status": "pass",
                "detail": "stage0-visual-smoke.sh present in pinned sprout source (live PPM requires built EFI)",
            }
        )
    else:
        results.append(
            {
                "check": "love_elf_logo_dab127",
                "status": "fail",
                "detail": f"missing {smoke}",
            }
        )

    philia_lib = sprout_src / "crates" / "philia093" / "src" / "lib.rs"
    if not philia_lib.is_file():
        results.append({"check": "philia093_efi_abi", "status": "fail", "detail": f"missing {philia_lib}"})
    else:
        text = philia_lib.read_text(encoding="utf-8", errors="replace")
        if EXPECTED_PHILIA_GUID in text and EXPECTED_PHILIA_MAGIC in text:
            results.append(
                {
                    "check": "philia093_efi_abi",
                    "status": "pass",
                    "detail": f"guid={EXPECTED_PHILIA_GUID} magic={EXPECTED_PHILIA_MAGIC}",
                }
            )
        else:
            results.append(
                {
                    "check": "philia093_efi_abi",
                    "status": "fail",
                    "detail": f"expected guid={EXPECTED_PHILIA_GUID} and magic={EXPECTED_PHILIA_MAGIC} in philia093",
                }
            )
    return results


def check_miss_pink_elf() -> dict:
    return {
        "check": "miss_pink_elf_theme_dab130",
        "status": "skipped:not-wired-in-repo",
        "detail": "Miss Pink Elf theme assets (DAB-130) are not yet wired in nixos or sprout",
    }


def check_ovmf_harness(
    ovmf_bin: str | None,
    static_json: Path | None,
    sprout_efi: Path | None,
    payload_efi: Path | None,
    timeout: float,
) -> dict:
    if not ovmf_bin:
        return {"check": "cyrene_sprout_ovmf_test", "status": "skipped:no-ovmf-runner"}
    if static_json is None or not static_json.is_file():
        return {"check": "cyrene_sprout_ovmf_test", "status": "skipped:no-static-json"}

    live_mode = sprout_efi is not None and payload_efi is not None
    with tempfile.TemporaryDirectory(prefix="cyrene-stage0-preflight.") as td:
        if live_mode:
            assert sprout_efi is not None and payload_efi is not None
            cmd = [
                ovmf_bin,
                "--static-json",
                str(static_json),
                "--sprout-efi",
                str(sprout_efi),
                "--payload-efi",
                str(payload_efi),
            ]
            mode = "live"
        else:
            dummy_sprout = Path(td) / "sprout.efi"
            dummy_payload = Path(td) / "payload.efi"
            dummy_sprout.write_bytes(b"MZ")
            dummy_payload.write_bytes(b"MZ")
            cmd = [
                ovmf_bin,
                "--static-json",
                str(static_json),
                "--sprout-efi",
                str(dummy_sprout),
                "--payload-efi",
                str(dummy_payload),
                "--dry-run",
            ]
            mode = "dry-run"
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired) as err:
            return {"check": "cyrene_sprout_ovmf_test", "status": "fail", "detail": f"{mode} failed: {err}"}
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout).splitlines()[-3:]
            return {
                "check": "cyrene_sprout_ovmf_test",
                "status": "fail",
                "detail": f"{mode} exited {proc.returncode}: {' | '.join(tail)}",
            }
        if mode == "dry-run":
            try:
                payload = json.loads(proc.stdout)
            except json.JSONDecodeError as err:
                return {"check": "cyrene_sprout_ovmf_test", "status": "fail", "detail": f"bad dry-run json: {err}"}
            if not payload.get("dry_run") or payload.get("manifest", {}).get("configuration_limit") != 20:
                return {"check": "cyrene_sprout_ovmf_test", "status": "fail", "detail": "dry-run manifest mismatch"}
        return {
            "check": "cyrene_sprout_ovmf_test",
            "status": "pass",
            "detail": f"{mode} verified (systemd-bootx64.efi retention + philia093 contract enabled)",
        }


def build_report(args: argparse.Namespace) -> tuple[dict, int]:
    static_json = Path(args.static_json) if args.static_json else None
    elyld_check = Path(args.elyld_check) if args.elyld_check else None
    sprout_src = Path(args.sprout_src) if args.sprout_src else None
    sprout_efi = Path(args.sprout_efi) if args.sprout_efi else None
    payload_efi = Path(args.payload_efi) if args.payload_efi else None

    checks = [
        check_use_sprout_default(args.use_sprout_default),
        check_sprout_static_json(static_json),
        check_elyld_comment(elyld_check),
        *check_sprout_source_contracts(sprout_src),
        check_ovmf_harness(args.ovmf_bin, static_json, sprout_efi, payload_efi, args.timeout),
        check_miss_pink_elf(),
    ]
    counts = {"pass": 0, "fail": 0, "skipped": 0}
    for item in checks:
        counts[item["status"].split(":", 1)[0]] += 1
    if counts["fail"] > 0:
        verdict, rc = "fail", 1
    else:
        verdict, rc = "pass", 0
    report = {
        "schema": SCHEMA,
        "checks": checks,
        "overall": {"verdict": verdict, "counts": counts, "total": len(checks)},
    }
    return report, rc


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="cyrene-stage0-preflight", description=__doc__.splitlines()[0])
    ap.add_argument("--static-json", default=os.environ.get("CYRENE_SPROUT_STATIC_JSON"))
    ap.add_argument("--elyld-check", default=os.environ.get("CYRENE_ELYLD_CHECK"))
    ap.add_argument("--sprout-src", default=os.environ.get("CYRENE_SPROUT_SRC"))
    ap.add_argument("--ovmf-bin", default=os.environ.get("CYRENE_SPROUT_OVMF_BIN"))
    ap.add_argument("--sprout-efi", default=os.environ.get("CYRENE_SPROUT_EFI"))
    ap.add_argument("--payload-efi", default=os.environ.get("CYRENE_PAYLOAD_EFI"))
    ap.add_argument("--use-sprout-default", default=os.environ.get("CYRENE_USE_SPROUT_DEFAULT"))
    ap.add_argument("--timeout", type=float, default=120.0)
    ap.add_argument("--json-out", default=None)
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    report, rc = build_report(args)
    rendered = json.dumps(report, indent=2) + "\n"
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
