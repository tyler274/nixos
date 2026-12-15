"""GDB Python helper extension for debugging moss-kernel (x86_64).

Usage inside GDB:
    source packages/curie-sandbox/gdb_moss.py

Registered commands:
    moss-cpu                         Dump CPU control regs, GSBASE, and CpuLocal fields
    moss-walk <va> [cr3] [dm_base]   Walk 4-level x86_64 page tables for <va>
    moss-fault [err_code]            Decode x86_64 #PF error bits and walk $cr2
    moss-bt [max_frames]             Walk $rbp frame-pointer chain with symbol lookup
    moss-heap                        Inspect ElyMalloc / kernel heap debug symbols
"""

from __future__ import annotations

from dataclasses import dataclass
import struct
from typing import Callable

DEFAULT_DIRECT_MAP_BASE = 0xFFFF_8000_0000_0000
PTE_ADDR_MASK = 0x000F_FFFF_FFFF_F000

# Moss CpuLocal 64-bit field offsets (x86_64, src/arch/x86_64/percpu.rs const assertions)
CPULOCAL_OFFSETS = {
    "self_ptr": 0,
    "cpu_id": 8,
    "timer_irqs": 24,
    "ipi_irqs": 32,
    "kernel_rsp": 40,
    "user_rsp_scratch": 48,
    "active_pml4": 56,
    "elymalloc_tls": 64,
    "tlb_req": 128,
    "tlb_ack": 136,
}
CPULOCAL_APIC_META_OFFSET = 16  # u32 apic_id (+16), u8 active_irq_vector (+20), u8 in_kernel (+21)


def is_canonical_48(va: int) -> bool:
    va &= 0xFFFF_FFFF_FFFF_FFFF
    top = va >> 47
    return top == 0 or top == 0x1FFFF


def decode_pte_flags(entry: int, is_leaf_large: bool = False) -> list[str]:
    flags: list[str] = []
    if entry & (1 << 0):
        flags.append("P")
    if entry & (1 << 1):
        flags.append("RW")
    if entry & (1 << 2):
        flags.append("US")
    if entry & (1 << 3):
        flags.append("PWT")
    if entry & (1 << 4):
        flags.append("PCD")
    if entry & (1 << 5):
        flags.append("A")
    if entry & (1 << 6):
        flags.append("D")
    if is_leaf_large:
        if entry & (1 << 7):
            flags.append("PS")
        if entry & (1 << 12):
            flags.append("PAT")
    else:
        if entry & (1 << 7):
            flags.append("PAT")
    if entry & (1 << 8):
        flags.append("G")
    if entry & (1 << 9):
        flags.append("COW")
    if entry & (1 << 63):
        flags.append("NX")
    return flags


def decode_pf_error(err: int) -> list[str]:
    bits = [
        (0, "P(protection-violation)", "NP(non-present)"),
        (1, "W(write)", "R(read)"),
        (2, "U(user)", "S(supervisor)"),
        (3, "RSVD(reserved-bit)", None),
        (4, "I(instruction-fetch)", None),
        (5, "PK(protection-key)", None),
        (6, "SS(shadow-stack)", None),
    ]
    out: list[str] = []
    for bit, on_label, off_label in bits:
        if err & (1 << bit):
            out.append(on_label)
        elif off_label is not None:
            out.append(off_label)
    return out


@dataclass(frozen=True)
class PageWalkStep:
    level: str
    index: int
    entry_phys: int
    entry: int
    flags: list[str]


@dataclass(frozen=True)
class PageWalkResult:
    va: int
    canonical: bool
    mapped: bool
    phys_addr: int | None
    page_size: int | None
    steps: list[PageWalkStep]
    error: str | None = None


