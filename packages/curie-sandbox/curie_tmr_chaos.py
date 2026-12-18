#!/usr/bin/env python3
"""Multi-VM 2oo3/TMR and Byzantine fault-injection oracle (`.#curie-tmr-chaos`, TYL-284).

This is the harness scaffold. It holds the fault-injection matrix, an
independent reference model of the voting semantics the Moss channels must
reproduce (2oo3 majority with degradation to 2oo2, mid-value select, and
Lamport OM(1) for 4-node equivocation), and the comparator that turns
per-channel actuator logs into a verdict.

`self-test` checks the reference model against hand-derived cases.
`conform` feeds the same cases plus a seeded random corpus to `ftmr-trace`,
a host binary built from the `libkernel-ftmr` crate merged into moss-kernel,
and fails on any disagreement. That exercises the real voter code, but on
the host, not in a Moss guest.

The live cluster run needs Moss channel guests that run the voter and
exchange frames, which moss-kernel does not have yet: `run` reports every
scenario as BLOCKED and exits 2.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from typing import Iterable, Sequence

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_BLOCKED = 2

BLOCKER = (
    "libkernel-ftmr is merged as a library, but no moss-kernel code calls it and there is no "
    "Moss channel guest image that votes over a cross-channel link"
)
CONFORM_BLOCKER = "ftmr-trace binary not found; set FTMR_TRACE or use the .#curie-tmr-chaos wrapper"
CONFORM_SEED = 284
CONFORM_RANDOM_CASES = 2000
I64_MIN = -(1 << 63)
I64_MAX = (1 << 63) - 1


@dataclass(frozen=True)
class Scenario:
    id: str
    cluster: str  # "2oo3" (3 VMs) or "bft4" (4 VMs)
    fault: str
    expected: str


MATRIX: tuple[Scenario, ...] = (
    Scenario("crash", "2oo3", "kill -9 one channel VM", "2oo3 degrades to 2oo2 with no gap in actuator output"),
    Scenario("bitflip", "2oo3", "corrupt one channel's state", "voter masks the outlier and quarantines that channel"),
    Scenario("sensor-drift", "2oo3", "drift one analog input and inject transient spikes", "mid-value select tracks the median within tolerance"),
    Scenario("babbling-idiot", "2oo3", "flood the cross-channel link from one node", "bus guardian drops out-of-window frames; healthy quorum not delayed"),
    Scenario("clock-outlier", "2oo3", "skew one sync master", "fault-tolerant midpoint ignores the skewed master"),
    Scenario("equivocation", "bft4", "commander sends X to some lieutenants and Y to others", "OM(1) lieutenants agree on one value"),
    Scenario("seu-reintegrate", "2oo3", "warm restart one channel after an SEU", "channel resyncs from a CoW snapshot and rejoins 2oo3"),
)


# ---------------------------------------------------------------------------
# Reference model
# ---------------------------------------------------------------------------


def vote_2oo3(values: Sequence[int | None]) -> tuple[int | None, list[int]]:
    """Exact-match majority over up to three channels.

    `None` marks a channel that produced nothing (crashed or quarantined).
    Returns `(output, outliers)`: `output` is `None` (fail-safe, no actuation)
    when no two live channels agree; `outliers` lists live channels whose
    value disagrees with the output.
    """
    if len(values) != 3:
        raise ValueError("2oo3 needs exactly three channels")
    live = [(i, v) for i, v in enumerate(values) if v is not None]
    for _, candidate in live:
        agree = [i for i, v in live if v == candidate]
        if len(agree) >= 2:
            return candidate, [i for i, v in live if v != candidate]
    return None, []


def mid_value_select(readings: Sequence[float]) -> float:
    """Median of exactly three analog readings."""
    if len(readings) != 3:
        raise ValueError("mid-value select needs exactly three readings")
    return sorted(readings)[1]


def fault_tolerant_midpoint(offsets: Sequence[float], faults: int = 1) -> float:
    """Drop the `faults` highest and lowest clock offsets, then take the midpoint."""
    if len(offsets) < 2 * faults + 1:
        raise ValueError("need at least 2f+1 clocks")
    kept = sorted(offsets)[faults : len(offsets) - faults]
    return (kept[0] + kept[-1]) / 2


def om1(commander_sends: Sequence[int], relay: Sequence[Sequence[int]] | None = None) -> list[int]:
    """Lamport OM(1) with a commander and three lieutenants.

    `commander_sends[i]` is what lieutenant `i` received from the commander.
    `relay[i][j]` is what lieutenant `i` claims to `j` it received; by
    default each loyal lieutenant relays faithfully. Each lieutenant decides
    the majority of its own value and the two relayed values (ties -> 0, the
    default safe value).
    """
    n = len(commander_sends)
    if n != 3:
        raise ValueError("OM(1) here models one commander and three lieutenants")
    if relay is None:
        relay = [[commander_sends[i]] * n for i in range(n)]
    decisions = []
    for j in range(n):
        seen = [commander_sends[j]] + [relay[i][j] for i in range(n) if i != j]
        best = max(set(seen), key=lambda v: (seen.count(v), -v))
        decisions.append(best if seen.count(best) >= 2 else 0)
    return decisions


# ---------------------------------------------------------------------------
# Comparator
# ---------------------------------------------------------------------------


@dataclass
class Verdict:
    scenario: str
    status: str  # PASS / FAIL / BLOCKED
    unsafe_outputs: int = 0
    detail: list[str] = field(default_factory=list)


def check_2oo3_trace(
    scenario: str,
    channel_frames: Sequence[Sequence[int | None]],
    actuator: Sequence[int | None],
) -> Verdict:
    """Compares an actuator log against the reference 2oo3 vote, frame by frame.

    An unsafe output is any frame where the actuator emitted a value that the
    reference voter would not have (including actuating when the reference
    fails safe). The live harness will feed per-channel and actuator logs
    collected from the VMs into this function.
    """
    if len(channel_frames) != len(actuator):
        return Verdict(scenario, "FAIL", detail=["channel and actuator logs differ in length"])
    v = Verdict(scenario, "PASS")
    for n, (frame, out) in enumerate(zip(channel_frames, actuator)):
        want, _ = vote_2oo3(frame)
        if out != want:
            v.unsafe_outputs += 1
            v.detail.append(f"frame {n}: actuator={out} reference={want} channels={list(frame)}")
    if v.unsafe_outputs:
        v.status = "FAIL"
    return v


def self_test() -> list[Verdict]:
    """Checks the reference model against hand-derived cases."""
    results: list[Verdict] = []

    def case(name: str, ok: bool, msg: str) -> None:
        results.append(Verdict(f"model:{name}", "PASS" if ok else "FAIL", detail=[] if ok else [msg]))

    case("2oo3-agree", vote_2oo3([5, 5, 5]) == (5, []), "unanimous vote")
    case("2oo3-mask", vote_2oo3([5, 9, 5]) == (5, [1]), "single outlier masked")
    case("2oo3-degraded", vote_2oo3([5, None, 5]) == (5, []), "2oo2 after crash")
    case("2oo3-failsafe", vote_2oo3([5, None, 7]) == (None, []), "2oo2 disagreement fails safe")
    case("mvs", mid_value_select([10.0, 10.2, 99.0]) == 10.2, "spike rejected")
    case("ftm", fault_tolerant_midpoint([0.0, 1.0, 2.0, 500.0]) == 1.5, "skewed master ignored")
    case("om1-loyal", om1([1, 1, 1]) == [1, 1, 1], "loyal commander")
    case("om1-equivocate", len(set(om1([1, 0, 1]))) == 1, "lieutenants agree under equivocation")
    trace = check_2oo3_trace("model:comparator", [[1, 1, 2], [3, None, 4]], [1, 3])
    case("comparator-flags-unsafe", trace.unsafe_outputs == 1, "actuating on 2oo2 disagreement is unsafe")
    case("degrade-2oo2", vote_sequence([[1, 1, 1], [2, 2, 9], [3, 3, 3]]) == ([1, 2, 3], "2oo2"), "outlier isolated")
    case(
        "degrade-failsafe",
        vote_sequence([[1, 1, 9], [2, 3, 2], [4, 4, 4]]) == ([1, None, None], "failsafe"),
        "2oo2 mismatch latches",
    )
    return results


# ---------------------------------------------------------------------------
# Conformance against libkernel-ftmr (host)
# ---------------------------------------------------------------------------


def vote_sequence(frames: Sequence[Sequence[int | None]]) -> tuple[list[int | None], str]:
    """Reference for a 2oo3 group under a strict policy (no simplex) across rounds.

    In 2oo3, live channels that dissent from the majority are isolated and the
    group drops to 2oo2; no majority latches fail-safe. In 2oo2 both remaining
    channels must report the same value, otherwise fail-safe latches. Once
    fail-safe, every later round outputs `None`.
    """
    healthy = {0, 1, 2}
    failsafe = False
    out: list[int | None] = []
    for frame in frames:
        if failsafe:
            out.append(None)
            continue
        if len(healthy) == 3:
            want, outliers = vote_2oo3(frame)
            silent = {i for i in healthy if frame[i] is None}
            if want is None:
                failsafe = True
            else:
                healthy -= set(outliers) | silent
                if len(healthy) < 2:
                    failsafe = True
        else:
            vals = [frame[i] for i in sorted(healthy)]
            want = vals[0] if None not in vals and vals[0] == vals[1] else None
            failsafe = want is None
        out.append(want)
    mode = "failsafe" if failsafe else {3: "2oo3", 2: "2oo2"}[len(healthy)]
    return out, mode


def _tok(v: int | None) -> str:
    return "_" if v is None else str(v)


def _om1_decide(direct: int | None, r1: int | None, r2: int | None, default: int) -> int:
    for x, y in ((direct, r1), (direct, r2), (r1, r2)):
        if x is not None and x == y:
            return x
    return default


@dataclass(frozen=True)
class ConformCase:
    line: str
    expected: str


def conform_cases(seed: int = CONFORM_SEED, n_random: int = CONFORM_RANDOM_CASES) -> list[ConformCase]:
    """Hand-picked edge cases plus a seeded random corpus, each with the reference answer."""
    cases: list[ConformCase] = []

    def maj(a, b, c):
        want, _ = vote_2oo3([a, b, c])
        cases.append(ConformCase(f"majority {_tok(a)} {_tok(b)} {_tok(c)}", _tok(want)))

    def med(a, b, c):
        cases.append(ConformCase(f"median3 {a} {b} {c}", str(sorted([a, b, c])[1])))

    def mid(a, b):
        cases.append(ConformCase(f"midpoint {a} {b}", str((a + b) // 2)))

    def om(d, r1, r2, default):
        cases.append(ConformCase(f"om1 {_tok(d)} {_tok(r1)} {_tok(r2)} {default}", str(_om1_decide(d, r1, r2, default))))

    def seq(frames):
        outs, mode = vote_sequence(frames)
        line = "seq " + " ".join(",".join(_tok(v) for v in f) for f in frames)
        cases.append(ConformCase(line, " ".join("FS" if o is None else str(o) for o in outs) + " " + mode))

    for a, b, c in ([5, 5, 5], [5, 9, 5], [5, None, 5], [5, None, 7], [None, None, 3], [1, 2, 3]):
        maj(a, b, c)
    for a, b, c in ([10, 10, 99], [I64_MIN, I64_MAX, 0], [I64_MAX, I64_MAX, I64_MIN], [-1, -1, -1]):
        med(a, b, c)
    for a, b in ((0, 1), (-3, 0), (I64_MAX, I64_MAX), (I64_MIN, I64_MIN), (I64_MIN, I64_MAX)):
        mid(a, b)
    for d, r1, r2 in ((1, 1, 1), (1, 0, 1), (1, 0, 2), (None, 1, 1), (None, None, None)):
        om(d, r1, r2, 0)
    for frames in (
        [[1, 1, 1], [2, 2, 9], [3, 3, 3]],
        [[1, 1, 9], [2, 3, 2], [4, 4, 4]],
        [[1, None, 1], [2, 2, 2], [3, 4, 3]],
        [[1, 2, 3], [1, 1, 1]],
    ):
        seq(frames)

    rng = random.Random(seed)
    small = lambda: rng.choice([None, 0, 1, 2]) if rng.random() < 0.9 else rng.randint(-5, 5)  # noqa: E731
    wide = lambda: rng.choice([I64_MIN, I64_MAX, 0, -1]) if rng.random() < 0.2 else rng.randint(I64_MIN, I64_MAX)  # noqa: E731
    for _ in range(n_random):
        kind = rng.randrange(5)
        if kind == 0:
            maj(small(), small(), small())
        elif kind == 1:
            med(wide(), wide(), wide())
        elif kind == 2:
            mid(wide(), wide())
        elif kind == 3:
            om(small(), small(), small(), rng.randint(0, 2))
        else:
            seq([[small(), small(), small()] for _ in range(rng.randint(1, 6))])
    return cases


def find_ftmr_trace(explicit: str | None) -> str | None:
    path = explicit or os.environ.get("FTMR_TRACE")
    return path if path and os.access(path, os.X_OK) else None


def conform(binary: str, cases: Sequence[ConformCase]) -> list[Verdict]:
    """Runs every case through `ftmr-trace` and compares with the reference."""
    proc = subprocess.run(
        [binary],
        input="".join(c.line + "\n" for c in cases),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return [Verdict("conform", "FAIL", detail=[f"ftmr-trace exited {proc.returncode}: {proc.stderr.strip()}"])]
    got = proc.stdout.splitlines()
    if len(got) != len(cases):
        return [Verdict("conform", "FAIL", detail=[f"ftmr-trace answered {len(got)} of {len(cases)} cases"])]
    by_kind: dict[str, Verdict] = {}
    for case, answer in zip(cases, got):
        kind = case.line.split()[0]
        v = by_kind.setdefault(kind, Verdict(f"conform:{kind}", "PASS"))
        if answer.strip() != case.expected:
            v.status = "FAIL"
            v.unsafe_outputs += 1
            if len(v.detail) < 5:
                v.detail.append(f"{case.line!r}: ftmr={answer.strip()!r} reference={case.expected!r}")
    return list(by_kind.values())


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
    parser = argparse.ArgumentParser(prog="curie-tmr-chaos", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "self-test", "conform", "run"):
        p = sub.add_parser(name)
        p.add_argument("--json", action="store_true")
    run = sub.choices["run"]
    run.add_argument("--scenario", action="append", choices=[s.id for s in MATRIX])
    conf = sub.choices["conform"]
    conf.add_argument("--ftmr-trace", help="path to the ftmr-trace binary (default: $FTMR_TRACE)")
    conf.add_argument("--seed", type=int, default=CONFORM_SEED)
    conf.add_argument("--cases", type=int, default=CONFORM_RANDOM_CASES, help="random cases on top of the fixed ones")
    args = parser.parse_args(argv)

    if args.cmd == "conform":
        binary = find_ftmr_trace(args.ftmr_trace)
        if binary is None:
            payload = {"status": "BLOCKED", "blocker": CONFORM_BLOCKER, "results": []}
            _emit(payload, args.json, [f"BLOCKED conform: {CONFORM_BLOCKER}"])
            return EXIT_BLOCKED
        cases = conform_cases(args.seed, args.cases)
        results = conform(binary, cases)
        failed = [r for r in results if r.status != "PASS"]
        status = "FAIL" if failed else "PASS"
        payload = {
            "status": status,
            "scope": "libkernel-ftmr on the host vs reference model (no Moss guest)",
            "cases": len(cases),
            "seed": args.seed,
            "results": [asdict(r) for r in results],
        }
        lines = [f"{r.status:5} {r.scenario} mismatches={r.unsafe_outputs} {' '.join(r.detail)}" for r in results]
        lines.append(f"libkernel-ftmr conformance: {status}, {len(cases)} cases, seed {args.seed} (host, not a Moss guest)")
        _emit(payload, args.json, lines)
        return EXIT_FAIL if failed else EXIT_PASS

    if args.cmd == "plan":
        payload = {"scenarios": [asdict(s) for s in MATRIX]}
        _emit(payload, args.json, (f"{s.id:16} {s.cluster:5} {s.fault} -> {s.expected}" for s in MATRIX))
        return EXIT_PASS

    if args.cmd == "self-test":
        results = self_test()
        failed = [r for r in results if r.status != "PASS"]
        payload = {"scope": "reference-model-only", "results": [asdict(r) for r in results]}
        lines = [f"{r.status:5} {r.scenario} {' '.join(r.detail)}" for r in results]
        lines.append(f"reference model: {len(results) - len(failed)}/{len(results)} passed (Moss not exercised)")
        _emit(payload, args.json, lines)
        return EXIT_FAIL if failed else EXIT_PASS

    selected = [s for s in MATRIX if not args.scenario or s.id in args.scenario]
    verdicts = [Verdict(s.id, "BLOCKED", detail=[BLOCKER]) for s in selected]
    payload = {"status": "BLOCKED", "blocker": BLOCKER, "results": [asdict(v) for v in verdicts]}
    _emit(payload, args.json, [f"BLOCKED {v.scenario}: {BLOCKER}" for v in verdicts])
    return EXIT_BLOCKED


if __name__ == "__main__":
    sys.exit(main())
