#!/usr/bin/env python3
"""Guest-side unmodified OpenZFS ZTS `.ksh` executor (`DAB-489`).

Runs inside a Firecracker or QEMU guest microVM (or directly via
`curie-zts-live run --backend local` for offline harness validation). Executes
unmodified `.ksh` test scripts from OpenZFS `tests/zfs-tests/tests/functional/`
with STF environment variables, per-suite `setup.ksh`/`cleanup.ksh`, per-script
timeouts, and emits a single-line `CURIE_ZTS_LIVE_JSON={...}` report.

STF exit-code mapping (never treats skipped/untested/unsupported as pass):
  0 -> pass    (STF_PASS)
  4 -> skip    (STF_UNTESTED)
  5 -> skip    (STF_UNSUPPORTED)
  1 -> fail    (STF_FAIL)
  2 -> fail    (STF_UNRESOLVED)
  3 -> fail    (STF_NOTINUSE)
  124 / TimeoutExpired -> timeout
  other -> fail
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any, Sequence

JSON_PREFIX = "CURIE_ZTS_LIVE_JSON="

STF_CODES: dict[int, tuple[str, str]] = {
    0: ("pass", "STF_PASS"),
    1: ("fail", "STF_FAIL"),
    2: ("fail", "STF_UNRESOLVED"),
    3: ("fail", "STF_NOTINUSE"),
    4: ("skip", "STF_UNTESTED"),
    5: ("skip", "STF_UNSUPPORTED"),
    6: ("fail", "STF_WARNING"),
    7: ("fail", "STF_TIMED_OUT"),
    8: ("fail", "STF_OTHER"),
    9: ("fail", "STF_FAIL"),
    124: ("timeout", "TIMEOUT"),
}


def map_stf_rc(rc: int) -> tuple[str, str]:
    """Map an OpenZFS STF shell exit code to `(status, stf_label)`."""
    if rc in STF_CODES:
        return STF_CODES[rc]
    if rc < 0:
        return "fail", f"SIGNAL_{-rc}"
    return "fail", f"EXIT_{rc}"


def _tail_lines(text: str, limit: int = 8) -> list[str]:
    if not text:
        return []
    return text.splitlines()[-limit:]


def build_stf_env(
    *,
    zfs_src: Path,
    suite: str,
    suite_dir: Path,
    testdir: Path,
    disks: Sequence[str],
    keep: str,
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    zts_root = zfs_src / "tests" / "zfs-tests"
    include_dir = zts_root / "include"
    env.update(
        {
            "DISKS": " ".join(disks),
            "KEEP": keep,
            "TESTDIR": str(testdir),
            "TESTPOOL": env.get("TESTPOOL", "testpool"),
            "TESTFS": env.get("TESTFS", "testfs"),
            "TESTVOL": env.get("TESTVOL", "testvol"),
            "TESTSNAP": env.get("TESTSNAP", "testsnap"),
            "STF_SUITE": str(zts_root),
            "STF_SUITE_NAME": suite,
            "STF_SUITE_DIR": str(suite_dir),
            "STF_TOOLS": str(include_dir),
            "ZFS_TESTS": str(zts_root),
            "__ZFS_POOL_EXCLUDE": env.get("__ZFS_POOL_EXCLUDE", ""),
        }
    )
    if include_dir.is_dir():
        cur_path = env.get("PATH", "")
        env["PATH"] = f"{include_dir}:{cur_path}" if cur_path else str(include_dir)
    return env


def run_ksh_script(
    ksh_bin: str,
    script_path: Path,
    *,
    env: dict[str, str],
    cwd: Path,
    timeout: float,
) -> dict[str, Any]:
    start = time.monotonic()
    try:
        proc = subprocess.run(
            [ksh_bin, str(script_path)],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        status, label = map_stf_rc(proc.returncode)
        return {
            "rc": proc.returncode,
            "status": status,
            "stf": label,
            "duration_ms": int((time.monotonic() - start) * 1000),
            "stdout_tail": _tail_lines(proc.stdout),
            "stderr_tail": _tail_lines(proc.stderr),
        }
    except subprocess.TimeoutExpired as exc:
        return {
            "rc": 124,
            "status": "timeout",
            "stf": "TIMEOUT",
            "duration_ms": int((time.monotonic() - start) * 1000),
            "stdout_tail": _tail_lines(exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")),
            "stderr_tail": _tail_lines(exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")),
        }
    except OSError as exc:
        return {
            "rc": 127,
            "status": "fail",
            "stf": f"EXEC_ERROR:{type(exc).__name__}",
            "duration_ms": int((time.monotonic() - start) * 1000),
            "stdout_tail": [],
            "stderr_tail": [str(exc)],
        }


def execute_manifest(
    manifest: dict[str, Any],
    *,
    zfs_src: Path,
    ksh_bin: str,
    disks: Sequence[str],
    timeout: float,
    keep: str = "no",
) -> dict[str, Any]:
    """Execute every suite/script entry in `manifest` with setup/cleanup."""
    func_dir = zfs_src / "tests" / "zfs-tests" / "tests" / "functional"
    results: list[dict[str, Any]] = []
    suite_lifecycle: dict[str, dict[str, Any]] = {}

    for suite_entry in manifest.get("suites") or []:
        suite = str(suite_entry["suite"])
        scripts = list(suite_entry.get("scripts") or [])
        if not scripts:
            continue
        suite_dir = func_dir / suite
        if not suite_dir.is_dir():
            for rel in scripts:
                results.append(
                    {
                        "id": f"{suite}:{Path(rel).name}",
                        "suite": suite,
                        "script": rel,
                        "status": "fail",
                        "stf": "MISSING_SUITE_DIR",
                        "rc": 1,
                        "duration_ms": 0,
                        "reason": f"suite directory missing: {suite_dir}",
                    }
                )
            continue

        with tempfile.TemporaryDirectory(prefix="curie-zts-testdir.") as td:
            env = build_stf_env(
                zfs_src=zfs_src,
                suite=suite,
                suite_dir=suite_dir,
                testdir=Path(td),
                disks=disks,
                keep=keep,
            )
            setup_script = suite_dir / "setup.ksh"
            cleanup_script = suite_dir / "cleanup.ksh"
            setup_res: dict[str, Any] | None = None
            setup_ok = True
            if setup_script.is_file():
                setup_res = run_ksh_script(ksh_bin, setup_script, env=env, cwd=suite_dir, timeout=timeout)
                setup_ok = setup_res["status"] == "pass"

            try:
                for rel in scripts:
                    script_path = func_dir / rel
                    script_id = f"{suite}:{Path(rel).name}"
                    if not setup_ok:
                        reason = f"suite setup.ksh returned {setup_res['stf'] if setup_res else 'error'}"
                        results.append(
                            {
                                "id": script_id,
                                "suite": suite,
                                "script": rel,
                                "status": "blocked" if (setup_res and setup_res["status"] == "skip") else "fail",
                                "stf": setup_res["stf"] if setup_res else "SETUP_FAIL",
                                "rc": setup_res["rc"] if setup_res else 1,
                                "duration_ms": 0,
                                "reason": reason,
                            }
                        )
                        continue
                    if not script_path.is_file():
                        results.append(
                            {
                                "id": script_id,
                                "suite": suite,
                                "script": rel,
                                "status": "fail",
                                "stf": "MISSING_SCRIPT",
                                "rc": 1,
                                "duration_ms": 0,
                                "reason": f"script missing: {script_path}",
                            }
                        )
                        continue
                    run_res = run_ksh_script(ksh_bin, script_path, env=env, cwd=suite_dir, timeout=timeout)
                    results.append(
                        {
                            "id": script_id,
                            "suite": suite,
                            "script": rel,
                            "status": run_res["status"],
                            "stf": run_res["stf"],
                            "rc": run_res["rc"],
                            "duration_ms": run_res["duration_ms"],
                            "reason": "" if run_res["status"] == "pass" else run_res["stf"],
                            "stdout_tail": run_res["stdout_tail"],
                            "stderr_tail": run_res["stderr_tail"],
                        }
                    )
            finally:
                cleanup_res: dict[str, Any] | None = None
                if cleanup_script.is_file():
                    cleanup_res = run_ksh_script(ksh_bin, cleanup_script, env=env, cwd=suite_dir, timeout=timeout)
                suite_lifecycle[suite] = {
                    "setup": setup_res["status"] if setup_res else "absent",
                    "cleanup": cleanup_res["status"] if cleanup_res else "absent",
                }

    return {
        "schema": "curie-zts-live-guest/v1",
        "ksh_bin": ksh_bin,
        "disks": list(disks),
        "lifecycle": suite_lifecycle,
        "results": results,
    }


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="zts_live_guest", description=__doc__.splitlines()[0])
    ap.add_argument("--manifest", required=True, help="Path to suite/script execution manifest JSON")
    ap.add_argument("--zfs-src", default=os.environ.get("CURIE_OPENZFS_SRC"), help="OpenZFS source root")
    ap.add_argument("--ksh", default=os.environ.get("CURIE_ZTS_LIVE_KSH", "ksh"), help="ksh binary")
    ap.add_argument("--disks", default=os.environ.get("DISKS", ""), help="Space-separated DISKS for ZTS")
    ap.add_argument("--timeout", type=float, default=120.0, help="Per-script timeout in seconds")
    ap.add_argument("--keep", default="no", help="ZTS KEEP variable (default: no)")
    ap.add_argument("--out", default=None, help="Optional JSON output path")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.zfs_src:
        print("error: --zfs-src or CURIE_OPENZFS_SRC required", file=sys.stderr)
        return 1
    manifest = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
    disks = [d for d in args.disks.split() if d]
    payload = execute_manifest(
        manifest,
        zfs_src=Path(args.zfs_src),
        ksh_bin=args.ksh,
        disks=disks,
        timeout=args.timeout,
        keep=args.keep,
    )
    compact = json.dumps(payload, separators=(",", ":"))
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"{JSON_PREFIX}{compact}", flush=True)
    failed = sum(1 for r in payload["results"] if r["status"] in ("fail", "timeout"))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
