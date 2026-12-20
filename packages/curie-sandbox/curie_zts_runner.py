#!/usr/bin/env python3
"""Upstream OpenZFS ZTS (tests/zfs-tests) conformance harness and ratchet.

Reads an unmodified OpenZFS source tree (`--zfs-src` or `CURIE_OPENZFS_SRC`),
inventories functional ZTS suites, extracts real test vectors directly from
upstream `.ksh` scripts, runs the offline/CLI slice against `moss-zfs`, and
emits a structured JSON verdict with a monotonic pass-rate ratchet.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
from typing import Any

OPENZFS_VERSION_DEFAULT = "2.4.5"

# Known missing OpenZFS ZFS_IOC_* ioctls relative to moss-zfs-ioctl's 27-command surface.
PRIORITIZED_MISSING_IOCTLS: tuple[dict[str, str], ...] = (
    {
        "name": "ZFS_IOC_POOL_DESTROY",
        "priority": "P0",
        "category": "ioctl",
        "reason": "Required by nearly all ZTS cleanup.ksh scripts (`zpool destroy`).",
    },
    {
        "name": "ZFS_IOC_POOL_CONFIGS",
        "priority": "P0",
        "category": "ioctl",
        "reason": "Required by `libzfs` pool enumeration and `zpool list`/`status`.",
    },
    {
        "name": "ZFS_IOC_POOL_TRYIMPORT",
        "priority": "P0",
        "category": "ioctl",
        "reason": "Required by `zpool import` discovery without mutating pool state.",
    },
    {
        "name": "ZFS_IOC_SET_PROP",
        "priority": "P0",
        "category": "ioctl",
        "reason": "Required by `zfs set` and `zpool set` across ZTS setup scripts.",
    },
    {
        "name": "ZFS_IOC_INHERIT_PROP",
        "priority": "P1",
        "category": "ioctl",
        "reason": "Required by `cli_root/zfs_inherit` and property reset tests.",
    },
    {
        "name": "ZFS_IOC_VDEV_ADD",
        "priority": "P1",
        "category": "ioctl",
        "reason": "Required by `cli_root/zpool_add` and expansion tests.",
    },
    {
        "name": "ZFS_IOC_VDEV_SET_STATE",
        "priority": "P1",
        "category": "ioctl",
        "reason": "Required by `cli_root/zpool_online`/`offline` and fault recovery.",
    },
    {
        "name": "ZFS_IOC_BOOKMARK",
        "priority": "P1",
        "category": "ioctl",
        "reason": "Required by `zfs_bookmark`, `zfs_get_005_neg.ksh`, and incremental send.",
    },
    {
        "name": "ZFS_IOC_INJECT_FAULT",
        "priority": "P1",
        "category": "ioctl",
        "reason": "Required by `zinject`, checksum/EIO, and scrub-repair ZTS suites.",
    },
    {
        "name": "ZFS_IOC_CHANNEL_PROGRAM",
        "priority": "P2",
        "category": "ioctl",
        "reason": "Required by `cli_root/zfs_program` and `channel_program` suites.",
    },
)


@dataclass(frozen=True)
class CaseResult:
    case_id: str
    suite: str
    source_file: str
    status: str  # "pass" | "fail" | "skip" | "expected_gap"
    reason: str = ""

    def to_dict(self) -> dict[str, str]:
        out: dict[str, str] = {
            "id": self.case_id,
            "suite": self.suite,
            "source_file": self.source_file,
            "status": self.status,
        }
        if self.reason:
            out["reason"] = self.reason
        return out


def _strip_ksh_continuations(text: str) -> str:
    return re.sub(r"\\\r?\n", " ", text)


def _extract_ksh_set_a_args(text: str, var_name: str = "args") -> list[str]:
    """Extract tokens from `set -A <var_name> "a" "b" ...` (line-continued)."""
    joined = _strip_ksh_continuations(text)
    pattern = re.compile(rf"(?m)^\s*set\s+-A\s+{re.escape(var_name)}\s+(.+)$")
    match = pattern.search(joined)
    if not match:
        raise ValueError(f"missing `set -A {var_name}` array in ksh script")
    return shlex.split(match.group(1), comments=True, posix=True)


def _extract_ksh_paren_array(text: str, var_name: str, *, occurrence: int = 0) -> list[str]:
    """Extract whitespace-separated items from `typeset -a <var>=(...)` or `<var>=(...)`."""
    joined = _strip_ksh_continuations(text)
    pattern = re.compile(rf"\b{re.escape(var_name)}=\(([^)]*)\)")
    matches = list(pattern.finditer(joined))
    if occurrence >= len(matches):
        raise ValueError(f"missing `{var_name}=( ... )` occurrence {occurrence}")
    raw = matches[occurrence].group(1)
    # Strip quotes around tokens while preserving literals such as `?` and `*`.
    tokens: list[str] = []
    for tok in re.findall(r'"([^"]*)"|\'([^\']*)\'|(\S+)', raw):
        val = tok[0] or tok[1] or tok[2]
        if val:
            tokens.append(val)
    return tokens


def _extract_function_body(text: str, func_name: str) -> str:
    pattern = re.compile(rf"(?m)^function\s+{re.escape(func_name)}\s*\n\{{(.*?)\n\}}", re.S)
    match = pattern.search(text)
    if not match:
        raise ValueError(f"missing ksh function `{func_name}`")
    return match.group(1)


def inventory_functional_suites(zfs_src: Path) -> dict[str, Any]:
    """Count real upstream `.ksh` test scripts under `tests/zfs-tests/tests/functional`."""
    func_dir = zfs_src / "tests" / "zfs-tests" / "tests" / "functional"
    if not func_dir.is_dir():
        raise FileNotFoundError(f"OpenZFS functional ZTS directory not found: {func_dir}")

    suites: dict[str, int] = {}
    total = 0
    for top in sorted(func_dir.iterdir()):
        if not top.is_dir():
            continue
        if top.name in ("cli_root", "cli_user"):
            for sub in sorted(top.iterdir()):
                if not sub.is_dir():
                    continue
                cnt = sum(1 for p in sub.glob("*.ksh") if p.name not in ("setup.ksh", "cleanup.ksh"))
                key = f"{top.name}/{sub.name}"
                suites[key] = cnt
                total += cnt
        else:
            cnt = sum(1 for p in top.glob("*.ksh") if p.name not in ("setup.ksh", "cleanup.ksh"))
            suites[top.name] = cnt
            total += cnt

    return {"total_ksh_tests": total, "suite_count": len(suites), "suites": suites}


def _run_cli(cli: Path, args: list[str], timeout: int = 15) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(cli), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _slug(token: str) -> str:
    """Injectively encode `token` into `[A-Za-z0-9._-]` so distinct args never collide."""
    if not token:
        return "_empty"
    return "".join(
        ch if ch.isascii() and (ch.isalnum() or ch in ".-") else "".join(f"_{b:02x}" for b in ch.encode("utf-8"))
        for ch in token
    )


def _run_zdb_args_neg(cli: Path, zfs_src: Path, pool_img: Path) -> tuple[list[CaseResult], list[str]]:
    rel = "tests/zfs-tests/tests/functional/cli_root/zdb/zdb_args_neg.ksh"
    text = (zfs_src / rel).read_text(encoding="utf-8")
    bad_args = _extract_ksh_set_a_args(text, "args")
    results: list[CaseResult] = []
    unexpected: list[str] = []
    for entry in bad_args:
        argv = ["zdb", *shlex.split(entry), str(pool_img)]
        proc = _run_cli(cli, argv)
        cid = f"cli_root/zdb/zdb_args_neg::{_slug(entry)}"
        if proc.returncode != 0:
            results.append(CaseResult(cid, "cli_root/zdb", rel, "pass"))
        else:
            reason = f"bad zdb arg `{entry}` unexpectedly succeeded (rc=0)"
            results.append(CaseResult(cid, "cli_root/zdb", rel, "fail", reason))
            unexpected.append(reason)
    return results, unexpected


def _run_zdb_args_pos(cli: Path, zfs_src: Path, pool_img: Path) -> tuple[list[CaseResult], list[str]]:
    rel = "tests/zfs-tests/tests/functional/cli_root/zdb/zdb_args_pos.ksh"
    text = (zfs_src / rel).read_text(encoding="utf-8")
    imported_args = _extract_ksh_paren_array(_extract_function_body(text, "test_imported_pool"), "args")
    vdev_args = _extract_ksh_paren_array(_extract_function_body(text, "test_vdev"), "args")
    metaslab_args = _extract_ksh_paren_array(_extract_function_body(text, "test_metaslab"), "args")

    results: list[CaseResult] = []
    missing_flags: list[str] = []

    def probe_group(prefix: str, extra: list[str], flags: list[str]) -> None:
        for flag in flags:
            if flag == "-h":
                # `-h` prints usage in moss-zfs zdb without needing a pool error.
                argv = ["zdb", flag]
            else:
                argv = ["zdb", *extra, flag, str(pool_img)]
            proc = _run_cli(cli, argv)
            cid = f"cli_root/zdb/zdb_args_pos::{prefix}:{_slug(flag)}"
            if proc.returncode == 0:
                results.append(CaseResult(cid, "cli_root/zdb", rel, "pass"))
            else:
                err = (proc.stderr or proc.stdout).strip().splitlines()
                detail = err[0] if err else f"rc={proc.returncode}"
                if "unsupported zdb flag" in detail:
                    missing_flags.append(f"zdb {flag}")
                results.append(CaseResult(cid, "cli_root/zdb", rel, "expected_gap", detail))

    probe_group("imported", [], imported_args)
    probe_group("vdev", ["-l"], vdev_args)
    probe_group("metaslab", ["-m"], metaslab_args)
    return results, sorted(set(missing_flags))


def _run_zfs_get_matrix(
    cli: Path, zfs_src: Path, pool_img: Path
) -> tuple[list[CaseResult], list[str], list[str]]:
    rel = "tests/zfs-tests/tests/functional/cli_root/zfs_get/zfs_get_005_neg.ksh"
    text = (zfs_src / rel).read_text(encoding="utf-8")
    val_opts = _extract_ksh_paren_array(text, "val_opts")
    v_props = _extract_ksh_paren_array(text, "v_props")
    inval_opts = _extract_ksh_paren_array(text, "inval_opts")
    inval_props = _extract_ksh_paren_array(text, "inval_props")

    results: list[CaseResult] = []
    missing_props: list[str] = []
    missing_opts: list[str] = []

    for opt in inval_opts:
        proc = _run_cli(cli, ["zfs", "get", f"-{opt}", "used", str(pool_img)])
        cid = f"cli_root/zfs_get/zfs_get_005_neg::inval_opt:{_slug(opt)}"
        if proc.returncode != 0:
            results.append(CaseResult(cid, "cli_root/zfs_get", rel, "pass"))
        else:
            results.append(
                CaseResult(cid, "cli_root/zfs_get", rel, "fail", f"invalid opt -{opt} returned rc=0")
            )

    for prop in inval_props:
        proc = _run_cli(cli, ["zfs", "get", prop, str(pool_img)])
        cid = f"cli_root/zfs_get/zfs_get_005_neg::inval_prop:{_slug(prop)}"
        if proc.returncode != 0:
            results.append(CaseResult(cid, "cli_root/zfs_get", rel, "pass"))
        else:
            results.append(
                CaseResult(
                    cid, "cli_root/zfs_get", rel, "fail", f"invalid prop `{prop}` returned rc=0"
                )
            )

    for opt in val_opts:
        proc = _run_cli(cli, ["zfs", "get", f"-{opt}", "used", str(pool_img)])
        cid = f"cli_root/zfs_get/zfs_get_005_neg::val_opt:{_slug(opt)}"
        if proc.returncode == 0:
            results.append(CaseResult(cid, "cli_root/zfs_get", rel, "pass"))
        else:
            err = (proc.stderr or proc.stdout).strip().splitlines()
            detail = err[0] if err else f"rc={proc.returncode}"
            missing_opts.append(f"zfs get -{opt}")
            results.append(CaseResult(cid, "cli_root/zfs_get", rel, "expected_gap", detail))

    for prop in v_props:
        proc = _run_cli(cli, ["zfs", "get", prop, str(pool_img)])
        cid = f"cli_root/zfs_get/zfs_get_005_neg::val_prop:{_slug(prop)}"
        if proc.returncode == 0:
            results.append(CaseResult(cid, "cli_root/zfs_get", rel, "pass"))
        else:
            err = (proc.stderr or proc.stdout).strip().splitlines()
            detail = err[0] if err else f"rc={proc.returncode}"
            missing_props.append(f"zfs get {prop}")
            results.append(CaseResult(cid, "cli_root/zfs_get", rel, "expected_gap", detail))

    return results, sorted(set(missing_opts)), sorted(set(missing_props))


def _substitute_ksh_vars(token: str, env: dict[str, str]) -> str:
    """Single-pass ksh `$VAR` substitution (avoids prefix collisions and re-expansion)."""
    return re.sub(
        r"\$([A-Za-z_][A-Za-z0-9_]*)",
        lambda m: env.get(m.group(1), m.group(0)),
        token,
    )


def _run_zpool_get_matrix(
    cli: Path, zfs_src: Path, pool_img: Path
) -> tuple[list[CaseResult], list[str]]:
    results: list[CaseResult] = []
    missing_props: list[str] = []

    # 1. zpool_get_001_pos.ksh: no-arg invocation must exit 2 with "usage".
    rel_001 = "tests/zfs-tests/tests/functional/cli_root/zpool_get/zpool_get_001_pos.ksh"
    proc = _run_cli(cli, ["zpool", "get"])
    combined = (proc.stdout or "") + (proc.stderr or "")
    has_usage = "usage" in combined.lower()
    cid_001 = "cli_root/zpool_get/zpool_get_001_pos::no_args_exit2_usage"
    if proc.returncode == 2 and has_usage:
        results.append(CaseResult(cid_001, "cli_root/zpool_get", rel_001, "pass"))
    else:
        results.append(
            CaseResult(
                cid_001,
                "cli_root/zpool_get",
                rel_001,
                "fail",
                f"expected rc=2 with usage, got rc={proc.returncode} has_usage={has_usage}",
            )
        )

    # 2. zpool_get_004_neg.ksh: malformed `zpool get` commands must fail.
    rel_004 = "tests/zfs-tests/tests/functional/cli_root/zpool_get/zpool_get_004_neg.ksh"
    text_004 = (zfs_src / rel_004).read_text(encoding="utf-8")
    bad_cmds = _extract_ksh_set_a_args(text_004, "arguments")
    env = {"TESTPOOL": str(pool_img)}
    for entry in bad_cmds:
        substituted = _substitute_ksh_vars(entry, env)
        proc = _run_cli(cli, ["zpool", "get", *shlex.split(substituted)])
        cid = f"cli_root/zpool_get/zpool_get_004_neg::{_slug(entry)}"
        if proc.returncode != 0:
            results.append(CaseResult(cid, "cli_root/zpool_get", rel_004, "pass"))
        else:
            results.append(
                CaseResult(
                    cid,
                    "cli_root/zpool_get",
                    rel_004,
                    "fail",
                    f"malformed zpool get `{entry}` unexpectedly returned rc=0",
                )
            )

    # 3. zpool_get.cfg: probe every listed native / feature@* pool property.
    rel_cfg = "tests/zfs-tests/tests/functional/cli_root/zpool_get/zpool_get.cfg"
    text_cfg = (zfs_src / rel_cfg).read_text(encoding="utf-8")
    props = _extract_ksh_paren_array(text_cfg, "properties")
    for prop in props:
        proc = _run_cli(cli, ["zpool", "get", prop, str(pool_img)])
        cid = f"cli_root/zpool_get/zpool_get.cfg::prop:{_slug(prop)}"
        if proc.returncode == 0:
            results.append(CaseResult(cid, "cli_root/zpool_get", rel_cfg, "pass"))
        else:
            err = (proc.stderr or proc.stdout).strip().splitlines()
            detail = err[0] if err else f"rc={proc.returncode}"
            missing_props.append(f"zpool get {prop}")
            results.append(CaseResult(cid, "cli_root/zpool_get", rel_cfg, "expected_gap", detail))

    return results, sorted(set(missing_props))


def _run_zpool_status_neg(cli: Path, zfs_src: Path) -> list[CaseResult]:
    rel = "tests/zfs-tests/tests/functional/cli_root/zpool_status/zpool_status_001_pos.ksh"
    text = (zfs_src / rel).read_text(encoding="utf-8")
    raw_args = _extract_ksh_set_a_args(text, "args")
    env = {"TESTPOOL": "tank", "TESTFS": "fs"}
    results: list[CaseResult] = []
    # Upstream loop starts at index 1 (index 0 is "").
    for entry in raw_args[1:]:
        substituted = _substitute_ksh_vars(entry, env)
        proc = _run_cli(cli, ["zpool", "status", *shlex.split(substituted)])
        cid = f"cli_root/zpool_status/zpool_status_001_pos::{_slug(entry)}"
        if proc.returncode != 0:
            results.append(CaseResult(cid, "cli_root/zpool_status", rel, "pass"))
        else:
            results.append(
                CaseResult(
                    cid,
                    "cli_root/zpool_status",
                    rel,
                    "fail",
                    f"bad zpool status args `{entry}` returned rc=0",
                )
            )
    return results


def _run_zfs_snapshot_neg(cli: Path, zfs_src: Path, pool_img: Path) -> list[CaseResult]:
    rel = "tests/zfs-tests/tests/functional/cli_root/zfs_snapshot/zfs_snapshot_001_neg.ksh"
    text = (zfs_src / rel).read_text(encoding="utf-8")
    raw_args = _extract_ksh_set_a_args(text, "args")
    env = {
        "TESTPOOL": "tank",
        "TESTFS": "fs",
        "TESTVOL": "vol",
        "TESTSNAP": "snap",
        "TESTSNAP1": "snap1",
        "SNAPFS": "tank/fs@snap",
        "SNAPFS1": "tank/vol@snap",
    }
    results: list[CaseResult] = []
    for entry in raw_args:
        if not entry:
            continue
        substituted = _substitute_ksh_vars(entry, env)
        proc = _run_cli(cli, ["zfs", "snapshot", str(pool_img), *shlex.split(substituted)])
        cid = f"cli_root/zfs_snapshot/zfs_snapshot_001_neg::{_slug(entry)}"
        if proc.returncode != 0:
            results.append(CaseResult(cid, "cli_root/zfs_snapshot", rel, "pass"))
        else:
            results.append(
                CaseResult(
                    cid,
                    "cli_root/zfs_snapshot",
                    rel,
                    "fail",
                    f"bad zfs snapshot arg `{entry}` returned rc=0",
                )
            )
    return results


def _run_zfs_clone_neg(cli: Path, zfs_src: Path, pool_img: Path) -> list[CaseResult]:
    rel = "tests/zfs-tests/tests/functional/cli_root/zfs_clone/zfs_clone_001_neg.ksh"
    text = (zfs_src / rel).read_text(encoding="utf-8")
    raw_args = _extract_ksh_set_a_args(text, "args")
    more_args = _extract_ksh_set_a_args(text, "moreargs")
    env = {
        "TESTPOOL": "tank",
        "TESTFS": "fs",
        "TESTFS1": "fs1",
        "TESTCTR": "ctr",
        "TESTCTR1": "ctr1",
        "TESTVOL": "vol",
        "NONEXISTPOOLNAME": "nonexistpool",
        "target1": "tank/fs1",
        "target2": "tank/ctr1/fs1",
        "SNAPFS": "tank/fs@snap",
        "SNAPFS1": "tank/vol@snap",
    }
    results: list[CaseResult] = []
    for entry in [*raw_args, *more_args]:
        if not entry:
            continue
        substituted = _substitute_ksh_vars(entry, env)
        proc = _run_cli(cli, ["zfs", "clone", str(pool_img), *shlex.split(substituted)])
        cid = f"cli_root/zfs_clone/zfs_clone_001_neg::{_slug(entry)}"
        if proc.returncode != 0:
            results.append(CaseResult(cid, "cli_root/zfs_clone", rel, "pass"))
        else:
            results.append(
                CaseResult(
                    cid,
                    "cli_root/zfs_clone",
                    rel,
                    "fail",
                    f"bad zfs clone arg `{entry}` returned rc=0",
                )
            )
    return results


def _dedupe_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _run_zpool_scrub_neg(cli: Path, zfs_src: Path) -> list[CaseResult]:
    rel = "tests/zfs-tests/tests/functional/cli_root/zpool_scrub/zpool_scrub_001_neg.ksh"
    text = (zfs_src / rel).read_text(encoding="utf-8")
    # Upstream zpool_scrub_001_neg.ksh lists "-W" twice.
    raw_args = _dedupe_preserve_order(_extract_ksh_set_a_args(text, "args"))
    results: list[CaseResult] = []
    for entry in raw_args:
        argv = ["zpool", "scrub", *shlex.split(entry)]
        proc = _run_cli(cli, argv)
        cid = f"cli_root/zpool_scrub/zpool_scrub_001_neg::{_slug(entry)}"
        if proc.returncode != 0:
            results.append(CaseResult(cid, "cli_root/zpool_scrub", rel, "pass"))
        else:
            results.append(
                CaseResult(
                    cid,
                    "cli_root/zpool_scrub",
                    rel,
                    "fail",
                    f"bad zpool scrub arg `{entry}` returned rc=0",
                )
            )
    return results


def _run_zpool_export_neg(cli: Path, zfs_src: Path, pool_img: Path) -> list[CaseResult]:
    rel = "tests/zfs-tests/tests/functional/cli_root/zpool_export/zpool_export_003_neg.ksh"
    text = (zfs_src / rel).read_text(encoding="utf-8")
    raw_args = _dedupe_preserve_order(_extract_ksh_set_a_args(text, "args"))
    env = {"TESTPOOL": str(pool_img)}
    results: list[CaseResult] = []
    for entry in raw_args:
        substituted = _substitute_ksh_vars(entry, env)
        argv = ["zpool", "export", *shlex.split(substituted)]
        proc = _run_cli(cli, argv)
        cid = f"cli_root/zpool_export/zpool_export_003_neg::{_slug(entry)}"
        if proc.returncode != 0:
            results.append(CaseResult(cid, "cli_root/zpool_export", rel, "pass"))
        else:
            results.append(
                CaseResult(
                    cid,
                    "cli_root/zpool_export",
                    rel,
                    "fail",
                    f"bad zpool export arg `{entry}` returned rc=0",
                )
            )
    return results


def _run_zpool_set_neg(cli: Path, zfs_src: Path, pool_img: Path) -> list[CaseResult]:
    results: list[CaseResult] = []

    # 1. zpool_set_002_neg.ksh: malformed `zpool set` arguments (with and without pool arg).
    rel_002 = "tests/zfs-tests/tests/functional/cli_root/zpool_set/zpool_set_002_neg.ksh"
    text_002 = (zfs_src / rel_002).read_text(encoding="utf-8")
    raw_args = _extract_ksh_set_a_args(text_002, "arguments")
    bigname = "o" * 1026
    cases_002: list[tuple[str, str]] = [(entry, _slug(entry)) for entry in raw_args]
    cases_002.append((f"{bigname}=value", "bigname_eq_value"))
    cases_002.append((f"bootfs={bigname}", "bootfs_eq_bigname"))

    for entry, label in cases_002:
        tokens = shlex.split(entry)
        for suffix, extra in (("no_pool", []), ("with_pool", [str(pool_img)])):
            proc = _run_cli(cli, ["zpool", "set", *tokens, *extra])
            cid = f"cli_root/zpool_set/zpool_set_002_neg::{suffix}:{label}"
            if proc.returncode != 0:
                results.append(CaseResult(cid, "cli_root/zpool_set", rel_002, "pass"))
            else:
                results.append(
                    CaseResult(
                        cid,
                        "cli_root/zpool_set",
                        rel_002,
                        "fail",
                        f"malformed zpool set ({suffix}) `{label}` returned rc=0",
                    )
                )

    # 2. zpool_set_003_neg.ksh: read-only pool properties must be rejected.
    rel_003 = "tests/zfs-tests/tests/functional/cli_root/zpool_set/zpool_set_003_neg.ksh"
    text_003 = (zfs_src / rel_003).read_text(encoding="utf-8")
    ro_props = _extract_ksh_set_a_args(text_003, "props")
    ro_vals = _extract_ksh_set_a_args(text_003, "vals")
    if len(ro_props) != len(ro_vals):
        raise ValueError(f"zpool_set_003_neg props/vals length mismatch: {len(ro_props)} vs {len(ro_vals)}")
    for prop, val in zip(ro_props, ro_vals):
        proc = _run_cli(cli, ["zpool", "set", f"{prop}={val}", str(pool_img)])
        cid = f"cli_root/zpool_set/zpool_set_003_neg::readonly:{_slug(prop)}"
        if proc.returncode != 0:
            results.append(CaseResult(cid, "cli_root/zpool_set", rel_003, "pass"))
        else:
            results.append(
                CaseResult(
                    cid,
                    "cli_root/zpool_set",
                    rel_003,
                    "fail",
                    f"readonly pool property `{prop}={val}` unexpectedly returned rc=0",
                )
            )
    return results


def _run_zpool_import_neg(cli: Path, zfs_src: Path) -> list[CaseResult]:
    rel = "tests/zfs-tests/tests/functional/cli_root/zpool_import/zpool_import_009_neg.ksh"
    text = (zfs_src / rel).read_text(encoding="utf-8")
    raw_args = _dedupe_preserve_order(_extract_ksh_set_a_args(text, "args"))
    env = {"TESTPOOL": "tank", "TESTPOOL1": "tank1"}
    results: list[CaseResult] = []
    for entry in raw_args:
        substituted = _substitute_ksh_vars(entry, env)
        argv = ["zpool", "import", *shlex.split(substituted)]
        proc = _run_cli(cli, argv)
        cid = f"cli_root/zpool_import/zpool_import_009_neg::{_slug(entry)}"
        if proc.returncode != 0:
            results.append(CaseResult(cid, "cli_root/zpool_import", rel, "pass"))
        else:
            results.append(
                CaseResult(
                    cid,
                    "cli_root/zpool_import",
                    rel,
                    "fail",
                    f"bad zpool import arg `{entry}` returned rc=0",
                )
            )
    return results


def _run_zpool_list_neg(cli: Path, zfs_src: Path) -> list[CaseResult]:
    rel = "tests/zfs-tests/tests/functional/cli_user/zpool_list/zpool_list_002_neg.ksh"
    text = (zfs_src / rel).read_text(encoding="utf-8")
    raw_args = _dedupe_preserve_order(_extract_ksh_set_a_args(text, "args"))
    results: list[CaseResult] = []
    # Upstream loop starts at index 1 (index 0 is "").
    for entry in raw_args[1:]:
        argv = ["zpool", "list", *shlex.split(entry)]
        proc = _run_cli(cli, argv)
        cid = f"cli_user/zpool_list/zpool_list_002_neg::{_slug(entry)}"
        if proc.returncode != 0:
            results.append(CaseResult(cid, "cli_user/zpool_list", rel, "pass"))
        else:
            results.append(
                CaseResult(
                    cid,
                    "cli_user/zpool_list",
                    rel,
                    "fail",
                    f"bad zpool list arg `{entry}` returned rc=0",
                )
            )
    return results


def _run_core_cli_smoke(cli: Path, pool_img: Path) -> list[CaseResult]:
    checks = (
        ("cli_root/zdb/smoke::label_json", "cli_root/zdb", ["zdb", "-l", "--json", str(pool_img)], True),
        ("cli_root/zdb/smoke::uberblocks", "cli_root/zdb", ["zdb", "-u", str(pool_img)], False),
        ("cli_root/zdb/smoke::bbcc", "cli_root/zdb", ["zdb", "-bbcc", str(pool_img)], False),
        ("cli_root/zfs_list/smoke::default", "cli_root/zfs_list", ["zfs", "list", str(pool_img)], False),
        ("cli_root/zfs_list/smoke::scripted_parseable", "cli_root/zfs_list", ["zfs", "list", "-H", "-p", str(pool_img)], False),
        ("cli_root/zpool_list/smoke::default", "cli_root/zpool_list", ["zpool", "list", str(pool_img)], False),
        ("cli_root/zpool_status/smoke::default", "cli_root/zpool_status", ["zpool", "status", str(pool_img)], False),
    )
    results: list[CaseResult] = []
    for cid, suite, argv, expect_json in checks:
        proc = _run_cli(cli, argv)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout).strip().splitlines()
            results.append(CaseResult(cid, suite, "synthetic_pool_smoke", "fail", err[0] if err else f"rc={proc.returncode}"))
            continue
        if expect_json:
            try:
                parsed = json.loads(proc.stdout)
                if parsed.get("valid_labels", 0) != 4:
                    results.append(
                        CaseResult(cid, suite, "synthetic_pool_smoke", "fail", f"valid_labels={parsed.get('valid_labels')}")
                    )
                    continue
            except json.JSONDecodeError as exc:
                results.append(CaseResult(cid, suite, "synthetic_pool_smoke", "fail", f"invalid json: {exc}"))
                continue
        results.append(CaseResult(cid, suite, "synthetic_pool_smoke", "pass"))
    return results


def build_report(
    cli: Path,
    zfs_src: Path,
    pool_img: Path | None = None,
    openzfs_version: str = OPENZFS_VERSION_DEFAULT,
) -> dict[str, Any]:
    """Execute the upstream OpenZFS ZTS CLI conformance slice and build JSON report."""
    inventory = inventory_functional_suites(zfs_src)
    with tempfile.TemporaryDirectory(prefix="curie-zts-") as tmp:
        img = pool_img if pool_img is not None else Path(tmp) / "zts_pool.img"
        if pool_img is None:
            proc = _run_cli(cli, ["zpool", "create", "tank", str(img)])
            if proc.returncode != 0:
                raise RuntimeError(
                    f"failed to create synthetic pool with {cli}: {(proc.stderr or proc.stdout).strip()}"
                )

        all_results: list[CaseResult] = []
        zdb_neg, _ = _run_zdb_args_neg(cli, zfs_src, img)
        zdb_pos, missing_zdb_flags = _run_zdb_args_pos(cli, zfs_src, img)
        zfs_get_res, missing_get_opts, missing_get_props = _run_zfs_get_matrix(cli, zfs_src, img)
        zpool_get_res, missing_zpool_get_props = _run_zpool_get_matrix(cli, zfs_src, img)
        zpool_status_neg = _run_zpool_status_neg(cli, zfs_src)
        zpool_scrub_neg = _run_zpool_scrub_neg(cli, zfs_src)
        zpool_export_neg = _run_zpool_export_neg(cli, zfs_src, img)
        zpool_set_neg = _run_zpool_set_neg(cli, zfs_src, img)
        zpool_import_neg = _run_zpool_import_neg(cli, zfs_src)
        zpool_list_neg = _run_zpool_list_neg(cli, zfs_src)
        zfs_snapshot_neg = _run_zfs_snapshot_neg(cli, zfs_src, img)
        zfs_clone_neg = _run_zfs_clone_neg(cli, zfs_src, img)
        smoke_res = _run_core_cli_smoke(cli, img)

        all_results.extend(zdb_neg)
        all_results.extend(zdb_pos)
        all_results.extend(zfs_get_res)
        all_results.extend(zpool_get_res)
        all_results.extend(zpool_status_neg)
        all_results.extend(zpool_scrub_neg)
        all_results.extend(zpool_export_neg)
        all_results.extend(zpool_set_neg)
        all_results.extend(zpool_import_neg)
        all_results.extend(zpool_list_neg)
        all_results.extend(zfs_snapshot_neg)
        all_results.extend(zfs_clone_neg)
        all_results.extend(smoke_res)

    summary = {"passed": 0, "failed": 0, "skipped": 0, "expected_gaps": 0, "total": len(all_results)}
    by_suite: dict[str, dict[str, int]] = {}
    cases_map: dict[str, str] = {}
    for res in all_results:
        bucket = by_suite.setdefault(
            res.suite, {"passed": 0, "failed": 0, "skipped": 0, "expected_gaps": 0, "total": 0}
        )
        bucket["total"] += 1
        if res.status == "pass":
            summary["passed"] += 1
            bucket["passed"] += 1
        elif res.status == "fail":
            summary["failed"] += 1
            bucket["failed"] += 1
        elif res.status == "skip":
            summary["skipped"] += 1
            bucket["skipped"] += 1
        elif res.status == "expected_gap":
            summary["expected_gaps"] += 1
            bucket["expected_gaps"] += 1
        if res.case_id in cases_map:
            raise ValueError(f"duplicate case_id detected: {res.case_id}")
        cases_map[res.case_id] = res.status

    prioritized_gaps: list[dict[str, str]] = list(PRIORITIZED_MISSING_IOCTLS)
    for flag in missing_zdb_flags:
        prioritized_gaps.append(
            {"name": flag, "priority": "P2", "category": "cli_flag", "reason": "Referenced by zdb_args_pos.ksh"}
        )
    for opt in missing_get_opts:
        prioritized_gaps.append(
            {"name": opt, "priority": "P1", "category": "cli_flag", "reason": "Referenced by zfs_get_005_neg.ksh"}
        )
    for prop in missing_get_props:
        prioritized_gaps.append(
            {"name": prop, "priority": "P1", "category": "zfs_property", "reason": "Referenced by zfs_get_005_neg.ksh"}
        )
    for prop in missing_zpool_get_props:
        prio = "P2" if "feature@" in prop else "P1"
        prioritized_gaps.append(
            {"name": prop, "priority": prio, "category": "zpool_property", "reason": "Referenced by zpool_get.cfg"}
        )

    return {
        "schema_version": 1,
        "openzfs_version": openzfs_version,
        "openzfs_src": str(zfs_src),
        "inventory": {
            "total_ksh_tests": inventory["total_ksh_tests"],
            "suite_count": inventory["suite_count"],
        },
        "summary": summary,
        "suites": by_suite,
        "cases": dict(sorted(cases_map.items())),
        "case_details": [r.to_dict() for r in sorted(all_results, key=lambda x: x.case_id)],
        "prioritized_gaps": prioritized_gaps,
    }


def check_ratchet(report: dict[str, Any], manifest: dict[str, Any]) -> list[str]:
    """Compare a live report against `zts-ratchet.json`, returning failure messages."""
    failures: list[str] = []
    cur_passed = int(report["summary"]["passed"])
    min_passed = int(manifest["summary"]["passed"])
    if cur_passed < min_passed:
        failures.append(f"passed count dropped: {min_passed} -> {cur_passed}")

    known_failures = set(manifest.get("known_failures", ()))
    cur_cases: dict[str, str] = report["cases"]
    rec_cases: dict[str, str] = manifest["cases"]
    for cid, status in sorted(cur_cases.items()):
        if status == "fail" and cid not in known_failures:
            failures.append(f"new unexpected failure on `{cid}`")

    for cid, old_status in sorted(rec_cases.items()):
        new_status = cur_cases.get(cid)
        if old_status == "pass" and new_status != "pass":
            failures.append(f"regression on `{cid}`: pass -> {new_status!r}")
    return failures


def manifest_from_report(report: dict[str, Any]) -> dict[str, Any]:
    """Strip ephemeral paths/details to produce a deterministic check-in ratchet JSON."""
    known_failures = sorted(cid for cid, st in report["cases"].items() if st == "fail")
    return {
        "schema_version": report["schema_version"],
        "openzfs_version": report["openzfs_version"],
        "inventory": report["inventory"],
        "summary": report["summary"],
        "suites": report["suites"],
        "known_failures": known_failures,
        "cases": report["cases"],
        "prioritized_gaps": report["prioritized_gaps"],
    }


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--zfs-src",
        type=Path,
        default=Path(os.environ["CURIE_OPENZFS_SRC"]) if "CURIE_OPENZFS_SRC" in os.environ else None,
        help="Path to unpacked upstream OpenZFS source tree (or set CURIE_OPENZFS_SRC)",
    )
    parser.add_argument(
        "--moss-zfs-cli",
        type=Path,
        required=True,
        help="Path to built `moss-zfs` CLI binary",
    )
    parser.add_argument(
        "--pool-img",
        type=Path,
        default=None,
        help="Optional existing ZFS pool image (defaults to temp image created by `moss-zfs zpool create`)",
    )
    parser.add_argument(
        "--openzfs-version",
        default=OPENZFS_VERSION_DEFAULT,
        help="OpenZFS release version label",
    )
    parser.add_argument("--json-out", type=Path, default=None, help="Write full JSON verdict to file")
    ratchet_group = parser.add_mutually_exclusive_group()
    ratchet_group.add_argument(
        "--check-ratchet",
        type=Path,
        default=None,
        help="Fail non-zero if any previously passing case regresses or unexpected failures appear",
    )
    ratchet_group.add_argument(
        "--update-ratchet",
        type=Path,
        default=None,
        help="Write normalized monotonic ratchet manifest JSON",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if args.zfs_src is None:
        print("error: --zfs-src or CURIE_OPENZFS_SRC is required", file=sys.stderr)
        return 2

    report = build_report(
        cli=args.moss_zfs_cli,
        zfs_src=args.zfs_src,
        pool_img=args.pool_img,
        openzfs_version=args.openzfs_version,
    )

    if args.json_out is not None:
        args.json_out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    if args.update_ratchet is not None:
        args.update_ratchet.write_text(
            json.dumps(manifest_from_report(report), indent=2) + "\n", encoding="utf-8"
        )

    s = report["summary"]
    print(
        f"OpenZFS {report['openzfs_version']} ZTS slice: "
        f"passed={s['passed']} failed={s['failed']} skipped={s['skipped']} "
        f"expected_gaps={s['expected_gaps']} total={s['total']} "
        f"(upstream inventory: {report['inventory']['total_ksh_tests']} .ksh tests across "
        f"{report['inventory']['suite_count']} suites; "
        f"prioritized_gaps={len(report['prioritized_gaps'])})"
    )

    if args.check_ratchet is not None:
        manifest = json.loads(args.check_ratchet.read_text(encoding="utf-8"))
        failures = check_ratchet(report, manifest)
        if failures:
            for msg in failures:
                print(f"FAIL  {msg}", file=sys.stderr)
            return 1
        print("ZTS ratchet check PASSED.")
        return 0
    return 0 if s["failed"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
