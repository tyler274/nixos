#!/usr/bin/env python3
"""Live Sovereign Network Oracle (`.#curie-net-oracle`, DAB-522..525, DAB-245).

Exercises the three Sovereign Network stack pillars over Firecracker, QEMU, or
local loopback:
  - `nftables` (`NETLINK_NETFILTER`, `NFNL_SUBSYS_NFTABLES` atomic batch)
  - `wg0` (`NETLINK_GENERIC` `"wireguard"` + `Noise_IKpsk2` UDP loopback)
  - `elysian-sshd` post-quantum hybrid KEX (`mlkem768x25519-sha256` / `sntrup761`)

Subcommands:
  plan        Emit complete check matrix (`planned`, zero silent skips, exit 2).
  self-test   Offline codec/parser/loopback verification (exit 0 on pass).
  run         Run checks via `--backend firecracker|qemu|local` (honest `skip`
              and exit 2 when KVM/kernel/netlink/sshd is unavailable).
  validate    Verify a `curie-net-oracle/v1` JSON report against the matrix.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import fcntl
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
from typing import Any, Mapping, Sequence

import net_oracle_guest as guest

SCHEMA = "curie-net-oracle/v1"
JSON_PREFIX = guest.JSON_PREFIX

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCOMPLETE = 2

VALID_STATUSES = ("pass", "fail", "skip", "timeout", "blocked", "planned")
KVM_GET_API_VERSION = 0xAE00
KVM_API_VERSION = 12


@dataclass(frozen=True)
class CheckSpec:
    id: str
    component: str
    ticket: str
    description: str


MATRIX: tuple[CheckSpec, ...] = (
    CheckSpec(
        "nftables-batch",
        "nftables",
        "DAB-523",
        "NETLINK_NETFILTER atomic batch creates inet table, chain, and rule",
    ),
    CheckSpec(
        "nftables-rule-cleanup",
        "nftables",
        "DAB-523",
        "NETLINK_NETFILTER atomic batch deletes rule and table cleanly",
    ),
    CheckSpec(
        "wg0-genl-family",
        "wg0",
        "DAB-524",
        "NETLINK_GENERIC resolves wireguard family and queries wg0 device",
    ),
    CheckSpec(
        "wg0-noise-ikpsk2-loopback",
        "wg0",
        "DAB-524",
        "Noise_IKpsk2 initiation/response/transport frames round-trip over UDP loopback",
    ),
    CheckSpec(
        "sshd-pq-kex-banner",
        "elysian-sshd",
        "DAB-525",
        "elysian-sshd completes RFC 4253 SSH-2.0 banner exchange",
    ),
    CheckSpec(
        "sshd-pq-kex-negotiate",
        "elysian-sshd",
        "DAB-525",
        "elysian-sshd advertises PQ hybrid KEX (mlkem768x25519-sha256 or sntrup761)",
    ),
)

MATRIX_BY_ID: dict[str, CheckSpec] = {c.id: c for c in MATRIX}


def kvm_available(path: str = "/dev/kvm") -> bool:
    try:
        fd = os.open(path, os.O_RDWR | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        return fcntl.ioctl(fd, KVM_GET_API_VERSION) == KVM_API_VERSION
    except OSError:
        return False
    finally:
        os.close(fd)


def _empty_counts() -> dict[str, int]:
    return {s: 0 for s in VALID_STATUSES}


def compute_overall(summary: Mapping[str, int], *, accounting_ok: bool) -> tuple[str, int]:
    if not accounting_ok or summary.get("fail", 0) > 0 or summary.get("timeout", 0) > 0:
        return "fail", EXIT_FAIL
    total = summary.get("total", 0)
    if total > 0 and summary.get("pass", 0) == total:
        return "pass", EXIT_PASS
    return "incomplete", EXIT_INCOMPLETE


def validate_report(report: Mapping[str, Any]) -> list[str]:
    """Fail-closed accounting validator (zero missing, duplicate, or invalid checks)."""
    errors: list[str] = []
    if report.get("schema") != SCHEMA:
        errors.append(f"unexpected schema: {report.get('schema')!r}")

    checks = report.get("checks")
    if not isinstance(checks, list):
        return errors + ["report.checks must be a list"]

    seen: set[str] = set()
    counts = _empty_counts()
    for rec in checks:
        if not isinstance(rec, dict) or not isinstance(rec.get("id"), str):
            errors.append("malformed check entry")
            continue
        cid = rec["id"]
        if cid in seen:
            errors.append(f"duplicate check id: {cid}")
        seen.add(cid)
        st = rec.get("status")
        if st not in counts:
            errors.append(f"check {cid}: invalid status {st!r}")
            continue
        counts[st] += 1

    expected = set(MATRIX_BY_ID)
    missing = sorted(expected - seen)
    extra = sorted(seen - expected)
    if missing:
        errors.append(f"missing check(s): {missing}")
    if extra:
        errors.append(f"unexpected check(s): {extra}")

    summary = report.get("summary")
    if not isinstance(summary, dict):
        errors.append("report.summary must be a dict")
        return errors
    for st in VALID_STATUSES:
        if summary.get(st) != counts[st]:
            errors.append(f"summary count mismatch for {st}: {summary.get(st)} != {counts[st]}")
    total = sum(counts.values())
    if summary.get("total") != total:
        errors.append(f"summary total mismatch: {summary.get('total')} != {total}")
    if total != len(MATRIX):
        errors.append(f"total checks {total} != matrix size {len(MATRIX)}")
    return errors


def build_report(
    *,
    mode: str,
    backend: str,
    results_by_id: Mapping[str, Mapping[str, Any]],
    default_status: str = "skip",
    default_reason: str = "",
    notes: Sequence[str] = (),
) -> dict[str, Any]:
    counts = _empty_counts()
    checks_out: list[dict[str, Any]] = []
    for spec in MATRIX:
        raw = results_by_id.get(spec.id)
        if raw is None:
            rec: dict[str, Any] = {
                "id": spec.id,
                "component": spec.component,
                "ticket": spec.ticket,
                "status": default_status,
                "duration_ms": 0,
                "reason": default_reason,
                "detail": {},
            }
        else:
            rec = dict(raw)
            rec.setdefault("ticket", spec.ticket)
            rec.setdefault("component", spec.component)
            rec.setdefault("duration_ms", 0)
            rec.setdefault("reason", "")
            rec.setdefault("detail", {})
        st = str(rec.get("status", "fail"))
        if st not in counts:
            st = "fail"
            rec["status"] = "fail"
            rec["reason"] = "invalid status normalized to fail"
        counts[st] += 1
        checks_out.append(rec)

    summary = {**counts, "total": sum(counts.values())}
    report: dict[str, Any] = {
        "schema": SCHEMA,
        "epic": "DAB-522",
        "mode": mode,
        "backend": backend,
        "summary": summary,
        "checks": checks_out,
        "notes": list(notes),
    }
    errors = validate_report(report)
    report["accounting_ok"] = len(errors) == 0
    verdict, rc = compute_overall(summary, accounting_ok=report["accounting_ok"])
    report["overall"] = {"verdict": verdict, "exit_code": rc, "accounting_errors": errors}
    return report


def parse_guest_output(output: str) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    for line in output.splitlines():
        idx = line.find(JSON_PREFIX)
        if idx == -1:
            continue
        blob = line[idx + len(JSON_PREFIX) :].strip()
        try:
            rec = json.loads(blob)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict) and isinstance(rec.get("id"), str):
            results[rec["id"]] = rec
    return results


def self_test() -> list[dict[str, Any]]:
    """Offline verification of nftables, genetlink/Noise_IKpsk2, and SSH PQ KEX codecs."""
    results: list[dict[str, Any]] = []

    def case(name: str, ok: bool, detail: str = "") -> None:
        results.append({"id": f"codec:{name}", "status": "pass" if ok else "fail", "reason": "" if ok else detail})

    # 1. nftables batch layout & NLMSG_ERROR parser
    batch = guest.build_nft_create_and_cleanup_batch("curie_test", "input")
    labels = [s[0] for s in batch]
    expected_labels = ["batch_begin", "new_table", "new_chain", "new_rule", "del_rule", "del_table", "batch_end"]
    case("nftables-batch-order", labels == expected_labels, repr(labels))
    begin_frame = batch[0][1]
    nl_len, nl_ty, _flags, seq, _pid = struct.unpack_from("<IHHII", begin_frame, 0)
    family, _ver, res_id = struct.unpack_from(">BBH", begin_frame, 16)
    case(
        "nftables-batch-begin-wire",
        nl_len == 20 and nl_ty == 0x10 and seq == 1 and family == 0 and res_id == guest.NFNL_SUBSYS_NFTABLES,
        f"len={nl_len} ty={nl_ty:#x} res_id={res_id}",
    )
    ack_err = struct.pack("<IHHIIi", 20, guest.NLMSG_ERROR, 0, 1, 0, -22)
    case("nlmsg-error-parse", guest.parse_nlmsg_error(ack_err) == (guest.NLMSG_ERROR, -22), "bad error parse")
    try:
        guest.parse_nlmsg_error(b"\x01\x02")
        case("nlmsg-short-reject", False, "expected ValueError on short header")
    except ValueError:
        case("nlmsg-short-reject", True)

    # 2. genetlink WireGuard family/device + Noise_IKpsk2 UDP loopback framing
    req = guest.build_genl_getfamily(guest.WG_GENL_NAME, 1)
    attrs = guest.iter_nlas(req[guest.NLMSG_HDR_LEN + guest.GENL_HDR_LEN :])
    case(
        "genl-getfamily-wire",
        len(attrs) == 1 and attrs[0][0] == guest.CTRL_ATTR_FAMILY_NAME and attrs[0][1].rstrip(b"\x00") == b"wireguard",
        repr(attrs),
    )
    reply_payload = (
        struct.pack("<BBH", 1, 1, 0)
        + guest.pack_nla(guest.CTRL_ATTR_FAMILY_ID, struct.pack("<H", 0x11))
        + guest.pack_nla(guest.CTRL_ATTR_VERSION, struct.pack("<I", 1))
    )
    reply = struct.pack("<IHHII", 16 + len(reply_payload), guest.GENL_ID_CTRL, 0, 1, 0) + reply_payload
    case("genl-family-reply-parse", guest.parse_genl_family_reply(reply) == (0x11, 1), "family parse mismatch")
    try:
        loop_info = guest.run_wg_udp_loopback_framing()
        case(
            "wg-udp-loopback-framing",
            loop_info["initiation_len"] == 148 and loop_info["response_len"] == 92 and loop_info["transport_len"] > 32,
            repr(loop_info),
        )
    except OSError as exc:
        case("wg-udp-loopback-framing", False, f"loopback failed: {exc}")
    try:
        guest.validate_wg_frame(struct.pack("<I", guest.WG_MSG_TRANSPORT_DATA) + b"\x00" * 10)
        case("wg-truncated-reject", False, "expected ValueError on truncated transport")
    except ValueError:
        case("wg-truncated-reject", True)

    # 3. elysian-sshd PQ hybrid KEX parser
    pq_pkt = guest.build_ssh_kexinit_packet(("mlkem768x25519-sha256", "curve25519-sha256"))
    parsed_pq = guest.parse_ssh_kexinit_packet(pq_pkt)
    case("ssh-kexinit-mlkem", parsed_pq["pq_kex"] == ["mlkem768x25519-sha256"], repr(parsed_pq))
    sntrup_pkt = guest.build_ssh_kexinit_packet(("sntrup761x25519-sha512@openssh.com",))
    parsed_sntrup = guest.parse_ssh_kexinit_packet(sntrup_pkt)
    case("ssh-kexinit-sntrup", parsed_sntrup["pq_kex"] == ["sntrup761x25519-sha512@openssh.com"], repr(parsed_sntrup))
    legacy_pkt = guest.build_ssh_kexinit_packet(("curve25519-sha256", "diffie-hellman-group14-sha256"))
    parsed_legacy = guest.parse_ssh_kexinit_packet(legacy_pkt)
    case("ssh-kexinit-legacy-rejected", parsed_legacy["pq_kex"] == [], repr(parsed_legacy))
    return results


def _run_vm_backend(args: argparse.Namespace) -> dict[str, Any]:
    backend = args.backend
    if not args.kernel:
        return build_report(
            mode="run",
            backend=backend,
            results_by_id={},
            default_status="skip",
            default_reason=f"{backend} backend skipped: --kernel not provided",
        )
    if not Path(args.kernel).is_file():
        return build_report(
            mode="run",
            backend=backend,
            results_by_id={},
            default_status="skip",
            default_reason=f"{backend} backend skipped: kernel not found: {args.kernel}",
        )
    if not kvm_available():
        return build_report(
            mode="run",
            backend=backend,
            results_by_id={},
            default_status="skip",
            default_reason=f"{backend} backend skipped: /dev/kvm unavailable in host environment",
        )

    if backend == "firecracker":
        fc_bin = os.environ.get("CURIE_FC_RUNNER") or shutil.which("curie-firecracker")
        if not fc_bin:
            return build_report(
                mode="run",
                backend=backend,
                results_by_id={},
                default_status="skip",
                default_reason="firecracker backend skipped: curie-firecracker runner not found",
            )
        cmd = [
            fc_bin,
            "run",
            "--kernel",
            args.kernel,
            "--vcpus",
            str(args.vcpus),
            "--mem-mib",
            str(args.mem_mib),
            "--timeout",
            str(args.timeout),
            "--boot-args",
            args.boot_args,
        ]
        if args.initrd:
            cmd.extend(["--initrd", args.initrd])
        if args.rootfs:
            cmd.extend(["--rootfs", args.rootfs])
    else:
        qemu_bin = shutil.which("qemu-system-x86_64")
        if not qemu_bin:
            return build_report(
                mode="run",
                backend=backend,
                results_by_id={},
                default_status="skip",
                default_reason="qemu backend skipped: qemu-system-x86_64 not found on PATH",
            )
        cmd = [
            qemu_bin,
            "-enable-kvm",
            "-cpu",
            "host",
            "-m",
            str(args.mem_mib),
            "-smp",
            str(args.vcpus),
            "-nographic",
            "-no-reboot",
            "-kernel",
            args.kernel,
            "-append",
            args.boot_args,
            "-netdev",
            "user,id=n0",
            "-device",
            "virtio-net-pci,netdev=n0",
        ]
        if args.initrd:
            cmd.extend(["-initrd", args.initrd])

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=args.timeout + 15.0, check=False)
    except subprocess.TimeoutExpired:
        return build_report(
            mode="run",
            backend=backend,
            results_by_id={},
            default_status="timeout",
            default_reason=f"{backend} VM timed out after {args.timeout}s",
        )
    parsed = parse_guest_output(proc.stdout + "\n" + proc.stderr)
    return build_report(
        mode="run",
        backend=backend,
        results_by_id=parsed,
        default_status="skip",
        default_reason=f"guest did not emit result line (vm rc={proc.returncode})",
        notes=[f"vm_rc={proc.returncode}"],
    )


def _write_json(path_str: str | None, payload: Mapping[str, Any], *, quiet: bool) -> None:
    rendered = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    if path_str:
        out_path = Path(path_str)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    if not (quiet and path_str):
        print(rendered, end="")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="curie-net-oracle", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_plan = sub.add_parser("plan", help="Emit complete Sovereign Network check matrix (exit 2)")
    p_plan.add_argument("--out", "--json-out", dest="out", default=None)
    p_plan.add_argument("--quiet", action="store_true")

    p_self = sub.add_parser("self-test", help="Run offline codec/parser/UDP-loopback tests")
    p_self.add_argument("--out", "--json-out", dest="out", default=None)
    p_self.add_argument("--quiet", action="store_true")

    p_run = sub.add_parser("run", help="Run live Sovereign Network oracle checks")
    p_run.add_argument("--backend", choices=("firecracker", "qemu", "local"), default="firecracker")
    p_run.add_argument("--kernel", default=None)
    p_run.add_argument("--initrd", default=None)
    p_run.add_argument("--rootfs", default=None)
    p_run.add_argument("--ifname", default="wg0")
    p_run.add_argument("--ssh-target", default=None, help="Live elysian-sshd HOST:PORT")
    p_run.add_argument("--sshd-bin", default=None, help="Optional elysian-sshd binary path")
    p_run.add_argument("--vcpus", type=int, default=2)
    p_run.add_argument("--mem-mib", type=int, default=512)
    p_run.add_argument("--timeout", type=float, default=60.0)
    p_run.add_argument("--boot-args", default="console=ttyS0 reboot=k panic=1")
    p_run.add_argument("--out", "--json-out", dest="out", default=None)
    p_run.add_argument("--quiet", action="store_true")

    p_val = sub.add_parser("validate", help="Validate a curie-net-oracle/v1 JSON report")
    p_val.add_argument("--report", required=True)
    p_val.add_argument("--out", "--json-out", dest="out", default=None)
    p_val.add_argument("--quiet", action="store_true")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.cmd == "plan":
        report = build_report(
            mode="plan",
            backend="none",
            results_by_id={},
            default_status="planned",
            default_reason="dry-run-plan",
            notes=[f"{c.id}: {c.ticket} {c.description}" for c in MATRIX],
        )
        _write_json(args.out, report, quiet=args.quiet)
        return report["overall"]["exit_code"]

    if args.cmd == "self-test":
        results = self_test()
        failed = [r for r in results if r["status"] != "pass"]
        payload = {
            "schema": SCHEMA,
            "mode": "self-test",
            "passed": len(results) - len(failed),
            "failed": len(failed),
            "total": len(results),
            "results": results,
        }
        _write_json(args.out, payload, quiet=args.quiet)
        return EXIT_FAIL if failed else EXIT_PASS

    if args.cmd == "validate":
        data = json.loads(Path(args.report).read_text(encoding="utf-8"))
        errors = validate_report(data)
        payload = {"schema": SCHEMA, "accounting_ok": len(errors) == 0, "errors": errors}
        _write_json(args.out, payload, quiet=args.quiet)
        return EXIT_PASS if not errors else EXIT_FAIL

    if args.backend == "local":
        records = guest.run_all(ifname=args.ifname, ssh_target=args.ssh_target, sshd_bin=args.sshd_bin)
        report = build_report(mode="run", backend="local", results_by_id={r["id"]: r for r in records})
    else:
        report = _run_vm_backend(args)
    _write_json(args.out, report, quiet=args.quiet)
    return report["overall"]["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
