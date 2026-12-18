#!/usr/bin/env python3
"""Differential Linux-vs-Moss RDMA oracle (`.#curie-rdma-oracle`, TYL-290).

This is the harness scaffold. It holds the interop/perftest/red-team matrix,
parsers for unmodified `ibv_devinfo` and `perftest` output, and the
differential comparator that decides parity between a Linux and a Moss run
of the same matrix entry.

The paired two-VM run needs a Moss RDMA data path. `libkernel-rdma` is
merged as a pure control-plane library (resource DAG, pin state machine,
SGE bounds, quotas), but moss-kernel has no rxe/SoftRoCE driver or uverbs
device for unmodified `ibv_*` tools to open, so the run is not wired:
`run` reports every entry as BLOCKED and exits 2. `plan` and `self-test`
succeed; `self-test` checks the parsers and comparator against captured
sample output, not a live RDMA stack.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass, field
from typing import Iterable, Sequence

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_BLOCKED = 2

BLOCKER = (
    "libkernel-rdma is merged as a control-plane library only; moss-kernel has no rxe/SoftRoCE "
    "driver or /dev/infiniband/uverbs device, so there is no Moss RDMA guest to pair"
)


@dataclass(frozen=True)
class Entry:
    id: str
    kind: str  # interop / perf / redteam
    command: str
    parity: str


MATRIX: tuple[Entry, ...] = (
    Entry("devinfo", "interop", "ibv_devinfo -v", "same port state, MTU and capability fields"),
    Entry("rping", "interop", "rping -s / rping -c -C 100 -v", "100 verified ping-pong iterations both ways"),
    Entry("rdma-cm", "interop", "rdma_server / rdma_client", "connection established and data verified"),
    Entry("write-lat", "perf", "ib_write_lat -n 1000", "Moss typical latency within tolerance of Linux"),
    Entry("read-bw", "perf", "ib_read_bw -n 1000", "Moss average bandwidth within tolerance of Linux"),
    Entry("send-bw", "perf", "ib_send_bw -n 1000", "Moss average bandwidth within tolerance of Linux"),
    Entry("atomic-lat", "perf", "ib_atomic_lat -n 1000", "Moss typical latency within tolerance of Linux"),
    Entry("odp-unmap", "interop", "ODP MR, munmap, access", "remote access faults cleanly, no stale page"),
    Entry("dmabuf-race", "redteam", "concurrent dma-buf release vs ibv_reg_dmabuf_mr", "no UAF; registration fails or holds a reference"),
    Entry("sge-overflow", "redteam", "post_send with oversized/overflowing SGE lengths", "EINVAL, no kernel fault"),
    Entry("stale-rkey", "redteam", "RDMA READ with a deregistered rkey / foreign PD", "remote access error completion"),
    Entry("memlock", "redteam", "register past RLIMIT_MEMLOCK", "ENOMEM at the limit on both kernels"),
)


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------


def parse_devinfo(text: str) -> dict[str, str]:
    """Flat `key: value` fields from `ibv_devinfo` (first port only)."""
    fields: dict[str, str] = {}
    for line in text.splitlines():
        m = re.match(r"^\s*([a-z_]+):\s+(.+?)\s*$", line)
        if m and m.group(1) not in fields:
            fields[m.group(1)] = m.group(2)
    return fields


def parse_perftest(text: str) -> dict[str, float]:
    """Result row of a perftest run.

    Bandwidth tests print `#bytes #iterations BW peak[MB/sec] BW average[MB/sec] MsgRate[Mpps]`;
    latency tests print `#bytes #iterations t_min[usec] t_max[usec] t_typical[usec] ...`.
    Returns the numeric columns keyed by header name.
    """
    header: list[str] | None = None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#bytes"):
            header = re.findall(r"#?[A-Za-z_]+(?: [a-z]+)?(?:\[[^\]]*\])?", s)
            continue
        if header and re.match(r"^\d", s):
            nums = [float(x) for x in s.split()]
            if len(nums) >= len(header):
                return {h.strip(): v for h, v in zip(header, nums)}
    raise ValueError("no perftest result row found")


# ---------------------------------------------------------------------------
# Comparator
# ---------------------------------------------------------------------------


@dataclass
class Verdict:
    entry: str
    status: str  # PASS / FAIL / BLOCKED
    detail: list[str] = field(default_factory=list)


DEVINFO_PARITY_KEYS = ("state", "max_mtu", "active_mtu", "link_layer", "transport")


def compare_devinfo(entry: str, linux: dict[str, str], moss: dict[str, str]) -> Verdict:
    v = Verdict(entry, "PASS")
    for key in DEVINFO_PARITY_KEYS:
        if linux.get(key) != moss.get(key):
            v.detail.append(f"{key}: linux={linux.get(key)!r} moss={moss.get(key)!r}")
    if v.detail:
        v.status = "FAIL"
    return v


def compare_perf(entry: str, linux: dict[str, float], moss: dict[str, float], tolerance: float) -> Verdict:
    """Latency must not exceed Linux by more than `tolerance`; bandwidth must not fall below it."""
    lat = next((k for k in linux if k.startswith("t_typical")), None)
    bw = next((k for k in linux if k.startswith("BW average")), None)
    if lat:
        limit = linux[lat] * (1 + tolerance)
        ok = moss.get(lat, float("inf")) <= limit
        detail = f"{lat}: moss={moss.get(lat)} linux={linux[lat]} limit={limit:.3f}"
    elif bw:
        limit = linux[bw] * (1 - tolerance)
        ok = moss.get(bw, 0.0) >= limit
        detail = f"{bw}: moss={moss.get(bw)} linux={linux[bw]} floor={limit:.3f}"
    else:
        return Verdict(entry, "FAIL", ["no latency or bandwidth column in Linux result"])
    return Verdict(entry, "PASS" if ok else "FAIL", [detail])


SAMPLE_DEVINFO = """hca_id:\trxe0
\ttransport:\t\t\tInfiniBand (0)
\tfw_ver:\t\t\t\t0.0.0
\tnode_guid:\t\t\t5054:00ff:fe12:3456
\tphys_port_cnt:\t\t\t1
\t\tport:\t1
\t\t\tstate:\t\t\tPORT_ACTIVE (4)
\t\t\tmax_mtu:\t\t4096 (5)
\t\t\tactive_mtu:\t\t1024 (3)
\t\t\tlink_layer:\t\tEthernet
"""

SAMPLE_WRITE_LAT = """---------------------------------------------------------------------------------------
                    RDMA_Write Latency Test
 #bytes #iterations    t_min[usec]    t_max[usec]  t_typical[usec]    t_avg[usec]    t_stdev[usec]   99% percentile[usec]   99.9% percentile[usec]
 2       1000          9.71           41.02        10.37               10.62          1.33            14.89                  41.02
