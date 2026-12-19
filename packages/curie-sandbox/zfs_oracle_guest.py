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
import stat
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


def read_user_xattrs(path: Path) -> dict[str, str]:
    try:
        return {
            k: os.getxattr(path, k, follow_symlinks=False).decode("utf-8", errors="replace")
            for k in sorted(os.listxattr(path, follow_symlinks=False))
            if k.startswith("user.")
        }
    except OSError:
        return {}


def inventory_tree(root: Path) -> list[dict]:
    entries: list[dict] = []
    for cur, dirs, files in os.walk(root):
        dirs.sort()
        files.sort()
        cur_p = Path(cur)
        for name in dirs:
            p = cur_p / name
            rel = str(p.relative_to(root))
            lst = p.lstat()
            if p.is_symlink():
                entries.append(
                    {
                        "path": rel,
                        "type": "symlink",
                        "target": os.readlink(p),
                        "ino": lst.st_ino,
                    }
                )
            else:
                entry: dict[str, object] = {
                    "path": rel,
                    "type": "dir",
                    "ino": lst.st_ino,
                    "nlink": lst.st_nlink,
                    "mode": oct(stat.S_IMODE(lst.st_mode)),
                }
                xattrs = read_user_xattrs(p)
                if xattrs:
                    entry["xattrs"] = xattrs
                entries.append(entry)
        for name in files:
            p = cur_p / name
            rel = str(p.relative_to(root))
            lst = p.lstat()
            if p.is_symlink():
                entries.append(
                    {
                        "path": rel,
                        "type": "symlink",
                        "target": os.readlink(p),
                        "ino": lst.st_ino,
                    }
                )
            else:
                entry = {
                    "path": rel,
                    "type": "file",
                    "ino": lst.st_ino,
                    "nlink": lst.st_nlink,
                    "mode": oct(stat.S_IMODE(lst.st_mode)),
                    "size": lst.st_size,
                    "sha256": sha256_file(p),
                }
                xattrs = read_user_xattrs(p)
                if xattrs:
                    entry["xattrs"] = xattrs
                entries.append(entry)
    return entries


def list_zfs_datasets_and_snapshots(pool: str) -> list[dict]:
    proc = run(
        ["zfs", "list", "-H", "-p", "-r", "-t", "all", "-o", "name,type,used,refer,origin", pool],
        check=False,
    )
    out: list[dict] = []
    if proc.returncode != 0:
        return out
    for line in proc.stdout.splitlines():
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) != 5:
            raise RuntimeError(f"Malformed zfs list output line (expected 5 fields): {line!r}")
        out.append(
            {
                "name": parts[0],
                "type": parts[1],
                "used": int(parts[2]) if parts[2].isdigit() else parts[2],
                "refer": int(parts[3]) if parts[3].isdigit() else parts[3],
                "origin": None if parts[4] == "-" else parts[4],
            }
        )
    return out


