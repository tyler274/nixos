#!/usr/bin/env python3
"""Curie Browser & Electron Sandbox/Usability Oracle (`.#curie-browser-oracle`).

Tracks `DAB-273`, `DAB-268`, and `DAB-253`.

Modes:
  --host-probe            Run `browser_sandbox_probe` on the host and inspect
                          available Wayland/GPU/browser binaries.
  --linux-oracle          Boot the pinned Linux Firecracker guest and execute
                          the static `browser_sandbox_probe` battery.
  --kernel <moss.elf>     Boot Moss via `curie-firecracker` using the static
                          probe ext4 rootfs and compare against Linux/ratchet.
  --dry-run               Validate policy, matrix, and ratchet and emit the
                          execution plan as `browser-oracle.json` (exit 2).

Stage 2 enforces full sandboxing with zero `--no-sandbox` exemptions.
Skipped binaries/compositors/KVM are reported honestly and never count as pass.
"""

from __future__ import annotations

import argparse
import base64
from dataclasses import asdict, dataclass
import fcntl
import hashlib
import http.server
import json
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse
from urllib.request import urlopen

SCHEMA = "curie-browser-oracle/v1"
PROBE_SCHEMA = "curie-browser-probe/v1"
JSON_PREFIX = "CURIE_BROWSER_PROBE_JSON="
EXIT_PASS = 0
EXIT_FAIL = 1
EXIT_INCOMPLETE = 2

KVM_GET_API_VERSION = 0xAE00
KVM_API_VERSION = 12

FORBIDDEN_STAGE2_FLAGS = (
    "--no-sandbox",
    "--disable-seccomp-filter-sandbox",
    "--disable-setuid-sandbox",
    "--disable-namespace-sandbox",
)

SANDBOX_CASES: tuple[tuple[str, bool, bool], ...] = (
    # (name, stage1_mandatory, stage2_mandatory)
    ("ns_user_pid_net_ns", False, True),
    ("seccomp_bpf_tsync_sigsys_broker", True, True),
    ("pr_set_no_new_privs", True, True),
    ("landlock_monotonic_restrict", False, True),
    ("memfd_create_f_add_seals", True, True),
    ("mseal_immutable_mapping", False, True),
    ("unix_seqpacket_scm_rights", True, True),
    ("inotify_watch_events", True, True),
    ("wasm_sigsegv_guard_recovery", True, True),
    ("sqlite_file_persistence", True, True),
    ("zswap_memory_pressure_safety", False, True),
)

SANDBOX_CASE_NAMES = tuple(name for name, _, _ in SANDBOX_CASES)
STAGE1_MANDATORY = frozenset(name for name, s1, _ in SANDBOX_CASES if s1)
STAGE2_MANDATORY = frozenset(name for name, _, s2 in SANDBOX_CASES if s2)

BROWSERS = ("chromium", "firefox", "electron")
BROWSER_CHECKS = (
    "dom_css_non_blank",
    "js_jit_wasm_oob_trap",
    "webgl2_canvas2d_readback",
    "main_renderer_ipc",
    "clipboard_roundtrip",
    "synthetic_input",
    "clean_exit",
)

BROWSER_TEST_HTML = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>curie-browser-oracle</title>
<style>
  html, body { margin: 0; padding: 0; background: #102030; color: #f0f4f8; }
  #box { width: 128px; height: 128px; background: #22aa55; }
</style>
</head>
<body>
<div id="box">curie-oracle</div>
<canvas id="c2d" width="64" height="64"></canvas>
<script>
window.__curieState = { clicks: 0, keys: 0, ipc: null };
document.addEventListener("mousedown", () => { window.__curieState.clicks += 1; });
document.addEventListener("keydown", () => { window.__curieState.keys += 1; });

window.__curieRunChecks = async function() {
  const box = document.getElementById("box");
  const rect = box.getBoundingClientRect();
  const bg = getComputedStyle(box).backgroundColor;
  const domOk = rect.width >= 64 && rect.height >= 64 && bg !== "rgba(0, 0, 0, 0)";

  // JS JIT warm-up loop.
  let acc = 0;
  for (let i = 0; i < 200000; i++) { acc = (acc + (i * 3) ^ 0x55aa) | 0; }
  const jitOk = acc !== 0;

  // WebAssembly out-of-bounds trap recovery check.
  let wasmTrapOk = false;
  try {
    const wasmBytes = new Uint8Array([
      0x00,0x61,0x73,0x6d, 0x01,0x00,0x00,0x00,
      0x01,0x04,0x01,0x60,0x00,0x00,
      0x03,0x02,0x01,0x00,
      0x05,0x03,0x01,0x00,0x01,
      0x07,0x07,0x01,0x03,0x6f,0x6f,0x62,0x00,0x00,
      0x0a,0x0c,0x01,0x0a,0x00,0x41,0x80,0x80,0x08,0x28,0x02,0x00,0x1a,0x0b
    ]);
    const mod = await WebAssembly.instantiate(wasmBytes);
    try { mod.instance.exports.oob(); }
    catch (err) { wasmTrapOk = err instanceof WebAssembly.RuntimeError; }
  } catch (e) { wasmTrapOk = false; }

  // Canvas2D deterministic pixel readback (+ optional WebGL2 check).
  const c = document.getElementById("c2d");
  const ctx = c.getContext("2d");
  ctx.fillStyle = "rgb(34, 170, 85)";
  ctx.fillRect(0, 0, 64, 64);
  const px = ctx.getImageData(16, 16, 1, 1).data;
  const c2dOk = px[0] === 34 && px[1] === 170 && px[2] === 85 && px[3] === 255;

  let webgl2Ok = false;
  try {
    const gc = document.createElement("canvas");
    const gl = gc.getContext("webgl2");
    if (gl) {
      gl.clearColor(0.2, 0.6, 0.8, 1.0);
      gl.clear(gl.COLOR_BUFFER_BIT);
      const buf = new Uint8Array(4);
      gl.readPixels(0, 0, 1, 1, gl.RGBA, gl.UNSIGNED_BYTE, buf);
      webgl2Ok = buf[3] === 255 && buf[2] > buf[0];
    }
  } catch (e) { webgl2Ok = false; }

  // Main/Renderer or MessageChannel IPC roundtrip.
  let ipcOk = false;
  if (window.curieIPC && typeof window.curieIPC.ping === "function") {
    ipcOk = (await window.curieIPC.ping("curie-ping")) === "curie-pong:curie-ping";
  } else {
    ipcOk = await new Promise((resolve) => {
      const ch = new MessageChannel();
      const timer = setTimeout(() => resolve(false), 1000);
      ch.port1.onmessage = (ev) => {
        clearTimeout(timer);
        resolve(ev.data === "curie-pong:curie-ping");
      };
      ch.port2.onmessage = (ev) => { ch.port2.postMessage("curie-pong:" + ev.data); };
      ch.port1.postMessage("curie-ping");
    });
  }

  let clipOk = false;
  if (window.curieIPC && typeof window.curieIPC.clipboardRoundtrip === "function") {
    clipOk = await window.curieIPC.clipboardRoundtrip("curie-clip-token");
  } else if (navigator.clipboard && navigator.clipboard.writeText) {
    try {
      await navigator.clipboard.writeText("curie-clip-token");
      clipOk = (await navigator.clipboard.readText()) === "curie-clip-token";
    } catch (e) { clipOk = false; }
  }

  return {
    dom_css_non_blank: domOk,
    js_jit_wasm_oob_trap: jitOk && wasmTrapOk,
    webgl2_canvas2d_readback: c2dOk && webgl2Ok,
    canvas2d_ok: c2dOk,
    webgl2_ok: webgl2Ok,
    main_renderer_ipc: ipcOk,
    clipboard_roundtrip: clipOk,
    clicks: window.__curieState.clicks,
    keys: window.__curieState.keys
  };
};
</script>
</body>
</html>
"""

ELECTRON_MAIN_JS = """const { app, BrowserWindow, ipcMain, clipboard } = require("electron");
const path = require("path");

ipcMain.handle("curie:ping", (_event, payload) => `curie-pong:${payload}`);
ipcMain.handle("curie:clipboard", (_event, token) => {
  clipboard.writeText(token);
  return clipboard.readText() === token;
});

app.whenReady().then(() => {
  const win = new BrowserWindow({
    show: false,
    width: 640,
    height: 480,
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      preload: path.join(__dirname, "preload.js")
    }
  });
  win.loadFile(path.join(__dirname, "index.html"));
});

