#!/usr/bin/env python3
"""Headless QEMU + OVMF + swtpm Stage 2 networked workstation oracle.

Tracks `DAB-659` (`.#curie-stage2-oracle`).

Validates the 5-stage Elysia / PhiLia093 Stage 2 networked workstation boot
chain with strict fail-closed accounting and zero silent skips:
  1. philia093_elysia_zfs_mount  PhiLia093 -> Elysia -> multi-dataset ZFS mount
  2. dhcp_ipv6_network           DHCPv4 lease and IPv6 SLAAC/DHCPv6 readiness
  3. net_fw_rules                net-fw policy load, default-drop, allowlist
  4. wireguard_handshake         WireGuard wg0 Noise_IKpsk2 handshake & ping
  5. sunset_ssh_login            sunset SSH daemon key auth and remote command

The JSON report format is compatible with `.#curie-assurance-gate`
(`schema`, `mode`, `inventory`, `summary`, `accounting_ok`, `overall`, `gaps`).

Subcommands:
  plan        Emit complete 5-stage matrix (`planned`, exit 2).
  probe-host  Inspect QEMU, swtpm, OVMF firmware, and `/dev/kvm` readiness.
  render-cmd  Emit the headless QEMU + OVMF + swtpm command line without boot.
  run         Run host checks and, when guest images are provided, execute
              headless QEMU + OVMF + swtpm and parse `CURIE_STAGE2_JSON=` lines.
              Never reports unexecuted guest stages as `pass`.
  validate    Verify a `curie-stage2-oracle/v1` JSON report.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any, Mapping, Sequence

SCHEMA = "curie-stage2-oracle/v1"
JSON_PREFIX = "CURIE_STAGE2_JSON="
EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCOMPLETE = 2

KVM_GET_API_VERSION = 0xAE00
KVM_API_VERSION = 12

FORBIDDEN_HOST_PATHS = frozenset(
    {
        "/var/lib/sbctl",
        "/etc/secureboot",
        "/boot",
        "/efi",
        "/sys/firmware/efi/efivars",
    }
)

REQUIRED_ZFS_DATASETS: tuple[str, ...] = (
    "rpool/ROOT",
    "rpool/home",
    "rpool/var",
    "rpool/nix",
)

VALID_BUCKETS = ("pass", "fail", "skipped", "planned")


@dataclass(frozen=True)
class StageSpec:
    id: str
    order: int
    ticket: str
    description: str
    requires_guest: bool = True


STAGE_CHAIN: tuple[StageSpec, ...] = (
    StageSpec(
        "philia093_elysia_zfs_mount",
        1,
        "DAB-659",
        "PhiLia093 UEFI/TPM2 handoff to Elysia with multi-dataset ZFS mount "
        "(rpool/ROOT, rpool/home, rpool/var, rpool/nix)",
    ),
    StageSpec(
        "dhcp_ipv6_network",
        2,
        "DAB-659",
        "Guest NIC link-up with DHCPv4 lease and IPv6 SLAAC/DHCPv6 routing",
    ),
    StageSpec(
        "net_fw_rules",
        3,
        "DAB-659",
        "net-fw declarative firewall load, default-drop inbound, and allowlist pass",
    ),
    StageSpec(
        "wireguard_handshake",
        4,
        "DAB-659",
        "WireGuard wg0 Noise_IKpsk2 handshake completion and encrypted round-trip",
    ),
    StageSpec(
        "sunset_ssh_login",
        5,
        "DAB-659",
        "sunset SSH daemon ephemeral-key login and remote command verification",
    ),
)

STAGE_IDS: tuple[str, ...] = tuple(s.id for s in STAGE_CHAIN)
STAGE_BY_ID: dict[str, StageSpec] = {s.id: s for s in STAGE_CHAIN}


def validate_ephemeral_workspace(path: Path) -> Path:
    """Refuse host PKI, ESP, or live EFI variable paths."""
    resolved = str(path.resolve())
    for forbidden in FORBIDDEN_HOST_PATHS:
        if resolved == forbidden or resolved.startswith(forbidden + "/"):
            raise ValueError(f"Refusing to touch protected host path {forbidden!r}: {resolved!r}")
    return path


def kvm_available(path: str = "/dev/kvm") -> bool:
    """Return True only when `path` opens rw and reports KVM API version 12."""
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


def _find_binary(explicit: str | None, env_key: str, default_name: str) -> str | None:
    candidate = explicit or os.environ.get(env_key)
    if candidate:
        p = Path(candidate)
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        return None
    return shutil.which(default_name)


def _find_file(explicit: str | None, env_key: str) -> str | None:
    candidate = explicit or os.environ.get(env_key)
    if candidate and Path(candidate).is_file():
        return str(Path(candidate))
    return None


def probe_host_tools(
    *,
    qemu_bin: str | None = None,
    swtpm_bin: str | None = None,
    ovmf_code: str | None = None,
    ovmf_vars: str | None = None,
    kvm_path: str = "/dev/kvm",
) -> dict[str, Any]:
    """Read-only probe for headless QEMU + OVMF + swtpm + KVM prerequisites."""
    resolved_qemu = _find_binary(qemu_bin, "CURIE_QEMU_BIN", "qemu-system-x86_64")
    resolved_swtpm = _find_binary(swtpm_bin, "CURIE_SWTPM_BIN", "swtpm")
    resolved_code = _find_file(ovmf_code, "OVMF_CODE_PATH")
    resolved_vars = _find_file(ovmf_vars, "OVMF_VARS_PATH")
    has_kvm = kvm_available(kvm_path)

    checks = {
        "qemu_system_x86_64": {"available": resolved_qemu is not None, "path": resolved_qemu},
        "swtpm": {"available": resolved_swtpm is not None, "path": resolved_swtpm},
        "ovmf_code": {"available": resolved_code is not None, "path": resolved_code},
        "ovmf_vars": {"available": resolved_vars is not None, "path": resolved_vars},
        "kvm": {"available": has_kvm, "path": kvm_path if has_kvm else None},
    }
    missing = [name for name, info in checks.items() if not info["available"]]
    ready = len(missing) == 0
    return {
        "schema": SCHEMA,
        "mode": "probe-host",
        "ready": ready,
        "can_boot_tcg": all(checks[k]["available"] for k in ("qemu_system_x86_64", "swtpm", "ovmf_code", "ovmf_vars")),
        "missing": missing,
        "checks": checks,
    }


def validate_accounting(report: Mapping[str, Any]) -> list[str]:
    """Fail-closed accounting validator matching `.#curie-assurance-gate` invariants."""
    errors: list[str] = []
    if report.get("schema") != SCHEMA:
        errors.append(f"unexpected schema: {report.get('schema')!r}")

    if report.get("ephemeral_pki_only") is not True:
        errors.append("ephemeral_pki_only must be True")

    datasets = report.get("required_zfs_datasets")
    if datasets != list(REQUIRED_ZFS_DATASETS):
        errors.append(f"required_zfs_datasets mismatch: {datasets!r} != {list(REQUIRED_ZFS_DATASETS)!r}")

    stages = report.get("stages")
    if not isinstance(stages, dict):
        return errors + ["stages must be a dict"]

    missing = sorted(set(STAGE_IDS) - set(stages))
    extra = sorted(set(stages) - set(STAGE_IDS))
    if missing:
        errors.append(f"missing stages: {missing}")
    if extra:
        errors.append(f"unexpected stages: {extra}")

    counts = {b: 0 for b in VALID_BUCKETS}
    for sid, entry in stages.items():
        if not isinstance(entry, dict):
            errors.append(f"{sid}: malformed entry")
            continue
        status = entry.get("status")
        if not isinstance(status, str) or not status:
            errors.append(f"{sid}: missing status")
            continue
        bucket = status.split(":", 1)[0]
        if bucket not in counts:
            errors.append(f"{sid}: invalid status {status!r}")
            continue
        if bucket == "skipped" and (":" not in status or not status.split(":", 1)[1].strip()):
            errors.append(f"{sid}: skipped status must include a reason ({status!r})")
        counts[bucket] += 1

    summary = report.get("summary")
    if not isinstance(summary, dict):
        errors.append("summary must be a dict")
    else:
        for b in VALID_BUCKETS:
            if summary.get(b) != counts[b]:
                errors.append(f"summary.{b} mismatch ({summary.get(b)} != {counts[b]})")
        if summary.get("total") != len(STAGE_IDS):
            errors.append(f"summary.total mismatch ({summary.get('total')} != {len(STAGE_IDS)})")

    overall = report.get("overall")
    if not isinstance(overall, dict):
        errors.append("overall must be a dict")
    else:
        expected_verdict, expected_rc = _compute_overall(counts, accounting_ok=(len(errors) == 0))
        if overall.get("verdict") != expected_verdict:
            errors.append(f"overall.verdict mismatch ({overall.get('verdict')!r} != {expected_verdict!r})")
        if overall.get("exit_code") != expected_rc:
            errors.append(f"overall.exit_code mismatch ({overall.get('exit_code')!r} != {expected_rc!r})")

    return errors


def _compute_overall(counts: Mapping[str, int], *, accounting_ok: bool) -> tuple[str, int]:
    if not accounting_ok or counts.get("fail", 0) > 0:
        return "fail", EXIT_FAIL
    if counts.get("pass", 0) == len(STAGE_IDS):
        return "pass", EXIT_PASS
    return "incomplete", EXIT_INCOMPLETE


def build_report(
    *,
    mode: str,
    entries: Mapping[str, Mapping[str, Any]],
    gaps: Sequence[str] = (),
    host_probe: Mapping[str, Any] | None = None,
    notes: Sequence[str] = (),
) -> dict[str, Any]:
    counts = {b: 0 for b in VALID_BUCKETS}
    stages_out: dict[str, dict[str, Any]] = {}
    for spec in STAGE_CHAIN:
        raw = dict(entries.get(spec.id) or {"status": "fail", "detail": "missing stage result"})
        status = str(raw.get("status", "fail"))
        bucket = status.split(":", 1)[0]
        if bucket not in counts or (bucket == "skipped" and ":" not in status):
            bucket = "fail"
            raw["status"] = "fail"
        counts[bucket] += 1
        stages_out[spec.id] = {
            **asdict(spec),
            **raw,
        }

    summary = {**counts, "total": len(STAGE_IDS)}
    verdict, rc = _compute_overall(counts, accounting_ok=True)
    report: dict[str, Any] = {
        "schema": SCHEMA,
        "ticket": "DAB-659",
        "mode": mode,
        "ephemeral_pki_only": True,
        "required_zfs_datasets": list(REQUIRED_ZFS_DATASETS),
        "inventory": {
            "stage_count": len(STAGE_IDS),
            "stage_ids": list(STAGE_IDS),
            "zfs_datasets": list(REQUIRED_ZFS_DATASETS),
        },
        "summary": summary,
        "stages": stages_out,
        "gaps": list(gaps),
        "notes": list(notes),
        "overall": {"verdict": verdict, "exit_code": rc, "accounting_errors": []},
    }
    if host_probe is not None:
        report["host_probe"] = dict(host_probe)

    errors = validate_accounting(report)
    accounting_ok = len(errors) == 0
    report["accounting_ok"] = accounting_ok
    if errors:
        report["gaps"].extend(errors)
    verdict, rc = _compute_overall(counts, accounting_ok=accounting_ok)
    report["overall"] = {"verdict": verdict, "exit_code": rc, "accounting_errors": errors}
    return report


def build_stage2_qemu_command(
    *,
    qemu_bin: str,
    ovmf_code: Path,
    ovmf_vars_copy: Path,
    tpm_sock: Path,
    esp_img: Path,
    zfs_img: Path,
    serial_log: Path,
    accel: str = "kvm",
    vcpus: int = 4,
    mem_mib: int = 2048,
    ssh_host_port: int = 2222,
    wg_host_port: int = 51820,
    ipv6_net: str = "fd00:659::/64",
    secure_boot: bool = True,
) -> list[str]:
    """Construct the headless QEMU q35 + OVMF + swtpm Stage 2 command line."""
    if accel not in ("kvm", "tcg"):
        raise ValueError(f"Unsupported accel mode: {accel!r}")
    if vcpus < 1 or vcpus > 64:
        raise ValueError(f"vcpus out of range [1, 64]: {vcpus}")
    if mem_mib < 512:
        raise ValueError(f"mem_mib must be >= 512: {mem_mib}")
    for name, port in (("ssh_host_port", ssh_host_port), ("wg_host_port", wg_host_port)):
        if not (1024 <= port <= 65535):
            raise ValueError(f"{name} must be an unprivileged port [1024, 65535]: {port}")

    validate_ephemeral_workspace(ovmf_vars_copy)
    validate_ephemeral_workspace(tpm_sock)
    validate_ephemeral_workspace(serial_log)
    validate_ephemeral_workspace(esp_img)
    validate_ephemeral_workspace(zfs_img)

    accel_args = ["-accel", "kvm", "-cpu", "host"] if accel == "kvm" else ["-accel", "tcg", "-cpu", "max"]
    netdev = (
        f"user,id=net0,ipv6=on,ipv6-net={ipv6_net},"
        f"hostfwd=tcp:127.0.0.1:{ssh_host_port}-:22,"
        f"hostfwd=udp:127.0.0.1:{wg_host_port}-:51820"
    )
    cmd = [
        qemu_bin,
        "-M",
        "q35,smm=on",
        "-global",
        f"driver=cfi.pflash01,property=secure,value={'on' if secure_boot else 'off'}",
        "-global",
        "ICH9-LPC.disable_s3=1",
        *accel_args,
        "-smp",
        str(vcpus),
        "-m",
        str(mem_mib),
        "-nodefaults",
        "-no-reboot",
        "-display",
        "none",
        "-serial",
        f"file:{serial_log}",
        "-drive",
        f"if=pflash,format=raw,readonly=on,file={ovmf_code}",
        "-drive",
        f"if=pflash,format=raw,file={ovmf_vars_copy}",
        "-chardev",
        f"socket,id=chrtpm,path={tpm_sock}",
        "-tpmdev",
        "emulator,id=tpm0,chardev=chrtpm",
        "-device",
        "tpm-crb,tpmdev=tpm0",
        "-drive",
        f"if=none,id=esp,format=raw,readonly=on,file={esp_img}",
        "-device",
        "virtio-blk-pci,drive=esp,bootindex=1",
        "-drive",
        f"if=none,id=zfs0,format=raw,file={zfs_img}",
        "-device",
        "nvme,drive=zfs0,serial=ELYSIA2STAGE0",
        "-netdev",
        netdev,
        "-device",
        "virtio-net-pci,netdev=net0",
    ]
    return cmd


def build_swtpm_command(swtpm_bin: str, *, tpm_dir: Path, tpm_sock: Path, swtpm_log: Path) -> list[str]:
    """Construct the ephemeral `swtpm --tpm2` emulator command."""
    validate_ephemeral_workspace(tpm_dir)
    validate_ephemeral_workspace(tpm_sock)
    validate_ephemeral_workspace(swtpm_log)
    return [
        swtpm_bin,
        "socket",
        "--tpm2",
        "--tpmstate",
        f"dir={tpm_dir}",
        "--ctrl",
        f"type=unixio,path={tpm_sock}",
        "--log",
        f"file={swtpm_log},level=1",
    ]


def parse_stage2_serial(serial_text: str) -> dict[str, dict[str, Any]]:
    """Parse strict `CURIE_STAGE2_JSON={...}` lines emitted by a booted Stage 2 guest."""
    results: dict[str, dict[str, Any]] = {}
    for line in serial_text.splitlines():
        idx = line.find(JSON_PREFIX)
        if idx == -1:
            continue
        blob = line[idx + len(JSON_PREFIX) :].strip()
        try:
            rec = json.loads(blob)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        sid = rec.get("id")
        st = rec.get("status")
        if not isinstance(sid, str) or sid not in STAGE_BY_ID:
            continue
        if not isinstance(st, str) or st.split(":", 1)[0] not in VALID_BUCKETS:
            continue
        if sid == "philia093_elysia_zfs_mount" and st == "pass":
            mounted = rec.get("mounted_datasets")
            if not isinstance(mounted, list) or not all(ds in mounted for ds in REQUIRED_ZFS_DATASETS):
                results[sid] = {
                    "status": "fail",
                    "detail": (
                        f"missing required ZFS datasets; got {mounted!r}, "
                        f"expected {list(REQUIRED_ZFS_DATASETS)!r}"
                    ),
                }
                continue
        results[sid] = {
            "status": st,
            "detail": str(rec.get("detail") or ""),
            **({k: v for k, v in rec.items() if k not in ("id", "status", "detail")}),
        }
    return results


def _run_qemu_stage2(
    *,
    host: Mapping[str, Any],
    esp_img: Path | None,
    zfs_img: Path | None,
    accel: str,
    vcpus: int,
    mem_mib: int,
    ssh_host_port: int,
    wg_host_port: int,
    timeout_s: float,
    secure_boot: bool,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    gaps: list[str] = []
    for path in (esp_img, zfs_img):
        if path is not None:
            validate_ephemeral_workspace(path)

    missing = []
    if esp_img is None or not esp_img.is_file():
        missing.append(f"esp-img={esp_img if esp_img is not None else '<unset>'}")
    if zfs_img is None or not zfs_img.is_file():
        missing.append(f"zfs-img={zfs_img if zfs_img is not None else '<unset>'}")
    if missing:
        entries = {
            s.id: {"status": "skipped:missing-guest-image", "detail": f"absent: {', '.join(missing)}"}
            for s in STAGE_CHAIN
        }
        gaps.append(f"missing guest images: {', '.join(missing)}")
        return entries, gaps
    assert esp_img is not None and zfs_img is not None

    checks = host["checks"]
    qemu_bin = checks["qemu_system_x86_64"]["path"]
    swtpm_bin = checks["swtpm"]["path"]
    ovmf_code = checks["ovmf_code"]["path"]
    ovmf_vars = checks["ovmf_vars"]["path"]
    if not all((qemu_bin, swtpm_bin, ovmf_code, ovmf_vars)):
        reason = "missing-tools"
        entries = {
            s.id: {"status": f"skipped:{reason}", "detail": f"missing host tools: {host['missing']}"}
            for s in STAGE_CHAIN
        }
        gaps.append(f"missing host tools: {host['missing']}")
        return entries, gaps
    if accel == "kvm" and not checks["kvm"]["available"]:
        entries = {
            s.id: {"status": "skipped:no-kvm", "detail": "/dev/kvm unavailable for --accel kvm"}
            for s in STAGE_CHAIN
        }
        gaps.append("kvm unavailable for --accel kvm")
        return entries, gaps

    with tempfile.TemporaryDirectory(prefix="curie-stage2-oracle.") as td:
        run_dir = validate_ephemeral_workspace(Path(td))
        tpm_dir = run_dir / "tpm"
        tpm_dir.mkdir(mode=0o700)
        tpm_sock = run_dir / "swtpm.sock"
        swtpm_log = run_dir / "swtpm.log"
        serial_log = run_dir / "serial.log"
        qemu_stderr = run_dir / "qemu.stderr.log"
        vars_copy = run_dir / "OVMF_VARS.fd"
        shutil.copyfile(ovmf_vars, vars_copy)
        serial_log.write_bytes(b"")

        swtpm_cmd = build_swtpm_command(swtpm_bin, tpm_dir=tpm_dir, tpm_sock=tpm_sock, swtpm_log=swtpm_log)
        qemu_cmd = build_stage2_qemu_command(
            qemu_bin=qemu_bin,
            ovmf_code=Path(ovmf_code),
            ovmf_vars_copy=vars_copy,
            tpm_sock=tpm_sock,
            esp_img=esp_img,
            zfs_img=zfs_img,
            serial_log=serial_log,
            accel=accel,
            vcpus=vcpus,
            mem_mib=mem_mib,
            ssh_host_port=ssh_host_port,
            wg_host_port=wg_host_port,
            secure_boot=secure_boot,
        )

        swtpm_proc = subprocess.Popen(swtpm_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        qemu_proc: subprocess.Popen[bytes] | None = None
        timed_out = False
        try:
            for _ in range(50):
                if tpm_sock.exists():
                    break
                time.sleep(0.1)
            if not tpm_sock.exists():
                entries = {s.id: {"status": "fail", "detail": "swtpm socket did not appear"} for s in STAGE_CHAIN}
                gaps.append("swtpm socket did not appear")
                return entries, gaps

            with qemu_stderr.open("wb") as err_fh:
                qemu_proc = subprocess.Popen(
                    qemu_cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=err_fh,
                )
                deadline = time.monotonic() + timeout_s
                while qemu_proc.poll() is None:
                    text = serial_log.read_bytes().decode("utf-8", errors="replace")
                    if re.search(r"CURIE_STAGE2_DONE=", text):
                        time.sleep(0.5)
                        break
                    if time.monotonic() >= deadline:
                        timed_out = True
                        break
                    time.sleep(0.25)
        finally:
            if qemu_proc is not None and qemu_proc.poll() is None:
                qemu_proc.terminate()
                try:
                    qemu_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    qemu_proc.kill()
                    qemu_proc.wait(timeout=5)
            if swtpm_proc.poll() is None:
                swtpm_proc.terminate()
                try:
                    swtpm_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    swtpm_proc.kill()
                    swtpm_proc.wait(timeout=5)

        serial_text = serial_log.read_bytes().decode("utf-8", errors="replace")
        parsed = parse_stage2_serial(serial_text)
        entries = {}
        for spec in STAGE_CHAIN:
            if spec.id in parsed:
                entries[spec.id] = parsed[spec.id]
            elif timed_out:
                entries[spec.id] = {"status": "fail", "detail": f"VM timed out after {timeout_s:g}s before emitting result"}
                gaps.append(f"{spec.id}: timeout")
            else:
                entries[spec.id] = {"status": "skipped:no-guest-marker", "detail": "guest did not emit CURIE_STAGE2_JSON line"}
                gaps.append(f"{spec.id}: skipped:no-guest-marker")
        return entries, gaps


def _write_json(path_str: str | None, payload: Mapping[str, Any], *, quiet: bool) -> None:
    rendered = json.dumps(payload, indent=2) + "\n"
    if path_str:
        out_path = Path(path_str)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    if not (quiet and path_str):
        print(rendered, end="")


def _add_tool_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--qemu-bin", default=None)
    parser.add_argument("--swtpm-bin", default=None)
    parser.add_argument("--ovmf-code", default=None)
    parser.add_argument("--ovmf-vars", default=None)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="curie-stage2-oracle", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_plan = sub.add_parser("plan", help="Emit complete 5-stage Stage 2 plan (exit 2)")
    p_plan.add_argument("--out", "--json-out", dest="out", default=None)
    p_plan.add_argument("--quiet", action="store_true")

    p_probe = sub.add_parser("probe-host", help="Inspect QEMU, swtpm, OVMF, and KVM readiness")
    _add_tool_args(p_probe)
    p_probe.add_argument("--out", "--json-out", dest="out", default=None)
    p_probe.add_argument("--quiet", action="store_true")

    p_render = sub.add_parser("render-cmd", help="Render headless QEMU+OVMF+swtpm command without booting")
    _add_tool_args(p_render)
    p_render.add_argument("--esp-img", default="/tmp/stage2-esp.img")
    p_render.add_argument("--zfs-img", default="/tmp/stage2-zfs.img")
    p_render.add_argument("--accel", choices=("kvm", "tcg"), default="kvm")
    p_render.add_argument("--vcpus", type=int, default=4)
    p_render.add_argument("--mem-mib", type=int, default=2048)
    p_render.add_argument("--ssh-host-port", type=int, default=2222)
    p_render.add_argument("--wg-host-port", type=int, default=51820)
    p_render.add_argument("--insecure-boot", action="store_true", help="Disable pflash secure=on (debug only)")
    p_render.add_argument("--out", "--json-out", dest="out", default=None)
    p_render.add_argument("--quiet", action="store_true")

    p_run = sub.add_parser("run", help="Run host checks and optional headless Stage 2 QEMU+OVMF+swtpm boot")
    _add_tool_args(p_run)
    p_run.add_argument("--esp-img", default=None)
    p_run.add_argument("--zfs-img", default=None)
    p_run.add_argument("--accel", choices=("kvm", "tcg"), default="kvm")
    p_run.add_argument("--vcpus", type=int, default=4)
    p_run.add_argument("--mem-mib", type=int, default=2048)
    p_run.add_argument("--ssh-host-port", type=int, default=2222)
    p_run.add_argument("--wg-host-port", type=int, default=51820)
    p_run.add_argument("--timeout", type=float, default=180.0)
    p_run.add_argument("--insecure-boot", action="store_true", help="Disable pflash secure=on (debug only)")
    p_run.add_argument("--out", "--json-out", dest="out", default=None)
    p_run.add_argument("--quiet", action="store_true")

    p_val = sub.add_parser("validate", help="Validate a curie-stage2-oracle/v1 JSON report")
    p_val.add_argument("--report", required=True)
    p_val.add_argument("--out", "--json-out", dest="out", default=None)
    p_val.add_argument("--quiet", action="store_true")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.cmd == "plan":
        entries = {s.id: {"status": "planned", "detail": "plan-only; not executed"} for s in STAGE_CHAIN}
        report = build_report(mode="plan", entries=entries)
        _write_json(args.out, report, quiet=args.quiet)
        return report["overall"]["exit_code"]

    if args.cmd == "probe-host":
        probe = probe_host_tools(
            qemu_bin=args.qemu_bin,
            swtpm_bin=args.swtpm_bin,
            ovmf_code=args.ovmf_code,
            ovmf_vars=args.ovmf_vars,
        )
        _write_json(args.out, probe, quiet=args.quiet)
        return EXIT_PASS if probe["ready"] else EXIT_INCOMPLETE

    if args.cmd == "render-cmd":
        with tempfile.TemporaryDirectory(prefix="curie-stage2-render.") as td:
            d = validate_ephemeral_workspace(Path(td))
            qemu_bin = _find_binary(args.qemu_bin, "CURIE_QEMU_BIN", "qemu-system-x86_64") or "qemu-system-x86_64"
            swtpm_bin = _find_binary(args.swtpm_bin, "CURIE_SWTPM_BIN", "swtpm") or "swtpm"
            ovmf_code = Path(_find_file(args.ovmf_code, "OVMF_CODE_PATH") or "/path/to/OVMF_CODE.fd")
            vars_copy = d / "OVMF_VARS.fd"
            tpm_dir = d / "tpm"
            tpm_sock = d / "swtpm.sock"
            swtpm_log = d / "swtpm.log"
            serial_log = d / "serial.log"
            try:
                swtpm_cmd = build_swtpm_command(swtpm_bin, tpm_dir=tpm_dir, tpm_sock=tpm_sock, swtpm_log=swtpm_log)
                qemu_cmd = build_stage2_qemu_command(
                    qemu_bin=qemu_bin,
                    ovmf_code=ovmf_code,
                    ovmf_vars_copy=vars_copy,
                    tpm_sock=tpm_sock,
                    esp_img=Path(args.esp_img),
                    zfs_img=Path(args.zfs_img),
                    serial_log=serial_log,
                    accel=args.accel,
                    vcpus=args.vcpus,
                    mem_mib=args.mem_mib,
                    ssh_host_port=args.ssh_host_port,
                    wg_host_port=args.wg_host_port,
                    secure_boot=not args.insecure_boot,
                )
            except ValueError as err:
                _write_json(args.out, {"schema": SCHEMA, "mode": "render-cmd", "error": str(err)}, quiet=args.quiet)
                return EXIT_FAIL
            payload = {
                "schema": SCHEMA,
                "mode": "render-cmd",
                "ephemeral_pki_only": True,
                "required_zfs_datasets": list(REQUIRED_ZFS_DATASETS),
                "swtpm_cmd": swtpm_cmd,
                "qemu_cmd": qemu_cmd,
            }
            _write_json(args.out, payload, quiet=args.quiet)
            return EXIT_PASS

    if args.cmd == "validate":
        data = json.loads(Path(args.report).read_text(encoding="utf-8"))
        errors = validate_accounting(data)
        payload = {"schema": SCHEMA, "report": args.report, "accounting_ok": len(errors) == 0, "errors": errors}
        _write_json(args.out, payload, quiet=args.quiet)
        return EXIT_PASS if not errors else EXIT_FAIL

    # args.cmd == "run"
    host = probe_host_tools(
        qemu_bin=args.qemu_bin,
        swtpm_bin=args.swtpm_bin,
        ovmf_code=args.ovmf_code,
        ovmf_vars=args.ovmf_vars,
    )
    if args.esp_img or args.zfs_img:
        try:
            entries, gaps = _run_qemu_stage2(
                host=host,
                esp_img=Path(args.esp_img) if args.esp_img else None,
                zfs_img=Path(args.zfs_img) if args.zfs_img else None,
                accel=args.accel,
                vcpus=args.vcpus,
                mem_mib=args.mem_mib,
                ssh_host_port=args.ssh_host_port,
                wg_host_port=args.wg_host_port,
                timeout_s=args.timeout,
                secure_boot=not args.insecure_boot,
            )
        except ValueError as err:
            entries = {s.id: {"status": "fail", "detail": str(err)} for s in STAGE_CHAIN}
            gaps = [str(err)]
        mode = f"run:qemu-{args.accel}"
    else:
        reason = "no-stage2-guest-image" if host["ready"] or host["can_boot_tcg"] else "missing-tools"
        detail = (
            "pass --esp-img and --zfs-img to boot headless QEMU+OVMF+swtpm Stage 2 guest"
            if reason == "no-stage2-guest-image"
            else f"missing host tools: {host['missing']}"
        )
        entries = {s.id: {"status": f"skipped:{reason}", "detail": detail} for s in STAGE_CHAIN}
        gaps = [f"{s.id}: skipped:{reason}" for s in STAGE_CHAIN]
        mode = "run:host"

    report = build_report(mode=mode, entries=entries, gaps=gaps, host_probe=host)
    _write_json(args.out, report, quiet=args.quiet)
    return report["overall"]["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