def populate_plain_pool(pool: str, mnt: Path) -> list[str]:
    run(["zfs", "create", f"{pool}/nested"])
    run(["zfs", "create", f"{pool}/nested/deep"])
    root_dir = mnt / pool
    nested_dir = mnt / pool / "nested"
    deep_dir = mnt / pool / "nested" / "deep"

    hello = root_dir / "hello.txt"
    hello.write_text("Hello from real OpenZFS on Firecracker!\n", encoding="utf-8")
    (root_dir / "multi_block.bin").write_bytes(bytes((i * 31 + 7) & 0xFF for i in range(300_000)))
    (root_dir / "dir" / "sub").mkdir(parents=True)
    (root_dir / "dir" / "sub" / "nested.txt").write_text("nested directory file\n", encoding="utf-8")
    os.symlink("hello.txt", root_dir / "link_hello")
    os.symlink("/nix/store", root_dir / "link_abs")

    # POSIX hardlinks (same inode / ZPL object ID across root and subdirectory, nlink=3).
    hl_a = root_dir / "hardlink_a.txt"
    hl_a.write_text("shared inode via POSIX hardlinks\n", encoding="utf-8")
    os.link(hl_a, root_dir / "hardlink_b.txt")
    os.link(hl_a, root_dir / "dir" / "hardlink_c.txt")

    # Explicit POSIX permission modes for ZPL mode-bit verification.
    exec_sh = root_dir / "executable.sh"
    exec_sh.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    os.chmod(exec_sh, 0o755)
    ro_txt = root_dir / "readonly.txt"
    ro_txt.write_text("read-only zpl file\n", encoding="utf-8")
    os.chmod(ro_txt, 0o444)

    # Sparse file with 1 MiB hole + tail payload, plus multi-hole indirect sparse file.
    sparse = root_dir / "sparse.bin"
    with sparse.open("wb") as fh:
        fh.write(b"SPARSE_HEAD")
        fh.seek(1024 * 1024)
        fh.write(b"SPARSE_TAIL")

    sparse_multi = root_dir / "sparse_multi.bin"
    with sparse_multi.open("wb") as fh:
        fh.write(b"MULTI_HEAD_0000\n")
        fh.seek(256 * 1024)
        fh.write(b"MULTI_MID_256K\n")
        fh.seek(1280 * 1024)
        fh.write(b"MULTI_TAIL_1280K\n")

    # Fat-ZAP directory: 80 entries with long names deterministically promotes
    # OpenZFS Micro-ZAP -> Fat-ZAP (ZBT_HEADER + hash leaf blocks).
    fat_dir = root_dir / "fat_zap_dir"
    fat_dir.mkdir()
    for i in range(80):
        fname = f"entry_{i:03d}_long_filename_to_promote_microzap_to_fatzap.txt"
        (fat_dir / fname).write_text(f"fat-zap entry {i}\n", encoding="utf-8")

    # Multiple SA xattrs (short + 320-byte spill xattr + directory SA xattr).
    try:
        os.setxattr(hello, "user.curie_oracle", b"openzfs-sa-xattr")
        os.setxattr(hello, "user.curie_long", b"X" * 320)
        os.setxattr(root_dir / "dir", "user.dir_tag", b"zpl-dir-sa-xattr")
    except OSError:
        pass

    # Nested 3-level dataset + snapshot-only deleted file for historical snapshot reads.
    (deep_dir / "deep_file.txt").write_text("three-level nested dataset payload\n", encoding="utf-8")
    os.symlink("../base.txt", deep_dir / "link_parent_base")

    (nested_dir / "base.txt").write_text("snapshot baseline content\n", encoding="utf-8")
    (nested_dir / "ephemeral_in_snap1.txt").write_text("only exists in snap1 and clone1\n", encoding="utf-8")
    run(["zfs", "snapshot", f"{pool}/nested@snap1"])
    run(["zfs", "clone", f"{pool}/nested@snap1", f"{pool}/clone1"])
    (mnt / pool / "clone1" / "clone_delta.txt").write_text("cow clone modification\n", encoding="utf-8")

    # Diverge live plain/nested after @snap1 so snap1 != live HEAD.
    (nested_dir / "ephemeral_in_snap1.txt").unlink()
    (nested_dir / "base.txt").write_text("updated live content after snap1\n", encoding="utf-8")
    run(["zfs", "snapshot", f"{pool}/nested@snap2"])
    return [pool, f"{pool}/nested", f"{pool}/nested/deep", f"{pool}/clone1"]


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
    secret = mnt / pool / "secret.txt"
    secret.write_text(f"encrypted payload ({label})\n", encoding="utf-8")
    os.link(secret, mnt / pool / "secret_hardlink.txt")
    os.symlink("secret.txt", mnt / pool / "secret_link")
    try:
        os.setxattr(secret, "user.enc_xattr", f"encrypted-sa-{label}".encode("utf-8"))
    except OSError:
        pass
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
        zfs_objects = list_zfs_datasets_and_snapshots(name)
        snapshot_files: dict[str, list[dict]] = {}
        for obj in zfs_objects:
            if obj["type"] == "snapshot" and "@" in obj["name"]:
                ds_name, snap_name = obj["name"].split("@", 1)
                snap_root = mnt / ds_name / ".zfs" / "snapshot" / snap_name
                if snap_root.is_dir():
                    snapshot_files[obj["name"]] = inventory_tree(snap_root)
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
            "zfs_objects": zfs_objects,
            "labels": host_mod.parse_zdb_labels(zdb_l_out),
            "zdb_bbcc": host_mod.parse_zdb_bbcc(zdb_bbcc_out),
            "files": files_manifest,
            "snapshot_files": snapshot_files,
        }
    finally:
        detach_loop(loop_dev)


