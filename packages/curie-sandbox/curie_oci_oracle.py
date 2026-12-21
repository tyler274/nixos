#!/usr/bin/env python3
"""Rootless Elysia OCI, ZFS lease, CDI, and escape-check oracle.

Tracks `DAB-605` (`.#curie-oci-oracle`, `M8.7f`).

Validates the 4-check Elysia / PhiLia093 container assurance contract aligned
with `elysian-realm/src/oci.rs` (`OCI Runtime Spec 1.2.0`):
  1. rootless_oci_lifecycle      Rootless create/start/pause/stop/delete FSM & UID map
  2. zfs_lease_zero_leak_teardown  ZFS DatasetLease acquire/release with zero lingering state
  3. gpu_dmabuf_cdi_contract     GPU/DMA-BUF CDI allowlist, no host-root escape, no secrets
  4. am_i_isolated_hook          Optional `am-i-isolated` JSON escape self-check hook

The JSON report format is compatible with `.#curie-assurance-gate`
(`schema`, `mode`, `inventory`, `summary`, `accounting_ok`, `overall`, `gaps`).

Subcommands:
  plan           Emit complete 4-check matrix (`planned`, exit 2).
  self-test      Run offline contract checks (FSM, lease teardown, CDI, path guards).
  probe-host     Inspect `elysian-oci`, `elysian-ctr`, `am-i-isolated`, `zfs`, `zpool`.
  validate-spec  Validate an OCI bundle spec JSON and optional CDI document JSON.
  run            Run available host/hook checks and honestly mark absent live checks
                 as `skipped:<reason>` (exit 2). Never reports absent runs as `pass`.
  validate       Verify a `curie-oci-oracle/v1` JSON report.
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Mapping, Sequence

SCHEMA = "curie-oci-oracle/v1"
OCI_SPEC_VERSION = "1.2.0"
VALID_CDI_VERSIONS = frozenset({"0.5.0", "0.6.0", "0.7.0", "0.8.0"})

EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCOMPLETE = 2

MAX_ID_LEN = 64
MAX_PATH_LEN = 256
MAX_CONTAINER_ENV_KEYS = 32
MAX_CDI_DEVICES = 32

VALID_TIERS = frozenset({"elysian-ns", "elysian-microvm", "elysian-vtl1"})
VALID_STATES = frozenset({"creating", "created", "running", "paused", "stopped", "deleted"})
VALID_BUCKETS = ("pass", "fail", "skipped", "planned")

# Matches elysian-realm/src/oci.rs::FORBIDDEN_SECRET_KEYS.
FORBIDDEN_SECRET_KEYS = frozenset(
    {
        "password",
        "passphrase",
        "secret",
        "raw_key",
        "key_material",
        "key_bytes",
        "key_hex",
        "key_b64",
        "luks_passphrase",
        "api_key",
        "private_key",
        "token",
    }
)

FORBIDDEN_HOST_PATHS = frozenset(
    {
        "/",
        "/var/lib/sbctl",
        "/etc/secureboot",
        "/boot",
        "/efi",
        "/sys/firmware/efi/efivars",
        "/dev",
        "/proc",
        "/sys",
    }
)

ALLOWED_CDI_DEV_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^/dev/dri/renderD[0-9]+$"),
    re.compile(r"^/dev/nvidia[0-9]+$"),
    re.compile(r"^/dev/nvidiactl$"),
    re.compile(r"^/dev/nvidia-uvm(?:-tools)?$"),
    re.compile(r"^/dev/nvidia-modeset$"),
    re.compile(r"^/dev/dma_heap/[A-Za-z0-9_.-]+$"),
)

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
CDI_KIND_RE = re.compile(r"^[a-z0-9][a-z0-9.-]*/[a-z0-9][a-z0-9._-]*$")


@dataclass(frozen=True)
class CheckSpec:
    id: str
    order: int
    ticket: str
    description: str


CHECK_CHAIN: tuple[CheckSpec, ...] = (
    CheckSpec(
        "rootless_oci_lifecycle",
        1,
        "DAB-605",
        "Rootless elysian-oci 1.2.0 lifecycle FSM, non-root UID mapping, and guarded delete",
    ),
    CheckSpec(
        "zfs_lease_zero_leak_teardown",
        2,
        "DAB-605",
        "ZFS DatasetLease acquire/release with zero lingering leases, mounts, or clones",
    ),
    CheckSpec(
        "gpu_dmabuf_cdi_contract",
        3,
        "DAB-605",
        "GPU/DMA-BUF CDI device allowlist, zero host-root bind escape, zero secret env keys",
    ),
    CheckSpec(
        "am_i_isolated_hook",
        4,
        "DAB-605",
        "Optional am-i-isolated JSON escape self-check hook",
    ),
)

CHECK_IDS: tuple[str, ...] = tuple(c.id for c in CHECK_CHAIN)


def validate_ephemeral_workspace(path: Path) -> Path:
    """Refuse host root, PKI, ESP, live EFI vars, and pseudo-filesystems."""
    raw = str(path)
    if not raw or "\x00" in raw:
        raise ValueError(f"Invalid path: {raw!r}")
    resolved = str(path.resolve())
    if resolved == "/":
        raise ValueError("Refusing to touch protected host path '/'")
    for forbidden in FORBIDDEN_HOST_PATHS:
        if forbidden == "/":
            continue
        if resolved == forbidden or resolved.startswith(forbidden + "/"):
            raise ValueError(f"Refusing to touch protected host path {forbidden!r}: {resolved!r}")
    return path


def _has_control_bytes(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def _check_env_list(env: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(env, list):
        return ["env must be a list of KEY=VALUE strings"]
    if len(env) > MAX_CONTAINER_ENV_KEYS:
        errors.append(f"env exceeds MAX_CONTAINER_ENV_KEYS ({len(env)} > {MAX_CONTAINER_ENV_KEYS})")
    for item in env:
        if not isinstance(item, str) or "=" not in item or _has_control_bytes(item):
            errors.append(f"malformed env entry: {item!r}")
            continue
        key = item.split("=", 1)[0].strip().lower()
        if key in FORBIDDEN_SECRET_KEYS:
            errors.append(f"forbidden secret env key: {key!r}")
    return errors


def next_container_state(
    current: str,
    event: str,
    *,
    held_leases: int = 0,
    held_gpus: int = 0,
) -> tuple[str | None, str | None]:
    """Mirror of `elysian-realm/src/oci.rs::next_container_state`."""
    if current not in VALID_STATES:
        return None, f"invalid state: {current!r}"
    if held_leases < 0 or held_gpus < 0:
        return None, "negative lease/gpu count"
    if (current, event) == ("creating", "finish_create"):
        return "created", None
    if (current, event) == ("created", "start"):
        return "running", None
    if (current, event) == ("running", "pause"):
        return "paused", None
    if (current, event) == ("paused", "resume"):
        return "running", None
    if event == "stop" and current in ("created", "running", "paused"):
        return "stopped", None
    if (current, event) == ("stopped", "delete"):
        if held_leases > 0:
            return None, f"cannot delete container while holding {held_leases} ZFS lease(s)"
        if held_gpus > 0:
            return None, f"cannot delete container while holding {held_gpus} GPU attachment(s)"
        return "deleted", None
    return None, f"illegal transition {current!r} --{event!r}--> ?"


def validate_oci_bundle_spec(spec: Mapping[str, Any]) -> list[str]:
    """Validate an Elysia OCI 1.2.0 rootless bundle specification."""
    errors: list[str] = []
    if not isinstance(spec, dict):
        return ["spec must be a JSON object"]

    if spec.get("ociVersion") != OCI_SPEC_VERSION:
        errors.append(f"ociVersion must be {OCI_SPEC_VERSION!r}, got {spec.get('ociVersion')!r}")

    cid = spec.get("id")
    if not isinstance(cid, str) or len(cid) > MAX_ID_LEN or not ID_RE.match(cid):
        errors.append(f"invalid container id: {cid!r}")

    tier = spec.get("tier")
    if tier not in VALID_TIERS:
        errors.append(f"invalid container tier: {tier!r} (expected one of {sorted(VALID_TIERS)})")

    if spec.get("rootless") is not True:
        errors.append("rootless must be True")

    uid_maps = spec.get("uidMappings")
    if not isinstance(uid_maps, list) or not uid_maps:
        errors.append("uidMappings must be a non-empty list for rootless containers")
    else:
        for entry in uid_maps:
            if not isinstance(entry, dict):
                errors.append(f"malformed uidMapping: {entry!r}")
                continue
            host_id = entry.get("hostID")
            size = entry.get("size")
            if isinstance(host_id, bool) or not isinstance(host_id, int) or host_id <= 0:
                errors.append(f"rootless uidMapping hostID must be > 0, got {host_id!r}")
            if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
                errors.append(f"uidMapping size must be > 0, got {size!r}")

    env = spec.get("env", [])
    errors.extend(_check_env_list(env))

    mounts = spec.get("mounts", [])
    if not isinstance(mounts, list):
        errors.append("mounts must be a list")
    else:
        for m in mounts:
            if not isinstance(m, dict):
                errors.append(f"malformed mount entry: {m!r}")
                continue
            src = m.get("source")
            if not isinstance(src, str) or len(src) > MAX_PATH_LEN or _has_control_bytes(src):
                errors.append(f"invalid mount source: {src!r}")
                continue
            if ".." in Path(src).parts:
                errors.append(f"mount source must not contain '..': {src!r}")
                continue
            if src.startswith("/"):
                try:
                    validate_ephemeral_workspace(Path(src))
                except ValueError as err:
                    errors.append(f"mount source rejected: {err}")

    return errors


def validate_cdi_document(doc: Mapping[str, Any]) -> list[str]:
    """Validate a Container Device Interface (CDI) document for GPU/DMA-BUF devices."""
    errors: list[str] = []
    if not isinstance(doc, dict):
        return ["cdi document must be a JSON object"]

    if doc.get("cdiVersion") not in VALID_CDI_VERSIONS:
        errors.append(f"unsupported cdiVersion: {doc.get('cdiVersion')!r}")

    kind = doc.get("kind")
    if not isinstance(kind, str) or not CDI_KIND_RE.match(kind):
        errors.append(f"invalid CDI kind: {kind!r}")

    devices = doc.get("devices")
    if not isinstance(devices, list) or not devices:
        return errors + ["devices must be a non-empty list"]
    if len(devices) > MAX_CDI_DEVICES:
        errors.append(f"devices exceeds MAX_CDI_DEVICES ({len(devices)} > {MAX_CDI_DEVICES})")

    for dev in devices:
        if not isinstance(dev, dict):
            errors.append(f"malformed CDI device: {dev!r}")
            continue
        name = dev.get("name")
        if not isinstance(name, str) or not ID_RE.match(name):
            errors.append(f"invalid CDI device name: {name!r}")
        edits = dev.get("containerEdits")
        if not isinstance(edits, dict):
            errors.append(f"device {name!r}: containerEdits must be a dict")
            continue
        if "env" in edits:
            errors.extend(f"device {name!r}: {e}" for e in _check_env_list(edits["env"]))
        nodes = edits.get("deviceNodes", [])
        if not isinstance(nodes, list):
            errors.append(f"device {name!r}: deviceNodes must be a list")
            continue
        for node in nodes:
            if not isinstance(node, dict):
                errors.append(f"device {name!r}: malformed deviceNode {node!r}")
                continue
            path = node.get("path")
            if not isinstance(path, str) or ".." in Path(path).parts or _has_control_bytes(path):
                errors.append(f"device {name!r}: invalid deviceNode path {path!r}")
                continue
            if not any(pat.match(path) for pat in ALLOWED_CDI_DEV_PATTERNS):
                errors.append(f"device {name!r}: disallowed CDI deviceNode path {path!r}")

    return errors


def validate_zfs_lease_teardown(report: Mapping[str, Any]) -> list[str]:
    """Verify zero lingering ZFS leases, mounts, clones, or GPU attachments."""
    errors: list[str] = []
    if not isinstance(report, dict):
        return ["lease teardown report must be a dict"]
    for key in ("acquired_leases", "released_leases", "lingering_leases", "lingering_mounts", "lingering_clones", "lingering_gpu_attachments"):
        val = report.get(key)
        if not isinstance(val, int) or isinstance(val, bool) or val < 0:
            errors.append(f"{key} must be a non-negative integer, got {val!r}")
    if errors:
        return errors
    if report["acquired_leases"] != report["released_leases"]:
        errors.append(f"lease count mismatch: acquired={report['acquired_leases']} != released={report['released_leases']}")
    for key in ("lingering_leases", "lingering_mounts", "lingering_clones", "lingering_gpu_attachments"):
        if report[key] != 0:
            errors.append(f"{key} must be 0 after teardown, got {report[key]}")
    return errors


def _find_binary(explicit: str | None, env_key: str, default_name: str) -> str | None:
    candidate = explicit or os.environ.get(env_key)
    if candidate:
        p = Path(candidate)
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        return None
    return shutil.which(default_name)


def probe_host_tools(
    *,
    oci_bin: str | None = None,
    ctr_bin: str | None = None,
    am_i_isolated_bin: str | None = None,
) -> dict[str, Any]:
    """Read-only probe for Elysia OCI runtime and ZFS CLI host tooling."""
    checks = {
        "elysian_oci": {"available": False, "path": _find_binary(oci_bin, "CURIE_ELYSIAN_OCI_BIN", "elysian-oci")},
        "elysian_ctr": {"available": False, "path": _find_binary(ctr_bin, "CURIE_ELYSIAN_CTR_BIN", "elysian-ctr")},
        "am_i_isolated": {
            "available": False,
            "path": _find_binary(am_i_isolated_bin, "CURIE_AM_I_ISOLATED_BIN", "am-i-isolated"),
        },
        "zfs": {"available": False, "path": shutil.which("zfs")},
        "zpool": {"available": False, "path": shutil.which("zpool")},
    }
    for info in checks.values():
        info["available"] = info["path"] is not None
    missing = [k for k, v in checks.items() if not v["available"]]
    return {
        "schema": SCHEMA,
        "mode": "probe-host",
        "ready": len(missing) == 0,
        "missing": missing,
        "checks": checks,
    }


def run_am_i_isolated_hook(binary: str | None, *, timeout_s: float = 30.0) -> dict[str, Any]:
    """Run optional `am-i-isolated --json` hook with strict JSON verdict parsing."""
    if not binary:
        return {"status": "skipped:no-am-i-isolated-bin", "detail": "am-i-isolated binary not found"}
    p = Path(binary)
    if not (p.is_file() and os.access(p, os.X_OK)):
        return {"status": "skipped:no-am-i-isolated-bin", "detail": f"not executable: {binary}"}
    try:
        proc = subprocess.run(
            [str(p), "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as err:
        return {"status": "fail", "detail": f"am-i-isolated execution error: {err}"}
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {"status": "fail", "detail": f"am-i-isolated emitted invalid JSON (rc={proc.returncode})"}
    if not isinstance(payload, dict):
        return {"status": "fail", "detail": "am-i-isolated JSON output must be an object"}
    verdict = payload.get("verdict")
    isolated = payload.get("isolated")
    if proc.returncode == 0 and (verdict == "pass" or isolated is True):
        return {"status": "pass", "detail": "am-i-isolated confirmed containment", "hook_payload": payload}
    return {
        "status": "fail",
        "detail": f"am-i-isolated failed (rc={proc.returncode}, verdict={verdict!r}, isolated={isolated!r})",
        "hook_payload": payload,
    }


def _compute_overall(counts: Mapping[str, int], *, accounting_ok: bool) -> tuple[str, int]:
    if not accounting_ok or counts.get("fail", 0) > 0:
        return "fail", EXIT_FAIL
    if counts.get("pass", 0) == len(CHECK_IDS):
        return "pass", EXIT_PASS
    return "incomplete", EXIT_INCOMPLETE


def validate_accounting(report: Mapping[str, Any]) -> list[str]:
    """Fail-closed accounting validator compatible with `.#curie-assurance-gate`."""
    errors: list[str] = []
    if report.get("schema") != SCHEMA:
        errors.append(f"unexpected schema: {report.get('schema')!r}")
    if report.get("ephemeral_only") is not True:
        errors.append("ephemeral_only must be True")
    if report.get("oci_spec_version") != OCI_SPEC_VERSION:
        errors.append(f"oci_spec_version must be {OCI_SPEC_VERSION!r}")

    checks = report.get("checks")
    if not isinstance(checks, dict):
        return errors + ["checks must be a dict"]

    missing = sorted(set(CHECK_IDS) - set(checks))
    extra = sorted(set(checks) - set(CHECK_IDS))
    if missing:
        errors.append(f"missing checks: {missing}")
    if extra:
        errors.append(f"unexpected checks: {extra}")

    counts = {b: 0 for b in VALID_BUCKETS}
    for cid, entry in checks.items():
        if not isinstance(entry, dict):
            errors.append(f"{cid}: malformed entry")
            continue
        status = entry.get("status")
        if not isinstance(status, str) or not status:
            errors.append(f"{cid}: missing status")
            continue
        bucket = status.split(":", 1)[0]
        if bucket not in counts:
            errors.append(f"{cid}: invalid status {status!r}")
            continue
        if bucket == "skipped" and (":" not in status or not status.split(":", 1)[1].strip()):
            errors.append(f"{cid}: skipped status must include a reason ({status!r})")
        counts[bucket] += 1

    summary = report.get("summary")
    if not isinstance(summary, dict):
        errors.append("summary must be a dict")
    else:
        for b in VALID_BUCKETS:
            if summary.get(b) != counts[b]:
                errors.append(f"summary.{b} mismatch ({summary.get(b)} != {counts[b]})")
        if summary.get("total") != len(CHECK_IDS):
            errors.append(f"summary.total mismatch ({summary.get('total')} != {len(CHECK_IDS)})")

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


def build_report(
    *,
    mode: str,
    entries: Mapping[str, Mapping[str, Any]],
    gaps: Sequence[str] = (),
    host_probe: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    counts = {b: 0 for b in VALID_BUCKETS}
    checks_out: dict[str, dict[str, Any]] = {}
    for spec in CHECK_CHAIN:
        raw = dict(entries.get(spec.id) or {"status": "fail", "detail": "missing check result"})
        status = str(raw.get("status", "fail"))
        bucket = status.split(":", 1)[0]
        if bucket not in counts or (bucket == "skipped" and (":" not in status or not status.split(":", 1)[1].strip())):
            bucket = "fail"
            raw["status"] = "fail"
        counts[bucket] += 1
        checks_out[spec.id] = {**asdict(spec), **raw}

    summary = {**counts, "total": len(CHECK_IDS)}
    verdict, rc = _compute_overall(counts, accounting_ok=True)
    report: dict[str, Any] = {
        "schema": SCHEMA,
        "ticket": "DAB-605",
        "mode": mode,
        "ephemeral_only": True,
        "oci_spec_version": OCI_SPEC_VERSION,
        "inventory": {"check_count": len(CHECK_IDS), "check_ids": list(CHECK_IDS)},
        "summary": summary,
        "checks": checks_out,
        "gaps": list(gaps),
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


def self_test() -> dict[str, Any]:
    """Deterministic offline checks for lifecycle FSM, lease teardown, CDI, and path guards."""
    cases: list[dict[str, Any]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        cases.append({"name": name, "status": "pass" if ok else "fail", "detail": detail})

    # Lifecycle happy path + guarded delete rejection.
    st, err = next_container_state("creating", "finish_create")
    check("fsm_create", st == "created" and err is None)
    st, err = next_container_state("created", "start")
    check("fsm_start", st == "running" and err is None)
    st, err = next_container_state("running", "pause")
    check("fsm_pause", st == "paused" and err is None)
    st, err = next_container_state("paused", "resume")
    check("fsm_resume", st == "running" and err is None)
    st, err = next_container_state("running", "delete")
    check("fsm_forbid_delete_running", st is None and err is not None)
    st, err = next_container_state("stopped", "delete", held_leases=1)
    check("fsm_forbid_delete_with_lease", st is None and err is not None)
    st, err = next_container_state("stopped", "delete", held_gpus=1)
    check("fsm_forbid_delete_with_gpu", st is None and err is not None)
    st, err = next_container_state("stopped", "delete", held_leases=0, held_gpus=0)
    check("fsm_delete_clean", st == "deleted" and err is None)

    good_spec = {
        "ociVersion": OCI_SPEC_VERSION,
        "id": "elysia-ctr-01",
        "tier": "elysian-ns",
        "rootless": True,
        "uidMappings": [{"containerID": 0, "hostID": 100000, "size": 65536}],
        "env": ["TERM=xterm-256color"],
        "mounts": [{"source": "/tmp/elysia-oci-work/rootfs", "destination": "/"}],
    }
    check("oci_spec_valid", validate_oci_bundle_spec(good_spec) == [])
    bad_spec = {**good_spec, "env": ["API_KEY=nope"], "mounts": [{"source": "/boot", "destination": "/b"}]}
    errs = validate_oci_bundle_spec(bad_spec)
    check("oci_spec_rejects_secret_and_boot_mount", len(errs) == 2, f"errs={errs}")

    good_cdi = {
        "cdiVersion": "0.6.0",
        "kind": "elysia.io/gpu",
        "devices": [
            {
                "name": "render0",
                "containerEdits": {
                    "deviceNodes": [
                        {"path": "/dev/dri/renderD128"},
                        {"path": "/dev/dma_heap/system"},
                    ]
                },
            }
        ],
    }
    check("cdi_valid", validate_cdi_document(good_cdi) == [])
    bad_cdi = {
        "cdiVersion": "0.6.0",
        "kind": "elysia.io/gpu",
        "devices": [{"name": "bad0", "containerEdits": {"deviceNodes": [{"path": "/dev/mem"}]}}],
    }
    check("cdi_rejects_dev_mem", len(validate_cdi_document(bad_cdi)) == 1)

    check(
        "lease_teardown_clean",
        validate_zfs_lease_teardown(
            {
                "acquired_leases": 2,
                "released_leases": 2,
                "lingering_leases": 0,
                "lingering_mounts": 0,
                "lingering_clones": 0,
                "lingering_gpu_attachments": 0,
            }
        )
        == [],
    )
    check(
        "lease_teardown_detects_leak",
        len(
            validate_zfs_lease_teardown(
                {
                    "acquired_leases": 2,
                    "released_leases": 1,
                    "lingering_leases": 1,
                    "lingering_mounts": 0,
                    "lingering_clones": 0,
                    "lingering_gpu_attachments": 0,
                }
            )
        )
        >= 2,
    )

    passed = sum(1 for c in cases if c["status"] == "pass")
    failed = len(cases) - passed
    return {
        "schema": SCHEMA,
        "mode": "self-test",
        "passed": passed,
        "failed": failed,
        "total": len(cases),
        "cases": cases,
    }


def _write_json(path_str: str | None, payload: Mapping[str, Any], *, quiet: bool) -> None:
    rendered = json.dumps(payload, indent=2) + "\n"
    if path_str:
        out_path = Path(path_str)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    if not (quiet and path_str):
        print(rendered, end="")


def _load_json_object(path_str: str) -> dict[str, Any]:
    path = Path(path_str)
    validate_ephemeral_workspace(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path_str} must contain a JSON object")
    return data


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="curie-oci-oracle", description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_plan = sub.add_parser("plan", help="Emit complete 4-check OCI oracle plan (exit 2)")
    p_plan.add_argument("--out", "--json-out", dest="out", default=None)
    p_plan.add_argument("--quiet", action="store_true")

    p_self = sub.add_parser("self-test", help="Run deterministic offline contract self-tests")
    p_self.add_argument("--out", "--json-out", dest="out", default=None)
    p_self.add_argument("--quiet", action="store_true")

    p_probe = sub.add_parser("probe-host", help="Inspect elysian-oci/ctr, am-i-isolated, and ZFS binaries")
    p_probe.add_argument("--oci-bin", default=None)
    p_probe.add_argument("--ctr-bin", default=None)
    p_probe.add_argument("--am-i-isolated-bin", default=None)
    p_probe.add_argument("--out", "--json-out", dest="out", default=None)
    p_probe.add_argument("--quiet", action="store_true")

    p_spec = sub.add_parser("validate-spec", help="Validate OCI 1.2.0 bundle spec and optional CDI doc")
    p_spec.add_argument("--spec", required=True)
    p_spec.add_argument("--cdi", default=None)
    p_spec.add_argument("--out", "--json-out", dest="out", default=None)
    p_spec.add_argument("--quiet", action="store_true")

    p_run = sub.add_parser("run", help="Run host/hook checks and honestly report unexecuted live checks")
    p_run.add_argument("--oci-bin", default=None)
    p_run.add_argument("--ctr-bin", default=None)
    p_run.add_argument("--am-i-isolated-bin", default=None)
    p_run.add_argument("--spec", default=None)
    p_run.add_argument("--cdi", default=None)
    p_run.add_argument("--lease-report", default=None)
    p_run.add_argument("--workspace", default=None)
    p_run.add_argument("--out", "--json-out", dest="out", default=None)
    p_run.add_argument("--quiet", action="store_true")

    p_val = sub.add_parser("validate", help="Validate a curie-oci-oracle/v1 JSON report")
    p_val.add_argument("--report", required=True)
    p_val.add_argument("--out", "--json-out", dest="out", default=None)
    p_val.add_argument("--quiet", action="store_true")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.cmd == "plan":
        entries = {c.id: {"status": "planned", "detail": "plan-only; not executed"} for c in CHECK_CHAIN}
        report = build_report(mode="plan", entries=entries)
        _write_json(args.out, report, quiet=args.quiet)
        return report["overall"]["exit_code"]

    if args.cmd == "self-test":
        res = self_test()
        _write_json(args.out, res, quiet=args.quiet)
        return EXIT_PASS if res["failed"] == 0 else EXIT_FAIL

    if args.cmd == "probe-host":
        probe = probe_host_tools(
            oci_bin=args.oci_bin,
            ctr_bin=args.ctr_bin,
            am_i_isolated_bin=args.am_i_isolated_bin,
        )
        _write_json(args.out, probe, quiet=args.quiet)
        return EXIT_PASS if probe["ready"] else EXIT_INCOMPLETE

    if args.cmd == "validate-spec":
        errors: list[str] = []
        try:
            spec = _load_json_object(args.spec)
            errors.extend(validate_oci_bundle_spec(spec))
            if args.cdi:
                cdi = _load_json_object(args.cdi)
                errors.extend(validate_cdi_document(cdi))
        except (OSError, ValueError, json.JSONDecodeError) as err:
            errors.append(str(err))
        payload = {"schema": SCHEMA, "mode": "validate-spec", "valid": len(errors) == 0, "errors": errors}
        _write_json(args.out, payload, quiet=args.quiet)
        return EXIT_PASS if not errors else EXIT_FAIL

    if args.cmd == "validate":
        data = json.loads(Path(args.report).read_text(encoding="utf-8"))
        errors = validate_accounting(data)
        payload = {"schema": SCHEMA, "report": args.report, "accounting_ok": len(errors) == 0, "errors": errors}
        _write_json(args.out, payload, quiet=args.quiet)
        return EXIT_PASS if not errors else EXIT_FAIL

    # args.cmd == "run"
    host = probe_host_tools(
        oci_bin=args.oci_bin,
        ctr_bin=args.ctr_bin,
        am_i_isolated_bin=args.am_i_isolated_bin,
    )
    entries: dict[str, dict[str, Any]] = {}
    gaps: list[str] = []

    if args.workspace:
        try:
            validate_ephemeral_workspace(Path(args.workspace))
        except ValueError as err:
            entries = {c.id: {"status": "fail", "detail": str(err)} for c in CHECK_CHAIN}
            report = build_report(mode="run:host", entries=entries, gaps=[str(err)], host_probe=host)
            _write_json(args.out, report, quiet=args.quiet)
            return report["overall"]["exit_code"]

    if args.spec:
        try:
            spec = _load_json_object(args.spec)
            spec_errs = validate_oci_bundle_spec(spec)
            if spec_errs:
                entries["rootless_oci_lifecycle"] = {"status": "fail", "detail": "; ".join(spec_errs)}
                gaps.append(f"rootless_oci_lifecycle: {'; '.join(spec_errs)}")
            else:
                entries["rootless_oci_lifecycle"] = {
                    "status": "skipped:no-live-elysian-oci",
                    "detail": "OCI 1.2.0 bundle spec valid; live rootless execution not run",
                }
                gaps.append("rootless_oci_lifecycle: skipped:no-live-elysian-oci")
        except (OSError, ValueError, json.JSONDecodeError) as err:
            entries["rootless_oci_lifecycle"] = {"status": "fail", "detail": str(err)}
            gaps.append(f"rootless_oci_lifecycle: {err}")
    else:
        reason = "no-elysian-oci" if not host["checks"]["elysian_oci"]["available"] else "no-bundle-spec"
        entries["rootless_oci_lifecycle"] = {"status": f"skipped:{reason}", "detail": "live OCI lifecycle not executed"}
        gaps.append(f"rootless_oci_lifecycle: skipped:{reason}")

    if args.lease_report:
        try:
            lease_data = _load_json_object(args.lease_report)
            lease_errs = validate_zfs_lease_teardown(lease_data)
            if lease_errs:
                entries["zfs_lease_zero_leak_teardown"] = {"status": "fail", "detail": "; ".join(lease_errs)}
                gaps.append(f"zfs_lease_zero_leak_teardown: {'; '.join(lease_errs)}")
            else:
                entries["zfs_lease_zero_leak_teardown"] = {
                    "status": "pass",
                    "detail": f"zero leaks verified across {lease_data['acquired_leases']} lease(s)",
                }
        except (OSError, ValueError, json.JSONDecodeError) as err:
            entries["zfs_lease_zero_leak_teardown"] = {"status": "fail", "detail": str(err)}
            gaps.append(f"zfs_lease_zero_leak_teardown: {err}")
    else:
        entries["zfs_lease_zero_leak_teardown"] = {
            "status": "skipped:no-lease-report",
            "detail": "pass --lease-report from a live container run to verify zero-leak teardown",
        }
        gaps.append("zfs_lease_zero_leak_teardown: skipped:no-lease-report")

    if args.cdi:
        try:
            cdi_doc = _load_json_object(args.cdi)
            cdi_errs = validate_cdi_document(cdi_doc)
            if cdi_errs:
                entries["gpu_dmabuf_cdi_contract"] = {"status": "fail", "detail": "; ".join(cdi_errs)}
                gaps.append(f"gpu_dmabuf_cdi_contract: {'; '.join(cdi_errs)}")
            else:
                entries["gpu_dmabuf_cdi_contract"] = {
                    "status": "pass",
                    "detail": f"CDI document valid ({len(cdi_doc['devices'])} device(s))",
                }
        except (OSError, ValueError, json.JSONDecodeError) as err:
            entries["gpu_dmabuf_cdi_contract"] = {"status": "fail", "detail": str(err)}
            gaps.append(f"gpu_dmabuf_cdi_contract: {err}")
    else:
        entries["gpu_dmabuf_cdi_contract"] = {
            "status": "skipped:no-cdi-doc",
            "detail": "pass --cdi to validate GPU/DMA-BUF CDI device contract",
        }
        gaps.append("gpu_dmabuf_cdi_contract: skipped:no-cdi-doc")

    hook_res = run_am_i_isolated_hook(host["checks"]["am_i_isolated"]["path"])
    entries["am_i_isolated_hook"] = hook_res
    if hook_res["status"] != "pass":
        gaps.append(f"am_i_isolated_hook: {hook_res['status']}")

    report = build_report(mode="run:host", entries=entries, gaps=gaps, host_probe=host)
    _write_json(args.out, report, quiet=args.quiet)
    return report["overall"]["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
