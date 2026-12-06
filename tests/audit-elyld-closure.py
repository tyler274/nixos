#!/usr/bin/env python3
"""Strict .comment linker auditor for ElyLD-linked glibc, Linux kernel, modules, initrd, and NixOS closures."""

import argparse
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import tempfile


ELF_MAGIC = b"\x7fELF"


def is_elf(path: Path) -> bool:
    try:
        if path.is_symlink() or not path.is_file():
            return False
        with path.open("rb") as f:
            return f.read(4) == ELF_MAGIC
    except OSError:
        return False


def read_comment_bytes(data: bytes) -> str:
    with tempfile.NamedTemporaryFile(prefix="elyld-audit-", suffix=".elf", delete=True) as tmp:
        tmp.write(data)
        tmp.flush()
        return read_comment_path(Path(tmp.name))


def read_comment_path(path: Path) -> str:
    proc = subprocess.run(
        ["readelf", "-p", ".comment", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout + proc.stderr


def decompress_module(path: Path) -> bytes:
    name = path.name
    if name.endswith(".ko.zst"):
        return subprocess.check_output(["zstd", "-dc", str(path)])
    if name.endswith(".ko.xz"):
        return subprocess.check_output(["xz", "-dc", str(path)])
    if name.endswith(".ko.gz"):
        return subprocess.check_output(["gzip", "-dc", str(path)])
    return path.read_bytes()


def check_et_rel_bytes(data: bytes) -> tuple[bool, str]:
    with tempfile.NamedTemporaryFile(prefix="elyld-audit-", suffix=".ko", delete=True) as tmp:
        tmp.write(data)
        tmp.flush()
        proc = subprocess.run(
            ["readelf", "-h", tmp.name],
            capture_output=True,
            text=True,
            check=False,
        )
        out = proc.stdout + proc.stderr
        if proc.returncode != 0:
            return False, f"readelf -h failed: {out.strip()}"
        type_line = None
        for ln in out.splitlines():
            if "Type:" in ln:
                type_line = ln.strip()
                if "REL (Relocatable file)" not in ln:
                    return False, type_line
                break
        if type_line is None:
            return False, "Missing ELF Type in readelf -h"
        # Verify scripts/module.lds merged ksymtab/kflagstab/codetag sections during ld -r -T.
        ws = subprocess.run(["readelf", "-WS", tmp.name], capture_output=True, text=True, check=False)
        unmerged: list[str] = []
        for ln in ws.stdout.splitlines():
            m = re.match(r"\s*\[\s*\d+\]\s+(\S+)\s+", ln)
            if not m:
                continue
            sec = m.group(1)
            if sec.startswith(("___ksymtab+", "___kflagstab+", "___kcrctab+")) or sec == "alloc_tags":
                unmerged.append(sec)
        if unmerged:
            return False, f"Unmerged module.lds sections ({len(unmerged)}): {', '.join(unmerged[:4])}"
        return True, type_line + " (ld -r omits .comment banner; module.lds sections merged)"


def check_pt_interp_path(path: Path) -> str | None:
    """Return an error string if an ELF PT_INTERP segment has extra/missing NUL bytes."""
    data = path.read_bytes()
    if len(data) < 64 or not data.startswith(ELF_MAGIC):
        return None
    ei_class = data[4]
    if ei_class == 2:  # ELF64
        e_phoff = struct.unpack_from("<Q", data, 32)[0]
        e_phentsize, e_phnum = struct.unpack_from("<HH", data, 54)
        for i in range(e_phnum):
            off = e_phoff + i * e_phentsize
            if off + 56 > len(data):
                break
            p_type, _p_flags, p_offset, _va, _pa, p_filesz, _msz, _align = struct.unpack_from("<IIQQQQQQ", data, off)
            if p_type == 3:
                raw = data[p_offset : p_offset + p_filesz]
                if not raw or not raw.endswith(b"\x00") or b"\x00" in raw[:-1]:
                    return f"Invalid PT_INTERP ({p_filesz:#x} bytes, extra/missing NUL): {raw!r}"
    elif ei_class == 1:  # ELF32
        e_phoff = struct.unpack_from("<I", data, 28)[0]
        e_phentsize, e_phnum = struct.unpack_from("<HH", data, 42)
        for i in range(e_phnum):
            off = e_phoff + i * e_phentsize
            if off + 32 > len(data):
                break
            p_type, p_offset, _va, _pa, p_filesz, _msz, _flags, _align = struct.unpack_from("<IIIIIIII", data, off)
            if p_type == 3:
                raw = data[p_offset : p_offset + p_filesz]
                if not raw or not raw.endswith(b"\x00") or b"\x00" in raw[:-1]:
                    return f"Invalid PT_INTERP ({p_filesz:#x} bytes, extra/missing NUL): {raw!r}"
    return None


def check_file(label: str, path: Path, results: list[tuple[str, bool, str]], compressed_ko: bool = False) -> None:
    if not path.exists():
        results.append((label, False, f"MISSING: {path}"))
        return
    try:
        if compressed_ko:
            raw = decompress_module(path)
            if not raw.startswith(ELF_MAGIC):
                results.append((label, False, f"Decompressed module is not ELF: {path}"))
                return
            out = read_comment_bytes(raw)
            if "Linker: ElyLD " in out:
                lines = [ln.strip() for ln in out.splitlines() if ln.strip() and not ln.startswith("String dump")]
                results.append((label, True, " | ".join(lines[:4])))
                return
            ok_rel, rel_info = check_et_rel_bytes(raw)
            results.append((label, ok_rel, rel_info))
            return
        else:
            out = read_comment_path(path)
            interp_err = check_pt_interp_path(path)
            if interp_err is not None:
                results.append((label, False, interp_err))
                return
    except Exception as exc:
        results.append((label, False, f"ERROR reading {path}: {exc}"))
        return
    ok = "Linker: ElyLD " in out
    lines = [ln.strip() for ln in out.splitlines() if ln.strip() and not ln.startswith("String dump")]
    summary = " | ".join(lines[:4]) if lines else "<empty .comment>"
    results.append((label, ok, summary))


def audit_glibc(glibc_out: Path, results: list[tuple[str, bool, str]]) -> None:
    lib_dir = glibc_out / "lib"
    if not lib_dir.is_dir():
        results.append(("glibc/lib", False, f"MISSING dir: {lib_dir}"))
        return
    found = 0
    for p in sorted(lib_dir.iterdir()):
        if p.is_symlink() or not p.is_file():
            continue
        if p.suffix == ".o" or p.name.endswith(".a") or p.name.endswith(".so") or ".so." in p.name:
            if not is_elf(p):
                continue
            # Ignore relocatable .o CRT objects (assembled by gas, not linked unless ld -r)
            if p.suffix == ".o":
                continue
            found += 1
            check_file(f"glibc:{p.name}", p, results)
    if found == 0:
        results.append(("glibc:dso-count", False, f"No ELF DSOs found in {lib_dir}"))


def check_vmlinux_layout(vmlinux: Path, results: list[tuple[str, bool, str]]) -> None:
    if not vmlinux.exists():
        return
    wl = subprocess.check_output(["readelf", "-Wl", str(vmlinux)], text=True)
    ws = subprocess.check_output(["readelf", "-WS", str(vmlinux)], text=True)
    loads: list[tuple[int, int, int, int, int]] = []
    bad_align: list[str] = []
    for line in wl.splitlines():
        m = re.match(
            r"\s*LOAD\s+0x([0-9a-f]+)\s+0x([0-9a-f]+)\s+0x([0-9a-f]+)\s+0x([0-9a-f]+)\s+0x([0-9a-f]+)\s+\S+(?:\s+\S+)?\s+0x([0-9a-f]+)",
            line,
        )
        if not m:
            continue
        off, va, _pa, fsz, msz, align = (int(x, 16) for x in m.groups())
        loads.append((off, va, fsz, msz, align))
        if align % 0x200000 != 0:
            bad_align.append(f"LOAD va={va:#x} off={off:#x} align={align:#x}")
    if not loads:
        results.append(("kernel:vmlinux-pt-load-2mb", False, "No PT_LOAD segments found"))
    elif bad_align:
        results.append(("kernel:vmlinux-pt-load-2mb", False, "; ".join(bad_align)))
    else:
        results.append(("kernel:vmlinux-pt-load-2mb", True, f"{len(loads)} PT_LOAD segments aligned to 2MB"))

    mismatches: list[str] = []
    for line in ws.splitlines():
        m = re.match(
            r"\s*\[\s*\d+\]\s+(\S+)\s+(\S+)\s+([0-9a-f]+)\s+([0-9a-f]+)\s+([0-9a-f]+)\s+[0-9a-f]+\s+(\S*)",
            line,
        )
        if not m:
            continue
        name, stype, va_s, off_s, _sz_s, flg = m.groups()
        if stype != "PROGBITS" or "A" not in flg:
            continue
        va, off = int(va_s, 16), int(off_s, 16)
        for poff, pva, _pfsz, pmsz, _align in loads:
            if pva <= va < pva + pmsz:
                expected = poff + (va - pva)
                if off != expected:
                    mismatches.append(f"{name}: off={off:#x} expected={expected:#x} (delta={off-expected:+#x})")
                break
    if mismatches:
        results.append(("kernel:vmlinux-progbits-offsets", False, "; ".join(mismatches[:5])))
    else:
        results.append(("kernel:vmlinux-progbits-offsets", True, "All PROGBITS sections match p_vaddr - p_offset"))


def audit_kernel(kernel_dev: Path, results: list[tuple[str, bool, str]]) -> None:
    vmlinux = kernel_dev / "vmlinux"
    if vmlinux.is_symlink():
        vmlinux = vmlinux.resolve()
    check_file("kernel:vmlinux", vmlinux, results)
    check_vmlinux_layout(vmlinux, results)

    mod_dirs = list((kernel_dev / "lib" / "modules").glob("*/build"))
    if mod_dirs:
        build_dir = mod_dirs[0]
        cfg = build_dir / ".config"
        if cfg.exists():
            cfg_text = cfg.read_text(errors="replace")
            m = re.search(r"^CONFIG_LD_VERSION=(\d+)", cfg_text, re.MULTILINE)
            ld_ver = m.group(1) if m else "missing"
            results.append(("kernel:.config-ld-version", ld_ver == "24400", f"CONFIG_LD_VERSION={ld_ver}"))
        for rel in (
            "arch/x86/entry/vdso/vdso64.so.dbg",
            "arch/x86/boot/compressed/vmlinux",
        ):
            cand = build_dir / rel
            if cand.exists():
                check_file(f"kernel:{rel}", cand, results)


def audit_modules(mod_root: Path, results: list[tuple[str, bool, str]], limit: int = 0) -> None:
    seen: set[Path] = set()
    kos: list[tuple[Path, Path]] = []
    for root, _, files in os.walk(mod_root, followlinks=True):
        for fname in sorted(files):
            if not (
                fname.endswith(".ko")
                or fname.endswith(".ko.zst")
                or fname.endswith(".ko.xz")
                or fname.endswith(".ko.gz")
            ):
                continue
            p = Path(root) / fname
            rp = p.resolve()
            if rp in seen or not rp.is_file():
                continue
            seen.add(rp)
            kos.append((p, rp))
    kos.sort(key=lambda pair: str(pair[0]))
    if not kos:
        results.append((f"modules:{mod_root}", False, "No kernel modules found"))
        return
    if limit > 0:
        # Always include zfs.ko* if present, plus up to `limit` other modules.
        priority = [pair for pair in kos if pair[0].name.startswith(("zfs.", "spl."))]
        rest = [pair for pair in kos if pair not in priority]
        kos = (priority + rest)[:max(limit, len(priority))]
    for p, rp in kos:
        rel = p.relative_to(mod_root)
        check_file(f"module:{rel}", rp, results, compressed_ko=True)


def _skip_newc_cpio(data: bytes) -> int:
    """Advance past one or more uncompressed newc ('070701') cpio archives (e.g. CPU microcode)."""
    pos = 0
    n = len(data)
    while pos + 110 <= n and data[pos : pos + 6] == b"070701":
        filesize = int(data[pos + 54 : pos + 62], 16)
        namesize = int(data[pos + 94 : pos + 102], 16)
        name_start = pos + 110
        name = data[name_start : name_start + namesize].rstrip(b"\x00")
        data_start = (name_start + namesize + 3) & ~3
        pos = (data_start + filesize + 3) & ~3
        if name == b"TRAILER!!!":
            while pos < n and data[pos] == 0:
                pos += 1
    return pos


def audit_initrd(initrd_path: Path, results: list[tuple[str, bool, str]]) -> None:
    if not initrd_path.is_file():
        results.append((f"initrd:{initrd_path}", False, f"MISSING: {initrd_path}"))
        return
    data = initrd_path.read_bytes()
    # NixOS initrds may prepend uncompressed newc cpio (CPU microcode) before a zstd/gzip/xz cpio.
    offset = _skip_newc_cpio(data) if data.startswith(b"070701") else 0
    payload = data[offset:]
    decomp_cmd: list[str] | None = None
    if payload.startswith(b"\x28\xb5\x2f\xfd"):
        decomp_cmd = ["zstd", "-dc"]
    elif payload.startswith(b"\x1f\x8b\x08"):
        decomp_cmd = ["gzip", "-dc"]
    elif payload.startswith(b"\xfd7zXZ\x00"):
        decomp_cmd = ["xz", "-dc"]
    with tempfile.TemporaryDirectory(prefix="elyld-initrd-audit-") as tmpdir:
        tmp = Path(tmpdir)
        if decomp_cmd is not None:
            cpio_bytes = subprocess.check_output(decomp_cmd, input=payload)
        else:
            cpio_bytes = payload
        subprocess.run(
            ["cpio", "-id", "--quiet", "--no-absolute-filenames"],
            input=cpio_bytes,
            cwd=tmp,
            check=False,
            stderr=subprocess.DEVNULL,
        )
        elfs: list[Path] = []
        kos: list[Path] = []
        for p in sorted(tmp.rglob("*")):
            if p.is_symlink() or not p.is_file():
                continue
            if (
                p.name.endswith(".ko")
                or p.name.endswith(".ko.zst")
                or p.name.endswith(".ko.xz")
                or p.name.endswith(".ko.gz")
            ):
                kos.append(p)
            elif is_elf(p):
                elfs.append(p)
        if not elfs and not kos:
            results.append((f"initrd:{initrd_path.name}", False, "No ELFs or modules extracted from initrd"))
            return
        for p in elfs:
            check_file(f"initrd:{p.relative_to(tmp)}", p, results)
        for p in kos:
            check_file(f"initrd-mod:{p.relative_to(tmp)}", p, results, compressed_ko=True)


def audit_paths(paths: list[Path], results: list[tuple[str, bool, str]]) -> None:
    for p in paths:
        rp = p.resolve() if p.exists() else p
        if rp.is_dir():
            for child in sorted(rp.rglob("*")):
                if is_elf(child):
                    check_file(f"elf:{child.relative_to(rp)}", child, results)
        else:
            check_file(f"elf:{p.name}", rp, results)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--glibc", type=Path, help="glibc output directory (/nix/store/...-glibc-...)")
    ap.add_argument("--kernel-dev", type=Path, help="kernel dev output directory (/nix/store/...-linux-...-dev)")
    ap.add_argument("--modules", type=Path, action="append", default=[], help="kernel modules root directory")
    ap.add_argument("--initrd", type=Path, help="initrd image (/run/booted-system/initrd)")
    ap.add_argument("--module-limit", type=int, default=0, help="max --modules .ko items to inspect (0 = all; never caps --initrd)")
    ap.add_argument("--elf", type=Path, action="append", default=[], help="specific ELF file or directory to inspect")
    args = ap.parse_args()

    results: list[tuple[str, bool, str]] = []
    if args.glibc:
        audit_glibc(args.glibc, results)
    if args.kernel_dev:
        audit_kernel(args.kernel_dev, results)
    if args.initrd:
        audit_initrd(args.initrd, results)
    for mod in args.modules:
        audit_modules(mod, results, limit=args.module_limit)
    if args.elf:
        audit_paths(args.elf, results)

    if not results:
        ap.error("Specify at least one of --glibc, --kernel-dev, --initrd, --modules, or --elf")

    passed = sum(1 for _, ok, _ in results if ok)
    failed = [(lbl, info) for lbl, ok, info in results if not ok]
    print(f"ElyLD .comment audit: {passed}/{len(results)} passed, {len(failed)} failed")
    for lbl, ok, info in results:
        tag = "PASS" if ok else "FAIL"
        if not ok or len(results) <= 40:
            print(f"  [{tag}] {lbl}: {info}")
    if failed:
        print(f"\nFAIL: {len(failed)} ElyLD audit check(s) failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