def locked_boot_properties(name: str) -> dict:
    # Reimport without mounting or loading keys so the oracle sees only the MOS.
    dev = attach_loop(EXCHANGE / f"{name}.img")
    try:
        run(["zpool", "import", "-N", "-o", "readonly=on", "-o", "cachefile=none", "-d", dev, name])
        try:
            bootfs = run(["zpool", "get", "-H", "-o", "value", "bootfs", name]).stdout.strip()
            props = {prop: run(["zfs", "get", "-H", "-o", "value", prop, bootfs]).stdout.strip()
                     for prop in ("encryptionroot", "keystatus", "mounted", "canmount")}
            return {"bootfs": bootfs, **props}
        finally:
            run(["zpool", "export", name])
    finally:
        detach_loop(dev)


def build_raw_fixture(name: str, pool_size_mb: int, raw_key_path: Path, canmount: str | None = None) -> dict:
    def populate(pool: str, mnt: Path) -> list[str]:
        datasets = populate_encrypted_pool(pool, mnt, "raw")
        if canmount is not None:
            # Populate while mounted; noauto should only skip the child on reimport.
            run(["zpool", "set", f"bootfs={pool}/child", pool])
            run(["zfs", "set", f"canmount={canmount}", f"{pool}/child"])
        return datasets

    info = build_pool_fixture(
        name=name,
        pool_size_mb=pool_size_mb,
        create_opts=[
            "-O", "encryption=aes-256-gcm",
            "-O", "keyformat=raw",
            "-O", f"keylocation=file://{raw_key_path}",
            "-O", "compression=zstd",
            "-O", "checksum=blake3",
            "-O", "xattr=sa",
            "-O", "atime=off",
        ],
        populate_fn=populate,
    )
    if canmount is not None:
        info.update(locked_boot_properties(name), expected_keyed_verify=canmount == "on")
    return info


def handle_generate(req: dict) -> int:
    suite = req.get("suite", "all")
    pool_size_mb = int(req.get("pool_size_mb", 64))

    zfs_ver = run(["zfs", "--version"]).stdout.strip().splitlines()[0]
    print(f"==> curie-zfs-oracle generate suite={suite} pool_size_mb={pool_size_mb} ({zfs_ver})")

    pools: list[dict] = []
    corrupt_fixtures: list[dict] = []
    keys = {}
    if suite in ("all", "bootfs"):
        raw_key_path = EXCHANGE / "encrypted-raw.key"
        raw_key_path.write_bytes(hashlib.sha256(b"curie-moss-zfs-oracle-raw-key-v1").digest())

    if suite == "bootfs":
        for name, canmount in (("encboot", "on"), ("encskip", "noauto")):
            pools.append(build_raw_fixture(name, pool_size_mb, raw_key_path, canmount))
            keys[name] = raw_key_path.name
        return write_manifest(zfs_ver, suite, pools, corrupt_fixtures, keys)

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

        pools.append(build_raw_fixture("encraw", pool_size_mb, raw_key_path))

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

    if suite == "m5b":
        # 3-disk sparse loopback RAIDZ1 fixture for ZFS-M5b verification.
        vdevs = []
        disk_names = []
        for idx in range(3):
            dname = f"raidz1-d{idx}.img"
            dpath = EXCHANGE / dname
            subprocess.run(["truncate", "-s", f"{pool_size_mb}M", str(dpath)], check=True)
            vdevs.append(attach_loop(dpath))
            disk_names.append(dname)
        mnt = MNT_ROOT / "raidz1"
        mnt.mkdir(parents=True, exist_ok=True)
        try:
            run(
                [
                    "zpool",
                    "create",
                    "-f",
                    "-o",
                    "ashift=12",
                    "-R",
                    str(mnt),
                    "-O",
                    "compression=lz4",
                    "-O",
                    "xattr=sa",
                    "-O",
                    "atime=off",
                    "m5b_raidz1",
                    "raidz1",
                    *vdevs,
                ]
            )
            root = mnt / "m5b_raidz1"
            (root / "hello.txt").write_text("Hello RAIDZ1 ZFS-M5b!\n", encoding="utf-8")
            (root / "sub").mkdir(exist_ok=True)
            (root / "sub" / "pattern.bin").write_bytes(bytes((i * 17) & 0xFF for i in range(16384)))
            files = inventory_tree(root)
            zpool_status = run(["zpool", "status", "-v", "m5b_raidz1"]).stdout
            run(["zpool", "export", "m5b_raidz1"])
            zdb_l = run(["zdb", "-lu", vdevs[0]]).stdout
            zdb_bbcc = run(["zdb", "-e", "-p", "/dev", "-bbcc", "m5b_raidz1"], check=False)
            zdb_bbcc_out = (zdb_bbcc.stdout + "\n" + zdb_bbcc.stderr).strip() + "\n"
            bbcc_parsed = host_mod.parse_zdb_bbcc(zdb_bbcc_out)
            pools.append(
                {
                    "name": "m5b_raidz1",
                    "images": disk_names,
                    "topology": "raidz1",
                    "labels": host_mod.parse_zdb_labels(zdb_l),
                    "zdb_bbcc": bbcc_parsed,
                    "zpool_status": zpool_status,
                    "files": files,
                }
            )
        finally:
            for ld in vdevs:
                detach_loop(ld)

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

    keys = {
        "encraw": "encrypted-raw.key" if suite == "all" else None,
        "encpass": "encrypted-passphrase.txt" if suite == "all" else None,
    }
    return write_manifest(zfs_ver, suite, pools, corrupt_fixtures, keys)