def walk_page_table(
    va: int,
    cr3: int,
    read_u64_phys: Callable[[int], int],
) -> PageWalkResult:
    va &= 0xFFFF_FFFF_FFFF_FFFF
    if not is_canonical_48(va):
        return PageWalkResult(
            va=va,
            canonical=False,
            mapped=False,
            phys_addr=None,
            page_size=None,
            steps=[],
            error="non-canonical 48-bit virtual address",
        )

    indices = [
        ("PML4", (va >> 39) & 0x1FF, None),
        ("PDPT", (va >> 30) & 0x1FF, 1 << 30),
        ("PD", (va >> 21) & 0x1FF, 1 << 21),
        ("PT", (va >> 12) & 0x1FF, 1 << 12),
    ]
    table_phys = cr3 & PTE_ADDR_MASK
    steps: list[PageWalkStep] = []

    for level_name, idx, leaf_size in indices:
        entry_phys = table_phys + idx * 8
        entry = read_u64_phys(entry_phys)
        present = bool(entry & 1)
        is_huge = bool(entry & (1 << 7)) and level_name in ("PDPT", "PD")
        is_leaf = level_name == "PT" or is_huge
        flags = decode_pte_flags(entry, is_leaf_large=is_huge)
        steps.append(PageWalkStep(level_name, idx, entry_phys, entry, flags))

        if not present:
            return PageWalkResult(
                va=va,
                canonical=True,
                mapped=False,
                phys_addr=None,
                page_size=None,
                steps=steps,
                error=f"not present at {level_name}[{idx}]",
            )
        if is_leaf:
            assert leaf_size is not None
            offset_mask = leaf_size - 1
            base_mask = PTE_ADDR_MASK & ~offset_mask
            phys = (entry & base_mask) | (va & offset_mask)
            return PageWalkResult(
                va=va,
                canonical=True,
                mapped=True,
                phys_addr=phys,
                page_size=leaf_size,
                steps=steps,
            )
        table_phys = entry & PTE_ADDR_MASK

    return PageWalkResult(va=va, canonical=True, mapped=False, phys_addr=None, page_size=None, steps=steps)


def format_walk_result(res: PageWalkResult) -> str:
    lines = [f"VA 0x{res.va:016x} (canonical={res.canonical})"]
    for st in res.steps:
        lines.append(
            f"  {st.level:4s}[{st.index:3d}] @ phys 0x{st.entry_phys:012x}: "
            f"0x{st.entry:016x} [{' '.join(st.flags) or 'EMPTY'}]"
        )
    if res.mapped and res.phys_addr is not None and res.page_size is not None:
        lines.append(f"  => MAPPED phys=0x{res.phys_addr:016x} page_size={res.page_size}")
    else:
        lines.append(f"  => UNMAPPED ({res.error})")
    return "\n".join(lines)


# GDB registration (only active when imported inside GDB).
try:
    import gdb  # type: ignore[import-not-found]
except ImportError:
    gdb = None


