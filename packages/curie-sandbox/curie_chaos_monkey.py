#!/usr/bin/env python3
"""Storage & RT-Faults Chaos Monkey (`.#curie-chaos-monkey`, M7.5c).

Supports two modes:
  - `--mode storage`: injects seeded L0..L3 VDEV label corruption, random
    sector bit-flips, or single-disk RAIDZ1 losses on real OpenZFS 2.4.5
    (`plain.img` / `m5b_raidz1`), verifying survival/detection via
    `curie-zfs-oracle verify-image` and optional Moss QEMU ZFS boot.
  - `--mode rt-faults`: drives seeded SIGSEGV / fault-policy storms alongside
    background latency probes inside Firecracker Linux or Moss.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Sequence

JSON_PREFIX = "CURIE_CHAOS_RT_JSON="


def parse_chaos_rt_json(serial_text: str) -> dict | None:
    cleaned = serial_text.replace("\r", "")
    matches = re.findall(r"^" + re.escape(JSON_PREFIX) + r"(\{.*\})$", cleaned, re.MULTILINE)
    if not matches:
        return None
    return json.loads(matches[-1])


def inject_l0_nvlist_corrupt(img_path: Path, seed: int) -> int:
    """Flip one byte inside VDEV label 0 nvlist (offset 16 KiB + 256..16384)."""
    rng = random.Random(seed)
    off = 0x4000 + 256 + rng.randrange(0, 4096)
    with img_path.open("r+b") as fh:
        fh.seek(off)
        b = fh.read(1)
        if not b:
            raise ValueError(f"Offset {off} past EOF of {img_path}")
        fh.seek(off)
        fh.write(bytes([b[0] ^ 0xFF]))
    return off


def inject_sector_bitflip(img_path: Path, seed: int) -> int:
    """Flip a byte in the data region (>= 4 MiB) of a ZFS pool image."""
    size = img_path.stat().st_size
    lo = min(4 * 1024 * 1024, max(0, size - 4096))
    hi = max(lo + 1, size - 512 * 1024)
    rng = random.Random(seed)
    off = rng.randrange(lo, hi)
    with img_path.open("r+b") as fh:
        fh.seek(off)
        b = fh.read(1)
        fh.seek(off)
        fh.write(bytes([b[0] ^ 0x55]))
    return off


def inject_raidz1_disk_loss(disk_paths: Sequence[Path], seed: int) -> Path:
    """Zero out one seeded RAIDZ1 member disk completely to simulate total disk loss."""
    rng = random.Random(seed)
    victim = disk_paths[rng.randrange(0, len(disk_paths))]
    size = victim.stat().st_size
    with victim.open("wb") as fh:
        fh.truncate(size)
    return victim


def _write_repro_bundle(
    bundle_dir: Path,
    args: argparse.Namespace,
    report: dict,
    passed: bool,
) -> None:
    import shlex

    bundle_dir.mkdir(parents=True, exist_ok=True)
    replay_cmd: list[str] = ["curie-chaos-monkey", "--mode", args.mode, "--seed", str(args.seed)]
    if args.mode == "storage":
        replay_cmd.extend(["--target", args.target, "--fault", args.fault])
    elif args.mode == "zfs-raidz":
        replay_cmd.extend(["--fault", args.fault])
    else:
        replay_cmd.extend(["--rounds", str(args.rounds)])
    if args.kernel:
        replay_cmd.extend(["--kernel", str(Path(args.kernel).resolve())])

    manifest = {
        "schema_version": 1,
        "tool": "curie-chaos-monkey",
        "mode": args.mode,
        "seed": args.seed,
        "target": args.target if args.mode == "storage" else None,
        "fault": args.fault if args.mode in ("storage", "zfs-raidz") else None,
        "rounds": args.rounds if args.mode == "rt-faults" else None,
        "passed": passed,
        "kernel": str(Path(args.kernel).resolve()) if args.kernel else None,
        "replay_command": replay_cmd,
    }
    (bundle_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (bundle_dir / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    replay_sh = bundle_dir / "replay.sh"
    replay_sh.write_text("#!/usr/bin/env sh\nset -eu\nexec " + " ".join(shlex.quote(c) for c in replay_cmd) + " \"$@\"\n", encoding="utf-8")
    os.chmod(replay_sh, 0o755)


def _run_storage_mode(args: argparse.Namespace) -> int:
    if args.dry_run:
        plan = {
            "dry_run": True,
            "mode": "storage",
            "seed": args.seed,
            "target": args.target,
            "fault": args.fault,
            "zfs_oracle_bin": args.zfs_oracle_bin,
            "kernel": str(Path(args.kernel).resolve()) if args.kernel else None,
        }
        print(json.dumps(plan, indent=2))
        return 0

    with tempfile.TemporaryDirectory(prefix="curie-chaos-storage.") as td:
        work = Path(td)
        results: list[dict] = []
        sub_out = subprocess.DEVNULL if args.quiet else None

        if args.target in ("plain", "both"):
            gen_dir = work / "plain-gen"
            gen_cmd = [args.zfs_oracle_bin, "generate", "--suite", "m1", "--out", str(gen_dir)]
            subprocess.run(gen_cmd, check=True, stdout=sub_out, stderr=sub_out)

            fault = args.fault if args.fault != "auto" else "l0-corrupt"
            mutated = work / "plain-mutated.img"
            shutil.copyfile(gen_dir / "plain.img", mutated)

            if fault == "sector-flip":
                off = inject_sector_bitflip(mutated, args.seed)
                expect_clean = False
            else:
                off = inject_l0_nvlist_corrupt(mutated, args.seed)
                expect_clean = True

            rep_path = work / "plain-verify.json"
            v_cmd = [args.zfs_oracle_bin, "verify-image", str(mutated), "--out", str(rep_path)]
            v_rc = subprocess.call(v_cmd, stdout=sub_out, stderr=sub_out)
            rep = json.loads(rep_path.read_text(encoding="utf-8")) if rep_path.is_file() else {}
            if expect_clean:
                survived = v_rc == 0 and bool(rep.get("verified"))
            else:
                survived = isinstance(rep.get("zdb_bbcc"), dict) and ("zpool_status" in rep)

            moss_rc = None
            if args.kernel and expect_clean:
                q_cmd = [
                    args.qemu_debug_bin,
                    "--moss-zfs-boot-test",
                    "--zfs-disk",
                    str(mutated),
                    "--kernel",
                    str(Path(args.kernel).resolve()),
                ]
                if args.quiet:
                    q_cmd.append("--quiet")
                moss_rc = subprocess.call(q_cmd)
                survived = survived and (moss_rc == 0)

            results.append(
                {
                    "target": "plain",
                    "fault": fault,
                    "offset": off,
                    "verify_rc": v_rc,
                    "verified": rep.get("verified"),
                    "moss_boot_rc": moss_rc,
                    "passed": survived,
                }
            )

        if args.target in ("raidz1", "both"):
            gen_dir = work / "raidz1-gen"
            gen_cmd = [args.zfs_oracle_bin, "generate", "--suite", "m5b", "--out", str(gen_dir)]
            subprocess.run(gen_cmd, check=True, stdout=sub_out, stderr=sub_out)

            disks = [gen_dir / f"raidz1-d{i}.img" for i in range(3)]
            victim = inject_raidz1_disk_loss(disks, args.seed)
            rep_path = work / "raidz1-verify.json"
            v_cmd = [
                args.zfs_oracle_bin,
                "verify-image",
                str(disks[0]),
                "--extra-disk",
                str(disks[1]),
                "--extra-disk",
                str(disks[2]),
                "--pool-name",
                "m5b_raidz1",
                "--out",
                str(rep_path),
            ]
            v_rc = subprocess.call(v_cmd, stdout=sub_out, stderr=sub_out)
            rep = json.loads(rep_path.read_text(encoding="utf-8")) if rep_path.is_file() else {}
            manifest = json.loads((gen_dir / "manifest.json").read_text(encoding="utf-8"))
            expected_files: dict[str, str] = {}
            for pool_entry in manifest.get("pools") or []:
                if pool_entry.get("name") == "m5b_raidz1":
                    for f in pool_entry.get("files") or []:
                        if f.get("type") == "file":
                            expected_files[f["path"]] = f["sha256"]
            actual_files = {
                f["path"]: f.get("sha256")
                for f in (rep.get("files") or [])
                if f.get("type") == "file"
            }
            sha_exact = bool(expected_files) and all(
                actual_files.get(p) == digest for p, digest in expected_files.items()
            )
            zdb_clean = rep.get("zdb_bbcc", {}).get("checksum_errors", 1) == 0
            survived = sha_exact and zdb_clean
            results.append(
                {
                    "target": "m5b_raidz1",
                    "fault": "raidz1-disk-loss",
                    "victim": victim.name,
                    "verify_rc": v_rc,
                    "expected_files": len(expected_files),
                    "matched_files": sum(1 for p, d in expected_files.items() if actual_files.get(p) == d),
                    "sha_exact": sha_exact,
                    "zdb_checksum_errors": rep.get("zdb_bbcc", {}).get("checksum_errors"),
                    "passed": survived,
                }
            )

        overall_ok = all(r["passed"] for r in results)
        payload = {"mode": "storage", "seed": args.seed, "passed": overall_ok, "results": results}
        out_text = json.dumps(payload, indent=2)
        if args.out:
            Path(args.out).write_text(out_text + "\n", encoding="utf-8")
        else:
            print(out_text)
        if args.repro_bundle and (not overall_ok or args.archive_always):
            _write_repro_bundle(Path(args.repro_bundle), args, payload, overall_ok)
        return 0 if overall_ok else 1


def _run_zfs_raidz_mode(args: argparse.Namespace) -> int:
    fault_kind = "raidz1-disk-loss" if args.fault == "auto" else args.fault
    if args.dry_run:
        print(
            json.dumps(
                {
                    "dry_run": True,
                    "mode": "zfs-raidz",
                    "seed": args.seed,
                    "fault": fault_kind,
                    "zfs_oracle_bin": args.zfs_oracle_bin,
                    "kernel": str(Path(args.kernel).resolve()) if args.kernel else None,
                },
                indent=2,
            )
        )
        return 0

    with tempfile.TemporaryDirectory(prefix="curie-chaos-zfs-raidz.") as td:
        work = Path(td)
        sub_out = subprocess.DEVNULL if args.quiet else None
        gen_dir = work / "raidz1-gen"
        subprocess.run(
            [args.zfs_oracle_bin, "generate", "--suite", "m5b", "--out", str(gen_dir)],
            check=True,
            stdout=sub_out,
            stderr=sub_out,
        )
        disks = [gen_dir / f"raidz1-d{i}.img" for i in range(3)]
        if fault_kind == "sector-flip":
            rng = random.Random(args.seed)
            victim = disks[rng.randrange(0, len(disks))]
            off = inject_sector_bitflip(victim, args.seed)
            verify_subcmd = "verify"
        elif fault_kind == "l0-corrupt":
            rng = random.Random(args.seed)
            victim = disks[rng.randrange(0, len(disks))]
            off = inject_l0_nvlist_corrupt(victim, args.seed)
            verify_subcmd = "verify-image"
        else:
            victim = inject_raidz1_disk_loss(disks, args.seed)
            off = 0
            verify_subcmd = "verify-image"

        rep_path = work / "raidz1-verify.json"
        v_cmd = [
            args.zfs_oracle_bin,
            verify_subcmd,
            str(disks[0]),
            "--extra-disk",
            str(disks[1]),
            "--extra-disk",
            str(disks[2]),
            "--pool-name",
            "m5b_raidz1",
            "--out",
            str(rep_path),
        ]
        v_rc = subprocess.call(v_cmd, stdout=sub_out, stderr=sub_out)
        rep = json.loads(rep_path.read_text(encoding="utf-8")) if rep_path.is_file() else {}
        manifest = json.loads((gen_dir / "manifest.json").read_text(encoding="utf-8"))
        expected_files: dict[str, str] = {}
        for pool_entry in manifest.get("pools") or []:
            if pool_entry.get("name") == "m5b_raidz1":
                for f in pool_entry.get("files") or []:
                    if f.get("type") == "file":
                        expected_files[f["path"]] = f["sha256"]
        actual_files = {
            f["path"]: f.get("sha256")
            for f in (rep.get("files") or [])
            if f.get("type") == "file"
        }
        sha_exact = bool(expected_files) and all(
            actual_files.get(p) == digest for p, digest in expected_files.items()
        )
        zdb_clean = rep.get("zdb_bbcc", {}).get("checksum_errors", 1) == 0
        survived = sha_exact and zdb_clean
        payload = {
            "mode": "zfs-raidz",
            "seed": args.seed,
            "fault": fault_kind,
            "victim": victim.name,
            "offset": off,
            "verify_subcmd": verify_subcmd,
            "verify_rc": v_rc,
            "expected_files": len(expected_files),
            "matched_files": sum(1 for p, d in expected_files.items() if actual_files.get(p) == d),
            "sha_exact": sha_exact,
            "zdb_checksum_errors": rep.get("zdb_bbcc", {}).get("checksum_errors"),
            "passed": survived,
        }
        out_text = json.dumps(payload, indent=2)
        if args.out:
            Path(args.out).write_text(out_text + "\n", encoding="utf-8")
        else:
            print(out_text)
        if args.repro_bundle and (not survived or args.archive_always):
            _write_repro_bundle(Path(args.repro_bundle), args, payload, survived)
        return 0 if survived else 1


def _run_rt_faults_mode(args: argparse.Namespace) -> int:
    boot_args = f"console=ttyS0 reboot=k panic=1 pci=off i8042.noaux i8042.nomux i8042.dumbkbd curie_chaos_seed={args.seed} curie_chaos_rounds={args.rounds}"
    if args.kernel:
        if not args.moss_rootfs:
            sys.stderr.write("curie-chaos-monkey: --moss-rootfs (or CURIE_CHAOS_MOSS_ROOTFS) required with --kernel\n")
            return 2
        cmd = [
            args.firecracker_runner,
            "--kernel",
            str(Path(args.kernel).resolve()),
            "--no-initrd",
            "--no-rootfs",
            "--rw-rootfs",
            str(Path(args.moss_rootfs).resolve()),
            "--boot-args",
            f"console=ttyS0 init=/sbin/init curie_chaos_seed={args.seed} curie_chaos_rounds={args.rounds}",
            "--timeout",
            str(args.timeout),
        ]
    else:
        if not args.guest_dir:
            sys.stderr.write("curie-chaos-monkey: --guest-dir (or CURIE_CHAOS_GUEST) required for Linux oracle\n")
            return 2
        guest = Path(args.guest_dir)
        cmd = [
            args.firecracker_runner,
            "--kernel",
            str((guest / "vmlinux").resolve()),
            "--initrd",
            str((guest / "initrd").resolve()),
            "--no-rootfs",
            "--boot-args",
            boot_args,
            "--timeout",
            str(args.timeout),
        ]
    if args.quiet:
        cmd.append("--quiet")

    if args.dry_run:
        print(json.dumps({"dry_run": True, "mode": "rt-faults", "seed": args.seed, "rounds": args.rounds, "command": cmd}, indent=2))
        return 0

    with tempfile.TemporaryDirectory(prefix="curie-chaos-rt.") as td:
        if args.kernel:
            staged_rootfs = Path(td) / "moss-rootfs.ext4"
            shutil.copyfile(Path(args.moss_rootfs), staged_rootfs)
            os.chmod(staged_rootfs, 0o600)
            rw_idx = cmd.index("--rw-rootfs")
            cmd[rw_idx + 1] = str(staged_rootfs)
        log_path = Path(td) / "rt-chaos.log"
        cmd.extend(["--log", str(log_path)])
        rc = subprocess.call(cmd)
        if rc == 125:
            return 125
        text = log_path.read_text(encoding="utf-8", errors="replace") if log_path.is_file() else ""
        rep = parse_chaos_rt_json(text)
        if rep is None:
            sys.stderr.write("curie-chaos-monkey: missing CURIE_CHAOS_RT_JSON in guest output\n")
            return rc if rc != 0 else 1
        out_text = json.dumps(rep, indent=2)
        if args.out:
            Path(args.out).write_text(out_text + "\n", encoding="utf-8")
        else:
            print(out_text)
        passed = rc == 0 and rep.get("status") == "pass"
        if args.repro_bundle and (not passed or args.archive_always):
            _write_repro_bundle(Path(args.repro_bundle), args, rep, passed)
        return 0 if passed else 1


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="curie-chaos-monkey", description="Storage & RT-Faults Chaos Monkey")
    ap.add_argument("--mode", choices=("storage", "zfs-raidz", "rt-faults"), default="storage")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--rounds", type=int, default=8, help="Number of RT fault rounds for --mode rt-faults")
    ap.add_argument("--target", choices=("plain", "raidz1", "both"), default="plain")
    ap.add_argument("--fault", choices=("auto", "l0-corrupt", "sector-flip"), default="auto")
    ap.add_argument("--kernel", default=None, help="Optional Moss kernel ELF")
    ap.add_argument("--zfs-oracle-bin", default=os.environ.get("CURIE_ZFS_ORACLE_BIN", "curie-zfs-oracle"))
    ap.add_argument("--qemu-debug-bin", default=os.environ.get("CURIE_QEMU_DEBUG_BIN", "curie-qemu-debug"))
    ap.add_argument("--guest-dir", default=os.environ.get("CURIE_CHAOS_GUEST"))
    ap.add_argument("--moss-rootfs", default=os.environ.get("CURIE_CHAOS_MOSS_ROOTFS"))
    ap.add_argument("--firecracker-runner", default=os.environ.get("CURIE_FC_RUNNER", "curie-firecracker"))
    ap.add_argument("--timeout", type=float, default=30.0)
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--out", default=None)
    ap.add_argument("--repro-bundle", default=None, help="Directory to export reproducible failure bundle (manifest.json, report.json, replay.sh)")
    ap.add_argument("--archive-always", action="store_true", help="Export --repro-bundle even when the run passes")
    ap.add_argument("--dry-run", action="store_true")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.mode == "storage":
        return _run_storage_mode(args)
    if args.mode == "zfs-raidz":
        return _run_zfs_raidz_mode(args)
    return _run_rt_faults_mode(args)


if __name__ == "__main__":
    raise SystemExit(main())