def write_manifest(zfs_ver: str, suite: str, pools: list[dict], corrupt_fixtures: list[dict], keys: dict) -> int:
    manifest = {
        "openzfs_version": zfs_ver,
        "suite": suite,
        "pools": pools,
        "corrupt_fixtures": corrupt_fixtures,
        "keys": keys,
    }
    (EXCHANGE / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"PASS: generated {len(pools)} pools + {len(corrupt_fixtures)} corrupt fixtures")
    return 0


def handle_verify(req: dict) -> int:
    disk_count = max(1, int(req.get("disk_count", 1)))
    disk_imgs = [EXCHANGE / "pool.img"] + [EXCHANGE / f"pool-{idx}.img" for idx in range(1, disk_count)]
    for img in disk_imgs:
        if not img.is_file():
            print(f"FAIL: missing {img}", file=sys.stderr)
            return 2

    zdb_l_proc = run(["zdb", "-lu", str(disk_imgs[0])], check=False)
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

    loop_devs = [attach_loop(img) for img in disk_imgs]
    mnt = MNT_ROOT / "verify"
    mnt.mkdir(parents=True, exist_ok=True)
    imported = False
    readonly = bool(req.get("readonly", False))
    try:
        imp_cmd = ["zpool", "import", "-f", "-d", "/dev", "-R", str(mnt)]
        if readonly:
            imp_cmd.extend(["-o", "readonly=on"])
        imp_cmd.append(pool_name)
        imp = run(imp_cmd, check=False)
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

        root_dataset = pool_name
        if req.get("has_raw_key") or req.get("passphrase"):
            bootfs = run(["zpool", "get", "-H", "-o", "value", "bootfs", pool_name], check=False)
            if bootfs.stdout.strip() != "-":
                root_dataset = bootfs.stdout.strip()
            # An encrypted boot filesystem may inherit its key from an ancestor.
            key = run(["zfs", "get", "-H", "-o", "value", "encryptionroot", root_dataset], check=False)
            key_root = key.stdout.strip()
            if (bootfs.returncode or key.returncode or not key_root or key_root == "-"
                    or not (root_dataset + "/").startswith(key_root + "/")
                    or not (key_root + "/").startswith(pool_name + "/")):
                report = {
                    "verified": False,
                    "pool_name": pool_name,
                    "root_dataset": root_dataset,
                    "error": "Cannot resolve encrypted boot filesystem",
                }
                (EXCHANGE / "verify-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
                return 1
            if req.get("has_raw_key"):
                run(["zfs", "load-key", "-L", f"file://{EXCHANGE / 'verify.key'}", key_root])
            else:
                run(["zfs", "load-key", key_root], input_text=req["passphrase"] + "\n")

        child_keys = req.get("child_keys") or []
        loaded_children: list[str] = []
        for item in child_keys:
            dataset = str(item.get("dataset") or "")
            key_file = str(item.get("key_file") or "")
            key_path = EXCHANGE / key_file
            if (
                not dataset
                or (dataset != pool_name and not dataset.startswith(pool_name + "/"))
                or "/" in key_file
                or key_file in ("", ".", "..")
                or not key_path.is_file()
            ):
                report = {
                    "verified": False,
                    "pool_name": pool_name,
                    "error": "Invalid child encryption key request",
                    "child_dataset": dataset,
                }
                (EXCHANGE / "verify-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
                return 1
            load = run(["zfs", "load-key", "-L", f"file://{key_path}", dataset], check=False)
            if load.returncode:
                report = {
                    "verified": False,
                    "pool_name": pool_name,
                    "child_dataset": dataset,
                    "error": "Child encryption key load or mount failed",
                    "load_key_rc": load.returncode,
                }
                (EXCHANGE / "verify-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
                return 1
            loaded_children.append(dataset)

        if req.get("has_raw_key") or req.get("passphrase") or loaded_children:
            # mount -a may succeed while skipping bootfs (e.g. canmount=noauto).
            mount = run(["zfs", "mount", "-a"], check=False)
            if req.get("has_raw_key") or req.get("passphrase"):
                mounted = run(["zfs", "get", "-H", "-o", "value", "mounted", root_dataset], check=False)
                if mount.returncode or mounted.returncode or mounted.stdout.strip() != "yes":
                    report = {
                        "verified": False,
                        "pool_name": pool_name,
                        "root_dataset": root_dataset,
                        "encryption_root": key_root,
                        "error": "Encrypted root mount verification failed",
                        "mount_rc": mount.returncode,
                        "mounted_rc": mounted.returncode,
                        "mounted": mounted.stdout.strip(),
                    }
                    (EXCHANGE / "verify-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
                    return 1
            for dataset in loaded_children:
                child_mount = run(["zfs", "mount", dataset], check=False)
                child_mounted = run(["zfs", "get", "-H", "-o", "value", "mounted", dataset], check=False)
                # mount -a may already have mounted the child; OpenZFS then reports "already mounted".
                if child_mounted.returncode or child_mounted.stdout.strip() != "yes":
                    report = {
                        "verified": False,
                        "pool_name": pool_name,
                        "child_dataset": dataset,
                        "error": "Child encryption key load or mount failed",
                        "mount_rc": child_mount.returncode,
                        "mounted_rc": child_mounted.returncode,
                        "mounted": child_mounted.stdout.strip(),
                    }
                    (EXCHANGE / "verify-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
                    return 1

        # A child that is its own encryption root stays unreadable until its key is loaded.
        # Do not treat a checksum-clean pool as verified while that child is locked.
        listed = run(
            ["zfs", "list", "-H", "-o", "name,encryptionroot,keystatus", "-t", "filesystem,volume", "-r", pool_name],
            check=False,
        )
        if listed.returncode:
            report = {
                "verified": False,
                "pool_name": pool_name,
                "error": "Could not list dataset encryption roots",
                "list_rc": listed.returncode,
            }
            (EXCHANGE / "verify-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            return 1
        for line in listed.stdout.splitlines():
            if not line:
                continue
            parts = line.split("\t")
            if len(parts) != 3:
                report = {
                    "verified": False,
                    "pool_name": pool_name,
                    "error": "Malformed zfs list encryption-root output",
                    "line": line,
                }
                (EXCHANGE / "verify-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
                return 1
            name, encryption_root, keystatus = parts
            if name != pool_name and encryption_root == name and keystatus != "available":
                report = {
                    "verified": False,
                    "pool_name": pool_name,
                    "child_dataset": name,
                    "error": "Locked child encryption root",
                    "keystatus": keystatus,
                }
                (EXCHANGE / "verify-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
                return 1

        if readonly:
            scrub_ok = True
        else:
            scrub = run(["zpool", "scrub", "-w", pool_name], check=False)
            scrub_ok = scrub.returncode == 0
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
            scrub_ok
            and status.returncode == 0
            and zdb_bbcc.returncode == 0
            and status_clean
            and bbcc_parsed["verified_clean"]
        )
        report = {
            "verified": verified,
            "pool_name": pool_name,
            "disk_count": len(disk_imgs),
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
        for ld in loop_devs:
            detach_loop(ld)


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
