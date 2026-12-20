#!/usr/bin/env python3
"""Host CLI for the Firecracker OpenZFS ZTS Oracle (P-TYL-16 / Moss-ZFS).

Runs real OpenZFS (zfs.ko + zpool/zfs/zdb) inside an unprivileged Firecracker
Linux microVM attached to a temporary ext4 exchange disk (ZERO host root
privileges required!).

Modes:
  generate --out <dir>   Generate real OpenZFS loopback pool `.img` fixtures
                         (plain, lz4/zstd+sha256/blake3, aes-256-gcm raw &
                         passphrase encrypted, plus bit-flip corrupt fixtures)
                         together with `zdb -l` / `zdb -bbcc` ground-truth JSON.
  verify <pool.img>      Import a `moss-zfs`-written image inside real OpenZFS,
                         run `zpool scrub -w`, `zpool status -v`, and `zdb -bbcc`,
                         and emit a structured verification report JSON.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Sequence

LABEL_SIZE = 256 * 1024  # 256 KiB per OpenZFS vdev label
NVLIST_OFFSET = 16 * 1024  # nvlist begins at +16 KiB inside each vdev label
UBERBLOCK_ARRAY_OFFSET = 128 * 1024  # uberblock array begins at +128 KiB inside each vdev label


def parse_zdb_labels(text: str) -> dict:
    """Parse `zdb -l <vdev>` output into structured ground-truth fields."""
    pool_name = None
    pool_guid = None
    version = None
    ashift = None
    txg = None
    vdev_guid = None
    labels_unpacked: list[int] = []
    uberblocks: list[dict] = []

    current_label = None
    in_uberblock = False
    cur_ub: dict | None = None

    for raw in text.splitlines():
        line = raw.strip()
        m_lbl = re.match(r"^LABEL\s+(\d+)$", line)
        if m_lbl:
            current_label = int(m_lbl.group(1))
            in_uberblock = False
            cur_ub = None
            continue
        if line.startswith("failed to unpack label"):
            continue
        if current_label is not None and line.startswith("version:") and current_label not in labels_unpacked:
            labels_unpacked.append(current_label)

        if not in_uberblock and current_label is not None:
            m_lbls = re.match(r"^labels\s*=\s*([0-3\s]+)$", line)
            if m_lbls:
                for tok in m_lbls.group(1).split():
                    lbl_idx = int(tok)
                    if lbl_idx not in labels_unpacked:
                        labels_unpacked.append(lbl_idx)
                continue

        m_ub = re.match(r"^Uberblock\[(\d+)\]$", line)
        if m_ub:
            in_uberblock = True
            cur_ub = {"label": current_label, "slot": int(m_ub.group(1))}
            uberblocks.append(cur_ub)
            continue

        if in_uberblock and cur_ub is not None:
            if "=" in line:
                k, v = [p.strip() for p in line.split("=", 1)]
                if k == "magic":
                    try:
                        cur_ub[k] = int(v.split()[0], 16)
                    except ValueError:
                        cur_ub[k] = v
                elif k in ("version", "txg", "timestamp", "guid_sum"):
                    try:
                        cur_ub[k] = int(v.split()[0], 0)
                    except ValueError:
                        cur_ub[k] = v
                elif k in ("rootbp", "bp"):
                    cur_ub["rootbp"] = v
                elif k == "labels":
                    cur_ub["labels"] = [int(tok) for tok in v.split() if tok.isdigit()]
            elif line.startswith("---"):
                in_uberblock = False
                cur_ub = None
            continue

        if ":" in line:
            k, v = [p.strip() for p in line.split(":", 1)]
            v_unq = v.strip("'\"")
            if k == "name" and pool_name is None:
                pool_name = v_unq
            elif k == "pool_guid" and pool_guid is None:
                try:
                    pool_guid = int(v_unq, 0)
                except ValueError:
                    pass
            elif k == "version" and version is None:
                try:
                    version = int(v_unq, 0)
                except ValueError:
                    pass
            elif k == "ashift" and ashift is None:
                try:
                    ashift = int(v_unq, 0)
                except ValueError:
                    pass
            elif k == "txg" and txg is None:
                try:
                    txg = int(v_unq, 0)
                except ValueError:
                    pass
            elif k == "guid" and vdev_guid is None:
                try:
                    vdev_guid = int(v_unq, 0)
                except ValueError:
                    pass

    valid_ubs = [u for u in uberblocks if isinstance(u.get("txg"), int)]
    active_ub = max(valid_ubs, key=lambda u: (u["txg"], u.get("timestamp", 0))) if valid_ubs else None

    return {
        "pool_name": pool_name,
        "pool_guid": pool_guid,
        "vdev_guid": vdev_guid,
        "version": version,
        "ashift": ashift,
        "label_txg": txg,
        "labels_unpacked": sorted(set(labels_unpacked)),
        "uberblock_count": len(valid_ubs),
        "active_uberblock": active_ub,
    }


def parse_zdb_bbcc(text: str) -> dict:
    """Parse `zdb -bbcc <pool>` output for checksum errors and block leaks."""
    checksum_errors = 0
    leaked_bytes = 0
    m_ck = re.search(r"Error counts:\s*\n(?:\s*errno\s+count\s*\n)?(.*?)(?:\n\n|\Z)", text, re.S)
    error_lines: list[str] = []
    if m_ck:
        for ln in m_ck.group(1).splitlines():
            s = ln.strip()
            if s and not s.startswith("errno"):
                error_lines.append(s)
                parts = s.split()
                if len(parts) >= 2 and parts[-1].isdigit():
                    checksum_errors += int(parts[-1])
    m_leak = re.search(r"leaked space:\s*(\d+)", text, re.I)
    if m_leak:
        leaked_bytes = int(m_leak.group(1))
    no_leaks = "No leaks" in text or "No leaked block" in text or leaked_bytes == 0
    no_errors = "Error counts:" not in text or (len(error_lines) == 0 and checksum_errors == 0)
    return {
        "checksum_errors": checksum_errors,
        "leaked_bytes": leaked_bytes,
        "error_lines": error_lines,
        "verified_clean": bool(no_leaks and no_errors),
    }


def label_offsets(vdev_size: int) -> list[int]:
    """Return byte offsets of OpenZFS vdev labels L0, L1, L2, L3."""
    if vdev_size < 4 * LABEL_SIZE:
        raise ValueError(f"vdev too small for 4 labels: {vdev_size}")
    aligned_end = (vdev_size // LABEL_SIZE) * LABEL_SIZE
    return [
        0,
        LABEL_SIZE,
        aligned_end - 2 * LABEL_SIZE,
        aligned_end - LABEL_SIZE,
    ]


def uberblock_slot_size(ashift: int) -> int:
    return max(1024, 1 << ashift)


def flip_bytes_copy(src: Path, dst: Path, byte_offsets: Sequence[int]) -> None:
    """Copy `src` to `dst` and XOR 0xFF at each specified byte offset."""
    data = bytearray(src.read_bytes())
    for off in byte_offsets:
        if off < 0 or off >= len(data):
            raise ValueError(f"flip offset {off} out of range for size {len(data)}")
        data[off] ^= 0xFF
    dst.write_bytes(data)


def run_host_cmd(cmd: Sequence[str], **kwargs) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=True, text=True, **kwargs)


def make_exchange_ext4(stage_dir: Path, img_path: Path, size_mb: int) -> None:
    run_host_cmd(["mkfs.ext4", "-F", "-q", "-d", str(stage_dir), str(img_path), f"{size_mb}M"])


def extract_exchange_ext4(img_path: Path, out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    # debugfs rdump emits harmless "Operation not permitted while changing ownership"
    # messages on stderr when run unprivileged against guest uid-0 files.
    proc = subprocess.run(
        ["debugfs", "-R", f"rdump / {out_dir}", str(img_path)],
        text=True,
        capture_output=True,
    )
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr)
        raise subprocess.CalledProcessError(proc.returncode, proc.args, proc.stdout, proc.stderr)
    lost_found = out_dir / "lost+found"
    if lost_found.is_dir():
        shutil.rmtree(lost_found, ignore_errors=True)


def resolve_guest_paths(args: argparse.Namespace) -> tuple[Path, Path, Path]:
    guest_dir = Path(args.guest_dir) if args.guest_dir else None
    if guest_dir is None:
        raise ValueError("--guest-dir (or CURIE_ZFS_ORACLE_GUEST) is required")
    return guest_dir / "vmlinux", guest_dir / "initrd", guest_dir / "rootfs.squashfs"


def build_firecracker_invocation(
    fc_bin: str,
    kernel: Path,
    initrd: Path,
    rootfs_sqfs: Path,
    exchange_img: Path,
    timeout_s: float,
    vcpus: int,
    mem_mib: int,
    log_path: Path | None,
) -> list[str]:
    cmd = [
        fc_bin,
        "--kernel",
        str(kernel.resolve()),
        "--initrd",
        str(initrd.resolve()),
        "--rootfs",
        str(rootfs_sqfs.resolve()),
        "--scratch-disk",
        str(exchange_img.resolve()),
        "--vcpus",
        str(vcpus),
        "--mem-mib",
        str(mem_mib),
        "--timeout",
        str(timeout_s),
        "--no-symbolize",
    ]
    if log_path is not None:
        cmd.extend(["--log", str(log_path)])
    return cmd


DATASET_NAME_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9_.:-]*(?:/[A-Za-z0-9][A-Za-z0-9_.:-]*)*$"
)


def parse_child_key_specs(specs: Sequence[str]) -> list[tuple[str, Path]]:
    """Parse DATASET=KEYFILE specs. Key bytes stay in the file, never in argv."""
    parsed: list[tuple[str, Path]] = []
    seen: set[str] = set()
    for spec in specs:
        if "=" not in spec:
            raise ValueError(f"child key must be DATASET=KEYFILE, got {spec!r}")
        dataset, key_path = spec.split("=", 1)
        if not DATASET_NAME_RE.fullmatch(dataset):
            raise ValueError(f"invalid child dataset name: {dataset!r}")
        if dataset in seen:
            raise ValueError(f"duplicate child key for dataset {dataset!r}")
        if not key_path:
            raise ValueError(f"missing key file for child dataset {dataset!r}")
        seen.add(dataset)
        parsed.append((dataset, Path(key_path)))
    return parsed


def read_passphrase_file(path: Path) -> str:
    """Read a passphrase file and strip trailing newlines without exposing its contents."""
    if not path.is_file():
        raise ValueError(f"missing passphrase file: {path}")
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        raise ValueError(f"unreadable passphrase file: {path}") from None
    except UnicodeDecodeError:
        raise ValueError(f"invalid UTF-8 in passphrase file: {path}") from None
    passphrase = raw.rstrip("\r\n")
    if not passphrase:
        raise ValueError(f"empty passphrase file: {path}")
    return passphrase


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--guest-dir", default=os.environ.get("CURIE_ZFS_ORACLE_GUEST"))
    ap.add_argument("--firecracker-runner", default=os.environ.get("CURIE_FC_RUNNER", "curie-firecracker"))
    ap.add_argument("--vcpus", type=int, default=2)
    ap.add_argument("--mem-mib", type=int, default=1024)
    ap.add_argument("--timeout", type=float, default=120.0)
    ap.add_argument("--log", default=None, help="Optional path to save Firecracker serial log")
    ap.add_argument("--dry-run", action="store_true", help="Emit request/invocation plan JSON and exit 0")

    sub = ap.add_subparsers(dest="command", required=True)

    p_gen = sub.add_parser("generate", help="Generate real OpenZFS pool images and zdb ground-truth JSON")
    p_gen.add_argument("--out", required=True, help="Output directory for generated .img fixtures and manifest.json")
    p_gen.add_argument(
        "--suite", choices=("all", "m1", "m5b", "bootfs"), default="all",
        help="Fixture set (default: all); bootfs generates encrypted children with canmount=on and noauto",
    )
    p_gen.add_argument("--pool-size-mb", type=int, default=64, help="Size of each loopback ZFS pool in MiB (min 64)")

    for sub_name, sub_help in (
        ("verify", "Import and scrub/zdb-verify a pool image inside real OpenZFS"),
        ("verify-image", "Read-only import + zdb -bbcc verification of a Moss-written pool image inside real OpenZFS"),
    ):
        p_ver = sub.add_parser(sub_name, help=sub_help)
        p_ver.add_argument("pool_img", nargs="+", help="Path(s) to pool .img file(s) to verify")
        p_ver.add_argument(
            "--extra-disk",
            action="append",
            default=[],
            help="Additional pool vdev .img file (repeatable for raidz1/mirror pools)",
        )
        p_ver.add_argument("--out", default=None, help="Optional output path for verify-report.json")
        p_ver.add_argument("--pool-name", default=None, help="Expected pool name (auto-detected if omitted)")
        p_ver.add_argument(
            "--key",
            "--raw-key-file",
            dest="key",
            default=None,
            help="Optional raw encryption key file to load before mount/scrub",
        )
        p_ver.add_argument("--passphrase", default=None, help="Optional encryption passphrase to load")
        p_ver.add_argument(
            "--passphrase-file",
            default=None,
            metavar="PATH",
            help="Optional file containing encryption passphrase (trailing newline stripped)",
        )
        p_ver.add_argument(
            "--child-key",
            action="append",
            default=[],
            metavar="DATASET=KEYFILE",
            help="Raw key file for a child dataset that is its own encryption root (repeatable)",
        )

    p_rt = sub.add_parser("redteam-audit", help="Run moss-zfs redteam-audit --json and assert all adversarial ZFS checks pass")
    p_rt.add_argument("--moss-zfs-bin", default=os.environ.get("MOSS_ZFS_BIN", "moss-zfs"), help="Path or name of moss-zfs CLI binary")
    p_rt.add_argument("--out", default=None, help="Optional output path for JSON report")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)

    if args.command == "redteam-audit":
        raw_bin = str(args.moss_zfs_bin or "moss-zfs")
        resolved_bin = (
            shutil.which(raw_bin)
            if os.sep not in raw_bin
            else (raw_bin if Path(raw_bin).is_file() and os.access(raw_bin, os.X_OK) else None)
        )
        cmd = [resolved_bin or raw_bin, "redteam-audit", "--json"]
        if args.dry_run:
            print(
                json.dumps(
                    {
                        "dry_run": True,
                        "mode": "redteam-audit",
                        "moss_zfs_bin": raw_bin,
                        "command": cmd,
                    },
                    indent=2,
                )
            )
            return 0
        if not resolved_bin:
            sys.stderr.write(f"curie-zfs-oracle: executable moss-zfs binary not found: {raw_bin}\n")
            return 2
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=args.timeout)
        except (OSError, subprocess.TimeoutExpired) as err:
            sys.stderr.write(f"curie-zfs-oracle: redteam-audit execution failed: {err}\n")
            return 1
        payload: dict | None = None
        if proc.stdout.strip():
            try:
                payload = json.loads(proc.stdout)
            except json.JSONDecodeError:
                idx = proc.stdout.find("{")
                if idx >= 0:
                    try:
                        payload = json.loads(proc.stdout[idx:])
                    except json.JSONDecodeError:
                        payload = None
        checks = list(payload.get("checks") or payload.get("cases") or []) if isinstance(payload, dict) else []
        passed_checks = sum(
            1
            for c in checks
            if isinstance(c, dict) and (c.get("passed") is True or str(c.get("status", "")).lower() == "pass")
        )
        all_ok = (
            proc.returncode == 0
            and isinstance(payload, dict)
            and (payload.get("passed") is True or str(payload.get("status", "")).upper() == "PASS")
            and len(checks) >= 10
            and passed_checks == len(checks)
        )
        envelope = {
            "mode": "zfs-redteam-audit",
            "passed": all_ok,
            "moss_zfs_bin": resolved_bin,
            "returncode": proc.returncode,
            "passed_checks": passed_checks,
            "total_checks": len(checks),
            "report": payload,
            "stderr_tail": proc.stderr.splitlines()[-10:] if proc.stderr else [],
        }
        rendered = json.dumps(envelope, indent=2) + "\n"
        if args.out:
            out_p = Path(args.out)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(rendered, encoding="utf-8")
        print(rendered, end="")
        return 0 if all_ok else 1

    try:
        kernel, initrd, rootfs_sqfs = resolve_guest_paths(args)
    except ValueError as err:
        sys.stderr.write(f"curie-zfs-oracle: {err}\n")
        return 2

    if args.command == "generate":
        if args.pool_size_mb < 64:
            ap.error("--pool-size-mb must be >= 64 (OpenZFS minimum vdev size)")
        request = {
            "mode": "generate",
            "suite": args.suite,
            "pool_size_mb": args.pool_size_mb,
        }
        # Reserve enough ext4 exchange space for all generated pools + corrupt copies + zdb text.
        pool_count = {"all": 7, "bootfs": 2}.get(args.suite, 4)
        exchange_mb = max(320, pool_count * args.pool_size_mb + 128)
        out_dir = Path(args.out).resolve()

        if args.dry_run:
            print(
                json.dumps(
                    {
                        "dry_run": True,
                        "request": request,
                        "exchange_mb": exchange_mb,
                        "out": str(out_dir),
                        "guest": {
                            "kernel": str(kernel),
                            "initrd": str(initrd),
                            "rootfs": str(rootfs_sqfs),
                        },
                    },
                    indent=2,
                )
            )
            return 0

        with tempfile.TemporaryDirectory(prefix="curie-zfs-oracle.") as td:
            work = Path(td)
            stage = work / "stage"
            stage.mkdir()
            (stage / "request.json").write_text(json.dumps(request, indent=2), encoding="utf-8")
            exchange_img = work / "exchange.ext4"
            make_exchange_ext4(stage, exchange_img, exchange_mb)

            fc_cmd = build_firecracker_invocation(
                fc_bin=args.firecracker_runner,
                kernel=kernel,
                initrd=initrd,
                rootfs_sqfs=rootfs_sqfs,
                exchange_img=exchange_img,
                timeout_s=args.timeout,
                vcpus=args.vcpus,
                mem_mib=args.mem_mib,
                log_path=Path(args.log) if args.log else None,
            )
            rc = subprocess.call(fc_cmd)
            if rc != 0:
                return rc

            extracted = work / "out"
            extract_exchange_ext4(exchange_img, extracted)
            (extracted / "request.json").unlink(missing_ok=True)
            out_dir.mkdir(parents=True, exist_ok=True)
            for item in sorted(extracted.iterdir()):
                dst = out_dir / item.name
                if dst.exists():
                    if dst.is_dir():
                        shutil.rmtree(dst)
                    else:
                        dst.unlink()
                shutil.move(str(item), str(dst))

            manifest_path = out_dir / "manifest.json"
            if not manifest_path.is_file():
                sys.stderr.write("curie-zfs-oracle: guest exited 0 but manifest.json is missing\n")
                return 1
            print(f"PASS: OpenZFS oracle fixtures written to {out_dir} (manifest: {manifest_path})")
            return 0

    if args.command in ("verify", "verify-image"):
        pool_srcs = [Path(p).resolve() for p in args.pool_img] + [Path(p).resolve() for p in args.extra_disk]
        try:
            child_key_specs = parse_child_key_specs(args.child_key)
        except ValueError as err:
            sys.stderr.write(f"curie-zfs-oracle: {err}\n")
            return 2
        if args.passphrase is not None and args.passphrase_file is not None:
            sys.stderr.write(
                "curie-zfs-oracle: cannot specify both --passphrase and --passphrase-file\n"
            )
            return 2
        passphrase = args.passphrase
        if not args.dry_run:
            for pool_src in pool_srcs:
                if not pool_src.is_file():
                    sys.stderr.write(f"curie-zfs-oracle: missing pool image: {pool_src}\n")
                    return 2
            if args.key and not Path(args.key).is_file():
                sys.stderr.write(f"curie-zfs-oracle: missing raw key file: {args.key}\n")
                return 2
            if args.passphrase_file is not None:
                try:
                    passphrase = read_passphrase_file(Path(args.passphrase_file))
                except ValueError as err:
                    sys.stderr.write(f"curie-zfs-oracle: {err}\n")
                    return 2
            for dataset, key_path in child_key_specs:
                if not key_path.is_file():
                    sys.stderr.write(
                        f"curie-zfs-oracle: missing child key file for {dataset}: {key_path}\n"
                    )
                    return 2
        child_keys = [
            {"dataset": dataset, "key_file": f"child-key-{idx}.key"}
            for idx, (dataset, _key_path) in enumerate(child_key_specs)
        ]
        request = {
            "mode": "verify",
            "readonly": args.command == "verify-image",
            "pool_name": args.pool_name,
            "disk_count": len(pool_srcs),
            "has_raw_key": bool(args.key),
            "passphrase": passphrase,
            "child_keys": child_keys,
        }
        pool_mb = sum(
            max(64, int((p.stat().st_size if p.is_file() else 64 * 1024 * 1024) / (1024 * 1024)) + 1)
            for p in pool_srcs
        )
        exchange_mb = max(128, pool_mb + 64)

        if args.dry_run:
            print(
                json.dumps(
                    {
                        "dry_run": True,
                        "request": {
                            k: (
                                "<redacted>"
                                if k == "passphrase" and (v or args.passphrase_file is not None)
                                else v
                            )
                            for k, v in request.items()
                        },
                        "pool_img": str(pool_srcs[0]),
                        "pool_imgs": [str(p) for p in pool_srcs],
                        "exchange_mb": exchange_mb,
                    },
                    indent=2,
                )
            )
            return 0

        with tempfile.TemporaryDirectory(prefix="curie-zfs-oracle.") as td:
            work = Path(td)
            stage = work / "stage"
            stage.mkdir()
            (stage / "request.json").write_text(json.dumps(request, indent=2), encoding="utf-8")
            shutil.copyfile(pool_srcs[0], stage / "pool.img")
            for idx, extra_src in enumerate(pool_srcs[1:], start=1):
                shutil.copyfile(extra_src, stage / f"pool-{idx}.img")
            if args.key:
                shutil.copyfile(Path(args.key), stage / "verify.key")
            for idx, (_dataset, key_path) in enumerate(child_key_specs):
                shutil.copyfile(key_path, stage / f"child-key-{idx}.key")

            exchange_img = work / "exchange.ext4"
            make_exchange_ext4(stage, exchange_img, exchange_mb)

            fc_cmd = build_firecracker_invocation(
                fc_bin=args.firecracker_runner,
                kernel=kernel,
                initrd=initrd,
                rootfs_sqfs=rootfs_sqfs,
                exchange_img=exchange_img,
                timeout_s=args.timeout,
                vcpus=args.vcpus,
                mem_mib=args.mem_mib,
                log_path=Path(args.log) if args.log else None,
            )
            rc = subprocess.call(fc_cmd)

            extracted = work / "out"
            extract_exchange_ext4(exchange_img, extracted)
            report_src = extracted / "verify-report.json"
            if report_src.is_file():
                report_text = report_src.read_text(encoding="utf-8")
                if args.out:
                    out_p = Path(args.out)
                    out_p.parent.mkdir(parents=True, exist_ok=True)
                    out_p.write_text(report_text, encoding="utf-8")
                else:
                    print(report_text)
            return rc

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