if gdb is not None:
    def _read_reg(name: str) -> int | None:
        try:
            return int(gdb.parse_and_eval(f"${name}")) & 0xFFFF_FFFF_FFFF_FFFF
        except gdb.error:
            return None

    def _read_u64_va(va: int) -> int:
        inf = gdb.selected_inferior()
        mem = bytes(inf.read_memory(va, 8))
        return struct.unpack("<Q", mem)[0]

    def _make_phys_reader(direct_map_base: int) -> Callable[[int], int]:
        def reader(phys: int) -> int:
            return _read_u64_va(direct_map_base + phys)

        return reader

    class MossCpuCmd(gdb.Command):
        """Dump x86_64 CPU control registers, GSBASE, and Moss CpuLocal fields."""

        def __init__(self) -> None:
            super().__init__("moss-cpu", gdb.COMMAND_STATUS)

        def invoke(self, arg: str, from_tty: bool) -> None:
            for reg in ("rip", "rsp", "rbp", "rflags", "cr0", "cr2", "cr3", "cr4", "efer", "gs_base", "kernel_gs_base"):
                val = _read_reg(reg)
                if val is not None:
                    print(f"  {reg:15s} = 0x{val:016x}")
            gs = _read_reg("gs_base")
            if gs and gs >= 0xFFFF_8000_0000_0000:
                print(f"  CpuLocal @ 0x{gs:016x}:")
                try:
                    meta = _read_u64_va(gs + CPULOCAL_APIC_META_OFFSET)
                    apic_id = meta & 0xFFFF_FFFF
                    active_vec = (meta >> 32) & 0xFF
                    in_kernel = (meta >> 40) & 0xFF
                    print(
                        f"    + 16 apic_id={apic_id} active_irq_vector=0x{active_vec:02x} in_kernel={bool(in_kernel)}"
                    )
                except gdb.error:
                    print("    + 16 apic_id/irq_meta = <unreadable>")
                for field, off in CPULOCAL_OFFSETS.items():
                    try:
                        val = _read_u64_va(gs + off)
                        print(f"    +{off:3d} {field:18s} = 0x{val:016x} ({val})")
                    except gdb.error:
                        print(f"    +{off:3d} {field:18s} = <unreadable>")

    class MossWalkCmd(gdb.Command):
        """Walk 4-level x86_64 page tables: moss-walk <va> [cr3] [direct_map_base]."""

        def __init__(self) -> None:
            super().__init__("moss-walk", gdb.COMMAND_DATA)

        def invoke(self, arg: str, from_tty: bool) -> None:
            argv = gdb.string_to_argv(arg)
            if not argv:
                print("Usage: moss-walk <va> [cr3] [direct_map_base]")
                return
            va = int(gdb.parse_and_eval(argv[0])) & 0xFFFF_FFFF_FFFF_FFFF
            cr3 = int(gdb.parse_and_eval(argv[1])) if len(argv) > 1 else (_read_reg("cr3") or 0)
            dm = int(gdb.parse_and_eval(argv[2])) if len(argv) > 2 else DEFAULT_DIRECT_MAP_BASE
            res = walk_page_table(va, cr3, _make_phys_reader(dm))
            print(format_walk_result(res))

    class MossFaultCmd(gdb.Command):
        """Decode #PF error code and walk $cr2: moss-fault [err_code]."""

        def __init__(self) -> None:
            super().__init__("moss-fault", gdb.COMMAND_DATA)

        def invoke(self, arg: str, from_tty: bool) -> None:
            argv = gdb.string_to_argv(arg)
            cr2 = _read_reg("cr2")
            cr3 = _read_reg("cr3") or 0
            if argv:
                err = int(gdb.parse_and_eval(argv[0]))
                print(f"#PF error=0x{err:x}: {' | '.join(decode_pf_error(err))}")
            if cr2 is not None:
                res = walk_page_table(cr2, cr3, _make_phys_reader(DEFAULT_DIRECT_MAP_BASE))
                print(format_walk_result(res))

    class MossBtCmd(gdb.Command):
        """Walk x86_64 frame-pointer ($rbp) backtrace safely: moss-bt [max_frames]."""

        def __init__(self) -> None:
            super().__init__("moss-bt", gdb.COMMAND_STACK)

        def invoke(self, arg: str, from_tty: bool) -> None:
            argv = gdb.string_to_argv(arg)
            max_frames = int(argv[0]) if argv else 32
            rip = _read_reg("rip") or 0
            rbp = _read_reg("rbp") or 0
            seen: set[int] = set()

            def sym(addr: int) -> str:
                try:
                    return gdb.execute(f"info symbol 0x{addr:x}", to_string=True).strip()
                except gdb.error:
                    return "??"

            print(f"#0  0x{rip:016x}  {sym(rip)}")
            for idx in range(1, max_frames):
                if rbp == 0 or (rbp & 0x7) != 0 or not is_canonical_48(rbp) or rbp in seen:
                    break
                seen.add(rbp)
                try:
                    next_rbp = _read_u64_va(rbp)
                    ret_rip = _read_u64_va(rbp + 8)
                except gdb.error:
                    print(f"#{idx:<2d} <unreadable frame @ rbp=0x{rbp:016x}>")
                    break
                if ret_rip == 0:
                    break
                print(f"#{idx:<2d} 0x{ret_rip:016x}  {sym(ret_rip)}")
                rbp = next_rbp

    class MossHeapCmd(gdb.Command):
        """Inspect ElyMalloc / kernel allocator symbols if present in ELF."""

        def __init__(self) -> None:
            super().__init__("moss-heap", gdb.COMMAND_DATA)

        def invoke(self, arg: str, from_tty: bool) -> None:
            candidates = (
                "moss::memory::heap::ALLOCATOR",
                "elymalloc_core::os::kernel::HOOKS",
                "elymalloc_core::os::kernel::VA_BASE",
            )
            found = False
            for sym in candidates:
                try:
                    val = gdb.parse_and_eval(f"&'{sym}'")
                    print(f"  {sym} @ {val}")
                    found = True
                except gdb.error:
                    pass
            if not found:
                print("  No ElyMalloc debug symbols resolved (build kernel with debug info).")

    MossCpuCmd()
    MossWalkCmd()
    MossFaultCmd()
    MossBtCmd()
    MossHeapCmd()
    print("Loaded gdb_moss.py commands: moss-cpu, moss-walk, moss-fault, moss-bt, moss-heap")
