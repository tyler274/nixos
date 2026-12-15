#!/usr/bin/env python3
"""Guest-side OpenZFS ZTS Oracle workload running inside Firecracker KVM.

Executes inside the Firecracker guest with real `zfs.ko` loaded and `/dev/vdb`
mounted at `/exchange`. Generates deterministic OpenZFS loopback pool fixtures
or imports/scrubs/zdb-verifies an external `moss-zfs` pool image.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Sequence

import curie_zfs_oracle as host_mod

EXCHANGE = Path("/exchange")
MNT_ROOT = Path("/tmp/zfs-mnt")


def run(cmd: Sequence[str], check: bool = True, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=check, text=True, input=input_text, capture_output=True)


def attach_loop(img: Path) -> str:
    proc = run(["losetup", "-f", "--show", str(img)])
    return proc.stdout.strip()


def detach_loop(dev: str) -> None:
    run(["losetup", "-d", dev], check=False)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def inventory_tree(root: Path) -> list[dict]:
    entries: list[dict] = []
    for cur, dirs, files in os.walk(root):
        dirs.sort()
        files.sort()
        cur_p = Path(cur)
        for name in dirs:
            p = cur_p / name
            rel = str(p.relative_to(root))
            if p.is_symlink():
                entries.append({"path": rel, "type": "symlink", "target": os.readlink(p)})
            else:
                entries.append({"path": rel, "type": "dir"})
        for name in files:
            p = cur_p / name
            rel = str(p.relative_to(root))
            if p.is_symlink():
                entries.append({"path": rel, "type": "symlink", "target": os.readlink(p)})
            else:
                st = p.stat()
                entry: dict[str, object] = {
                    "path": rel,
                    "type": "file",
                    "size": st.st_size,
                    "sha256": sha256_file(p),
                }
                try:
                    xattrs = {
                        k: os.getxattr(p, k).decode("utf-8", errors="replace")
                        for k in sorted(os.listxattr(p))
                        if k.startswith("user.")
                    }
                    if xattrs:
                        entry["xattrs"] = xattrs
                except OSError:
                    pass
                entries.append(entry)
    return entries


def populate_plain_pool(pool: str, mnt: Path) -> list[str]:
    run(["zfs", "create", f"{pool}/nested"])
    root_dir = mnt / pool
    nested_dir = mnt / pool / "nested"

    (root_dir / "hello.txt").write_text("Hello from real OpenZFS on Firecracker!\n", encoding="utf-8")
    (root_dir / "multi_block.bin").write_bytes(bytes((i * 31 + 7) & 0xFF for i in range(300_000)))
    (root_dir / "dir" / "sub").mkdir(parents=True)
    (root_dir / "dir" / "sub" / "nested.txt").write_text("nested directory file\n", encoding="utf-8")
    os.symlink("hello.txt", root_dir / "link_hello")
    os.symlink("/nix/store", root_dir / "link_abs")

    # Sparse file with 1 MiB hole + tail payload.
    sparse = root_dir / "sparse.bin"
    with sparse.open("wb") as fh:
        fh.write(b"SPARSE_HEAD")
        fh.seek(1024 * 1024)
        fh.write(b"SPARSE_TAIL")

    # Extended attribute stored via xattr=sa.
    try:
        os.setxattr(root_dir / "hello.txt", "user.curie_oracle", b"openzfs-sa-xattr")
    except OSError:
        pass

    (nested_dir / "base.txt").write_text("snapshot baseline content\n", encoding="utf-8")
    run(["zfs", "snapshot", f"{pool}/nested@snap1"])
    run(["zfs", "clone", f"{pool}/nested@snap1", f"{pool}/clone1"])
    (mnt / pool / "clone1" / "clone_delta.txt").write_text("cow clone modification\n", encoding="utf-8")
    return [pool, f"{pool}/nested", f"{pool}/clone1"]


def populate_compressed_pool(pool: str, mnt: Path) -> list[str]:
    run(["zfs", "create", "-o", "compression=lz4", "-o", "checksum=sha256", f"{pool}/lz4"])
    run(["zfs", "create", "-o", "compression=zstd", "-o", "checksum=blake3", f"{pool}/zstd"])
    payload = ("Curie Moss-ZFS differential oracle compressible text block.\n" * 2048).encode("utf-8")
    (mnt / pool / "lz4" / "text_lz4.txt").write_bytes(payload)
    (mnt / pool / "zstd" / "text_zstd.txt").write_bytes(payload)
    (mnt / pool / "zstd" / "incompressible.bin").write_bytes(
        hashlib.sha256(b"seed").digest() * 1024
    )
    run(["zfs", "snapshot", f"{pool}/zstd@s1"])
    run(["zfs", "clone", f"{pool}/zstd@s1", f"{pool}/zstd_clone"])
    (mnt / pool / "zstd_clone" / "extra.txt").write_text("cloned zstd blake3 file\n", encoding="utf-8")
    return [pool, f"{pool}/lz4", f"{pool}/zstd", f"{pool}/zstd_clone"]


def populate_encrypted_pool(pool: str, mnt: Path, label: str) -> list[str]:
    run(["zfs", "create", f"{pool}/child"])
    (mnt / pool / "secret.txt").write_text(f"encrypted payload ({label})\n", encoding="utf-8")
    (mnt / pool / "child" / "child_secret.bin").write_bytes(bytes((i * 17 + 3) & 0xFF for i in range(65536)))
    run(["zfs", "snapshot", f"{pool}/child@enc1"])
    return [pool, f"{pool}/child"]


def build_pool_fixture(
    name: str,
    pool_size_mb: int,
    create_opts: Sequence[str],
    populate_fn,
    input_text: str | None = None,
) -> dict:
    img = EXCHANGE / f"{name}.img"
    with img.open("wb") as fh:
        fh.truncate(pool_size_mb * 1024 * 1024)

    loop_dev = attach_loop(img)
    mnt = MNT_ROOT / name
    mnt.mkdir(parents=True, exist_ok=True)
    try:
        cmd = [
            "zpool",
            "create",
            "-f",
            "-o",
            "ashift=12",
            "-o",
            "cachefile=none",
            "-R",
            str(mnt),
            *create_opts,
            name,
            loop_dev,
        ]
        run(cmd, input_text=input_text)
        datasets = populate_fn(name, mnt)
        run(["zpool", "sync", name])
        files_manifest = inventory_tree(mnt / name)
        status_out = run(["zpool", "status", "-v", name]).stdout
        run(["zpool", "export", name])

        zdb_bbcc_proc = run(["zdb", "-e", "-p", "/dev", "-bbcc", name])
        zdb_bbcc_out = (zdb_bbcc_proc.stdout + "\n" + zdb_bbcc_proc.stderr).strip() + "\n"

        zdb_l_out = run(["zdb", "-lu", str(img)]).stdout
        (EXCHANGE / f"zdb-l-{name}.txt").write_text(zdb_l_out, encoding="utf-8")
        (EXCHANGE / f"zdb-bbcc-{name}.txt").write_text(zdb_bbcc_out, encoding="utf-8")
        (EXCHANGE / f"zpool-status-{name}.txt").write_text(status_out, encoding="utf-8")

        return {
            "name": name,
            "image": img.name,
            "size_bytes": img.stat().st_size,
            "datasets": datasets,
            "labels": host_mod.parse_zdb_labels(zdb_l_out),
            "zdb_bbcc": host_mod.parse_zdb_bbcc(zdb_bbcc_out),
            "files": files_manifest,
        }
    finally:
        detach_loop(loop_dev)


def handle_generate(req: dict) -> int:
    suite = req.get("suite", "all")
    pool_size_mb = int(req.get("pool_size_mb", 64))

    zfs_ver = run(["zfs", "--version"]).stdout.strip().splitlines()[0]
    print(f"==> curie-zfs-oracle generate suite={suite} pool_size_mb={pool_size_mb} ({zfs_ver})")

    pools: list[dict] = []

    plain_info = build_pool_fixture(
        name="plain",
        pool_size_mb=pool_size_mb,
        create_opts=[
            "-O",
            "compression=off",
            "-O",
            "checksum=fletcher4",
            "-O",
            "xattr=sa",
            "-O",
            "atime=off",
        ],
        populate_fn=populate_plain_pool,
    )
    pools.append(plain_info)

    if suite == "all":
        pools.append(
            build_pool_fixture(
                name="compressed",
                pool_size_mb=pool_size_mb,
                create_opts=[
                    "-O",
                    "compression=lz4",
                    "-O",
                    "checksum=sha256",
                    "-O",
                    "xattr=sa",
                    "-O",
                    "atime=off",
                ],
                populate_fn=populate_compressed_pool,
            )
        )

        # Deterministic 32-byte raw key for reproducible native AES-256-GCM test pool.
        raw_key_path = EXCHANGE / "encrypted-raw.key"
        raw_key_path.write_bytes(hashlib.sha256(b"curie-moss-zfs-oracle-raw-key-v1").digest())
        pools.append(
            build_pool_fixture(
                name="encraw",
                pool_size_mb=pool_size_mb,
                create_opts=[
                    "-O",
                    "encryption=aes-256-gcm",
                    "-O",
                    "keyformat=raw",
                    "-O",
                    f"keylocation=file://{raw_key_path}",
                    "-O",
                    "compression=zstd",
                    "-O",
                    "checksum=blake3",
                    "-O",
                    "xattr=sa",
                    "-O",
                    "atime=off",
                ],
                populate_fn=lambda p, m: populate_encrypted_pool(p, m, "raw"),
            )
        )

        passphrase = "curie-zfs-oracle-passphrase"
        (EXCHANGE / "encrypted-passphrase.txt").write_text(passphrase + "\n", encoding="utf-8")
        pools.append(
            build_pool_fixture(
                name="encpass",
                pool_size_mb=pool_size_mb,
                create_opts=[
                    "-O",
                    "encryption=aes-256-gcm",
                    "-O",
                    "keyformat=passphrase",
                    "-O",
                    "keylocation=prompt",
                    "-O",
                    "compression=lz4",
                    "-O",
                    "checksum=sha256",
                    "-O",
                    "xattr=sa",
                    "-O",
                    "atime=off",
                ],
                populate_fn=lambda p, m: populate_encrypted_pool(p, m, "passphrase"),
                input_text=f"{passphrase}\n{passphrase}\n",
            )
        )

    # Generate deterministic bit-flip negative fixtures from plain.img.
    plain_img = EXCHANGE / "plain.img"
    plain_size = plain_img.stat().st_size
    lbl_offs = host_mod.label_offsets(plain_size)
    ashift = plain_info["labels"].get("ashift") or 12
    ub_slot = (plain_info["labels"].get("active_uberblock") or {}).get("slot", 0)
    ub_stride = host_mod.uberblock_slot_size(ashift)

    corrupt_fixtures: list[dict] = []

    c_l0 = EXCHANGE / "corrupt-label0.img"
    l0_flip = [lbl_offs[0] + host_mod.NVLIST_OFFSET + 256]
    host_mod.flip_bytes_copy(plain_img, c_l0, l0_flip)
    corrupt_fixtures.append(
        {
            "name": "corrupt-label0",
            "image": c_l0.name,
            "kind": "single-label-nvlist-bitflip",
            "flipped_offsets": l0_flip,
            "expected": "label 0 checksum fails; fallback to labels 1-3 succeeds",
        }
    )

    c_all = EXCHANGE / "corrupt-all-labels.img"
    all_flips = [off + host_mod.NVLIST_OFFSET + 256 for off in lbl_offs]
    host_mod.flip_bytes_copy(plain_img, c_all, all_flips)
    corrupt_fixtures.append(
        {
            "name": "corrupt-all-labels",
            "image": c_all.name,
            "kind": "all-labels-nvlist-bitflip",
            "flipped_offsets": all_flips,
            "expected": "all 4 vdev labels fail zio_eck_t checksum verification",
        }
    )

    c_ub = EXCHANGE / "corrupt-uberblock.img"
    ub_flips = [off + host_mod.UBERBLOCK_ARRAY_OFFSET + ub_slot * ub_stride + 16 for off in lbl_offs]
    host_mod.flip_bytes_copy(plain_img, c_ub, ub_flips)
    corrupt_fixtures.append(
        {
            "name": "corrupt-uberblock",
            "image": c_ub.name,
            "kind": "active-uberblock-bitflip-all-labels",
            "flipped_offsets": ub_flips,
            "active_slot": ub_slot,
            "ub_stride": ub_stride,
            "expected": "highest-txg uberblock fails checksum across all 4 labels; older valid txg elected",
        }
    )

    manifest = {
        "openzfs_version": zfs_ver,
        "suite": suite,
        "pools": pools,
        "corrupt_fixtures": corrupt_fixtures,
        "keys": {
            "encraw": "encrypted-raw.key" if suite == "all" else None,
            "encpass": "encrypted-passphrase.txt" if suite == "all" else None,
        },
    }
    (EXCHANGE / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"PASS: generated {len(pools)} pools + {len(corrupt_fixtures)} corrupt fixtures")
    return 0


def handle_verify(req: dict) -> int:
    pool_img = EXCHANGE / "pool.img"
    if not pool_img.is_file():
        print("FAIL: missing /exchange/pool.img", file=sys.stderr)
        return 2

    zdb_l_proc = run(["zdb", "-lu", str(pool_img)], check=False)
    labels = host_mod.parse_zdb_labels(zdb_l_proc.stdout)
    pool_name = req.get("pool_name") or labels.get("pool_name")
    if not pool_name:
        report = {
            "verified": False,
            "error": "Could not determine pool name from zdb -l",
            "labels": labels,
            "zdb_l_rc": zdb_l_proc.returncode,
        }
        (EXCHANGE / "verify-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        return 1

    loop_dev = attach_loop(pool_img)
    mnt = MNT_ROOT / "verify"
    mnt.mkdir(parents=True, exist_ok=True)
    imported = False
    try:
        imp = run(["zpool", "import", "-f", "-d", loop_dev, "-R", str(mnt), pool_name], check=False)
        if imp.returncode != 0:
            report = {
                "verified": False,
                "pool_name": pool_name,
                "labels": labels,
                "import_rc": imp.returncode,
                "import_stderr": imp.stderr,
            }
            (EXCHANGE / "verify-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            return 1
        imported = True

        if req.get("has_raw_key") and (EXCHANGE / "verify.key").is_file():
            run(["zfs", "load-key", "-L", f"file://{EXCHANGE / 'verify.key'}", pool_name])
            run(["zfs", "mount", "-a"], check=False)
        elif req.get("passphrase"):
            run(["zfs", "load-key", pool_name], input_text=req["passphrase"] + "\n")
            run(["zfs", "mount", "-a"], check=False)

        scrub = run(["zpool", "scrub", "-w", pool_name], check=False)
        status = run(["zpool", "status", "-v", pool_name], check=False)
        status_clean = "No known data errors" in status.stdout and "DEGRADED" not in status.stdout and "FAULTED" not in status.stdout

        files = inventory_tree(mnt / pool_name) if (mnt / pool_name).is_dir() else []

        # Export cleanly before running `zdb -e -p /dev -bbcc` on the quiescent on-disk state.
        run(["zpool", "export", pool_name], check=False)
        imported = False

        zdb_bbcc = run(["zdb", "-e", "-p", "/dev", "-bbcc", pool_name], check=False)
        zdb_bbcc_combined = (zdb_bbcc.stdout + "\n" + zdb_bbcc.stderr).strip() + "\n"
        bbcc_parsed = host_mod.parse_zdb_bbcc(zdb_bbcc_combined)
        verified = (
            scrub.returncode == 0
            and status.returncode == 0
            and zdb_bbcc.returncode == 0
            and status_clean
            and bbcc_parsed["verified_clean"]
        )
        report = {
            "verified": verified,
            "pool_name": pool_name,
            "labels": labels,
            "zdb_bbcc": bbcc_parsed,
            "zdb_bbcc_rc": zdb_bbcc.returncode,
            "status_clean": status_clean,
            "zpool_status": status.stdout,
            "files": files,
        }
        (EXCHANGE / "verify-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"VERIFY pool={pool_name} verified={verified} checksum_errors={bbcc_parsed['checksum_errors']} leaked={bbcc_parsed['leaked_bytes']}")
        return 0 if verified else 1
    finally:
        if imported:
            run(["zpool", "export", pool_name], check=False)
        detach_loop(loop_dev)


def main() -> int:
    req_path = EXCHANGE / "request.json"
    if not req_path.is_file():
        print("FAIL: missing /exchange/request.json", file=sys.stderr)
        return 2
    req = json.loads(req_path.read_text(encoding="utf-8"))
    mode = req.get("mode")
    if mode == "generate":
        return handle_generate(req)
    if mode == "verify":
        return handle_verify(req)
    print(f"FAIL: unknown mode: {mode!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
