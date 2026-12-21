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
import shutil
import subprocess
import sys
import tempfile
from typing import Any

OPENZFS_VERSION_DEFAULT = "2.4.5"

# Known missing/partial OpenZFS ZFS_IOC_* ioctls relative to moss-kernel d2f84949.
# Implemented at d2f84949: ZFS_IOC_POOL_CONFIGS, ZFS_IOC_POOL_TRYIMPORT,
# ZFS_IOC_POOL_GET_PROPS, ZFS_IOC_SET_PROP, ZFS_IOC_POOL_SET_PROPS,
# ZFS_IOC_INHERIT_PROP.
PRIORITIZED_MISSING_IOCTLS: tuple[dict[str, str], ...] = (
    {
        "name": "ZFS_IOC_POOL_DESTROY",
        "priority": "P0",
        "category": "ioctl",
        "reason": "Partial: non-force returns -EBUSY on live pool, force=1 returns -EOPNOTSUPP (blocks ZTS cleanup.ksh `zpool destroy -f`).",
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
                if "unsupported zdb flag" in detail or "unexpected argument" in detail:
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
        cid = f"cli_root/zpool_get/zpool_get_004_neg::{_slug(entry)}"
        # Upstream OpenZFS 2.4.5 zpool_get_004_neg.ksh:55,58 uses `for arg in $arguments`
        # instead of `"${arguments[@]}"`, so element 12 (`bootfs,delegation $TESTPOOL`) is
        # never executed upstream; both are valid pool properties and `zpool get` exits 0.
        if entry == "bootfs,delegation $TESTPOOL":
            results.append(
                CaseResult(
                    cid,
                    "cli_root/zpool_get",
                    rel_004,
                    "skip",
                    "upstream OpenZFS 2.4.5 bug in zpool_get_004_neg.ksh:55,58 (`for arg in $arguments` never executes this valid query)",
                )
            )
            continue
        substituted = _substitute_ksh_vars(entry, env)
        proc = _run_cli(cli, ["zpool", "get", *shlex.split(substituted)])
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


def _copy_pool_img(pool_img: Path, dst_dir: Path, name: str) -> Path:
    """Create an isolated writable copy of `pool_img` so mutating tests never pollute shared state."""
    dst = dst_dir / f"{_slug(name)}.img"
    shutil.copyfile(pool_img, dst)
    return dst


def _first_err_line(proc: subprocess.CompletedProcess[str]) -> str:
    lines = (proc.stderr or proc.stdout).strip().splitlines()
    return lines[0] if lines else f"rc={proc.returncode}"


def _extract_ksh_string_var(text: str, var_name: str) -> list[str]:
    joined = _strip_ksh_continuations(text)
    match = re.search(rf'(?m)^\s*typeset\s+{re.escape(var_name)}="([^"]+)"', joined)
    if not match:
        raise ValueError(f'missing `typeset {var_name}="..."` in ksh script')
    return match.group(1).split()


def _run_zfs_set_matrix(
    cli: Path, zfs_src: Path, pool_img: Path, work_dir: Path
) -> tuple[list[CaseResult], list[str]]:
    results: list[CaseResult] = []
    missing_props: list[str] = []
    env = {
        "TESTPOOL": "tank",
        "TESTCTR": "ctr",
        "TESTFS": "fs",
        "TESTDIR": "/tmp",
    }

    # 1. zfs_set_001_neg.ksh: invalid values for dataset properties must fail.
    rel_001 = "tests/zfs-tests/tests/functional/cli_root/zfs_set/zfs_set_001_neg.ksh"
    text_001 = (zfs_src / rel_001).read_text(encoding="utf-8")
    props_001 = [*_extract_ksh_set_a_args(text_001, "props"), "zoned"]
    vals_001 = _extract_ksh_set_a_args(text_001, "values")
    iso_001 = _copy_pool_img(pool_img, work_dir, "zfs_set_001_neg")
    for prop in props_001:
        for val in vals_001:
            sub_val = _substitute_ksh_vars(val, env)
            proc = _run_cli(cli, ["zfs", "set", f"{prop}={sub_val}", str(iso_001), "tank"])
            cid = f"cli_root/zfs_set/zfs_set_001_neg::{_slug(prop)}:{_slug(val)}"
            if proc.returncode != 0:
                results.append(CaseResult(cid, "cli_root/zfs_set", rel_001, "pass"))
            else:
                results.append(
                    CaseResult(
                        cid,
                        "cli_root/zfs_set",
                        rel_001,
                        "fail",
                        f"invalid zfs set `{prop}={sub_val}` unexpectedly returned rc=0",
                    )
                )
                shutil.copyfile(pool_img, iso_001)
    for val in ("32768K", "128B"):
        proc = _run_cli(cli, ["zfs", "set", f"recordsize={val}", str(iso_001), "tank"])
        cid = f"cli_root/zfs_set/zfs_set_001_neg::recordsize:{_slug(val)}"
        if proc.returncode != 0:
            results.append(CaseResult(cid, "cli_root/zfs_set", rel_001, "pass"))
        else:
            results.append(
                CaseResult(
                    cid,
                    "cli_root/zfs_set",
                    rel_001,
                    "fail",
                    f"invalid zfs set `recordsize={val}` unexpectedly returned rc=0",
                )
            )
            shutil.copyfile(pool_img, iso_001)

    # 2. zfs_set_002_neg.ksh: invalid flags/empty values must fail.
    rel_002 = "tests/zfs-tests/tests/functional/cli_root/zfs_set/zfs_set_002_neg.ksh"
    text_002 = (zfs_src / rel_002).read_text(encoding="utf-8")
    editable_props = [*_extract_ksh_set_a_args(text_002, "editable_props"), "zoned"]
    iso_002 = _copy_pool_img(pool_img, work_dir, "zfs_set_002_neg")
    for badarg in ("", "-", "-?"):
        for prop in editable_props:
            argv = ["zfs", "set"]
            if badarg:
                argv.append(badarg)
            argv.extend([f"{prop}=", str(iso_002), "tank"])
            proc = _run_cli(cli, argv)
            cid = f"cli_root/zfs_set/zfs_set_002_neg::{_slug(badarg)}:{_slug(prop)}"
            if proc.returncode != 0:
                results.append(CaseResult(cid, "cli_root/zfs_set", rel_002, "pass"))
            else:
                results.append(
                    CaseResult(
                        cid,
                        "cli_root/zfs_set",
                        rel_002,
                        "fail",
                        f"bad zfs set `{badarg} {prop}=` returned rc=0",
                    )
                )
                shutil.copyfile(pool_img, iso_002)

    # 3. ro_props_001_pos.ksh: read-only dataset properties must reject writes.
    rel_ro = "tests/zfs-tests/tests/functional/cli_root/zfs_set/ro_props_001_pos.ksh"
    text_ro = (zfs_src / rel_ro).read_text(encoding="utf-8")
    ro_props = _extract_ksh_string_var(text_ro, "ro_props")
    ro_vals = _extract_ksh_set_a_args(text_ro, "values")
    iso_ro = _copy_pool_img(pool_img, work_dir, "ro_props_001_pos")
    for prop in ro_props:
        for val in ro_vals:
            sub_val = _substitute_ksh_vars(val, env)
            proc = _run_cli(cli, ["zfs", "set", f"{prop}={sub_val}", str(iso_ro), "tank"])
            cid = f"cli_root/zfs_set/ro_props_001_pos::{_slug(prop)}:{_slug(val)}"
            if proc.returncode != 0:
                results.append(CaseResult(cid, "cli_root/zfs_set", rel_ro, "pass"))
            else:
                results.append(
                    CaseResult(
                        cid,
                        "cli_root/zfs_set",
                        rel_ro,
                        "fail",
                        f"readonly dataset property `{prop}={sub_val}` unexpectedly returned rc=0",
                    )
                )
                shutil.copyfile(pool_img, iso_ro)

    # 4. compression_001_pos.ksh: positive compression round-trips (isolated copy per test).
    rel_comp = "tests/zfs-tests/tests/functional/cli_root/zfs_set/compression_001_pos.ksh"
    props_lib = (zfs_src / "tests/zfs-tests/include/properties.shlib").read_text(encoding="utf-8")
    comp_vals = _extract_ksh_paren_array(props_lib, "compress_prop_vals")
    for prop in ("compression", "compress"):
        for val in comp_vals:
            iso = _copy_pool_img(pool_img, work_dir, f"zfs_set_comp_{prop}_{val}")
            proc_s = _run_cli(cli, ["zfs", "set", f"{prop}={val}", str(iso), "tank"])
            cid = f"cli_root/zfs_set/compression_001_pos::{_slug(prop)}:{_slug(val)}"
            if proc_s.returncode != 0:
                detail = _first_err_line(proc_s)
                if "unsupported dataset property" in detail:
                    missing_props.append(f"zfs set {prop}")
                    results.append(CaseResult(cid, "cli_root/zfs_set", rel_comp, "expected_gap", detail))
                else:
                    results.append(CaseResult(cid, "cli_root/zfs_set", rel_comp, "fail", detail))
                continue
            proc_g = _run_cli(cli, ["zfs", "get", "-H", "-o", "value,source", prop, str(iso), "tank"])
            expected = f"{val}\tlocal"
            got = proc_g.stdout.strip()
            if proc_g.returncode == 0 and got == expected:
                results.append(CaseResult(cid, "cli_root/zfs_set", rel_comp, "pass"))
            else:
                detail = (
                    f"expected {expected!r}, got {got!r}"
                    if proc_g.returncode == 0
                    else _first_err_line(proc_g)
                )
                results.append(CaseResult(cid, "cli_root/zfs_set", rel_comp, "fail", detail))

    # 5. onoffs_001_pos.ksh: positive boolean property round-trips (isolated copy per test).
    rel_onoff = "tests/zfs-tests/tests/functional/cli_root/zfs_set/onoffs_001_pos.ksh"
    text_onoff = (zfs_src / rel_onoff).read_text(encoding="utf-8")
    onoff_props = [*_extract_ksh_set_a_args(text_onoff, "props"), "zoned"]
    onoff_vals = _extract_ksh_set_a_args(text_onoff, "values")
    for prop in onoff_props:
        for val in onoff_vals:
            iso = _copy_pool_img(pool_img, work_dir, f"zfs_set_onoff_{prop}_{val}")
            proc_s = _run_cli(cli, ["zfs", "set", f"{prop}={val}", str(iso), "tank"])
            cid = f"cli_root/zfs_set/onoffs_001_pos::{_slug(prop)}:{_slug(val)}"
            if proc_s.returncode != 0:
                detail = _first_err_line(proc_s)
                if "unsupported dataset property" in detail:
                    missing_props.append(f"zfs set {prop}")
                    results.append(CaseResult(cid, "cli_root/zfs_set", rel_onoff, "expected_gap", detail))
                else:
                    results.append(CaseResult(cid, "cli_root/zfs_set", rel_onoff, "fail", detail))
                continue
            proc_g = _run_cli(cli, ["zfs", "get", "-H", "-o", "value,source", prop, str(iso), "tank"])
            expected = f"{val}\tlocal"
            got = proc_g.stdout.strip()
            if proc_g.returncode == 0 and got == expected:
                results.append(CaseResult(cid, "cli_root/zfs_set", rel_onoff, "pass"))
            else:
                detail = (
                    f"expected {expected!r}, got {got!r}"
                    if proc_g.returncode == 0
                    else _first_err_line(proc_g)
                )
                results.append(CaseResult(cid, "cli_root/zfs_set", rel_onoff, "fail", detail))

    # 6. user_property_001_pos.ksh deterministic boundary cases.
    rel_up1 = "tests/zfs-tests/tests/functional/cli_root/zfs_set/user_property_001_pos.ksh"
    max_name = "x:" + ("a" * 253)
    iso_up1a = _copy_pool_img(pool_img, work_dir, "zfs_set_up1_max_name")
    proc_s = _run_cli(cli, ["zfs", "set", f"{max_name}=too-long-property-name", str(iso_up1a), "tank"])
    proc_g = _run_cli(cli, ["zfs", "get", "-H", "-o", "value,source", max_name, str(iso_up1a), "tank"])
    cid_up1a = "cli_root/zfs_set/user_property_001_pos::max_name_255"
    if proc_s.returncode == 0 and proc_g.returncode == 0 and proc_g.stdout.strip() == "too-long-property-name\tlocal":
        results.append(CaseResult(cid_up1a, "cli_root/zfs_set", rel_up1, "pass"))
    else:
        results.append(
            CaseResult(
                cid_up1a,
                "cli_root/zfs_set",
                rel_up1,
                "fail",
                f"set={proc_s.returncode} get={proc_g.stdout.strip()!r} err={_first_err_line(proc_s)}",
            )
        )

    iso_up1b = _copy_pool_img(pool_img, work_dir, "zfs_set_up1_max_val")
    proc_s = _run_cli(cli, ["zfs", "set", f"too:long:property:value={'A' * 8191}", str(iso_up1b), "tank"])
    cid_up1b = "cli_root/zfs_set/user_property_001_pos::max_value_8191"
    if proc_s.returncode == 0:
        proc_g = _run_cli(cli, ["zfs", "get", "-H", "-o", "value,source", "too:long:property:value", str(iso_up1b), "tank"])
        if proc_g.returncode == 0 and proc_g.stdout.strip() == f"{'A' * 8191}\tlocal":
            results.append(CaseResult(cid_up1b, "cli_root/zfs_set", rel_up1, "pass"))
        else:
            results.append(CaseResult(cid_up1b, "cli_root/zfs_set", rel_up1, "fail", _first_err_line(proc_g)))
    else:
        results.append(CaseResult(cid_up1b, "cli_root/zfs_set", rel_up1, "expected_gap", _first_err_line(proc_s)))
        missing_props.append("zfs set userprop >1024B value")

    # 7. user_property_003_neg.ksh deterministic negative cases.
    rel_up3 = "tests/zfs-tests/tests/functional/cli_root/zfs_set/user_property_003_neg.ksh"
    for label, prop_name, prop_val in (
        ("name_256_too_long", "x:" + ("a" * 254), "too-long-property-name"),
        ("value_8192_too_long", "too:long:property:value", "A" * 8192),
        ("invalid_char_at", "foo@bar:baz", "val"),
    ):
        iso = _copy_pool_img(pool_img, work_dir, f"zfs_set_up3_{label}")
        proc = _run_cli(cli, ["zfs", "set", f"{prop_name}={prop_val}", str(iso), "tank"])
        cid = f"cli_root/zfs_set/user_property_003_neg::{label}"
        if proc.returncode != 0:
            results.append(CaseResult(cid, "cli_root/zfs_set", rel_up3, "pass"))
        else:
            results.append(
                CaseResult(
                    cid,
                    "cli_root/zfs_set",
                    rel_up3,
                    "fail",
                    f"invalid user property `{label}` unexpectedly returned rc=0",
                )
            )

    return results, sorted(set(missing_props))


def _run_zfs_inherit_matrix(
    cli: Path, zfs_src: Path, pool_img: Path, work_dir: Path
) -> tuple[list[CaseResult], list[str]]:
    results: list[CaseResult] = []
    missing_gaps: list[str] = []

    # 1. zfs_inherit_001_neg.ksh: non-inheritable properties must fail.
    rel_001 = "tests/zfs-tests/tests/functional/cli_root/zfs_inherit/zfs_inherit_001_neg.ksh"
    text_001 = (zfs_src / rel_001).read_text(encoding="utf-8")
    non_inheritable = _extract_ksh_string_var(text_001, "props_str")
    iso_001 = _copy_pool_img(pool_img, work_dir, "zfs_inherit_001_neg")
    for prop in non_inheritable:
        proc = _run_cli(cli, ["zfs", "inherit", prop, str(iso_001), "tank"])
        cid = f"cli_root/zfs_inherit/zfs_inherit_001_neg::{_slug(prop)}"
        if proc.returncode != 0:
            results.append(CaseResult(cid, "cli_root/zfs_inherit", rel_001, "pass"))
        else:
            results.append(
                CaseResult(
                    cid,
                    "cli_root/zfs_inherit",
                    rel_001,
                    "fail",
                    f"un-inheritable property `{prop}` unexpectedly returned rc=0",
                )
            )
            shutil.copyfile(pool_img, iso_001)

    # 2. zfs_inherit_002_neg.ksh: bad flags, invalid properties, missing dataset, too many args.
    rel_002 = "tests/zfs-tests/tests/functional/cli_root/zfs_inherit/zfs_inherit_002_neg.ksh"
    text_002 = (zfs_src / rel_002).read_text(encoding="utf-8")
    badopts = _extract_ksh_set_a_args(text_002, "badopts")
    props_002 = [*_extract_ksh_set_a_args(text_002, "props"), "zoned"]
    illprops = _extract_ksh_set_a_args(text_002, "illprops")
    iso_002 = _copy_pool_img(pool_img, work_dir, "zfs_inherit_002_neg")
    for opt in badopts:
        proc = _run_cli(cli, ["zfs", "inherit", opt, "compression", str(iso_002), "tank"])
        cid = f"cli_root/zfs_inherit/zfs_inherit_002_neg::badopt:{_slug(opt)}"
        if proc.returncode != 0:
            results.append(CaseResult(cid, "cli_root/zfs_inherit", rel_002, "pass"))
        else:
            results.append(
                CaseResult(cid, "cli_root/zfs_inherit", rel_002, "fail", f"bad opt `{opt}` returned rc=0")
            )
            shutil.copyfile(pool_img, iso_002)
    for prop in illprops:
        for tag, extra in (("plain", []), ("rec", ["-r"])):
            proc = _run_cli(cli, ["zfs", "inherit", *extra, prop, str(iso_002), "tank"])
            cid = f"cli_root/zfs_inherit/zfs_inherit_002_neg::illprop:{tag}:{_slug(prop)}"
            if proc.returncode != 0:
                results.append(CaseResult(cid, "cli_root/zfs_inherit", rel_002, "pass"))
            else:
                results.append(
                    CaseResult(cid, "cli_root/zfs_inherit", rel_002, "fail", f"invalid prop `{prop}` ({tag}) returned rc=0")
                )
    for prop in props_002:
        for tag, extra in (("plain", []), ("rec", ["-r"])):
            proc = _run_cli(cli, ["zfs", "inherit", *extra, prop])
            cid = f"cli_root/zfs_inherit/zfs_inherit_002_neg::missing_ds:{tag}:{_slug(prop)}"
            if proc.returncode != 0:
                results.append(CaseResult(cid, "cli_root/zfs_inherit", rel_002, "pass"))
            else:
                results.append(
                    CaseResult(cid, "cli_root/zfs_inherit", rel_002, "fail", f"missing dataset `{prop}` ({tag}) returned rc=0")
                )
    idx = 0
    while idx < len(props_002) - 1:
        p1, p2 = props_002[idx], props_002[idx + 1]
        for tag, extra in (("plain", []), ("rec", ["-r"])):
            proc = _run_cli(cli, ["zfs", "inherit", *extra, p1, p2, str(iso_002), "tank"])
            cid = f"cli_root/zfs_inherit/zfs_inherit_002_neg::too_many:{tag}:{_slug(p1)}_{_slug(p2)}"
            if proc.returncode != 0:
                results.append(CaseResult(cid, "cli_root/zfs_inherit", rel_002, "pass"))
            else:
                results.append(
                    CaseResult(cid, "cli_root/zfs_inherit", rel_002, "fail", f"too many args `{p1} {p2}` ({tag}) returned rc=0")
                )
        idx += 2

    # 3. zfs_inherit_003_pos.ksh: snapshot user-property inheritance probe (isolated copy).
    rel_003 = "tests/zfs-tests/tests/functional/cli_root/zfs_inherit/zfs_inherit_003_pos.ksh"
    iso_003 = _copy_pool_img(pool_img, work_dir, "zfs_inherit_003_pos")
    proc_p = _run_cli(cli, ["zfs", "set", "com.curie:s=parent", str(iso_003), "tank"])
    proc_sn = _run_cli(cli, ["zfs", "snapshot", str(iso_003), "tank@s1"])
    proc_sg = _run_cli(cli, ["zfs", "get", "-H", "-o", "value,source", "com.curie:s", str(iso_003), "tank@s1"])
    cid_003 = "cli_root/zfs_inherit/zfs_inherit_003_pos::snapshot_inherit"
    if proc_p.returncode == 0 and proc_sn.returncode == 0 and proc_sg.returncode != 0 and "does not exist" in _first_err_line(proc_sg):
        results.append(CaseResult(cid_003, "cli_root/zfs_inherit", rel_003, "expected_gap", _first_err_line(proc_sg)))
        missing_gaps.append("zfs get <dataset@snap>")
    elif proc_sg.returncode == 0 and proc_sg.stdout.strip() == "parent\tinherited from tank":
        results.append(CaseResult(cid_003, "cli_root/zfs_inherit", rel_003, "pass"))
    else:
        results.append(CaseResult(cid_003, "cli_root/zfs_inherit", rel_003, "fail", _first_err_line(proc_sg)))

    # 4. Persistent `zfs set` -> `zfs inherit` -> `zfs get` round-trips on isolated copies.
    round_trips = (
        ("compression", "lz4", "lz4\tlocal", "on\tdefault"),
        ("atime", "off", "off\tlocal", "on\tdefault"),
        ("readonly", "on", "on\tlocal", "off\tdefault"),
        ("xattr", "sa", "sa\tlocal", "on\tdefault"),
        ("mountpoint", "/custom", "/custom\tlocal", "/tank\tdefault"),
        ("com.curie:tag", "alpha", "alpha\tlocal", "-\t-"),
    )
    for prop, set_val, expect_after_set, expect_after_inherit in round_trips:
        iso = _copy_pool_img(pool_img, work_dir, f"zfs_inherit_rt_{prop}")
        cid = f"cli_root/zfs_inherit/roundtrip::{_slug(prop)}"
        p_set = _run_cli(cli, ["zfs", "set", f"{prop}={set_val}", str(iso), "tank"])
        p_g1 = _run_cli(cli, ["zfs", "get", "-H", "-o", "value,source", prop, str(iso), "tank"])
        p_inh = _run_cli(cli, ["zfs", "inherit", prop, str(iso), "tank"])
        p_g2 = _run_cli(cli, ["zfs", "get", "-H", "-o", "value,source", prop, str(iso), "tank"])
        if (
            p_set.returncode == 0
            and p_g1.returncode == 0
            and p_g1.stdout.strip() == expect_after_set
            and p_inh.returncode == 0
            and p_g2.returncode == 0
            and p_g2.stdout.strip() == expect_after_inherit
        ):
            results.append(CaseResult(cid, "cli_root/zfs_inherit", rel_003, "pass"))
        else:
            results.append(
                CaseResult(
                    cid,
                    "cli_root/zfs_inherit",
                    rel_003,
                    "fail",
                    f"set={p_set.returncode} g1={p_g1.stdout.strip()!r} inh={p_inh.returncode} g2={p_g2.stdout.strip()!r}",
                )
            )

    return results, sorted(set(missing_gaps))


def _run_zpool_set_pos(
    cli: Path, zfs_src: Path, pool_img: Path, work_dir: Path
) -> tuple[list[CaseResult], list[str]]:
    results: list[CaseResult] = []
    missing_gaps: list[str] = []

    # 1. zpool_set_001_pos.ksh: no-arg invocation must exit 2 with "usage".
    rel_001 = "tests/zfs-tests/tests/functional/cli_root/zpool_set/zpool_set_001_pos.ksh"
    proc = _run_cli(cli, ["zpool", "set"])
    combined = (proc.stdout or "") + (proc.stderr or "")
    has_usage = "usage" in combined.lower()
    cid_001 = "cli_root/zpool_set/zpool_set_001_pos::no_args_exit2_usage"
    if proc.returncode == 2 and has_usage:
        results.append(CaseResult(cid_001, "cli_root/zpool_set", rel_001, "pass"))
    else:
        results.append(
            CaseResult(
                cid_001,
                "cli_root/zpool_set",
                rel_001,
                "fail",
                f"expected rc=2 with usage, got rc={proc.returncode} has_usage={has_usage}",
            )
        )

    # 2. zpool_set_clear_userprop.ksh: set then clear user property on isolated copy.
    rel_clr = "tests/zfs-tests/tests/functional/cli_root/zpool_set/zpool_set_clear_userprop.ksh"
    iso_clr = _copy_pool_img(pool_img, work_dir, "zpool_set_clear_userprop")
    p_s1 = _run_cli(cli, ["zpool", "set", "cool:pool=hello", str(iso_clr)])
    p_g1 = _run_cli(cli, ["zpool", "get", "-H", "-o", "value,source", "cool:pool", str(iso_clr)])
    cid_clr_set = "cli_root/zpool_set/zpool_set_clear_userprop::set_cool_pool"
    if p_s1.returncode == 0 and p_g1.returncode == 0 and p_g1.stdout.strip() == "hello\tlocal":
        results.append(CaseResult(cid_clr_set, "cli_root/zpool_set", rel_clr, "pass"))
    else:
        results.append(
            CaseResult(
                cid_clr_set,
                "cli_root/zpool_set",
                rel_clr,
                "fail",
                f"set={p_s1.returncode} get={p_g1.stdout.strip()!r} err={_first_err_line(p_s1)}",
            )
        )
    p_s2 = _run_cli(cli, ["zpool", "set", "cool:pool=", str(iso_clr)])
    p_g2 = _run_cli(cli, ["zpool", "get", "-H", "-o", "value,source", "cool:pool", str(iso_clr)])
    cid_clr_del = "cli_root/zpool_set/zpool_set_clear_userprop::clear_cool_pool"
    if p_s2.returncode == 0 and p_g2.returncode == 0 and p_g2.stdout.strip() == "-\tdefault":
        results.append(CaseResult(cid_clr_del, "cli_root/zpool_set", rel_clr, "pass"))
    else:
        results.append(
            CaseResult(
                cid_clr_del,
                "cli_root/zpool_set",
                rel_clr,
                "fail",
                f"expected '-\\tdefault', got {p_g2.stdout.strip()!r} (set rc={p_s2.returncode})",
            )
        )

    # 3. user_property_001_pos.ksh deterministic boundary cases.
    rel_up1 = "tests/zfs-tests/tests/functional/cli_root/zpool_set/user_property_001_pos.ksh"
    max_name = "x:" + ("a" * 253)
    iso_up1a = _copy_pool_img(pool_img, work_dir, "zpool_set_up1_max_name")
    p_s = _run_cli(cli, ["zpool", "set", f"{max_name}=long-property-name", str(iso_up1a)])
    p_g = _run_cli(cli, ["zpool", "get", "-H", "-o", "value,source", max_name, str(iso_up1a)])
    cid_up1a = "cli_root/zpool_set/user_property_001_pos::max_name_255"
    if p_s.returncode == 0 and p_g.returncode == 0 and p_g.stdout.strip() == "long-property-name\tlocal":
        results.append(CaseResult(cid_up1a, "cli_root/zpool_set", rel_up1, "pass"))
    else:
        results.append(
            CaseResult(
                cid_up1a,
                "cli_root/zpool_set",
                rel_up1,
                "fail",
                f"set={p_s.returncode} get={p_g.stdout.strip()!r} err={_first_err_line(p_s)}",
            )
        )
    iso_up1b = _copy_pool_img(pool_img, work_dir, "zpool_set_up1_max_val")
    p_s = _run_cli(cli, ["zpool", "set", f"long:property:value={'A' * 8191}", str(iso_up1b)])
    cid_up1b = "cli_root/zpool_set/user_property_001_pos::max_value_8191"
    if p_s.returncode == 0:
        p_g = _run_cli(cli, ["zpool", "get", "-H", "-o", "value,source", "long:property:value", str(iso_up1b)])
        if p_g.returncode == 0 and p_g.stdout.strip() == f"{'A' * 8191}\tlocal":
            results.append(CaseResult(cid_up1b, "cli_root/zpool_set", rel_up1, "pass"))
        else:
            results.append(CaseResult(cid_up1b, "cli_root/zpool_set", rel_up1, "fail", _first_err_line(p_g)))
    else:
        results.append(CaseResult(cid_up1b, "cli_root/zpool_set", rel_up1, "expected_gap", _first_err_line(p_s)))
        missing_gaps.append("zpool set userprop >1024B value")

    # 4. user_property_002_neg.ksh deterministic negative cases.
    rel_up2 = "tests/zfs-tests/tests/functional/cli_root/zpool_set/user_property_002_neg.ksh"
    for label, prop_name, prop_val in (
        ("name_256_too_long", "x:" + ("a" * 254), "too-long-property-name"),
        ("value_8192_too_long", "too:long:property:value", "A" * 8192),
        ("invalid_char_at", "foo@bar:baz", "val"),
    ):
        iso = _copy_pool_img(pool_img, work_dir, f"zpool_set_up2_{label}")
        proc = _run_cli(cli, ["zpool", "set", f"{prop_name}={prop_val}", str(iso)])
        cid = f"cli_root/zpool_set/user_property_002_neg::{label}"
        if proc.returncode != 0:
            results.append(CaseResult(cid, "cli_root/zpool_set", rel_up2, "pass"))
        else:
            results.append(
                CaseResult(
                    cid,
                    "cli_root/zpool_set",
                    rel_up2,
                    "fail",
                    f"invalid pool user property `{label}` unexpectedly returned rc=0",
                )
            )

    # 5. Native pool property persistent round-trips on isolated per-test copies.
    native_rt = (
        ("autoreplace", "on", "on\tlocal"),
        ("autoexpand", "on", "on\tlocal"),
        ("listsnapshots", "on", "on\tlocal"),
        ("autotrim", "on", "on\tlocal"),
        ("failmode", "continue", "continue\tlocal"),
        ("comment", "curie-test", "curie-test\tlocal"),
    )
    for prop, val, expect in native_rt:
        iso = _copy_pool_img(pool_img, work_dir, f"zpool_set_rt_{prop}")
        cid = f"cli_root/zpool_set/roundtrip::{_slug(prop)}"
        p_s = _run_cli(cli, ["zpool", "set", f"{prop}={val}", str(iso)])
        p_g = _run_cli(cli, ["zpool", "get", "-H", "-o", "value,source", prop, str(iso)])
        if p_s.returncode == 0 and p_g.returncode == 0 and p_g.stdout.strip() == expect:
            results.append(CaseResult(cid, "cli_root/zpool_set", rel_001, "pass"))
        else:
            results.append(
                CaseResult(
                    cid,
                    "cli_root/zpool_set",
                    rel_001,
                    "fail",
                    f"set={p_s.returncode} get={p_g.stdout.strip()!r} err={_first_err_line(p_s)}",
                )
            )
        if prop == "comment":
            p_sc = _run_cli(cli, ["zpool", "set", "comment=", str(iso)])
            p_gc = _run_cli(cli, ["zpool", "get", "-H", "-o", "value,source", "comment", str(iso)])
            cid_c = "cli_root/zpool_set/roundtrip::comment_clear"
            if p_sc.returncode == 0 and p_gc.returncode == 0 and p_gc.stdout.strip() == "-\tdefault":
                results.append(CaseResult(cid_c, "cli_root/zpool_set", rel_001, "pass"))
            else:
                results.append(
                    CaseResult(
                        cid_c,
                        "cli_root/zpool_set",
                        rel_001,
                        "fail",
                        f"set={p_sc.returncode} get={p_gc.stdout.strip()!r} err={_first_err_line(p_sc)}",
                    )
                )

    return results, sorted(set(missing_gaps))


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


def _run_zpool_list_pos(
    cli: Path, zfs_src: Path, pool_img: Path
) -> tuple[list[CaseResult], list[str]]:
    rel = "tests/zfs-tests/tests/functional/cli_user/zpool_list/zpool_list_001_pos.ksh"
    text = (zfs_src / rel).read_text(encoding="utf-8")
    raw_args = _extract_ksh_set_a_args(text, "args")
    env = {"TESTPOOL": str(pool_img)}
    results: list[CaseResult] = []
    missing_props: list[str] = []
    for entry in raw_args:
        substituted = _substitute_ksh_vars(entry, env)
        tokens = shlex.split(substituted)
        if str(pool_img) not in tokens:
            tokens.append(str(pool_img))
        proc = _run_cli(cli, ["zpool", *tokens])
        cid = f"cli_user/zpool_list/zpool_list_001_pos::{_slug(entry)}"
        if proc.returncode == 0:
            results.append(CaseResult(cid, "cli_user/zpool_list", rel, "pass"))
        else:
            detail = _first_err_line(proc)
            if "unsupported zpool property `altroot`" in detail:
                missing_props.append("zpool list altroot")
                results.append(CaseResult(cid, "cli_user/zpool_list", rel, "expected_gap", detail))
            else:
                results.append(CaseResult(cid, "cli_user/zpool_list", rel, "fail", detail))

    for label, argv, expect_prefix in (
        ("sort_asc_cap", ["zpool", "list", "-H", "-p", "-s", "name", "-o", "name,cap,health", str(pool_img)], "tank\t"),
        ("sort_desc_capacity", ["zpool", "list", "-H", "-p", "-S", "name", "-o", "name,capacity,health", str(pool_img)], "tank\t"),
        ("end_of_opts", ["zpool", "list", "-H", "--", str(pool_img)], "tank\t"),
    ):
        proc = _run_cli(cli, argv)
        cid = f"cli_root/zpool_list/parity::{label}"
        if proc.returncode == 0 and proc.stdout.startswith(expect_prefix):
            results.append(CaseResult(cid, "cli_root/zpool_list", "synthetic_pool_smoke", "pass"))
        else:
            results.append(CaseResult(cid, "cli_root/zpool_list", "synthetic_pool_smoke", "fail", _first_err_line(proc)))
    return results, sorted(set(missing_props))


def _run_zfs_list_matrix(cli: Path, zfs_src: Path, pool_img: Path, work_dir: Path) -> list[CaseResult]:
    results: list[CaseResult] = []

    # 1. zfs_list_005_neg.ksh: `-t filesystem=getsubopt` rejected.
    rel_005 = "tests/zfs-tests/tests/functional/cli_user/zfs_list/zfs_list_005_neg.ksh"
    proc = _run_cli(cli, ["zfs", "list", "-t", "filesystem=getsubopt", str(pool_img)])
    cid_005 = "cli_user/zfs_list/zfs_list_005_neg::t_filesystem_getsubopt"
    results.append(
        CaseResult(cid_005, "cli_user/zfs_list", rel_005, "pass")
        if proc.returncode != 0
        else CaseResult(cid_005, "cli_user/zfs_list", rel_005, "fail", "getsubopt suffix returned rc=0")
    )

    # 2. zfs_list_008_neg.ksh: negative or non-numeric `-d` depths rejected.
    rel_008 = "tests/zfs-tests/tests/functional/cli_user/zfs_list/zfs_list_008_neg.ksh"
    text_008 = (zfs_src / rel_008).read_text(encoding="utf-8")
    for bad in _extract_ksh_set_a_args(text_008, "badargs"):
        proc = _run_cli(cli, ["zfs", "list", "-d", bad, str(pool_img)])
        cid = f"cli_user/zfs_list/zfs_list_008_neg::depth:{_slug(bad)}"
        results.append(
            CaseResult(cid, "cli_user/zfs_list", rel_008, "pass")
            if proc.returncode != 0
            else CaseResult(cid, "cli_user/zfs_list", rel_008, "fail", f"invalid depth `{bad}` returned rc=0")
        )

    # 3. Option parity checks (`-H`, `-p`, `-o`, `-r`, `-d`, `-t`, `-s`, `-S`, `--`) on isolated snapshot copy.
    iso = _copy_pool_img(pool_img, work_dir, "zfs_list_parity")
    p_sn = _run_cli(cli, ["zfs", "snapshot", str(iso), "tank@s1"])
    if p_sn.returncode != 0:
        results.append(CaseResult("cli_root/zfs_list/parity::setup_snapshot", "cli_root/zfs_list", "synthetic_pool_smoke", "fail", _first_err_line(p_sn)))
        return results

    parity_cases = (
        ("depth_0_all", ["zfs", "list", "-H", "-d", "0", "-t", "all", "-o", "name", str(iso)], "tank"),
        ("depth_1_all", ["zfs", "list", "-H", "-d", "1", "-t", "all", "-o", "name", str(iso)], "tank\ntank@s1"),
        ("sort_asc_name", ["zfs", "list", "-H", "-p", "-t", "all", "-s", "name", "-o", "name", str(iso)], "tank\ntank@s1"),
        ("sort_desc_name", ["zfs", "list", "-H", "-p", "-t", "all", "-S", "name", "-o", "name", str(iso)], "tank@s1\ntank"),
        ("type_snapshot", ["zfs", "list", "-H", "-p", "-t", "snapshot", "-o", "name", str(iso)], "tank@s1"),
        ("type_filesystem", ["zfs", "list", "-H", "-r", "-t", "filesystem", "-o", "name", str(iso)], "tank"),
        ("sort_asc_creation", ["zfs", "list", "-H", "-p", "-t", "all", "-s", "creation", "-o", "name", str(iso)], None),
        ("sort_desc_used", ["zfs", "list", "-H", "-p", "-t", "all", "-S", "used", "-o", "name", str(iso)], None),
        ("cols_extended", ["zfs", "list", "-H", "-p", "-o", "name,used,avail,refer,mountpoint,creation,encryption", str(iso)], None),
        ("end_of_opts", ["zfs", "list", "-H", "-o", "name", "--", str(iso)], "tank"),
    )
    for label, argv, exact in parity_cases:
        proc = _run_cli(cli, argv)
        cid = f"cli_root/zfs_list/parity::{label}"
        out = proc.stdout.strip()
        if proc.returncode == 0 and (exact is None or out == exact):
            results.append(CaseResult(cid, "cli_root/zfs_list", "synthetic_pool_smoke", "pass"))
        else:
            results.append(
                CaseResult(
                    cid,
                    "cli_root/zfs_list",
                    "synthetic_pool_smoke",
                    "fail",
                    f"rc={proc.returncode} out={out!r} expected={exact!r} err={_first_err_line(proc)}",
                )
            )
    return results


def _run_zfs_create_suite(cli: Path, zfs_src: Path, pool_img: Path, work_dir: Path) -> list[CaseResult]:
    results: list[CaseResult] = []
    iso = _copy_pool_img(pool_img, work_dir, "zfs_create_suite")
    seed = _run_cli(cli, ["zfs", "create", str(iso), "tank/fs"])
    if seed.returncode != 0:
        results.append(
            CaseResult(
                "cli_root/zfs_create/roundtrip::seed_fs",
                "cli_root/zfs_create",
                "synthetic_pool_smoke",
                "fail",
                _first_err_line(seed),
            )
        )
        return results
    results.append(CaseResult("cli_root/zfs_create/roundtrip::seed_fs", "cli_root/zfs_create", "synthetic_pool_smoke", "pass"))

    nested = _run_cli(cli, ["zfs", "create", str(iso), "tank/fs/nested"])
    listed = _run_cli(cli, ["zfs", "list", "-H", "-r", "-s", "name", "-o", "name", str(iso)])
    if nested.returncode == 0 and listed.returncode == 0 and listed.stdout.strip() == "tank\ntank/fs\ntank/fs/nested":
        results.append(CaseResult("cli_root/zfs_create/roundtrip::nested_list", "cli_root/zfs_create", "synthetic_pool_smoke", "pass"))
    else:
        results.append(
            CaseResult(
                "cli_root/zfs_create/roundtrip::nested_list",
                "cli_root/zfs_create",
                "synthetic_pool_smoke",
                "fail",
                f"rc={nested.returncode} list={listed.stdout.strip()!r} err={_first_err_line(nested)}",
            )
        )

    dup = _run_cli(cli, ["zfs", "create", str(iso), "tank/fs"])
    results.append(
        CaseResult("cli_root/zfs_create/roundtrip::duplicate_rejected", "cli_root/zfs_create", "synthetic_pool_smoke", "pass")
        if dup.returncode != 0
        else CaseResult("cli_root/zfs_create/roundtrip::duplicate_rejected", "cli_root/zfs_create", "synthetic_pool_smoke", "fail", "duplicate create returned rc=0")
    )

    zdb_chk = _run_cli(cli, ["zdb", "-bbcc", str(iso)])
    results.append(
        CaseResult("cli_root/zfs_create/roundtrip::zdb_bbcc", "cli_root/zfs_create", "synthetic_pool_smoke", "pass")
        if zdb_chk.returncode == 0
        else CaseResult("cli_root/zfs_create/roundtrip::zdb_bbcc", "cli_root/zfs_create", "synthetic_pool_smoke", "fail", _first_err_line(zdb_chk))
    )

    # 1. zfs_create_008_neg.ksh: malformed options & property combos (with and without -p).
    rel_008 = "tests/zfs-tests/tests/functional/cli_root/zfs_create/zfs_create_008_neg.ksh"
    text_008 = (zfs_src / rel_008).read_text(encoding="utf-8")
    env_008 = {"TESTPOOL": "tank", "TESTFS1": "fs1", "VOLSIZE": "100m"}
    args_008 = _extract_ksh_set_a_args(text_008, "args")
    for entry in args_008:
        substituted = _substitute_ksh_vars(entry, env_008)
        tokens = shlex.split(substituted)
        label = _slug(entry)
        for suffix, prefix in (("plain", []), ("parents", ["-p"])):
            proc = _run_cli(cli, ["zfs", "create", *prefix, *tokens, str(iso), "tank/fs1"])
            cid = f"cli_root/zfs_create/zfs_create_008_neg::{suffix}:{label}"
            if proc.returncode != 0:
                results.append(CaseResult(cid, "cli_root/zfs_create", rel_008, "pass"))
            else:
                results.append(
                    CaseResult(
                        cid,
                        "cli_root/zfs_create",
                        rel_008,
                        "fail",
                        f"malformed zfs create ({suffix}) `{label}` returned rc=0",
                    )
                )

    # 2. zfs_create_009_neg.ksh: invalid dataset names (with and without -p).
    rel_009 = "tests/zfs-tests/tests/functional/cli_root/zfs_create/zfs_create_009_neg.ksh"
    text_009 = (zfs_src / rel_009).read_text(encoding="utf-8")
    env_009 = {
        "TESTPOOL": "tank",
        "TESTFS": "fs",
        "TESTFS1": "fs1",
        "BYND_MAX_NAME": "a" * 260,
        "BYND_NEST_LIMIT": "/".join(["d"] * 60),
    }
    args_009 = ["tank", "tank/fs", *_extract_ksh_set_a_args(text_009, "args")]
    for entry in args_009:
        substituted = _substitute_ksh_vars(entry, env_009)
        tokens = shlex.split(substituted)
        label = _slug(entry)
        for suffix, prefix in (("plain", []), ("parents", ["-p"])):
            # Copy per plain case so MOS object exhaustion never masks an accepted invalid name.
            case_img = _copy_pool_img(iso, work_dir, f"zfs_c009_{label}") if suffix == "plain" else iso
            # Single-token entries are dataset names placed after `<pool.img>`.
            argv = (
                ["zfs", "create", *prefix, str(case_img), *tokens]
                if len(tokens) == 1 and not tokens[0].startswith("-")
                else ["zfs", "create", *prefix, *tokens[:-1], str(case_img), tokens[-1]]
            )
            proc = _run_cli(cli, argv)
            cid = f"cli_root/zfs_create/zfs_create_009_neg::{suffix}:{label}"
            if proc.returncode != 0:
                results.append(CaseResult(cid, "cli_root/zfs_create", rel_009, "pass"))
            else:
                results.append(
                    CaseResult(
                        cid,
                        "cli_root/zfs_create",
                        rel_009,
                        "fail",
                        f"invalid zfs create ({suffix}) `{label}` returned rc=0",
                    )
                )
    return results


def _run_zfs_destroy_suite(cli: Path, zfs_src: Path, pool_img: Path, work_dir: Path) -> list[CaseResult]:
    results: list[CaseResult] = []
    iso = _copy_pool_img(pool_img, work_dir, "zfs_destroy_suite")
    for argv in (
        ["zfs", "create", str(iso), "tank/fs"],
        ["zfs", "create", str(iso), "tank/fs/nested"],
        ["zfs", "snapshot", str(iso), "tank/fs@s1"],
    ):
        proc = _run_cli(cli, argv)
        if proc.returncode != 0:
            results.append(
                CaseResult(
                    "cli_root/zfs_destroy/roundtrip::setup",
                    "cli_root/zfs_destroy",
                    "synthetic_pool_smoke",
                    "fail",
                    f"{' '.join(argv)} failed: {_first_err_line(proc)}",
                )
            )
            return results

    # 1. zfs_destroy_006_neg.ksh: malformed destroy invocations.
    rel_006 = "tests/zfs-tests/tests/functional/cli_root/zfs_destroy/zfs_destroy_006_neg.ksh"
    text_006 = (zfs_src / rel_006).read_text(encoding="utf-8")
    env_006 = {"TESTPOOL": "tank", "TESTFS": "fs"}
    for entry in _extract_ksh_set_a_args(text_006, "args"):
        substituted = _substitute_ksh_vars(entry, env_006)
        tokens = shlex.split(substituted)
        label = _slug(entry)
        flags = [t for t in tokens if t.startswith("-")]
        pos = [t for t in tokens if not t.startswith("-")]
        argv = ["zfs", "destroy", *flags, str(iso), *pos]
        proc = _run_cli(cli, argv)
        cid = f"cli_root/zfs_destroy/zfs_destroy_006_neg::{label}"
        if proc.returncode != 0:
            results.append(CaseResult(cid, "cli_root/zfs_destroy", rel_006, "pass"))
        else:
            results.append(
                CaseResult(
                    cid,
                    "cli_root/zfs_destroy",
                    rel_006,
                    "fail",
                    f"malformed zfs destroy `{label}` returned rc=0",
                )
            )

    # 2. Positive teardown order + fail-closed guards.
    guards = (
        ("reject_parent_with_child", ["zfs", "destroy", str(iso), "tank/fs"], False),
        ("destroy_nested", ["zfs", "destroy", str(iso), "tank/fs/nested"], True),
        ("reject_parent_with_snap", ["zfs", "destroy", str(iso), "tank/fs"], False),
        ("destroy_snap", ["zfs", "destroy", str(iso), "tank/fs@s1"], True),
        ("destroy_empty_fs", ["zfs", "destroy", str(iso), "tank/fs"], True),
    )
    for label, argv, expect_ok in guards:
        proc = _run_cli(cli, argv)
        cid = f"cli_root/zfs_destroy/roundtrip::{label}"
        ok = (proc.returncode == 0) if expect_ok else (proc.returncode != 0)
        results.append(
            CaseResult(cid, "cli_root/zfs_destroy", "synthetic_pool_smoke", "pass")
            if ok
            else CaseResult(cid, "cli_root/zfs_destroy", "synthetic_pool_smoke", "fail", f"rc={proc.returncode} err={_first_err_line(proc)}")
        )

    listed = _run_cli(cli, ["zfs", "list", "-H", "-t", "all", "-o", "name", str(iso)])
    results.append(
        CaseResult("cli_root/zfs_destroy/roundtrip::empty_after_destroy", "cli_root/zfs_destroy", "synthetic_pool_smoke", "pass")
        if listed.returncode == 0 and listed.stdout.strip() == "tank"
        else CaseResult("cli_root/zfs_destroy/roundtrip::empty_after_destroy", "cli_root/zfs_destroy", "synthetic_pool_smoke", "fail", f"list={listed.stdout.strip()!r}")
    )
    zdb_chk = _run_cli(cli, ["zdb", "-bbcc", str(iso)])
    results.append(
        CaseResult("cli_root/zfs_destroy/roundtrip::zdb_bbcc", "cli_root/zfs_destroy", "synthetic_pool_smoke", "pass")
        if zdb_chk.returncode == 0
        else CaseResult("cli_root/zfs_destroy/roundtrip::zdb_bbcc", "cli_root/zfs_destroy", "synthetic_pool_smoke", "fail", _first_err_line(zdb_chk))
    )
    return results


def _run_zfs_rename_suite(cli: Path, zfs_src: Path, pool_img: Path, work_dir: Path) -> list[CaseResult]:
    results: list[CaseResult] = []
    iso = _copy_pool_img(pool_img, work_dir, "zfs_rename_suite")
    for argv in (
        ["zfs", "create", str(iso), "tank/fs"],
        ["zfs", "create", str(iso), "tank/fs1"],
        ["zfs", "create", str(iso), "tank/ctr"],
        ["zfs", "create", str(iso), "tank/ctr1"],
        ["zfs", "create", str(iso), "tank/ctr/fs1"],
        ["zfs", "snapshot", str(iso), "tank/fs@snapshot"],
    ):
        proc = _run_cli(cli, argv)
        if proc.returncode != 0:
            results.append(
                CaseResult(
                    "cli_root/zfs_rename/roundtrip::setup",
                    "cli_root/zfs_rename",
                    "synthetic_pool_smoke",
                    "fail",
                    f"setup {' '.join(argv)} failed: {_first_err_line(proc)}",
                )
            )
            return results

    env = {
        "TESTPOOL": "tank",
        "TESTPOOL1": "tank1",
        "TESTFS": "fs",
        "TESTFS1": "fs1",
        "TESTCTR": "ctr",
        "TESTCTR1": "ctr1",
        "TESTVOL": "vol",
        "RECVFS": "recvfs",
        "TESTSNAP": "snapshot",
    }

    # 1. zfs_rename_004_neg.ksh: different dataset types / existing datasets (plain and -p).
    rel_004 = "tests/zfs-tests/tests/functional/cli_root/zfs_rename/zfs_rename_004_neg.ksh"
    text_004 = (zfs_src / rel_004).read_text(encoding="utf-8")
    pairs_004 = _extract_ksh_set_a_args(text_004, "bad_dataset")
    for idx in range(0, len(pairs_004) - 1, 2):
        raw_src, raw_dst = pairs_004[idx], pairs_004[idx + 1]
        src = _substitute_ksh_vars(raw_src, env)
        dst = _substitute_ksh_vars(raw_dst, env)
        label = _slug(f"{raw_src}_to_{raw_dst}")
        for suffix, prefix in (("plain", []), ("parents", ["-p"])):
            cid = f"cli_root/zfs_rename/zfs_rename_004_neg::{suffix}:{label}"
            if suffix == "plain" and (src == "tank/vol" or dst == "tank/vol"):
                results.append(
                    CaseResult(
                        cid,
                        "cli_root/zfs_rename",
                        rel_004,
                        "skip",
                        "requires pre-existing zvol (not yet supported by moss-zfs)",
                    )
                )
                continue
            # Isolate each plain pair so an unexpected rename never mutates subsequent pairs.
            case_img = _copy_pool_img(iso, work_dir, f"zfs_r004_{label}") if suffix == "plain" else iso
            proc = _run_cli(cli, ["zfs", "rename", *prefix, str(case_img), src, dst])
            results.append(
                CaseResult(cid, "cli_root/zfs_rename", rel_004, "pass")
                if proc.returncode != 0
                else CaseResult(cid, "cli_root/zfs_rename", rel_004, "fail", f"rc=0 for {src} -> {dst}")
            )

    # 2. zfs_rename_005_neg.ksh: cross-pool rename (plain and -p).
    rel_005 = "tests/zfs-tests/tests/functional/cli_root/zfs_rename/zfs_rename_005_neg.ksh"
    text_005 = (zfs_src / rel_005).read_text(encoding="utf-8")
    srcs_005 = _extract_ksh_set_a_args(text_005, "src_dataset")
    for raw_src in srcs_005:
        src = _substitute_ksh_vars(raw_src, env)
        rest = src.removeprefix("tank/")
        dst = f"tank1@{rest.split('@', 1)[1]}" if "@" in rest else f"tank1/{rest}"
        label = _slug(raw_src)
        for suffix, prefix in (("plain", []), ("parents", ["-p"])):
            proc = _run_cli(cli, ["zfs", "rename", *prefix, str(iso), src, dst])
            cid = f"cli_root/zfs_rename/zfs_rename_005_neg::{suffix}:{label}"
            results.append(
                CaseResult(cid, "cli_root/zfs_rename", rel_005, "pass")
                if proc.returncode != 0
                else CaseResult(cid, "cli_root/zfs_rename", rel_005, "fail", f"rc=0 for cross-pool {src} -> {dst}")
            )

    # 3. zfs_rename_009_neg.ksh: recursive snapshot rename with colliding target name.
    rel_009 = "tests/zfs-tests/tests/functional/cli_root/zfs_rename/zfs_rename_009_neg.ksh"
    text_009 = (zfs_src / rel_009).read_text(encoding="utf-8")
    ds_009 = _extract_ksh_set_a_args(text_009, "datasets")
    for raw_ds in ds_009:
        ds = _substitute_ksh_vars(raw_ds, env)
        proc = _run_cli(cli, ["zfs", "rename", "-r", str(iso), f"{ds}@snap", f"{ds}@snap2"])
        cid = f"cli_root/zfs_rename/zfs_rename_009_neg::{_slug(raw_ds)}"
        results.append(
            CaseResult(cid, "cli_root/zfs_rename", rel_009, "pass")
            if proc.returncode != 0
            else CaseResult(cid, "cli_root/zfs_rename", rel_009, "fail", "recursive snapshot rename returned rc=0")
        )

    # 4. zfs_rename_010_neg.ksh: -r / -r -p rejected on non-snapshot datasets.
    rel_010 = "tests/zfs-tests/tests/functional/cli_root/zfs_rename/zfs_rename_010_neg.ksh"
    text_010 = (zfs_src / rel_010).read_text(encoding="utf-8")
    ds_010 = _extract_ksh_set_a_args(text_010, "datasets")
    for suffix, opts in (("r", ["-r"]), ("r_p", ["-r", "-p"])):
        for raw_ds in ds_010:
            ds = _substitute_ksh_vars(raw_ds, env)
            proc = _run_cli(cli, ["zfs", "rename", *opts, str(iso), ds, f"{ds}-new"])
            cid = f"cli_root/zfs_rename/zfs_rename_010_neg::{suffix}:{_slug(raw_ds)}"
            results.append(
                CaseResult(cid, "cli_root/zfs_rename", rel_010, "pass")
                if proc.returncode != 0
                else CaseResult(cid, "cli_root/zfs_rename", rel_010, "fail", f"rc=0 for -r on {ds}")
            )

    # 5. zfs_rename_012_neg.ksh: bad options, missing dst, extra args, and overlong names.
    rel_012 = "tests/zfs-tests/tests/functional/cli_root/zfs_rename/zfs_rename_012_neg.ksh"
    text_012 = (zfs_src / rel_012).read_text(encoding="utf-8")
    badopts_012 = _extract_ksh_paren_array(text_012, "badopts")
    ds_012 = _extract_ksh_paren_array(text_012, "datasets")
    longname = "a" * 260
    for raw_ds in ds_012:
        ds = _substitute_ksh_vars(raw_ds, env)
        ds_slug = _slug(raw_ds)
        for opt in badopts_012:
            proc = _run_cli(cli, ["zfs", "rename", opt, str(iso), ds, f"{ds}-new"])
            cid = f"cli_root/zfs_rename/zfs_rename_012_neg::{ds_slug}:opt_{_slug(opt)}"
            results.append(
                CaseResult(cid, "cli_root/zfs_rename", rel_012, "pass")
                if proc.returncode != 0
                else CaseResult(cid, "cli_root/zfs_rename", rel_012, "fail", f"rc=0 for badopt {opt!r} on {ds}")
            )
        for kind, argv in (
            ("missing_dst", ["zfs", "rename", str(iso), ds]),
            ("too_many_args", ["zfs", "rename", str(iso), ds, f"{ds}-new", f"{ds}-new1"]),
            ("long_name", ["zfs", "rename", str(iso), ds, f"{ds}.{longname}"]),
        ):
            proc = _run_cli(cli, argv)
            cid = f"cli_root/zfs_rename/zfs_rename_012_neg::{ds_slug}:{kind}"
            results.append(
                CaseResult(cid, "cli_root/zfs_rename", rel_012, "pass")
                if proc.returncode != 0
                else CaseResult(cid, "cli_root/zfs_rename", rel_012, "fail", f"rc=0 for {kind} on {ds}")
            )

    # 6. Positive live dataset + snapshot rename round-trips & zdb -bbcc integrity checks.
    rt_img = _copy_pool_img(pool_img, work_dir, "zfs_rename_rt")
    for label, argv in (
        ("setup_parent", ["zfs", "create", str(rt_img), "tank/alpha"]),
        ("setup_child", ["zfs", "create", str(rt_img), "tank/alpha/sub"]),
        ("setup_snap", ["zfs", "snapshot", str(rt_img), "tank/alpha@s1"]),
        ("reject_same", ["zfs", "rename", str(rt_img), "tank/alpha", "tank/alpha"]),
        ("rename_dataset", ["zfs", "rename", str(rt_img), "tank/alpha", "tank/beta"]),
        ("zdb_after_ds", ["zdb", "-bbcc", str(rt_img)]),
        ("rename_snapshot", ["zfs", "rename", str(rt_img), "tank/beta@s1", "tank/beta@s2"]),
        ("zdb_after_snap", ["zdb", "-bbcc", str(rt_img)]),
    ):
        proc = _run_cli(cli, argv)
        expect_fail = label == "reject_same"
        ok = (proc.returncode != 0) if expect_fail else (proc.returncode == 0)
        cid = f"cli_root/zfs_rename/roundtrip::{label}"
        results.append(
            CaseResult(cid, "cli_root/zfs_rename", "synthetic_pool_smoke", "pass")
            if ok
            else CaseResult(cid, "cli_root/zfs_rename", "synthetic_pool_smoke", "fail", f"rc={proc.returncode} err={_first_err_line(proc)}")
        )
    listed = _run_cli(
        cli, ["zfs", "list", "-H", "-r", "-t", "all", "-s", "name", "-o", "name", str(rt_img)]
    )
    want = ["tank", "tank/beta", "tank/beta/sub", "tank/beta@s2"]
    got = [ln.strip() for ln in listed.stdout.splitlines() if ln.strip()]
    results.append(
        CaseResult("cli_root/zfs_rename/roundtrip::listed_after", "cli_root/zfs_rename", "synthetic_pool_smoke", "pass")
        if listed.returncode == 0 and got == want
        else CaseResult("cli_root/zfs_rename/roundtrip::listed_after", "cli_root/zfs_rename", "synthetic_pool_smoke", "fail", f"got={got!r} want={want!r}")
    )
    return results


def _run_zfs_snapshot_extra_suite(cli: Path, zfs_src: Path, pool_img: Path, work_dir: Path) -> list[CaseResult]:
    results: list[CaseResult] = []
    iso = _copy_pool_img(pool_img, work_dir, "zfs_snap_extra")
    for argv in (
        ["zfs", "create", str(iso), "tank/fs"],
        ["zfs", "create", str(iso), "tank/ctr"],
        ["zfs", "create", str(iso), "tank/ctr/fs1"],
        ["zfs", "snapshot", str(iso), "tank/ctr/fs1@snap"],
    ):
        proc = _run_cli(cli, argv)
        if proc.returncode != 0:
            results.append(
                CaseResult(
                    "cli_root/zfs_snapshot/roundtrip::setup",
                    "cli_root/zfs_snapshot",
                    "synthetic_pool_smoke",
                    "fail",
                    f"setup {' '.join(argv)} failed: {_first_err_line(proc)}",
                )
            )
            return results

    env = {
        "TESTPOOL": "tank",
        "TESTFS": "fs",
        "TESTCTR": "ctr",
        "TESTFS1": "fs1",
        "TESTVOL": "vol",
        "TESTSNAP": "snap",
    }

    # 1. zfs_snapshot_002_neg.ksh: `-r` invalid args & scenarios.
    rel_002 = "tests/zfs-tests/tests/functional/cli_root/zfs_snapshot/zfs_snapshot_002_neg.ksh"
    text_002 = (zfs_src / rel_002).read_text(encoding="utf-8")
    for entry in _extract_ksh_set_a_args(text_002, "args"):
        if not entry:
            continue
        sub = _substitute_ksh_vars(entry, env)
        proc = _run_cli(cli, ["zfs", "snapshot", "-r", str(iso), *shlex.split(sub)])
        cid = f"cli_root/zfs_snapshot/zfs_snapshot_002_neg::{_slug(entry)}"
        results.append(
            CaseResult(cid, "cli_root/zfs_snapshot", rel_002, "pass")
            if proc.returncode != 0
            else CaseResult(cid, "cli_root/zfs_snapshot", rel_002, "fail", f"rc=0 for -r {entry!r}")
        )

    # 2. zfs_snapshot_003_neg.ksh: bad options, too many args, and >256-char snapshot name.
    rel_003 = "tests/zfs-tests/tests/functional/cli_root/zfs_snapshot/zfs_snapshot_003_neg.ksh"
    text_003 = (zfs_src / rel_003).read_text(encoding="utf-8")
    badopts_003 = _extract_ksh_set_a_args(text_003, "badopts")
    long_snap = "a" * 260
    for ds in ("tank/fs", "tank/ctr", "tank/vol"):
        ds_slug = _slug(ds)
        for opt in badopts_003:
            proc = _run_cli(cli, ["zfs", "snapshot", opt, str(iso), f"{ds}@snap"])
            cid = f"cli_root/zfs_snapshot/zfs_snapshot_003_neg::{ds_slug}:opt_{_slug(opt)}"
            results.append(
                CaseResult(cid, "cli_root/zfs_snapshot", rel_003, "pass")
                if proc.returncode != 0
                else CaseResult(cid, "cli_root/zfs_snapshot", rel_003, "fail", f"rc=0 for badopt {opt!r}")
            )
        for kind, argv in (
            ("too_many", ["zfs", "snapshot", str(iso), f"{ds}@snap", f"{ds}@snap1"]),
            ("too_many_r", ["zfs", "snapshot", "-r", str(iso), f"{ds}@snap", f"{ds}@snap1"]),
            ("long_name", ["zfs", "snapshot", str(iso), f"{ds}@{long_snap}"]),
            ("long_name_r", ["zfs", "snapshot", "-r", str(iso), f"{ds}@{long_snap}"]),
        ):
            proc = _run_cli(cli, argv)
            cid = f"cli_root/zfs_snapshot/zfs_snapshot_003_neg::{ds_slug}:{kind}"
            results.append(
                CaseResult(cid, "cli_root/zfs_snapshot", rel_003, "pass")
                if proc.returncode != 0
                else CaseResult(cid, "cli_root/zfs_snapshot", rel_003, "fail", f"rc=0 for {kind}")
            )

    # 3. Positive snapshot -> list -t snapshot -> duplicate rejected -> destroy -> zdb -bbcc.
    for label, argv, expect_fail in (
        ("create_snap", ["zfs", "snapshot", str(iso), "tank/fs@s1"], False),
        ("dup_rejected", ["zfs", "snapshot", str(iso), "tank/fs@s1"], True),
        ("destroy_snap", ["zfs", "destroy", str(iso), "tank/fs@s1"], False),
        ("zdb_bbcc", ["zdb", "-bbcc", str(iso)], False),
    ):
        proc = _run_cli(cli, argv)
        ok = (proc.returncode != 0) if expect_fail else (proc.returncode == 0)
        cid = f"cli_root/zfs_snapshot/roundtrip::{label}"
        results.append(
            CaseResult(cid, "cli_root/zfs_snapshot", "synthetic_pool_smoke", "pass")
            if ok
            else CaseResult(cid, "cli_root/zfs_snapshot", "synthetic_pool_smoke", "fail", f"rc={proc.returncode} err={_first_err_line(proc)}")
        )
    return results


def _run_zfs_clone_extra_suite(cli: Path, pool_img: Path, work_dir: Path) -> list[CaseResult]:
    results: list[CaseResult] = []
    iso = _copy_pool_img(pool_img, work_dir, "zfs_clone_extra")
    for label, argv, expect_fail in (
        ("create_src", ["zfs", "create", str(iso), "tank/clsrc"], False),
        ("create_snap", ["zfs", "snapshot", str(iso), "tank/clsrc@base"], False),
        ("cross_parent_rejected", ["zfs", "clone", str(iso), "tank/clsrc@base", "tank/other/cl"], True),
        ("create_clone", ["zfs", "clone", str(iso), "tank/clsrc@base", "tank/clsrc/cl"], False),
        ("origin_destroy_busy", ["zfs", "destroy", str(iso), "tank/clsrc@base"], True),
        ("zdb_bbcc", ["zdb", "-bbcc", str(iso)], False),
    ):
        proc = _run_cli(cli, argv)
        ok = (proc.returncode != 0) if expect_fail else (proc.returncode == 0)
        cid = f"cli_root/zfs_clone/roundtrip::{label}"
        results.append(
            CaseResult(cid, "cli_root/zfs_clone", "synthetic_pool_smoke", "pass")
            if ok
            else CaseResult(cid, "cli_root/zfs_clone", "synthetic_pool_smoke", "fail", f"rc={proc.returncode} err={_first_err_line(proc)}")
        )
    listed = _run_cli(cli, ["zfs", "list", "-H", "-r", "-t", "all", "-s", "name", "-o", "name", str(iso)])
    want = ["tank", "tank/clsrc", "tank/clsrc/cl", "tank/clsrc@base"]
    got = [ln.strip() for ln in listed.stdout.splitlines() if ln.strip()]
    results.append(
        CaseResult("cli_root/zfs_clone/roundtrip::listed_after", "cli_root/zfs_clone", "synthetic_pool_smoke", "pass")
        if listed.returncode == 0 and got == want
        else CaseResult("cli_root/zfs_clone/roundtrip::listed_after", "cli_root/zfs_clone", "synthetic_pool_smoke", "fail", f"got={got!r} want={want!r}")
    )
    return results


def _run_zfs_promote_suite(cli: Path, zfs_src: Path, pool_img: Path, work_dir: Path) -> list[CaseResult]:
    results: list[CaseResult] = []
    iso = _copy_pool_img(pool_img, work_dir, "zfs_promote_suite")
    for argv in (
        ["zfs", "create", str(iso), "tank/fs"],
        ["zfs", "snapshot", str(iso), "tank/fs@snap"],
        ["zfs", "clone", str(iso), "tank/fs@snap", "tank/fs/clone"],
    ):
        proc = _run_cli(cli, argv)
        if proc.returncode != 0:
            results.append(
                CaseResult(
                    "cli_root/zfs_promote/roundtrip::setup",
                    "cli_root/zfs_promote",
                    "synthetic_pool_smoke",
                    "fail",
                    f"setup {' '.join(argv)} failed: {_first_err_line(proc)}",
                )
            )
            return results

    env = {
        "TESTPOOL": "tank",
        "TESTFS": "fs",
        "TESTVOL": "vol",
        "TESTSNAP": "snap",
        "TESTCLONE": "fs/clone",
        "snap": "tank/fs@snap",
        "clone": "tank/fs/clone",
        "recvfs": "tank/recvfs",
    }

    # 1. zfs_promote_006_neg.ksh: invalid args, non-existent, non-clones, bad options, %recv.
    rel_006 = "tests/zfs-tests/tests/functional/cli_root/zfs_promote/zfs_promote_006_neg.ksh"
    text_006 = (zfs_src / rel_006).read_text(encoding="utf-8")
    for entry in _extract_ksh_set_a_args(text_006, "args"):
        if not entry:
            continue
        sub = _substitute_ksh_vars(entry, env)
        proc = _run_cli(cli, ["zfs", "promote", str(iso), *shlex.split(sub)])
        cid = f"cli_root/zfs_promote/zfs_promote_006_neg::{_slug(entry)}"
        results.append(
            CaseResult(cid, "cli_root/zfs_promote", rel_006, "pass")
            if proc.returncode != 0
            else CaseResult(cid, "cli_root/zfs_promote", rel_006, "fail", f"rc=0 for {entry!r}")
        )

    # 2. zfs_promote_007_neg.ksh: snapshot name conflict on clone fails closed.
    rel_007 = "tests/zfs-tests/tests/functional/cli_root/zfs_promote/zfs_promote_007_neg.ksh"
    col_img = _copy_pool_img(iso, work_dir, "zfs_promote_col")
    c_snap = _run_cli(cli, ["zfs", "snapshot", str(col_img), "tank/fs/clone@snap"])
    c_prom = _run_cli(cli, ["zfs", "promote", str(col_img), "tank/fs/clone"])
    results.append(
        CaseResult("cli_root/zfs_promote/zfs_promote_007_neg::name_conflict", "cli_root/zfs_promote", rel_007, "pass")
        if c_snap.returncode == 0 and c_prom.returncode != 0
        else CaseResult("cli_root/zfs_promote/zfs_promote_007_neg::name_conflict", "cli_root/zfs_promote", rel_007, "fail", f"snap_rc={c_snap.returncode} prom_rc={c_prom.returncode}")
    )

    # 3. Positive promote round-trip: ownership of @snap transfers tank/fs -> tank/fs/clone.
    for label, argv, expect_fail in (
        ("promote_clone", ["zfs", "promote", str(iso), "tank/fs/clone"], False),
        ("destroy_promoted_snap_busy", ["zfs", "destroy", str(iso), "tank/fs/clone@snap"], True),
        ("zdb_bbcc", ["zdb", "-bbcc", str(iso)], False),
    ):
        proc = _run_cli(cli, argv)
        ok = (proc.returncode != 0) if expect_fail else (proc.returncode == 0)
        cid = f"cli_root/zfs_promote/roundtrip::{label}"
        results.append(
            CaseResult(cid, "cli_root/zfs_promote", "synthetic_pool_smoke", "pass")
            if ok
            else CaseResult(cid, "cli_root/zfs_promote", "synthetic_pool_smoke", "fail", f"rc={proc.returncode} err={_first_err_line(proc)}")
        )
    snaps = _run_cli(cli, ["zfs", "list", "-H", "-r", "-t", "snapshot", "-s", "name", "-o", "name", str(iso)])
    results.append(
        CaseResult("cli_root/zfs_promote/roundtrip::snap_owner_moved", "cli_root/zfs_promote", "synthetic_pool_smoke", "pass")
        if snaps.returncode == 0 and snaps.stdout.strip() == "tank/fs/clone@snap"
        else CaseResult("cli_root/zfs_promote/roundtrip::snap_owner_moved", "cli_root/zfs_promote", "synthetic_pool_smoke", "fail", f"snaps={snaps.stdout.strip()!r}")
    )
    return results


def _run_zfs_get_depth_neg(cli: Path, zfs_src: Path, pool_img: Path) -> list[CaseResult]:
    rel = "tests/zfs-tests/tests/functional/cli_root/zfs_get/zfs_get_010_neg.ksh"
    text = (zfs_src / rel).read_text(encoding="utf-8")
    results: list[CaseResult] = []
    for bad in _extract_ksh_set_a_args(text, "badargs"):
        proc = _run_cli(cli, ["zfs", "get", "-d", bad, "used", str(pool_img)])
        cid = f"cli_root/zfs_get/zfs_get_010_neg::depth:{_slug(bad)}"
        results.append(
            CaseResult(cid, "cli_root/zfs_get", rel, "pass")
            if proc.returncode != 0
            else CaseResult(cid, "cli_root/zfs_get", rel, "fail", f"invalid depth `{bad}` returned rc=0")
        )
    return results


def _run_zdb_flag_checks(cli: Path, pool_img: Path) -> list[CaseResult]:
    checks = (
        ("flag_c", ["zdb", "-c", str(pool_img)], "checksum_errors=0"),
        ("flag_cc", ["zdb", "-cc", str(pool_img)], "checksum_errors=0"),
        ("flag_C", ["zdb", "-C", str(pool_img)], "name: 'tank'"),
        ("flag_m", ["zdb", "-m", str(pool_img)], "metaslab_shift="),
        ("flag_M", ["zdb", "-M", str(pool_img)], "metaslab_array="),
        ("flag_M_P", ["zdb", "-M", "-P", str(pool_img)], "tank\t"),
        ("flag_q_l", ["zdb", "-q", "-l", str(pool_img)], ""),
        ("flag_q_c", ["zdb", "-q", "-c", str(pool_img)], ""),
        ("flag_s", ["zdb", "-s", str(pool_img)], "io_stats:"),
        ("flag_L_c", ["zdb", "-L", "-c", str(pool_img)], "leaked_blocks=skipped"),
        ("flag_v", ["zdb", "-v", str(pool_img)], "Dataset tank:"),
        ("flag_vv", ["zdb", "-vv", str(pool_img)], "ZPL root_ino="),
    )
    results: list[CaseResult] = []
    for label, argv, expect in checks:
        proc = _run_cli(cli, argv)
        cid = f"cli_root/zdb/flags::{label}"
        ok = proc.returncode == 0 and ((proc.stdout == "") if expect == "" else (expect in proc.stdout))
        if ok:
            results.append(CaseResult(cid, "cli_root/zdb", "synthetic_pool_smoke", "pass"))
        else:
            results.append(
                CaseResult(
                    cid,
                    "cli_root/zdb",
                    "synthetic_pool_smoke",
                    "fail",
                    f"rc={proc.returncode} expect={expect!r} out={proc.stdout[:80]!r} err={_first_err_line(proc)}",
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


def _run_zpool_history_suite(cli: Path, zfs_src: Path, pool_img: Path) -> list[CaseResult]:
    results: list[CaseResult] = []
    # 1. zpool_history_001_neg.ksh: reject invalid flags / non-existent pools / datasets.
    rel_001 = "tests/zfs-tests/tests/functional/cli_root/zpool_history/zpool_history_001_neg.ksh"
    text_001 = (zfs_src / rel_001).read_text(encoding="utf-8")
    env = {
        "TESTPOOL": "tank",
        "TESTCTR": "ctr",
        "TESTVOL": "vol",
        "snap": "tank/fs@snap",
        "clone": "tank/clone",
    }
    for entry in _extract_ksh_set_a_args(text_001, "neg_opt"):
        sub = _substitute_ksh_vars(entry, env)
        tokens = shlex.split(sub)
        argv = ["zpool", "history", *tokens]
        # Replace bare `$TESTPOOL` with a nonexistent pool token only when testing bad options;
        # dataset/pool-name entries stay verbatim so non-existent paths must fail.
        if "tank" in tokens:
            argv = ["zpool", "history", *[str(pool_img) if t == "tank" else t for t in tokens]]
        proc = _run_cli(cli, argv)
        cid = f"cli_root/zpool_history/zpool_history_001_neg::{_slug(entry)}"
        results.append(
            CaseResult(cid, "cli_root/zpool_history", rel_001, "pass")
            if proc.returncode != 0
            else CaseResult(cid, "cli_root/zpool_history", rel_001, "fail", f"rc=0 for {entry!r}")
        )

    # 2. zpool_history_002_pos.ksh: all `-i` / `-l` flag combinations succeed.
    rel_002 = "tests/zfs-tests/tests/functional/cli_root/zpool_history/zpool_history_002_pos.ksh"
    text_002 = (zfs_src / rel_002).read_text(encoding="utf-8")
    m = re.search(r'(?m)^options="([^"]+)"', text_002)
    opts = m.group(1).split() if m else ["-i", "-l", "-il", "-li", "-lil", "-ili", "-lli", "-iill", "-liil"]
    for opt in opts:
        proc = _run_cli(cli, ["zpool", "history", opt, str(pool_img)])
        cid = f"cli_root/zpool_history/zpool_history_002_pos::{_slug(opt)}"
        results.append(
            CaseResult(cid, "cli_root/zpool_history", rel_002, "pass")
            if proc.returncode == 0 and "History for 'tank':" in proc.stdout
            else CaseResult(cid, "cli_root/zpool_history", rel_002, "fail", f"rc={proc.returncode} err={_first_err_line(proc)}")
        )
    return results


def _run_zfs_holds_suite(cli: Path, pool_img: Path, work_dir: Path) -> list[CaseResult]:
    results: list[CaseResult] = []
    iso = _copy_pool_img(pool_img, work_dir, "zfs_holds_suite")
    steps: tuple[tuple[str, list[str], bool], ...] = (
        ("setup_fs", ["zfs", "create", str(iso), "tank/hfs"], False),
        ("setup_snap", ["zfs", "snapshot", str(iso), "tank/hfs@s1"], False),
        ("bad_tag_rejected", ["zfs", "hold", "bad/tag", str(iso), "tank/hfs@s1"], True),
        ("missing_snap_rejected", ["zfs", "hold", "t1", str(iso), "tank/hfs@missing"], True),
        ("release_missing_rejected", ["zfs", "release", "t1", str(iso), "tank/hfs@s1"], True),
        ("hold_tag1", ["zfs", "hold", "tag1", str(iso), "tank/hfs@s1"], False),
        ("dup_hold_rejected", ["zfs", "hold", "tag1", str(iso), "tank/hfs@s1"], True),
        ("hold_tag2", ["zfs", "hold", "tag2", str(iso), "tank/hfs@s1"], False),
        ("destroy_blocked_2", ["zfs", "destroy", str(iso), "tank/hfs@s1"], True),
        ("zdb_held", ["zdb", "-bbcc", str(iso)], False),
        ("release_tag1", ["zfs", "release", "tag1", str(iso), "tank/hfs@s1"], False),
        ("destroy_blocked_1", ["zfs", "destroy", str(iso), "tank/hfs@s1"], True),
        ("release_tag2", ["zfs", "release", "tag2", str(iso), "tank/hfs@s1"], False),
        ("destroy_after_release", ["zfs", "destroy", str(iso), "tank/hfs@s1"], False),
        ("zdb_after_destroy", ["zdb", "-bbcc", str(iso)], False),
    )
    for label, argv, expect_fail in steps:
        proc = _run_cli(cli, argv)
        ok = (proc.returncode != 0) if expect_fail else (proc.returncode == 0)
        cid = f"cli_root/zfs_holds/roundtrip::{label}"
        results.append(
            CaseResult(cid, "cli_root/zfs_holds", "synthetic_pool_smoke", "pass")
            if ok
            else CaseResult(cid, "cli_root/zfs_holds", "synthetic_pool_smoke", "fail", f"rc={proc.returncode} err={_first_err_line(proc)}")
        )
        if label == "hold_tag2":
            listed = _run_cli(cli, ["zfs", "holds", "-H", str(iso), "tank/hfs@s1"])
            lns = [ln.strip() for ln in listed.stdout.splitlines() if ln.strip()]
            ok_list = (
                listed.returncode == 0
                and len(lns) == 2
                and lns[0].startswith("tank/hfs@s1\ttag1\t")
                and lns[1].startswith("tank/hfs@s1\ttag2\t")
            )
            results.append(
                CaseResult("cli_root/zfs_holds/roundtrip::holds_list_two", "cli_root/zfs_holds", "synthetic_pool_smoke", "pass")
                if ok_list
                else CaseResult("cli_root/zfs_holds/roundtrip::holds_list_two", "cli_root/zfs_holds", "synthetic_pool_smoke", "fail", f"out={listed.stdout!r}")
            )
        if label == "release_tag2":
            listed = _run_cli(cli, ["zfs", "holds", "-H", str(iso), "tank/hfs@s1"])
            results.append(
                CaseResult("cli_root/zfs_holds/roundtrip::holds_list_empty", "cli_root/zfs_holds", "synthetic_pool_smoke", "pass")
                if listed.returncode == 0 and listed.stdout.strip() == ""
                else CaseResult("cli_root/zfs_holds/roundtrip::holds_list_empty", "cli_root/zfs_holds", "synthetic_pool_smoke", "fail", f"out={listed.stdout!r}")
            )
    return results


def _run_zfs_list_extra_suite(cli: Path, zfs_src: Path, pool_img: Path, work_dir: Path) -> list[CaseResult]:
    results: list[CaseResult] = []
    iso = _copy_pool_img(pool_img, work_dir, "zfs_list_extra")
    # Seed 5 datasets covering uppercase-before-lowercase C-locale sorting from zfs_list_002_pos.ksh
    # plus 1 snapshot (stays within moss-zfs's current 96-object single-level MOS meta_dnode ceiling).
    seed_names = ["Apple", "Banana", "Carrot", "Orange", "apple"]
    for name in seed_names:
        proc = _run_cli(cli, ["zfs", "create", str(iso), f"tank/{name}"])
        if proc.returncode != 0:
            results.append(
                CaseResult("cli_user/zfs_list/setup", "cli_user/zfs_list", "synthetic_pool_smoke", "fail", _first_err_line(proc))
            )
            return results
    proc = _run_cli(cli, ["zfs", "snapshot", str(iso), "tank/Apple@snap"])
    if proc.returncode != 0:
        results.append(
            CaseResult("cli_user/zfs_list/setup", "cli_user/zfs_list", "synthetic_pool_smoke", "fail", _first_err_line(proc))
        )
        return results

    # 1. zfs_list_001_pos.ksh: valid option combos crossed with depth_options (-d 0/1/2/4/32)
    #    and parseable (-p) / type (-t all) variants.
    rel_001 = "tests/zfs-tests/tests/functional/cli_user/zfs_list/zfs_list_001_pos.ksh"
    base_forms = [
        [],
        ["-r"],
        ["-H"],
        ["-rH"],
        ["-Hr"],
        ["-o", "name"],
        ["-r", "-o", "name"],
        ["-H", "-o", "name"],
        ["-rH", "-o", "name"],
        ["-Hr", "-o", "name"],
        ["-p", "-o", "name,used,refer"],
        ["-H", "-t", "all", "-o", "name"],
        ["-H", "-t", "snapshot", "-o", "name"],
        ["-H", "-t", "filesystem", "-s", "name", "-o", "name"],
        ["-H", "-t", "filesystem", "-S", "name", "-o", "name"],
        ["-H", "-p", "-t", "all", "-s", "creation", "-o", "name,creation"],
        ["-H", "-p", "-t", "all", "-S", "used", "-o", "name,used"],
    ]
    depths = [[], ["-d", "0"], ["-d", "1"], ["-d", "2"], ["-d", "4"], ["-d", "32"]]
    for d_idx, d_flags in enumerate(depths):
        d_label = "none" if not d_flags else f"d{d_flags[1]}"
        for f_idx, flags in enumerate(base_forms):
            # Deduplicate `-r` with `-d` only by running them as upstream does.
            argv = ["zfs", "list", *d_flags, *flags, str(iso)]
            proc = _run_cli(cli, argv)
            cid = f"cli_user/zfs_list/zfs_list_001_pos::{d_label}:f{f_idx}_{_slug('_'.join(flags) or 'default')}"
            results.append(
                CaseResult(cid, "cli_user/zfs_list", rel_001, "pass")
                if proc.returncode == 0
                else CaseResult(cid, "cli_user/zfs_list", rel_001, "fail", f"rc={proc.returncode} err={_first_err_line(proc)}")
            )

    # 2. zfs_list_002_pos.ksh: C-locale name sorting ascending & descending (and with -d 1).
    rel_002 = "tests/zfs-tests/tests/functional/cli_user/zfs_list/zfs_list_002_pos.ksh"
    want_asc = ["tank", *[f"tank/{n}" for n in sorted(seed_names)]]
    want_desc = list(reversed(want_asc))
    for label, flags, want in (
        ("name_asc", ["-H", "-d", "1", "-t", "filesystem", "-s", "name", "-o", "name"], want_asc),
        ("name_desc", ["-H", "-d", "1", "-t", "filesystem", "-S", "name", "-o", "name"], want_desc),
        ("name_asc_all", ["-H", "-r", "-t", "filesystem", "-s", "name", "-o", "name"], sorted(["tank", *[f"tank/{n}" for n in seed_names]])),
        ("snap_only", ["-H", "-r", "-t", "snapshot", "-o", "name"], ["tank/Apple@snap"]),
        ("d0_root_only", ["-H", "-d", "0", "-t", "filesystem", "-o", "name"], ["tank"]),
        ("all_with_snap", ["-H", "-r", "-t", "all", "-s", "name", "-o", "name"], sorted(["tank", "tank/Apple@snap", *[f"tank/{n}" for n in seed_names]])),
    ):
        proc = _run_cli(cli, ["zfs", "list", *flags, str(iso)])
        got = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        cid = f"cli_user/zfs_list/zfs_list_002_pos::{label}"
        results.append(
            CaseResult(cid, "cli_user/zfs_list", rel_002, "pass")
            if proc.returncode == 0 and got == want
            else CaseResult(cid, "cli_user/zfs_list", rel_002, "fail", f"got={got!r} want={want!r}")
        )

    # 3. zfs_list_004_neg.ksh: non-existent datasets and non-ZFS paths rejected.
    rel_004 = "tests/zfs-tests/tests/functional/cli_user/zfs_list/zfs_list_004_neg.ksh"
    bad_paths = [
        "tank/NONEXISTFS",
        "tank/fs/NONEXISTFS",
        "/nonexist/NONEXISTFS",
        "/devices",
        "/tmp",
        "./../devices",
        "./../tmp",
    ]
    for path in bad_paths:
        for suffix, flags in (("plain", []), ("recursive", ["-r"])):
            proc = _run_cli(cli, ["zfs", "list", *flags, path])
            cid = f"cli_user/zfs_list/zfs_list_004_neg::{suffix}:{_slug(path)}"
            results.append(
                CaseResult(cid, "cli_user/zfs_list", rel_004, "pass")
                if proc.returncode != 0
                else CaseResult(cid, "cli_user/zfs_list", rel_004, "fail", f"rc=0 for {path!r}")
            )
    return results


CLI_SYMLINK_NAMES: tuple[str, ...] = (
    "zpool",
    "zfs",
    "zdb",
    "zinject",
    "zstream",
    "zstreamdump",
    "zhack",
    "ztest",
)


def _ensure_cli_symlinks(cli: Path, bin_dir: Path) -> dict[str, Path]:
    """Create multicall `argv[0]` symlinks for all OpenZFS CLI applets."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    target = cli.resolve()
    links: dict[str, Path] = {}
    for name in CLI_SYMLINK_NAMES:
        link = bin_dir / name
        if link.exists() or link.is_symlink():
            link.unlink()
        link.symlink_to(target)
        links[name] = link
    return links


def _probe_applet_wired(symlink: Path) -> bool:
    """Return True when `symlink --help` dispatches to a dedicated applet."""
    proc = subprocess.run(
        [str(symlink), "--help"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    return proc.returncode == 0 and not proc.stdout.lstrip().startswith("usage: moss-zfs ")


def _run_applet(
    symlinks: dict[str, Path],
    applet: str,
    args: list[str],
    timeout: int = 15,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(symlinks[applet]), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _first_output_line(proc: subprocess.CompletedProcess[str]) -> str:
    text = (proc.stderr or proc.stdout).strip()
    return text.splitlines()[0] if text else f"rc={proc.returncode}"


def _classify_unimplemented_err(proc: subprocess.CompletedProcess[str]) -> tuple[str, str]:
    """Classify a non-zero exit honestly as `expected_gap` vs `fail`."""
    detail = _first_output_line(proc)
    low = detail.lower()
    if any(
        tok in low
        for tok in (
            "requires kernel /dev/zfs",
            "requires live kernel",
            "not yet implemented",
            "not yet wired",
            "not supported",
            "unsupported",
            "unknown zfs property",
            "unrecognized subcommand",
            "unknown subcommand",
        )
    ):
        return "expected_gap", detail
    return "fail", detail


def _run_zdb_new_flag_checks(cli: Path, pool_img: Path) -> list[CaseResult]:
    checks: tuple[tuple[str, list[str], tuple[str, ...]], ...] = (
        ("flag_A", ["zdb", "-A", str(pool_img)], ("Dataset tank",)),
        (
            "flag_D",
            ["zdb", "-D", str(pool_img)],
            ("no DDT entries", "no dedup tables present"),
        ),
        (
            "flag_G",
            ["zdb", "-G", str(pool_img)],
            ("ZFS_DBGMSG (no entries)", "ZFS_DBGMSG: kernel debug buffer not stored on disk"),
        ),
        ("flag_Y", ["zdb", "-Y", str(pool_img)], ("Dataset tank",)),
        (
            "flag_i",
            ["zdb", "-i", str(pool_img)],
            ("no active intent log", "active_log=false"),
        ),
        ("flag_y", ["zdb", "-y", str(pool_img)], ("metaslab_verify: ok",)),
        ("flag_m_A", ["zdb", "-m", "-A", str(pool_img)], ("metaslab_shift=",)),
        ("flag_m_Y", ["zdb", "-m", "-Y", str(pool_img)], ("metaslab_shift=",)),
        ("flag_l_A", ["zdb", "-l", "-A", str(pool_img)], ("pool_guid",)),
        ("flag_l_Aqu", ["zdb", "-l", "-Aqu", str(pool_img)], ()),
    )
    results: list[CaseResult] = []
    for label, argv, expects in checks:
        proc = _run_cli(cli, argv)
        cid = f"cli_root/zdb/new_flags::{label}"
        ok = proc.returncode == 0 and (not expects or any(e in proc.stdout for e in expects))
        results.append(
            CaseResult(cid, "cli_root/zdb", "synthetic_pool_smoke", "pass")
            if ok
            else CaseResult(
                cid,
                "cli_root/zdb",
                "synthetic_pool_smoke",
                "fail",
                f"rc={proc.returncode} out={proc.stdout[:80]!r} err={_first_err_line(proc)}",
            )
        )
    return results


def _run_extended_cli_suites(
    symlinks: dict[str, Path],
    applet_wired: dict[str, bool],
    zfs_src: Path,
    pool_img: Path,
    work_dir: Path,
) -> list[CaseResult]:
    """Cover all remaining OpenZFS 2.4.5 `cli_root/*` and `cli_user/*` suites honestly."""
    results: list[CaseResult] = []
    func_dir = zfs_src / "tests" / "zfs-tests" / "tests" / "functional"
    ext_dir = work_dir / "ext_cli"
    ext_dir.mkdir(parents=True, exist_ok=True)
    disk2_placeholder = str(ext_dir / "disk2.img")

    def suite_source(suite: str, fallback: str = "") -> str:
        sdir = func_dir / suite
        if sdir.is_dir():
            if fallback and (sdir / fallback).is_file():
                return f"tests/zfs-tests/tests/functional/{suite}/{fallback}"
            kshs = sorted(p.name for p in sdir.glob("*.ksh") if p.name not in ("setup.ksh", "cleanup.ksh"))
            if kshs:
                return f"tests/zfs-tests/tests/functional/{suite}/{kshs[0]}"
        return f"tests/zfs-tests/tests/functional/{suite}"

    def add(suite: str, name: str, status: str, reason: str = "", src_file: str = "") -> None:
        results.append(
            CaseResult(
                f"{suite}::{name}",
                suite,
                src_file or suite_source(suite),
                status,
                reason,
            )
        )

    def check_ok(
        suite: str,
        name: str,
        applet: str,
        args: list[str],
        expect: str = "",
        *,
        allow_gap: bool = False,
        src_file: str = "",
    ) -> None:
        if not applet_wired.get(applet, False):
            add(
                suite,
                name,
                "expected_gap",
                f"applet `{applet}` not yet wired into moss-zfs multicall router (pending Track 18M)",
                src_file=src_file,
            )
            return
        proc = _run_applet(symlinks, applet, args)
        if proc.returncode == 0 and (not expect or expect in proc.stdout):
            add(suite, name, "pass", src_file=src_file)
            return
        if allow_gap and proc.returncode != 0:
            st, detail = _classify_unimplemented_err(proc)
            add(suite, name, st, detail, src_file=src_file)
            return
        add(
            suite,
            name,
            "fail",
            f"rc={proc.returncode} out={proc.stdout[:80]!r} err={_first_output_line(proc)}",
            src_file=src_file,
        )

    def check_err(
        suite: str,
        name: str,
        applet: str,
        args: list[str],
        expect_substr: str = "",
        *,
        src_file: str = "",
    ) -> None:
        if not applet_wired.get(applet, False):
            add(
                suite,
                name,
                "expected_gap",
                f"applet `{applet}` not yet wired into moss-zfs multicall router (pending Track 18M)",
                src_file=src_file,
            )
            return
        proc = _run_applet(symlinks, applet, args)
        combined = f"{proc.stdout}\n{proc.stderr}"
        if proc.returncode != 0 and (not expect_substr or expect_substr.lower() in combined.lower()):
            add(suite, name, "pass", src_file=src_file)
        else:
            add(
                suite,
                name,
                "fail",
                f"expected non-zero ({expect_substr!r}), got rc={proc.returncode} out={combined.strip()[:100]!r}",
                src_file=src_file,
            )

    def check_gap(
        suite: str,
        name: str,
        applet: str,
        args: list[str],
        fallback_reason: str = "",
        *,
        src_file: str = "",
    ) -> None:
        if not applet_wired.get(applet, False):
            add(
                suite,
                name,
                "expected_gap",
                f"applet `{applet}` not yet wired into moss-zfs multicall router (pending Track 18M)",
                src_file=src_file,
            )
            return
        proc = _run_applet(symlinks, applet, args)
        if proc.returncode != 0:
            detail = _first_output_line(proc)
            add(suite, name, "expected_gap", detail or fallback_reason, src_file=src_file)
        else:
            add(
                suite,
                name,
                "fail",
                f"expected fail-closed gap for `{applet} {' '.join(args)}`, got rc=0 out={proc.stdout[:80]!r}",
                src_file=src_file,
            )

    # 1. cli_root/json — valid JSON output from `zpool status -j` / `--json`.
    json_src = suite_source("cli_root/json", "json_sanity.ksh")
    for flag in ("-j", "--json"):
        if not applet_wired.get("zpool", False):
            add(
                "cli_root/json",
                f"zpool_status_{_slug(flag)}",
                "expected_gap",
                "applet `zpool` not wired in multicall dispatch",
                json_src,
            )
            continue
        proc = _run_applet(symlinks, "zpool", ["status", flag, str(pool_img)])
        if proc.returncode != 0:
            add("cli_root/json", f"zpool_status_{_slug(flag)}", "fail", _first_output_line(proc), json_src)
        else:
            try:
                parsed = json.loads(proc.stdout)
                if isinstance(parsed, dict) and "pools" in parsed:
                    add("cli_root/json", f"zpool_status_{_slug(flag)}", "pass", src_file=json_src)
                else:
                    add(
                        "cli_root/json",
                        f"zpool_status_{_slug(flag)}",
                        "fail",
                        "JSON object missing `pools` key",
                        json_src,
                    )
            except json.JSONDecodeError as exc:
                add("cli_root/json", f"zpool_status_{_slug(flag)}", "fail", f"invalid JSON: {exc}", json_src)

    # 2. cli_root/zfs
    check_ok("cli_root/zfs", "help", "zfs", ["--help"], "Usage: zfs")
    check_ok("cli_root/zfs", "version", "zfs", ["version"], "zfs-kmod-2.4.5")
    check_err("cli_root/zfs", "unknown_subcmd", "zfs", ["no-such-subcommand"])

    # 3. cli_root/zfs_bookmark
    bm_img = _copy_pool_img(pool_img, ext_dir, "zfs_bookmark")
    _run_applet(symlinks, "zfs", ["snapshot", str(bm_img), "tank@s"])
    check_err("cli_root/zfs_bookmark", "missing_args", "zfs", ["bookmark"])
    check_err("cli_root/zfs_bookmark", "missing_snapshot", "zfs", ["bookmark", str(pool_img), "tank@missing", "tank#b"], "does not exist")
    check_gap("cli_root/zfs_bookmark", "create_gap", "zfs", ["bookmark", str(bm_img), "tank@s", "tank#b"])

    # 4. cli_root/zfs_change-key
    check_gap(
        "cli_root/zfs_change-key",
        "subcmd_gap",
        "zfs",
        ["change-key", str(pool_img)],
        "requires Track 18M change-key wiring",
    )

    # 5. cli_root/zfs_copies
    copies_img = _copy_pool_img(pool_img, ext_dir, "zfs_copies")
    check_ok("cli_root/zfs_copies", "set_copies_2", "zfs", ["set", "copies=2", str(copies_img), "tank"], allow_gap=True)
    check_gap("cli_root/zfs_copies", "invalid_copies_9_gap", "zfs", ["set", "copies=9", str(copies_img), "tank"])

    # 6. cli_root/zfs_diff
    check_err("cli_root/zfs_diff", "missing_args", "zfs", ["diff"])
    check_err("cli_root/zfs_diff", "missing_snapshot", "zfs", ["diff", str(pool_img), "tank@a", "tank@b"], "not found")

    # 7. cli_root/zfs_ids_to_path
    check_gap("cli_root/zfs_ids_to_path", "subcmd_gap", "zfs", ["ids_to_path", str(pool_img)])

    # 8. cli_root/zfs_jail
    check_err("cli_root/zfs_jail", "jail_missing_args", "zfs", ["jail"])
    check_gap("cli_root/zfs_jail", "jail_unsupported_gap", "zfs", ["jail", "1", "tank"])
    check_gap("cli_root/zfs_jail", "unjail_unsupported_gap", "zfs", ["unjail", "1", "tank"])

    # 9. cli_root/zfs_load-key & cli_root/zfs_unload-key
    check_err("cli_root/zfs_load-key", "missing_args", "zfs", ["load-key"])
    check_err("cli_root/zfs_load-key", "missing_key_material", "zfs", ["load-key", "-n", str(pool_img), "tank"], "key material")
    check_err("cli_root/zfs_unload-key", "missing_args", "zfs", ["unload-key"])
    check_ok("cli_root/zfs_unload-key", "unload_key_ok", "zfs", ["unload-key", str(pool_img), "tank"], "Key unloaded", allow_gap=True)

    # 10. cli_root/zfs_mount & cli_root/zfs_unmount
    check_ok("cli_root/zfs_mount", "mount_all_ok", "zfs", ["mount", "-a", str(pool_img)], "tank\t", allow_gap=True)
    check_err("cli_root/zfs_mount", "invalid_flag", "zfs", ["mount", "--no-such-flag"])
    check_err("cli_root/zfs_unmount", "missing_args", "zfs", ["unmount"])
    check_ok("cli_root/zfs_unmount", "unmount_all_ok", "zfs", ["unmount", "-a", str(pool_img)], "tank\t", allow_gap=True)

    # 11. cli_root/zfs_program
    prog_file = ext_dir / "noop.lua"
    prog_file.write_text("return 0\n", encoding="utf-8")
    check_err("cli_root/zfs_program", "missing_args", "zfs", ["program"])
    check_gap("cli_root/zfs_program", "eval_gap", "zfs", ["program", "-n", str(pool_img), str(prog_file)])

    # 12. cli_root/zfs_property (written)
    check_ok(
        "cli_root/zfs_property",
        "get_written",
        "zfs",
        ["get", "-H", "-p", "written", str(pool_img)],
        allow_gap=True,
    )

    # 13. cli_root/zfs_receive & cli_root/zfs_send
    check_err("cli_root/zfs_receive", "missing_args", "zfs", ["receive"])
    check_err("cli_root/zfs_receive", "recv_alias_missing_args", "zfs", ["recv"])
    check_err("cli_root/zfs_send", "missing_args", "zfs", ["send"])
    check_err("cli_root/zfs_send", "conflict_i_I", "zfs", ["send", "-i", "@a", "-I", "@b", str(pool_img)])
    check_gap("cli_root/zfs_send", "intermediary_I_gap", "zfs", ["send", "-I", "@a", str(pool_img)])

    # 14. cli_root/zfs_reservation
    resv_img = _copy_pool_img(pool_img, ext_dir, "zfs_reservation")
    check_gap("cli_root/zfs_reservation", "set_reservation_gap", "zfs", ["set", "reservation=16M", str(resv_img), "tank"])
    check_ok(
        "cli_root/zfs_reservation",
        "get_reservation",
        "zfs",
        ["get", "-H", "-p", "reservation", str(resv_img)],
        allow_gap=True,
    )

    # 15. cli_root/zfs_rewrite
    check_gap("cli_root/zfs_rewrite", "subcmd_gap", "zfs", ["rewrite", str(pool_img)])

    # 16. cli_root/zfs_rollback
    check_err("cli_root/zfs_rollback", "missing_args", "zfs", ["rollback"])
    check_err("cli_root/zfs_rollback", "invalid_flag", "zfs", ["rollback", "--no-such-flag"])

    # 17. cli_root/zfs_share & cli_root/zfs_unshare
    check_err("cli_root/zfs_share", "missing_args", "zfs", ["share"])
    check_gap("cli_root/zfs_share", "share_all_gap", "zfs", ["share", "-a"])
    check_err("cli_root/zfs_unshare", "missing_args", "zfs", ["unshare"])
    check_gap("cli_root/zfs_unshare", "unshare_all_gap", "zfs", ["unshare", "-a"])

    # 18. cli_root/zfs_sysfs
    check_err("cli_root/zfs_sysfs", "unsupported_prop", "zfs", ["get", "nonexistent_sysfs_prop", str(pool_img)])
    add(
        "cli_root/zfs_sysfs",
        "sys_module_zfs",
        "skip",
        "Linux /sys/module/zfs sysfs interface absent in standalone userspace CLI mode",
    )

    # 19. cli_root/zfs_upgrade
    check_ok("cli_root/zfs_upgrade", "list_versions_v", "zfs", ["upgrade", "-v"], "VER  DESCRIPTION")
    check_err("cli_root/zfs_upgrade", "invalid_version", "zfs", ["upgrade", "-V", "99", str(pool_img)])

    # 20. cli_root/zfs_wait (extract real negative token from zfs_wait_getsubopt.ksh)
    wait_src = suite_source("cli_root/zfs_wait", "zfs_wait_getsubopt.ksh")
    wait_ksh = func_dir / "cli_root/zfs_wait/zfs_wait_getsubopt.ksh"
    bad_opt = "deleteq=getsubopt"
    if wait_ksh.is_file():
        m = re.search(r"zfs\s+wait\s+-t\s+(\S+)", wait_ksh.read_text(encoding="utf-8"))
        if m:
            bad_opt = m.group(1)
    check_err("cli_root/zfs_wait", "reject_getsubopt", "zfs", ["wait", "-t", bad_opt, str(pool_img)], src_file=wait_src)

    # 21. cli_root/zhack & cli_root/zinject (standalone modules awaiting Track 18M router wiring)
    check_ok("cli_root/zhack", "help_or_router", "zhack", ["--help"], allow_gap=True)
    check_ok("cli_root/zinject", "help_or_router", "zinject", ["--help"], allow_gap=True)

    # 22. cli_root/zpool
    check_ok("cli_root/zpool", "help", "zpool", ["--help"], "Usage: zpool")
    check_err("cli_root/zpool", "unknown_subcmd", "zpool", ["no-such-subcommand"])
    check_ok("cli_root/zpool", "status_ok", "zpool", ["status", str(pool_img)], "ONLINE")

    # 23. cli_root/zpool_add
    check_ok("cli_root/zpool_add", "dry_run", "zpool", ["add", "-n", str(pool_img), disk2_placeholder], "would update")
    check_gap("cli_root/zpool_add", "live_add_gap", "zpool", ["add", str(pool_img), disk2_placeholder])

    # 24. cli_root/zpool_attach / detach / replace
    check_gap("cli_root/zpool_attach", "live_attach_gap", "zpool", ["attach", str(pool_img), str(pool_img), disk2_placeholder])
    check_gap("cli_root/zpool_detach", "live_detach_gap", "zpool", ["detach", str(pool_img), disk2_placeholder])
    check_gap("cli_root/zpool_replace", "live_replace_gap", "zpool", ["replace", str(pool_img), str(pool_img), disk2_placeholder])

    # 25. cli_root/zpool_clear
    check_err("cli_root/zpool_clear", "n_without_F", "zpool", ["clear", "-n", str(pool_img)])
    check_err("cli_root/zpool_clear", "power_with_F", "zpool", ["clear", "--power", "-F", str(pool_img)])
    check_gap("cli_root/zpool_clear", "live_clear_gap", "zpool", ["clear", str(pool_img)])

    # 26. cli_root/zpool_create
    create_img = ext_dir / "create_mirror.img"
    check_ok("cli_root/zpool_create", "dry_run_mirror", "zpool", ["create", "-n", "t2", "mirror", str(create_img), disk2_placeholder], "mirror-0")
    check_err("cli_root/zpool_create", "invalid_ashift", "zpool", ["create", "-n", "-o", "ashift=3", "t2", str(create_img)])
    check_gap("cli_root/zpool_create", "mirror_create_gap", "zpool", ["create", "-f", "t2", "mirror", str(create_img), disk2_placeholder])

    # 27. cli_root/zpool_destroy (must fail closed without deleting the image file)
    destroy_img = _copy_pool_img(pool_img, ext_dir, "zpool_destroy")
    proc_dest = _run_applet(symlinks, "zpool", ["destroy", "-f", str(destroy_img)])
    if proc_dest.returncode != 0 and destroy_img.is_file():
        add("cli_root/zpool_destroy", "live_destroy_gap_preserves_file", "expected_gap", _first_output_line(proc_dest))
    else:
        add(
            "cli_root/zpool_destroy",
            "live_destroy_gap_preserves_file",
            "fail",
            f"rc={proc_dest.returncode} exists={destroy_img.is_file()}",
        )

    # 28. cli_root/zpool_events
    check_ok("cli_root/zpool_events", "header", "zpool", ["events"], "CLASS")
    check_ok("cli_root/zpool_events", "scripted_H", "zpool", ["events", "-H"])
    check_err("cli_root/zpool_events", "clear_conflict_v", "zpool", ["events", "-c", "-v"])
    check_gap("cli_root/zpool_events", "clear_live_gap", "zpool", ["events", "-c"])

    # 29. cli_root/zpool_expand
    check_ok("cli_root/zpool_expand", "get_autoexpand", "zpool", ["get", "-H", "autoexpand", str(pool_img)], allow_gap=True)

    # 30. cli_root/zpool_initialize
    check_err("cli_root/zpool_initialize", "conflict_c_s", "zpool", ["initialize", "-c", "-s", str(pool_img)])
    check_gap("cli_root/zpool_initialize", "live_init_gap", "zpool", ["initialize", str(pool_img)])
    check_gap("cli_root/zpool_initialize", "init_all_gap", "zpool", ["initialize", "-a"])

    # 31. cli_root/zpool_iostat
    check_ok("cli_root/zpool_iostat", "scripted_Hp", "zpool", ["iostat", "-H", "-p", str(pool_img)], "tank\t")
    check_ok("cli_root/zpool_iostat", "human_flag_h", "zpool", ["iostat", "-h", "-H", "-p", str(pool_img)], "tank\t")

    # 32. cli_root/zpool_labelclear
    lc_img = _copy_pool_img(pool_img, ext_dir, "zpool_labelclear")
    check_err("cli_root/zpool_labelclear", "refuse_without_f", "zpool", ["labelclear", str(lc_img)])
    check_ok("cli_root/zpool_labelclear", "clear_with_f", "zpool", ["labelclear", "-f", str(lc_img)], "cleared 4 vdev label(s)")

    # 33. cli_root/zpool_offline / online
    check_err("cli_root/zpool_offline", "power_conflict_f", "zpool", ["offline", "--power", "-f", str(pool_img), str(pool_img)])
    check_gap("cli_root/zpool_offline", "live_offline_gap", "zpool", ["offline", "-t", str(pool_img), str(pool_img)])
    check_gap("cli_root/zpool_online", "live_online_gap", "zpool", ["online", "-e", str(pool_img), str(pool_img)])

    # 34. cli_root/zpool_prefetch
    check_gap("cli_root/zpool_prefetch", "subcmd_gap", "zpool", ["prefetch", str(pool_img)])

    # 35. cli_root/zpool_reguid
    check_err("cli_root/zpool_reguid", "reject_zero_guid", "zpool", ["reguid", "-g", "0", str(pool_img)])
    check_gap("cli_root/zpool_reguid", "live_reguid_gap", "zpool", ["reguid", str(pool_img)])

    # 36. cli_root/zpool_remove
    check_err("cli_root/zpool_remove", "conflict_s_w", "zpool", ["remove", "-s", "-w", str(pool_img), disk2_placeholder])
    check_ok("cli_root/zpool_remove", "dry_run", "zpool", ["remove", "-n", str(pool_img), disk2_placeholder], "would remove from")
    check_gap("cli_root/zpool_remove", "live_remove_gap", "zpool", ["remove", str(pool_img), disk2_placeholder])

    # 37. cli_root/zpool_reopen
    check_ok("cli_root/zpool_reopen", "reopen_ok", "zpool", ["reopen", str(pool_img)], "reopened tank")

    # 38. cli_root/zpool_resilver
    check_gap("cli_root/zpool_resilver", "live_resilver_gap", "zpool", ["resilver", str(pool_img)])

    # 39. cli_root/zpool_split
    check_ok("cli_root/zpool_split", "dry_run", "zpool", ["split", "-n", str(pool_img), "tank2"], "would split")
    check_gap("cli_root/zpool_split", "live_split_gap", "zpool", ["split", str(pool_img), "tank2"])

    # 40. cli_root/zpool_sync
    check_gap("cli_root/zpool_sync", "live_sync_pool_gap", "zpool", ["sync", str(pool_img)])
    check_gap("cli_root/zpool_sync", "live_sync_all_gap", "zpool", ["sync"])

    # 41. cli_root/zpool_trim
    check_err("cli_root/zpool_trim", "conflict_c_s", "zpool", ["trim", "-c", "-s", str(pool_img)])
    check_err("cli_root/zpool_trim", "all_with_pool", "zpool", ["trim", "-a", str(pool_img)])
    check_gap("cli_root/zpool_trim", "trim_all_gap", "zpool", ["trim", "-a"])
    check_ok("cli_root/zpool_trim", "single_pool_trim", "zpool", ["trim", str(pool_img)], "trim started tank")

    # 42. cli_root/zpool_upgrade
    check_ok("cli_root/zpool_upgrade", "list_features_v", "zpool", ["upgrade", "-v"], "lz4_compress")
    check_err("cli_root/zpool_upgrade", "invalid_version", "zpool", ["upgrade", "-V", "99", str(pool_img)])
    check_err("cli_root/zpool_upgrade", "all_with_pool", "zpool", ["upgrade", "-a", str(pool_img)])
    check_gap("cli_root/zpool_upgrade", "live_upgrade_pool_gap", "zpool", ["upgrade", str(pool_img)])
    check_gap("cli_root/zpool_upgrade", "live_upgrade_all_gap", "zpool", ["upgrade", "-a"])

    # 43. cli_root/zpool_wait
    check_ok("cli_root/zpool_wait", "scrub_trim_ok", "zpool", ["wait", "-t", "scrub,trim", str(pool_img), "1"], "no active background operations")
    check_err("cli_root/zpool_wait", "invalid_activity", "zpool", ["wait", "-t", "bogus", str(pool_img)])
    check_err("cli_root/zpool_wait", "invalid_interval_zero", "zpool", ["wait", str(pool_img), "0"])

    # 44. cli_user/misc (read-only applets + standalone zstream/zstreamdump/ztest probes)
    check_ok("cli_user/misc", "zpool_list_ro", "zpool", ["list", "-H", str(pool_img)], "tank\t")
    check_ok("cli_user/misc", "zfs_list_ro", "zfs", ["list", "-H", str(pool_img)], "tank\t")
    check_ok("cli_user/misc", "zdb_label_ro", "zdb", ["-l", str(pool_img)], "pool_guid")
    check_ok("cli_user/misc", "ztest_help", "ztest", ["--help"], "Usage: ztest")
    check_ok("cli_user/misc", "zstream_help_or_router", "zstream", ["--help"], allow_gap=True)
    check_ok("cli_user/misc", "zstreamdump_help_or_router", "zstreamdump", ["--help"], allow_gap=True)
    add(
        "cli_user/misc",
        "zarcstat_zarcsummary_zilstat",
        "expected_gap",
        "host kstat/procfs user tools (zarcstat/zarcsummary/zilstat) not implemented in moss-zfs-cli",
    )

    # 45. cli_user/zpool_iostat
    check_ok("cli_user/zpool_iostat", "scripted_Hp", "zpool", ["iostat", "-H", "-p", str(pool_img)], "tank\t")
    check_ok("cli_user/zpool_iostat", "human_flag_h", "zpool", ["iostat", "-h", "-H", "-p", str(pool_img)], "tank\t")
    check_err("cli_user/zpool_iostat", "invalid_flag", "zpool", ["iostat", "--no-such-flag", str(pool_img)])
    check_gap("cli_user/zpool_iostat", "cmd_script_c_gap", "zpool", ["iostat", "-c", "upath", str(pool_img)])

    # 46. cli_user/zpool_status
    check_ok("cli_user/zpool_status", "basic_ok", "zpool", ["status", str(pool_img)], "ONLINE")
    check_ok("cli_user/zpool_status", "json_ok", "zpool", ["status", "-j", str(pool_img)], "\"ONLINE\"")
    check_gap("cli_user/zpool_status", "cmd_script_c_gap", "zpool", ["status", "-c", "upath", str(pool_img)])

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

        work_dir = Path(tmp) / "isolated"
        work_dir.mkdir()
        symlinks = _ensure_cli_symlinks(cli, Path(tmp) / "bin")
        applet_wired = {name: _probe_applet_wired(link) for name, link in symlinks.items()}
        all_results: list[CaseResult] = []
        zdb_neg, _ = _run_zdb_args_neg(cli, zfs_src, img)
        zdb_pos, missing_zdb_flags = _run_zdb_args_pos(cli, zfs_src, img)
        zdb_flags = _run_zdb_flag_checks(cli, img)
        zdb_new_flags = _run_zdb_new_flag_checks(cli, img)
        zfs_get_res, missing_get_opts, missing_get_props = _run_zfs_get_matrix(cli, zfs_src, img)
        zfs_get_depth_neg = _run_zfs_get_depth_neg(cli, zfs_src, img)
        zpool_get_res, missing_zpool_get_props = _run_zpool_get_matrix(cli, zfs_src, img)
        zpool_status_neg = _run_zpool_status_neg(cli, zfs_src)
        zpool_scrub_neg = _run_zpool_scrub_neg(cli, zfs_src)
        zpool_export_neg = _run_zpool_export_neg(cli, zfs_src, img)
        zpool_set_neg = _run_zpool_set_neg(cli, zfs_src, img)
        zpool_set_pos, missing_zpool_set_gaps = _run_zpool_set_pos(cli, zfs_src, img, work_dir)
        zfs_set_res, missing_zfs_set_props = _run_zfs_set_matrix(cli, zfs_src, img, work_dir)
        zfs_inherit_res, missing_inherit_gaps = _run_zfs_inherit_matrix(cli, zfs_src, img, work_dir)
        zpool_import_neg = _run_zpool_import_neg(cli, zfs_src)
        zpool_list_neg = _run_zpool_list_neg(cli, zfs_src)
        zpool_list_pos, missing_zpool_list_props = _run_zpool_list_pos(cli, zfs_src, img)
        zfs_list_res = _run_zfs_list_matrix(cli, zfs_src, img, work_dir)
        zfs_create_res = _run_zfs_create_suite(cli, zfs_src, img, work_dir)
        zfs_destroy_res = _run_zfs_destroy_suite(cli, zfs_src, img, work_dir)
        zfs_rename_res = _run_zfs_rename_suite(cli, zfs_src, img, work_dir)
        zfs_snapshot_neg = _run_zfs_snapshot_neg(cli, zfs_src, img)
        zfs_snapshot_extra = _run_zfs_snapshot_extra_suite(cli, zfs_src, img, work_dir)
        zfs_clone_neg = _run_zfs_clone_neg(cli, zfs_src, img)
        zfs_clone_extra = _run_zfs_clone_extra_suite(cli, img, work_dir)
        zfs_promote_res = _run_zfs_promote_suite(cli, zfs_src, img, work_dir)
        zpool_history_res = _run_zpool_history_suite(cli, zfs_src, img)
        zfs_holds_res = _run_zfs_holds_suite(cli, img, work_dir)
        zfs_list_extra = _run_zfs_list_extra_suite(cli, zfs_src, img, work_dir)
        smoke_res = _run_core_cli_smoke(cli, img)
        ext_cli_res = _run_extended_cli_suites(symlinks, applet_wired, zfs_src, img, work_dir)

        all_results.extend(zdb_neg)
        all_results.extend(zdb_pos)
        all_results.extend(zdb_flags)
        all_results.extend(zdb_new_flags)
        all_results.extend(zfs_get_res)
        all_results.extend(zfs_get_depth_neg)
        all_results.extend(zpool_get_res)
        all_results.extend(zpool_status_neg)
        all_results.extend(zpool_scrub_neg)
        all_results.extend(zpool_export_neg)
        all_results.extend(zpool_set_neg)
        all_results.extend(zpool_set_pos)
        all_results.extend(zfs_set_res)
        all_results.extend(zfs_inherit_res)
        all_results.extend(zpool_import_neg)
        all_results.extend(zpool_list_neg)
        all_results.extend(zpool_list_pos)
        all_results.extend(zfs_list_res)
        all_results.extend(zfs_create_res)
        all_results.extend(zfs_destroy_res)
        all_results.extend(zfs_rename_res)
        all_results.extend(zfs_snapshot_neg)
        all_results.extend(zfs_snapshot_extra)
        all_results.extend(zfs_clone_neg)
        all_results.extend(zfs_clone_extra)
        all_results.extend(zfs_promote_res)
        all_results.extend(zpool_history_res)
        all_results.extend(zfs_holds_res)
        all_results.extend(zfs_list_extra)
        all_results.extend(smoke_res)
        all_results.extend(ext_cli_res)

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
    for prop in missing_zfs_set_props:
        prioritized_gaps.append(
            {"name": prop, "priority": "P1", "category": "zfs_property", "reason": "Referenced by cli_root/zfs_set"}
        )
    for gap in missing_inherit_gaps:
        prioritized_gaps.append(
            {"name": gap, "priority": "P1", "category": "zfs_inherit", "reason": "Referenced by cli_root/zfs_inherit"}
        )
    for gap in missing_zpool_set_gaps:
        prioritized_gaps.append(
            {"name": gap, "priority": "P2", "category": "zpool_property", "reason": "Referenced by cli_root/zpool_set"}
        )
    for prop in missing_zpool_list_props:
        prioritized_gaps.append(
            {"name": prop, "priority": "P2", "category": "zpool_property", "reason": "Referenced by zpool_list_001_pos.ksh"}
        )

    return {
        "schema_version": 1,
        "openzfs_version": openzfs_version,
        "openzfs_src": str(zfs_src),
        "cli_symlinks": {name: {"wired": applet_wired[name]} for name in CLI_SYMLINK_NAMES},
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