---------------------------------------------------------------------------------------
"""

SAMPLE_READ_BW = """---------------------------------------------------------------------------------------
 #bytes     #iterations    BW peak[MB/sec]    BW average[MB/sec]   MsgRate[Mpps]
 65536      1000             402.17             398.55               0.006377
---------------------------------------------------------------------------------------
"""


def self_test() -> list[Verdict]:
    results: list[Verdict] = []

    def case(name: str, ok: bool, msg: str) -> None:
        results.append(Verdict(f"model:{name}", "PASS" if ok else "FAIL", [] if ok else [msg]))

    dev = parse_devinfo(SAMPLE_DEVINFO)
    case("devinfo-parse", dev.get("state") == "PORT_ACTIVE (4)" and dev.get("link_layer") == "Ethernet", repr(dev))
    case("devinfo-parity", compare_devinfo("x", dev, dict(dev)).status == "PASS", "identical devinfo must match")
    bad = dict(dev, active_mtu="256 (1)")
    case("devinfo-mismatch", compare_devinfo("x", dev, bad).status == "FAIL", "MTU mismatch must fail")

    lat = parse_perftest(SAMPLE_WRITE_LAT)
    case("lat-parse", lat.get("t_typical[usec]") == 10.37, repr(lat))
    slow = dict(lat, **{"t_typical[usec]": 20.0})
    case("lat-within", compare_perf("x", lat, dict(lat), 0.25).status == "PASS", "equal latency passes")
    case("lat-regression", compare_perf("x", lat, slow, 0.25).status == "FAIL", "2x latency must fail")

    bw = parse_perftest(SAMPLE_READ_BW)
    case("bw-parse", bw.get("BW average[MB/sec]") == 398.55, repr(bw))
    case("bw-regression", compare_perf("x", bw, dict(bw, **{"BW average[MB/sec]": 100.0}), 0.25).status == "FAIL", "4x drop must fail")
    return results


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _emit(payload: dict, as_json: bool, lines: Iterable[str]) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        for line in lines:
            print(line)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="curie-rdma-oracle", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "self-test", "run"):
        p = sub.add_parser(name)
        p.add_argument("--json", action="store_true")
    run = sub.choices["run"]
    run.add_argument("--entry", action="append", choices=[e.id for e in MATRIX])
    run.add_argument("--tolerance", type=float, default=0.25)
    args = parser.parse_args(argv)

    if args.cmd == "plan":
        payload = {"entries": [asdict(e) for e in MATRIX]}
        _emit(payload, args.json, (f"{e.id:13} {e.kind:8} {e.command} -> {e.parity}" for e in MATRIX))
        return EXIT_PASS

    if args.cmd == "self-test":
        results = self_test()
        failed = [r for r in results if r.status != "PASS"]
        payload = {"scope": "parsers-and-comparator-only", "results": [asdict(r) for r in results]}
        lines = [f"{r.status:5} {r.entry} {' '.join(r.detail)}" for r in results]
        lines.append(f"parsers/comparator: {len(results) - len(failed)}/{len(results)} passed (no RDMA stack exercised)")
        _emit(payload, args.json, lines)
        return EXIT_FAIL if failed else EXIT_PASS

    selected = [e for e in MATRIX if not args.entry or e.id in args.entry]
    verdicts = [Verdict(e.id, "BLOCKED", [BLOCKER]) for e in selected]
    payload = {"status": "BLOCKED", "blocker": BLOCKER, "results": [asdict(v) for v in verdicts]}
    _emit(payload, args.json, [f"BLOCKED {v.entry}: {BLOCKER}" for v in verdicts])
    return EXIT_BLOCKED


if __name__ == "__main__":
    sys.exit(main())
