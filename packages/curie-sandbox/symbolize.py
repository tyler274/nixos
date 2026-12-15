#!/usr/bin/env python3
"""Automatic panic/backtrace kernel address symbolizer for Curie microVMs.

Extracts higher-half x86_64 kernel virtual addresses (default: 0xffffffff80000000+)
from serial logs and resolves function names, inlined frames, and source file:line
via `llvm-symbolizer` (preferred) or GNU `addr2line`.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Sequence

# Matches higher-half x86_64 kernel addresses (0xffffffff80000000..0xffffffffffffffff)
# as well as general 64-bit canonical high-half kernel pointers (0xffff800000000000+).
KERNEL_ADDR_RE = re.compile(r"\b(?:0x)?(ffff[89a-fA-F][0-9a-fA-F]{11})\b")


@dataclass(frozen=True)
class SymbolFrame:
    function: str
    location: str


def extract_kernel_addresses(
    text: str,
    min_addr: int = 0xFFFF_FFFF_8000_0000,
    max_unique: int = 64,
) -> list[str]:
    """Return unique kernel hex addresses in first-seen order."""
    seen: set[str] = set()
    ordered: list[str] = []
    for match in KERNEL_ADDR_RE.finditer(text):
        raw = match.group(1).lower()
        val = int(raw, 16)
        if val < min_addr or val == 0xFFFF_FFFF_FFFF_FFFF:
            continue
        addr = f"0x{raw}"
        if addr not in seen:
            seen.add(addr)
            ordered.append(addr)
            if len(ordered) >= max_unique:
                break
    return ordered


def parse_gnu_symbolizer_output(
    addresses: Sequence[str],
    stdout: str,
) -> dict[str, list[SymbolFrame]]:
    """Parse `llvm-symbolizer --output-style=GNU` or `addr2line -f -i -C` output."""
    result: dict[str, list[SymbolFrame]] = {}
    blocks = [b for b in stdout.strip().split("\n\n") if b.strip()]

    if len(blocks) == len(addresses):
        for addr, block in zip(addresses, blocks):
            lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
            frames: list[SymbolFrame] = []
            for i in range(0, len(lines) - 1, 2):
                frames.append(SymbolFrame(function=lines[i], location=lines[i + 1]))
            if frames:
                result[addr] = frames
        return result

    # Fallback: addr2line without blank-line separators emits 2 lines per address
    # when there are no inline frames.
    lines = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
    if len(lines) >= 2 * len(addresses):
        for idx, addr in enumerate(addresses):
            fn = lines[2 * idx]
            loc = lines[2 * idx + 1]
            result[addr] = [SymbolFrame(function=fn, location=loc)]
    return result


def find_symbolizer(preferred: str | None = None) -> tuple[str, str] | None:
    if preferred:
        p = shutil.which(preferred) or (preferred if Path(preferred).is_file() else None)
        if p:
            kind = "llvm" if "llvm-symbolizer" in Path(p).name else "addr2line"
            return kind, p
        return None
    for cand, kind in (("llvm-symbolizer", "llvm"), ("addr2line", "addr2line")):
        found = shutil.which(cand)
        if found:
            return kind, found
    return None


def symbolize_addresses(
    kernel: Path,
    addresses: Sequence[str],
    symbolizer_bin: str | None = None,
) -> dict[str, list[SymbolFrame]]:
    if not addresses or not kernel.is_file():
        return {}
    found = find_symbolizer(symbolizer_bin)
    if found is None:
        return {}
    kind, tool = found

    if kind == "llvm":
        cmd = [
            tool,
            "--demangle",
            "--inlines",
            "--output-style=GNU",
            "-e",
            str(kernel.resolve()),
        ]
        stdin_text = "\n".join(addresses) + "\n"
        proc = subprocess.run(cmd, input=stdin_text, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            return {}
        return parse_gnu_symbolizer_output(addresses, proc.stdout)

    # GNU addr2line: resolve per-address when inline frames may expand output.
    resolved: dict[str, list[SymbolFrame]] = {}
    for addr in addresses:
        proc = subprocess.run(
            [tool, "-f", "-i", "-C", "-e", str(kernel.resolve()), addr],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            continue
        lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        frames = [
            SymbolFrame(function=lines[i], location=lines[i + 1])
            for i in range(0, len(lines) - 1, 2)
        ]
        if frames:
            resolved[addr] = frames
    return resolved


def format_symbolized_report(
    kernel: Path,
    serial_text: str,
    symbolizer_bin: str | None = None,
    min_addr: int = 0xFFFF_FFFF_8000_0000,
) -> str:
    addresses = extract_kernel_addresses(serial_text, min_addr=min_addr)
    if not addresses:
        return ""
    resolved = symbolize_addresses(kernel, addresses, symbolizer_bin=symbolizer_bin)
    if not resolved:
        return ""
    out_lines = [f"=== SYMBOLIZED KERNEL ADDRESSES ({kernel.name}) ==="]
    any_useful = False
    for addr in addresses:
        frames = resolved.get(addr)
        if not frames:
            continue
        for idx, frame in enumerate(frames):
            if frame.function != "??" or frame.location != "??:0":
                any_useful = True
            prefix = f"  {addr} -> " if idx == 0 else "  " + (" " * len(addr)) + " -> [inlined] "
            out_lines.append(f"{prefix}{frame.function} ({frame.location})")
    if not any_useful:
        return ""
    return "\n".join(out_lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--kernel", required=True, help="Path to kernel ELF with debug symbols")
    ap.add_argument("--symbolizer-bin", default=None, help="Explicit llvm-symbolizer or addr2line binary")
    ap.add_argument(
        "--min-addr",
        default="0xffffffff80000000",
        help="Minimum hex kernel address to extract (default: 0xffffffff80000000)",
    )
    ap.add_argument("logfile", nargs="?", help="Serial log file to scan (default: stdin)")
    args = ap.parse_args(argv)

    min_addr = int(args.min_addr, 16)
    text = Path(args.logfile).read_text(encoding="utf-8", errors="replace") if args.logfile else sys.stdin.read()
    report = format_symbolized_report(
        Path(args.kernel),
        text,
        symbolizer_bin=args.symbolizer_bin,
        min_addr=min_addr,
    )
    if report:
        sys.stdout.write(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