app.on("window-all-closed", () => app.quit());
"""

ELECTRON_PRELOAD_JS = """const { contextBridge, ipcRenderer } = require("electron");
contextBridge.exposeInMainWorld("curieIPC", {
  ping: (payload) => ipcRenderer.invoke("curie:ping", payload),
  clipboardRoundtrip: (token) => ipcRenderer.invoke("curie:clipboard", token)
});
"""


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: str  # "pass" | "fail" | "skip"
    detail: str = ""
    errno: int = 0
    signal: int = 0


def parse_probe_json(serial_text: str) -> dict[str, Any] | None:
    """Extract the last `CURIE_BROWSER_PROBE_JSON={...}` line from output."""
    cleaned = serial_text.replace("\r", "")
    matches = re.findall(r"^" + re.escape(JSON_PREFIX) + r"(\{.*\})$", cleaned, re.MULTILINE)
    if not matches:
        return None
    payload = json.loads(matches[-1])
    if not isinstance(payload, dict):
        raise ValueError("probe JSON payload must be an object")
    return payload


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


def detect_lavapipe_icd() -> str | None:
    candidates = (
        Path("/run/opengl-driver/share/vulkan/icd.d"),
        Path("/usr/share/vulkan/icd.d"),
    )
    for directory in candidates:
        if not directory.is_dir():
            continue
        for entry in sorted(directory.glob("*lvp*.json")):
            return str(entry)
    return None


def detect_swiftshader_icd() -> str | None:
    candidates = (
        Path("/run/opengl-driver/share/vulkan/icd.d"),
        Path("/usr/share/vulkan/icd.d"),
    )
    for directory in candidates:
        if not directory.is_dir():
            continue
        for entry in sorted(directory.glob("*swiftshader*.json")):
            return str(entry)
    return None


def probe_host_mitigations() -> dict[str, Any]:
    """Read-only host kernel mitigation & memory-pressure telemetry."""
    def _read_first(path: str) -> str | None:
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace").strip()
            return text.splitlines()[0] if text else None
        except OSError:
            return None

    cpu_flags: set[str] = set()
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("flags"):
                cpu_flags = set(line.split(":", 1)[-1].split())
                break
    except OSError:
        pass

    mem_avail_kb: int | None = None
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("MemAvailable:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    mem_avail_kb = int(parts[1])
                break
    except OSError:
        pass

    return {
        "telemetry_source": "host",
        "kptr_restrict": _read_first("/proc/sys/kernel/kptr_restrict"),
        "unprivileged_bpf_disabled": _read_first("/proc/sys/kernel/unprivileged_bpf_disabled"),
        "randomize_va_space": _read_first("/proc/sys/kernel/randomize_va_space"),
        "zswap_enabled": _read_first("/sys/module/zswap/parameters/enabled"),
        "mem_available_kb": mem_avail_kb,
        "cpu_flags": {
            "shstk": "shstk" in cpu_flags,
            "ibt": "ibt" in cpu_flags,
            "pku": "pku" in cpu_flags,
            "ospke": "ospke" in cpu_flags,
        },
    }


def evaluate_cross_feature_matrix(
    sandbox_report: Mapping[str, Any] | None,
    *,
    stage: int,
    stage2_exemptions: int,
    host_mitigations: Mapping[str, Any],
    pressure_mb: int,
) -> dict[str, dict[str, Any]]:
    """Evaluate M7.9/M8.6 strict mitigations and M6.7 zswap pressure matrix."""
    by_name: dict[str, str] = {}
    guest_zswap: str | None = None
    if isinstance(sandbox_report, Mapping):
        for item in sandbox_report.get("cases") or []:
            if isinstance(item, Mapping) and isinstance(item.get("name"), str):
                cname = item["name"]
                by_name[cname] = str(item.get("status", "missing"))
                if cname == "zswap_memory_pressure_safety":
                    m = re.search(r"zswap=([A-Za-z0-9_-]+)", str(item.get("detail", "")))
                    if m:
                        guest_zswap = m.group(1)

    def _group_status(required: Sequence[str], *, require_zero_exemptions: bool = False) -> tuple[str, list[str]]:
        if not by_name:
            return "skipped:no-probe-data", ["sandbox probe did not execute"]
        issues: list[str] = []
        if require_zero_exemptions and stage == 2 and stage2_exemptions != 0:
            issues.append(f"stage2_exemptions={stage2_exemptions}")
        for name in required:
            st = by_name.get(name, "missing")
            if st != "pass":
                issues.append(f"{name}={st}")
        return ("pass" if not issues else "fail"), issues

    m79_req = (
        "ns_user_pid_net_ns",
        "seccomp_bpf_tsync_sigsys_broker",
        "pr_set_no_new_privs",
        "landlock_monotonic_restrict",
        "mseal_immutable_mapping",
    )
    m79_status, m79_issues = _group_status(m79_req, require_zero_exemptions=True)

    m86_req = (
        "memfd_create_f_add_seals",
        "mseal_immutable_mapping",
        "wasm_sigsegv_guard_recovery",
    )
    m86_status, m86_issues = _group_status(m86_req, require_zero_exemptions=True)

    m67_status, m67_issues = _group_status(("zswap_memory_pressure_safety",))
    host_source = str(host_mitigations.get("telemetry_source") or "host")
    return {
        "m79_strict_mitigations": {
            "status": m79_status,
            "required_cases": list(m79_req),
            "stage2_exemptions": stage2_exemptions,
            "issues": m79_issues,
            "host_telemetry_source": host_source,
            "host_sysctl": {
                "kptr_restrict": host_mitigations.get("kptr_restrict"),
                "unprivileged_bpf_disabled": host_mitigations.get("unprivileged_bpf_disabled"),
                "randomize_va_space": host_mitigations.get("randomize_va_space"),
            },
        },
        "m86_hardened_memory_policy": {
            "status": m86_status,
            "required_cases": list(m86_req),
            "host_telemetry_source": host_source,
            "cpu_flags": dict(host_mitigations.get("cpu_flags") or {}),
            "issues": m86_issues,
        },
        "m67_zswap_pressure": {
            "status": m67_status,
            "pressure_mb": pressure_mb,
            "probe_zswap_enabled": guest_zswap,
            "host_zswap_enabled": host_mitigations.get("zswap_enabled"),
            "host_telemetry_source": host_source,
            "host_mem_available_kb": host_mitigations.get("mem_available_kb"),
            "issues": m67_issues,
        },
    }


def build_compositor_cmd(
    compositor_path: str,
    *,
    socket_name: str,
    width: int = 1280,
    height: int = 720,
) -> list[str]:
    name = Path(compositor_path).name
    if "weston" in name:
        return [
            compositor_path,
            "--backend=headless-backend.so",
            f"--socket={socket_name}",
            f"--width={width}",
            f"--height={height}",
            "--no-config",
        ]
    return [compositor_path]


def build_wayland_env(
    caps: Mapping[str, Any],
    *,
    renderer: str = "auto",
    wayland_display: str | None = None,
    xdg_runtime_dir: str | None = None,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    env["MOZ_ENABLE_WAYLAND"] = "1"
    env["ELECTRON_OZONE_PLATFORM_HINT"] = "wayland"
    if wayland_display:
        env["WAYLAND_DISPLAY"] = wayland_display
    if xdg_runtime_dir:
        env["XDG_RUNTIME_DIR"] = xdg_runtime_dir

    selected = renderer
    if selected == "auto":
        if caps.get("lavapipe_icd"):
            selected = "lavapipe"
        elif caps.get("swiftshader_icd"):
            selected = "swiftshader"
        else:
            selected = "gpu"

    if selected == "lavapipe":
        if caps.get("lavapipe_icd"):
            env["VK_ICD_FILENAMES"] = str(caps["lavapipe_icd"])
        env["LIBGL_ALWAYS_SOFTWARE"] = "1"
        env["WLR_BACKENDS"] = "headless"
        env["WLR_RENDERER"] = "pixman"
    elif selected == "swiftshader":
        if caps.get("swiftshader_icd"):
            env["VK_ICD_FILENAMES"] = str(caps["swiftshader_icd"])
        env["LIBGL_ALWAYS_SOFTWARE"] = "1"
        env["WLR_BACKENDS"] = "headless"
        env["WLR_RENDERER"] = "pixman"
    return env


class HeadlessWaylandSession:
    """Manages an isolated headless `weston` compositor for automated runs."""

    def __init__(self, compositor_path: str, *, timeout: float = 5.0) -> None:
        self._compositor = compositor_path
        self._timeout = timeout
        self._td: tempfile.TemporaryDirectory[str] | None = None
        self._proc: subprocess.Popen[str] | None = None
        self.socket_name = "wayland-curie-0"
        self.xdg_runtime_dir: str | None = None

    def __enter__(self) -> "HeadlessWaylandSession":
        self._td = tempfile.TemporaryDirectory(prefix="curie-wayland-rt.")
        self.xdg_runtime_dir = self._td.name
        os.chmod(self.xdg_runtime_dir, 0o700)
        env = dict(os.environ)
        env["XDG_RUNTIME_DIR"] = self.xdg_runtime_dir
        cmd = build_compositor_cmd(self._compositor, socket_name=self.socket_name)
        self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        sock_path = Path(self.xdg_runtime_dir) / self.socket_name
        deadline = time.monotonic() + self._timeout
        while time.monotonic() < deadline:
            if self._proc.poll() is not None:
                err = self._proc.stderr.read() if self._proc.stderr else ""
                raise RuntimeError(f"headless compositor exited rc={self._proc.returncode}: {err.strip()}")
            if sock_path.exists():
                return self
            time.sleep(0.05)
        raise TimeoutError(f"timed out waiting for Wayland socket {sock_path}")

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=3)
        if self._td is not None:
            self._td.cleanup()


def probe_host_capabilities(
    *,
    chromium: str | None = None,
    firefox: str | None = None,
    electron: str | None = None,
    compositor: str | None = None,
) -> dict[str, Any]:
    def find(override: str | None, names: Sequence[str]) -> str | None:
        if override:
            return override if Path(override).exists() else shutil.which(override)
        for n in names:
            found = shutil.which(n)
            if found:
                return found
        return None

    weston = find(compositor if compositor and "weston" in compositor else None, ("weston",))
    cage = find(compositor if compositor and "cage" in compositor else None, ("cage",))
    if compositor and not weston and not cage:
        resolved = find(compositor, ())
    else:
        resolved = weston or cage

    return {
        "kvm": kvm_available(),
        "firecracker_runner": shutil.which("curie-firecracker") or os.environ.get("CURIE_FC_RUNNER") or None,
        "compositor": resolved,
        "weston": weston,
        "cage": cage,
        "chromium": find(chromium, ("chromium", "chromium-browser", "google-chrome")),
        "firefox": find(firefox, ("firefox",)),
        "electron": find(electron, ("electron",)),
        "wl_copy": shutil.which("wl-copy"),
        "wl_paste": shutil.which("wl-paste"),
        "wtype": shutil.which("wtype"),
        "lavapipe_icd": detect_lavapipe_icd(),
        "swiftshader_icd": detect_swiftshader_icd(),
        "wayland_display": os.environ.get("WAYLAND_DISPLAY") or None,
    }


def validate_no_sandbox_policy(extra_args: Sequence[str], stage: int) -> list[str]:
    """Return policy violation messages if forbidden sandbox bypass flags appear."""
    if stage != 2:
        return []
    violations: list[str] = []
    for arg in extra_args:
        for flag in FORBIDDEN_STAGE2_FLAGS:
            if arg == flag or arg.startswith(flag + "="):
                violations.append(f"forbidden flag in Stage 2: {arg}")
    return violations


def load_ratchet(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("ratchet must be a JSON object")
    if data.get("schema_version") != 1 or data.get("suite") != "browser-electron-sandbox":
        raise ValueError("unexpected ratchet schema_version or suite")
    if data.get("stage2_exemptions_allowed", -1) != 0:
        raise ValueError("ratchet must forbid Stage 2 exemptions (stage2_exemptions_allowed == 0)")
    cases = data.get("cases")
    if not isinstance(cases, dict) or not cases:
        raise ValueError("ratchet cases must be a non-empty mapping")
    valid_statuses = {"pass", "skip", "fail"}
    for name, val in cases.items():
        if not isinstance(name, str) or val not in valid_statuses:
            raise ValueError(f"invalid ratchet entry {name!r}: {val!r}")
    if data.get("total") != len(cases):
        raise ValueError("ratchet total does not match len(cases)")
    if data.get("passed") != sum(1 for v in cases.values() if v == "pass"):
        raise ValueError("ratchet passed count does not match cases")
    return data


def evaluate_probe_report(report: dict[str, Any], stage: int) -> list[str]:
    """Validate a `browser_sandbox_probe` report against Stage 1/2 policy."""
    errors: list[str] = []
    if report.get("schema") != PROBE_SCHEMA:
        errors.append(f"unexpected probe schema: {report.get('schema')!r}")
    if stage == 2:
        if report.get("no_sandbox_requested"):
            errors.append("Stage 2 violation: no_sandbox_requested is true")
        if int(report.get("stage2_exemptions", 0)) != 0:
            errors.append(f"Stage 2 violation: stage2_exemptions={report.get('stage2_exemptions')}")
    cases = report.get("cases")
    if not isinstance(cases, list):
        return errors + ["probe cases must be a list"]

    by_name: dict[str, dict[str, Any]] = {}
    for item in cases:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str):
            errors.append("malformed probe case entry")
            continue
        name = item["name"]
        if name in by_name:
            errors.append(f"duplicate probe case: {name}")
            continue
        by_name[name] = item

    mandatory = STAGE2_MANDATORY if stage == 2 else STAGE1_MANDATORY
    for name in sorted(mandatory):
        item = by_name.get(name)
        if item is None:
            errors.append(f"missing mandatory stage-{stage} case: {name}")
            continue
        status = item.get("status")
        if status != "pass":
            errors.append(
                f"mandatory stage-{stage} case {name} did not pass (status={status}, errno={item.get('errno')})"
            )

    if stage == 1:
        for name, item in sorted(by_name.items()):
            if item.get("status") == "fail":
                errors.append(f"stage-1 case failed: {name} ({item.get('detail')})")
    return errors


def flatten_observed_cases(
    sandbox_report: dict[str, Any] | None,
    browser_results: Mapping[str, Mapping[str, Any]],
) -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(sandbox_report, dict):
        for item in sandbox_report.get("cases") or []:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                out[f"sandbox:{item['name']}"] = str(item.get("status", "missing"))
    for browser, entry in browser_results.items():
        for check in (entry.get("checks") or []):
            if isinstance(check, dict) and isinstance(check.get("name"), str):
                out[f"browser:{browser}:{check['name']}"] = str(check.get("status", "missing"))
    return out


def compare_with_ratchet(
    observed: Mapping[str, str],
    ratchet: Mapping[str, Any],
    *,
    strict_missing: bool = True,
) -> dict[str, Any]:
    baseline: Mapping[str, str] = ratchet.get("cases") or {}
    regressions: list[str] = []
    improvements: list[str] = []
    passing: list[str] = []
    skipped: list[str] = []
    failing: list[str] = []

    for name in sorted(set(baseline) | set(observed)):
        expected = baseline.get(name)
        actual = observed.get(name, "missing")
        if actual == "pass":
            passing.append(name)
            if expected and expected != "pass":
                improvements.append(name)
        elif actual == "skip":
            skipped.append(name)
            if expected == "pass":
                regressions.append(f"{name}: expected pass, got skip")
        elif actual == "fail":
            failing.append(name)
            if expected == "pass":
                regressions.append(f"{name}: expected pass, got fail")
            else:
                regressions.append(f"{name}: case failed")
        elif expected == "pass" and strict_missing:
            regressions.append(f"{name}: expected pass, got missing")

    return {
        "ok": len(regressions) == 0,
        "passing_count": len(passing),
        "skipped_count": len(skipped),
        "failing_count": len(failing),
        "regressions": regressions,
        "improvements": improvements,
    }


def evaluate_browser_metrics(metrics: Mapping[str, Any], clean_exit_ok: bool) -> list[CheckResult]:
    """Convert raw CDP/BiDi/Electron probe metrics into structured CheckResults."""
    return [
        CheckResult(
            "dom_css_non_blank",
            "pass" if metrics.get("dom_css_non_blank") is True else "fail",
            "non-blank styled DOM box verified" if metrics.get("dom_css_non_blank") else "blank or unstyled DOM",
        ),
        CheckResult(
            "js_jit_wasm_oob_trap",
            "pass" if metrics.get("js_jit_wasm_oob_trap") is True else "fail",
            "JIT warm-up + Wasm OOB RuntimeError trap" if metrics.get("js_jit_wasm_oob_trap") else "JIT/Wasm trap failed",
        ),
        CheckResult(
            "webgl2_canvas2d_readback",
            "pass" if metrics.get("webgl2_canvas2d_readback") is True else "fail",
            (
                f"canvas2d={metrics.get('canvas2d_ok')} webgl2={metrics.get('webgl2_ok')}"
            ),
        ),
        CheckResult(
            "main_renderer_ipc",
            "pass" if metrics.get("main_renderer_ipc") is True else "fail",
            "IPC roundtrip matched" if metrics.get("main_renderer_ipc") else "IPC roundtrip failed",
        ),
        CheckResult(
            "clipboard_roundtrip",
            "pass" if metrics.get("clipboard_roundtrip") is True else "fail",
            "clipboard token matched" if metrics.get("clipboard_roundtrip") else "clipboard unavailable/mismatch",
        ),
        CheckResult(
            "synthetic_input",
            "pass"
            if (int(metrics.get("clicks", 0)) >= 1 or int(metrics.get("keys", 0)) >= 1)
            else "fail",
            f"clicks={metrics.get('clicks', 0)} keys={metrics.get('keys', 0)}",
        ),
        CheckResult(
            "clean_exit",
            "pass" if clean_exit_ok else "fail",
            "exited cleanly without orphan process" if clean_exit_ok else "unclean exit or orphan process",
        ),
    ]


def skipped_browser_entry(browser: str, reason: str, detail: str) -> dict[str, Any]:
    return {
        "browser": browser,
        "status": f"skipped:{reason}",
        "detail": detail,
        "checks": [asdict(CheckResult(c, "skip", detail)) for c in BROWSER_CHECKS],
    }


def write_electron_harness(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "package.json").write_text(
        json.dumps({"name": "curie-electron-harness", "version": "0.1.0", "main": "main.js"}, indent=2),
        encoding="utf-8",
    )
    (directory / "main.js").write_text(ELECTRON_MAIN_JS, encoding="utf-8")
    (directory / "preload.js").write_text(ELECTRON_PRELOAD_JS, encoding="utf-8")
    (directory / "index.html").write_text(BROWSER_TEST_HTML, encoding="utf-8")
    return directory


class MinimalWebSocket:
    """Minimal stdlib RFC 6455 text-frame client for loopback CDP / WebDriver BiDi."""

    def __init__(self, ws_url: str, timeout: float = 10.0) -> None:
        parsed = urlparse(ws_url)
        if parsed.scheme != "ws":
            raise ValueError(f"unsupported WebSocket scheme: {parsed.scheme!r}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buf = bytearray()
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode("ascii"))
        header = self._read_until(b"\r\n\r\n")
        if b" 101 " not in header.split(b"\r\n", 1)[0]:
            self.close()
            raise ConnectionError(f"WebSocket handshake rejected: {header!r}")
        expected = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        )
        if expected.lower() not in header.lower():
            self.close()
            raise ConnectionError("WebSocket Sec-WebSocket-Accept mismatch")

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket closed unexpectedly")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _read_until(self, marker: bytes) -> bytes:
        while True:
            idx = self._buf.find(marker)
            if idx != -1:
                end = idx + len(marker)
                out = bytes(self._buf[:end])
                del self._buf[:end]
                return out
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket EOF before header end")
            self._buf.extend(chunk)

    def send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask = os.urandom(4)
        length = len(payload)
        head = bytearray([0x81])
        if length < 126:
            head.append(0x80 | length)
        elif length < 65536:
            head.append(0x80 | 126)
            head.extend(struct.pack("!H", length))
        else:
            head.append(0x80 | 127)
            head.extend(struct.pack("!Q", length))
        head.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(bytes(head) + masked)

    def recv_json(self) -> dict[str, Any]:
        while True:
            b0, b1 = self._read_exact(2)
            opcode = b0 & 0x0F
            length = b1 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._read_exact(8))[0]
            masked = bool(b1 & 0x80)
            mask = self._read_exact(4) if masked else b""
            payload = self._read_exact(length)
            if masked:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x8:
                raise ConnectionError("WebSocket peer sent close frame")
            if opcode == 0x9:
                # Respond to ping frames with a masked pong.
                pm = os.urandom(4)
                phead = bytes([0x8A, 0x80 | len(payload)]) + pm
                self._sock.sendall(phead + bytes(b ^ pm[i % 4] for i, b in enumerate(payload)))
                continue
            if opcode == 0x1:
                return json.loads(payload.decode("utf-8"))

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _start_test_server() -> tuple[http.server.ThreadingHTTPServer, str]:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = BROWSER_TEST_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}/index.html"


def _cdp_call(ws: MinimalWebSocket, msg_id: int, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    req: dict[str, Any] = {"id": msg_id, "method": method}
    if params:
        req["params"] = params
    ws.send_text(json.dumps(req))
    while True:
        reply = ws.recv_json()
        if reply.get("id") == msg_id:
            return reply


def _bidi_call(ws: MinimalWebSocket, msg_id: int, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    req: dict[str, Any] = {"id": msg_id, "method": method, "params": params or {}}
    ws.send_text(json.dumps(req))
    while True:
        reply = ws.recv_json()
        if reply.get("id") == msg_id:
            return reply


def parse_bidi_eval_value(reply: Mapping[str, Any]) -> dict[str, Any]:
    """Decode a WebDriver BiDi `script.evaluate` RemoteValue object into a dict."""
    val = ((reply.get("result") or {}).get("result") or {})
    if val.get("type") == "object" and isinstance(val.get("value"), list):
        out: dict[str, Any] = {}
        for entry in val["value"]:
            if isinstance(entry, list) and len(entry) == 2 and isinstance(entry[1], Mapping):
                key = str(entry[0])
                vobj = entry[1]
                out[key] = vobj.get("value")
        return out
    return {}


def _run_firefox_bidi(
    binary: str,
    *,
    stage: int,
    extra_args: Sequence[str],
    env: Mapping[str, str],
    timeout: float,
) -> dict[str, Any]:
    violations = validate_no_sandbox_policy(extra_args, stage)
    if violations:
        return {
            "browser": "firefox",
            "status": "fail",
            "detail": "; ".join(violations),
            "checks": [asdict(CheckResult(c, "fail", "; ".join(violations))) for c in BROWSER_CHECKS],
        }

    debug_port = _pick_free_port()
    server, url = _start_test_server()
    proc: subprocess.Popen[str] | None = None
    with tempfile.TemporaryDirectory(prefix="curie-firefox.") as td:
        profile_dir = Path(td) / "profile"
        profile_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            binary,
            "--no-remote",
            "--new-instance",
            "--headless",
            f"--remote-debugging-port={debug_port}",
            "--profile",
            str(profile_dir),
            *extra_args,
        ]
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=dict(env))
            ws_url = f"ws://127.0.0.1:{debug_port}/session"
            deadline = time.monotonic() + timeout
            ws: MinimalWebSocket | None = None
            last_err: Exception | None = None
            while time.monotonic() < deadline and ws is None:
                if proc.poll() is not None:
                    err_tail = (proc.stderr.read() if proc.stderr else "").strip().splitlines()[-3:]
                    suffix = f": {' | '.join(err_tail)}" if err_tail else ""
                    raise RuntimeError(f"firefox exited early rc={proc.returncode}{suffix}")
                try:
                    ws = MinimalWebSocket(ws_url, timeout=timeout)
                except OSError as err:
                    last_err = err
                    time.sleep(0.15)
            if ws is None:
                raise TimeoutError(f"timed out waiting for Firefox BiDi on {ws_url}: {last_err}")
            try:
                _bidi_call(ws, 1, "session.new", {"capabilities": {}})
                tree = _bidi_call(ws, 2, "browsingContext.getTree", {})
                contexts = (tree.get("result") or {}).get("contexts") or []
                ctx_id = contexts[0]["context"]
                _bidi_call(ws, 3, "browsingContext.navigate", {"context": ctx_id, "url": url, "wait": "complete"})
                _bidi_call(
                    ws,
                    4,
                    "input.performActions",
                    {
                        "context": ctx_id,
                        "actions": [
                            {"type": "pointer", "id": "mouse", "actions": [
                                {"type": "pointerMove", "x": 20, "y": 20},
                                {"type": "pointerDown", "button": 0},
                                {"type": "pointerUp", "button": 0},
                            ]},
                            {"type": "key", "id": "kbd", "actions": [
                                {"type": "keyDown", "value": "a"},
                                {"type": "keyUp", "value": "a"},
                            ]},
                        ],
                    },
                )
                eval_reply = _bidi_call(
                    ws,
                    5,
                    "script.evaluate",
                    {
                        "expression": "window.__curieRunChecks()",
                        "target": {"context": ctx_id},
                        "awaitPromise": True,
                        "resultOwnership": "none",
                    },
                )
                _bidi_call(ws, 6, "session.end", {})
            finally:
                ws.close()

            metrics = parse_bidi_eval_value(eval_reply)
            proc.terminate()
            try:
                proc.wait(timeout=5)
                clean_exit = proc.returncode in (0, -15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
                clean_exit = False
            checks = evaluate_browser_metrics(metrics, clean_exit)
            all_ok = all(c.status == "pass" for c in checks)
            return {
                "browser": "firefox",
                "status": "pass" if all_ok else "fail",
                "detail": "WebDriver BiDi checks executed",
                "checks": [asdict(c) for c in checks],
            }
        except Exception as err:  # noqa: BLE001
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
            return {
                "browser": "firefox",
                "status": "fail",
                "detail": f"{type(err).__name__}: {err}",
                "checks": [asdict(CheckResult(c, "fail", str(err))) for c in BROWSER_CHECKS],
            }
        finally:
            server.shutdown()


def _run_chromium_or_electron_cdp(
    browser: str,
    binary: str,
    *,
    stage: int,
    extra_args: Sequence[str],
    compositor: str | None,
    timeout: float,
    env_override: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    violations = validate_no_sandbox_policy(extra_args, stage)
    if violations:
        return {
            "browser": browser,
            "status": "fail",
            "detail": "; ".join(violations),
            "checks": [asdict(CheckResult(c, "fail", "; ".join(violations))) for c in BROWSER_CHECKS],
        }

    debug_port = _pick_free_port()
    server = None
    with tempfile.TemporaryDirectory(prefix=f"curie-{browser}.") as td:
        td_path = Path(td)
        cmd: list[str] = [binary]
        if browser == "electron":
            harness_dir = write_electron_harness(td_path / "harness")
            cmd.append(str(harness_dir))
        else:
            server, url = _start_test_server()
            cmd.extend([
                f"--user-data-dir={td_path / 'profile'}",
                "--no-first-run",
                "--disable-gpu-sandbox" if stage == 1 else "--enable-sandbox-logging",
                "--ozone-platform=wayland",
                url,
            ])
        cmd.extend([f"--remote-debugging-port={debug_port}", *extra_args])

        env = dict(os.environ if env_override is None else env_override)
        env.setdefault("MOZ_ENABLE_WAYLAND", "1")
        if compositor and not env.get("WAYLAND_DISPLAY"):
            # Caller must supply a live WAYLAND_DISPLAY or run under weston/cage.
            if server:
                server.shutdown()
            return skipped_browser_entry(
                browser,
                "no-wayland-session",
                f"compositor {compositor} found but no active WAYLAND_DISPLAY for automated launch",
            )

        proc: subprocess.Popen[str] | None = None
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
            deadline = time.monotonic() + timeout
            ws_url: str | None = None
            while time.monotonic() < deadline and ws_url is None:
                if proc.poll() is not None:
                    raise RuntimeError(f"{browser} exited early rc={proc.returncode}")
                try:
                    with urlopen(f"http://127.0.0.1:{debug_port}/json/list", timeout=1.0) as resp:
                        targets = json.loads(resp.read().decode("utf-8"))
                    for t in targets:
                        if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                            ws_url = str(t["webSocketDebuggerUrl"])
                            break
                except OSError:
                    time.sleep(0.15)
            if not ws_url:
                raise TimeoutError(f"timed out waiting for {browser} CDP target on port {debug_port}")

            ws = MinimalWebSocket(ws_url, timeout=timeout)
            try:
                _cdp_call(ws, 1, "Input.dispatchMouseEvent", {"type": "mousePressed", "x": 20, "y": 20, "button": "left", "clickCount": 1})
                _cdp_call(ws, 2, "Input.dispatchMouseEvent", {"type": "mouseReleased", "x": 20, "y": 20, "button": "left", "clickCount": 1})
                _cdp_call(ws, 3, "Input.dispatchKeyEvent", {"type": "keyDown", "key": "a"})
                eval_reply = _cdp_call(
                    ws,
                    4,
                    "Runtime.evaluate",
                    {"expression": "window.__curieRunChecks()", "awaitPromise": True, "returnByValue": True},
                )
            finally:
                ws.close()

            metrics = (eval_reply.get("result") or {}).get("result", {}).get("value") or {}
            proc.terminate()
            try:
                proc.wait(timeout=5)
                clean_exit = proc.returncode in (0, -15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
                clean_exit = False
            checks = evaluate_browser_metrics(metrics, clean_exit)
            all_ok = all(c.status == "pass" for c in checks)
            return {
                "browser": browser,
                "status": "pass" if all_ok else "fail",
                "detail": "CDP checks executed",
                "checks": [asdict(c) for c in checks],
            }
        except Exception as err:  # noqa: BLE001
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
            return {
                "browser": browser,
                "status": "fail",
                "detail": f"{type(err).__name__}: {err}",
                "checks": [asdict(CheckResult(c, "fail", str(err))) for c in BROWSER_CHECKS],
            }
        finally:
            if server is not None:
                server.shutdown()


def run_browser_matrix(
    caps: Mapping[str, Any],
    *,
    stage: int,
    browsers: Sequence[str],
    extra_args: Sequence[str],
    timeout: float,
    execute_live: bool,
    renderer: str = "auto",
) -> dict[str, Any]:
    results: dict[str, Any] = {}
    compositor = caps.get("compositor")
    weston = caps.get("weston")

    def _run_with_env(browser: str, binary: str, run_env: Mapping[str, str]) -> dict[str, Any]:
        if browser in ("chromium", "electron"):
            return _run_chromium_or_electron_cdp(
                browser,
                binary,
                stage=stage,
                extra_args=extra_args,
                compositor=compositor,
                timeout=timeout,
                env_override=run_env,
            )
        return _run_firefox_bidi(
            binary,
            stage=stage,
            extra_args=extra_args,
            env=run_env,
            timeout=timeout,
        )

    for browser in browsers:
        binary = caps.get(browser)
        if not binary:
            results[browser] = skipped_browser_entry(browser, f"no-{browser}", f"{browser} binary not found")
            continue
        if not execute_live:
            results[browser] = skipped_browser_entry(browser, "not-requested", "live browser launch not enabled")
            continue
        if not compositor and not caps.get("wayland_display"):
            results[browser] = skipped_browser_entry(
                browser,
                "no-wayland-compositor",
                "neither weston/cage nor WAYLAND_DISPLAY is available",
            )
            continue
        if not caps.get("wayland_display") and weston:
            try:
                with HeadlessWaylandSession(str(weston), timeout=min(10.0, timeout)) as session:
                    run_env = build_wayland_env(
                        caps,
                        renderer=renderer,
                        wayland_display=session.socket_name,
                        xdg_runtime_dir=session.xdg_runtime_dir,
                    )
                    results[browser] = _run_with_env(browser, str(binary), run_env)
            except Exception as err:  # noqa: BLE001
                results[browser] = {
                    "browser": browser,
                    "status": "fail",
                    "detail": f"headless weston failed: {type(err).__name__}: {err}",
                    "checks": [asdict(CheckResult(c, "fail", str(err))) for c in BROWSER_CHECKS],
                }
        else:
            run_env = build_wayland_env(caps, renderer=renderer, wayland_display=caps.get("wayland_display"))
            results[browser] = _run_with_env(browser, str(binary), run_env)
    return results


def run_host_probe(
    probe_bin: str,
    stage: int,
    *,
    no_sandbox: bool = False,
    pressure_mb: int = 8,
) -> tuple[dict[str, Any] | None, int, str]:
    cmd = [probe_bin, "--stage", str(stage), "--pressure-mb", str(pressure_mb), "--json"]
    if no_sandbox:
        cmd.append("--no-sandbox")
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    parsed = parse_probe_json(proc.stdout)
    return parsed, proc.returncode, proc.stderr.strip()


def run_firecracker_probe(
    *,
    mode: str,
    stage: int,
    kernel: str | None,
    guest_dir: str | None,
    moss_rootfs: str | None,
    fc_runner: str,
    timeout: float,
) -> tuple[dict[str, Any] | None, int, str]:
    with tempfile.TemporaryDirectory(prefix=f"curie-browser-{mode}.") as td:
        td_path = Path(td)
        log_path = td_path / "serial.log"
        if mode == "linux":
            if not guest_dir:
                return None, EXIT_INCOMPLETE, "CURIE_BROWSER_ORACLE_GUEST not set"
            guest = Path(guest_dir)
            cmd = [
                fc_runner,
                "--kernel",
                str((guest / "vmlinux").resolve()),
                "--initrd",
                str((guest / "initrd").resolve()),
                "--no-rootfs",
                "--vcpus",
                "2",
                "--mem-mib",
                "512",
                "--timeout",
                str(int(timeout)),
                "--log",
                str(log_path),
                "--no-symbolize",
                "--extra-boot-args",
                f"curie_browser_stage={stage}",
                "--quiet",
            ]
        else:
            if not kernel or not moss_rootfs:
                return None, EXIT_INCOMPLETE, "moss kernel or rootfs missing"
            rw_rootfs = td_path / "moss-rootfs.ext4"
            shutil.copyfile(moss_rootfs, rw_rootfs)
            os.chmod(rw_rootfs, 0o644)
            cmd = [
                fc_runner,
                "--kernel",
                str(Path(kernel).resolve()),
                "--no-initrd",
                "--no-rootfs",
                "--rw-rootfs",
                str(rw_rootfs.resolve()),
                "--boot-args",
                f"console=ttyS0 init=/sbin/init curie_browser_stage={stage}",
                "--vcpus",
                "2",
                "--mem-mib",
                "512",
                "--timeout",
                str(int(timeout)),
                "--log",
                str(log_path),
                "--quiet",
            ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 30, stdin=subprocess.DEVNULL)
        combined = proc.stdout
        if log_path.is_file():
            combined += "\n" + log_path.read_text(encoding="utf-8", errors="replace")
        parsed = parse_probe_json(combined)
        if parsed is None:
            return None, EXIT_FAIL, proc.stderr.strip() or f"curie-firecracker exited {proc.returncode} without probe JSON"
        return parsed, proc.returncode, proc.stderr.strip()


def compute_overall(
    *,
    policy_errors: Sequence[str],
    probe_tier: str,
    browser_results: Mapping[str, Mapping[str, Any]],
    ratchet_result: Mapping[str, Any],
) -> tuple[str, int]:
    if policy_errors or not ratchet_result.get("ok", True):
        return "fail", EXIT_FAIL
    if probe_tier == "fail":
        return "fail", EXIT_FAIL
    if any(b.get("status") == "fail" for b in browser_results.values()):
        return "fail", EXIT_FAIL
    all_browsers_pass = bool(browser_results) and all(b.get("status") == "pass" for b in browser_results.values())
    if probe_tier == "pass" and all_browsers_pass:
        return "pass", EXIT_PASS
    return "incomplete", EXIT_INCOMPLETE


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="curie-browser-oracle", description=__doc__.splitlines()[0])
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--host-probe", action="store_true", help="Run static sandbox probe directly on the host")
    mode.add_argument("--linux-oracle", action="store_true", help="Run sandbox probe inside pinned Linux Firecracker guest")
    mode.add_argument("--kernel", default=None, help="Run sandbox probe against a Moss kernel ELF")
    mode.add_argument("--dry-run", action="store_true", help="Validate policy/ratchet and emit execution plan (exit 2)")

    ap.add_argument("--stage", type=int, choices=(1, 2), default=2, help="Enforcement stage (default: 2)")
    ap.add_argument("--no-sandbox", action="store_true", help="Forbidden in Stage 2; only valid as explicit Stage 1 flag")
    ap.add_argument("--browser-arg", action="append", default=[], help="Extra browser flag to validate against Stage 2 policy")
    ap.add_argument("--browsers", default="chromium,firefox,electron", help="Comma-separated browser targets")
    ap.add_argument("--live-browsers", action="store_true", help="Attempt live headless Wayland CDP/BiDi browser runs")
    ap.add_argument("--renderer", choices=("auto", "lavapipe", "swiftshader", "gpu"), default="auto", help="Software/GPU renderer selection")
    ap.add_argument("--pressure-mb", type=int, default=8, help="M6.7 zswap/reclaim pressure buffer size in MiB (1..256)")
    ap.add_argument("--chromium", default=None, help="Path to Chromium binary")
    ap.add_argument("--firefox", default=None, help="Path to Firefox binary")
    ap.add_argument("--electron", default=None, help="Path to Electron binary")
    ap.add_argument("--compositor", default=None, help="Path to weston or cage binary")
    ap.add_argument("--probe-bin", default=os.environ.get("CURIE_BROWSER_PROBE_BIN"), help="Path to browser_sandbox_probe binary")
    ap.add_argument(
        "--ratchet",
        default=os.environ.get("CURIE_BROWSER_ORACLE_RATCHET", str(Path(__file__).with_name("browser-oracle-ratchet.json"))),
        help="Path to browser-oracle-ratchet.json",
    )
    ap.add_argument("--timeout", type=float, default=120.0, help="Per-guest/browser timeout in seconds")
    ap.add_argument("--out", "--emit-json", dest="out", default=None, help="Write structured browser-oracle.json to path")
    ap.add_argument("--quiet", action="store_true", help="Suppress stdout JSON when --out is set")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    selected_browsers = tuple(b.strip() for b in args.browsers.split(",") if b.strip())
    for b in selected_browsers:
        if b not in BROWSERS:
            print(f"error: unknown browser target {b!r} (expected subset of {BROWSERS})", file=sys.stderr)
            return EXIT_FAIL

    if args.pressure_mb < 1 or args.pressure_mb > 256:
        print(f"error: --pressure-mb must be within 1..256 (got {args.pressure_mb})", file=sys.stderr)
        return EXIT_FAIL

    ratchet = load_ratchet(Path(args.ratchet))
    host_mitigations = probe_host_mitigations()
    caps = probe_host_capabilities(
        chromium=args.chromium,
        firefox=args.firefox,
        electron=args.electron,
        compositor=args.compositor,
    )

    policy_errors: list[str] = []
    if args.stage == 2 and args.no_sandbox:
        policy_errors.append("--no-sandbox is forbidden in Stage 2 (zero exemptions allowed)")
    policy_errors.extend(validate_no_sandbox_policy(args.browser_arg, args.stage))

    sandbox_report: dict[str, Any] | None = None
    probe_tier = "skipped:not-requested"
    probe_detail = ""
    gaps: list[str] = list(policy_errors)

    mode_name = "dry-run"
    if args.host_probe:
        mode_name = "host-probe"
    elif args.linux_oracle:
        mode_name = "linux-oracle"
    elif args.kernel:
        mode_name = "moss-kernel"

    if policy_errors:
        probe_tier = "fail"
        probe_detail = "; ".join(policy_errors)
    elif mode_name == "dry-run":
        probe_tier = "skipped:dry-run"
        probe_detail = "dry-run validates policy, matrix, and ratchet without executing guests or browsers"
    elif mode_name == "host-probe":
        if not args.probe_bin or not Path(args.probe_bin).is_file():
            probe_tier = "skipped:no-probe-bin"
            probe_detail = "CURIE_BROWSER_PROBE_BIN / --probe-bin not set or missing"
            gaps.append(probe_detail)
        else:
            sandbox_report, rc, err = run_host_probe(
                args.probe_bin,
                args.stage,
                no_sandbox=args.no_sandbox,
                pressure_mb=args.pressure_mb,
            )
            if sandbox_report is None:
                probe_tier = "fail"
                probe_detail = f"host probe emitted no JSON (rc={rc}): {err}"
                gaps.append(probe_detail)
            else:
                eval_errs = evaluate_probe_report(sandbox_report, args.stage)
                if eval_errs or rc != 0:
                    probe_tier = "fail"
                    probe_detail = "; ".join(eval_errs) if eval_errs else f"probe exited {rc}"
                    gaps.extend(eval_errs or [probe_detail])
                else:
                    probe_tier = "pass"
                    probe_detail = f"host probe stage {args.stage} passed"
    elif mode_name in ("linux-oracle", "moss-kernel"):
        fc_runner = caps.get("firecracker_runner")
        if not caps.get("kvm"):
            probe_tier = "skipped:no-kvm"
            probe_detail = "/dev/kvm unavailable"
            gaps.append(probe_detail)
        elif not fc_runner:
            probe_tier = "skipped:no-firecracker"
            probe_detail = "curie-firecracker runner unavailable"
            gaps.append(probe_detail)
        else:
            sandbox_report, rc, err = run_firecracker_probe(
                mode="linux" if mode_name == "linux-oracle" else "moss",
                stage=args.stage,
                kernel=args.kernel,
                guest_dir=os.environ.get("CURIE_BROWSER_ORACLE_GUEST"),
                moss_rootfs=os.environ.get("CURIE_BROWSER_ORACLE_MOSS_ROOTFS"),
                fc_runner=str(fc_runner),
                timeout=args.timeout,
            )
            if sandbox_report is None:
                probe_tier = "skipped:no-guest" if rc == EXIT_INCOMPLETE else "fail"
                probe_detail = err or f"Firecracker probe produced no JSON (rc={rc})"
                gaps.append(probe_detail)
            else:
                eval_errs = evaluate_probe_report(sandbox_report, args.stage)
                if eval_errs or rc != 0:
                    probe_tier = "fail"
                    probe_detail = "; ".join(eval_errs) if eval_errs else f"guest exited {rc}"
                    gaps.extend(eval_errs or [probe_detail])
                else:
                    probe_tier = "pass"
                    probe_detail = f"{mode_name} stage {args.stage} passed"

    browser_results = run_browser_matrix(
        caps,
        stage=args.stage,
        browsers=selected_browsers,
        extra_args=args.browser_arg,
        timeout=args.timeout,
        execute_live=bool(args.live_browsers and not policy_errors and mode_name != "dry-run"),
        renderer=args.renderer,
    )
    for browser, entry in browser_results.items():
        if entry["status"].startswith("skipped:"):
            gaps.append(f"{browser}: {entry['status']} ({entry['detail']})")
        elif entry["status"] == "fail":
            gaps.append(f"{browser}: fail ({entry['detail']})")

    observed = flatten_observed_cases(sandbox_report, browser_results)
    if sandbox_report is None and mode_name == "dry-run":
        ratchet_result = {
            "ok": True,
            "passing_count": 0,
            "skipped_count": len(ratchet["cases"]),
            "failing_count": 0,
            "regressions": [],
            "improvements": [],
        }
    else:
        ratchet_result = compare_with_ratchet(
            observed,
            ratchet,
            strict_missing=(sandbox_report is not None),
        )
        gaps.extend(ratchet_result["regressions"])

    verdict, rc = compute_overall(
        policy_errors=policy_errors,
        probe_tier=probe_tier,
        browser_results=browser_results,
        ratchet_result=ratchet_result,
    )

    tiers = {
        "sandbox_probe": probe_tier,
        **{f"browser_{b}": browser_results[b]["status"] for b in selected_browsers},
    }

    stage2_exemptions = 1 if (args.stage == 2 and policy_errors) else 0
    cross_matrix = evaluate_cross_feature_matrix(
        sandbox_report,
        stage=args.stage,
        stage2_exemptions=stage2_exemptions,
        host_mitigations=host_mitigations,
        pressure_mb=args.pressure_mb,
    )

    report: dict[str, Any] = {
        "schema": SCHEMA,
        "mode": mode_name,
        "stage": args.stage,
        "renderer": args.renderer,
        "no_sandbox_requested": bool(args.no_sandbox),
        "stage2_exemptions": stage2_exemptions,
        "tiers": tiers,
        "host_capabilities": caps,
        "host_mitigations": host_mitigations,
        "cross_feature_matrix": cross_matrix,
        "sandbox_probe": sandbox_report or {"status": probe_tier, "detail": probe_detail},
        "browsers": browser_results,
        "ratchet": {
            "path": args.ratchet,
            "suite": ratchet["suite"],
            **ratchet_result,
        },
        "execution_plan": {
            "sandbox_cases": list(SANDBOX_CASE_NAMES),
            "stage1_mandatory": sorted(STAGE1_MANDATORY),
            "stage2_mandatory": sorted(STAGE2_MANDATORY),
            "browsers": list(selected_browsers),
            "browser_checks": list(BROWSER_CHECKS),
        },
        "gaps": gaps,
        "overall": {
            "verdict": verdict,
            "exit_code": rc,
            "policy_errors": policy_errors,
        },
    }

    rendered = json.dumps(report, indent=2) + "\n"
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    if not (args.quiet and args.out):
        print(rendered, end="")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
