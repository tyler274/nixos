#!/usr/bin/env python3
"""Retarget NV Broadcast's optional-runtime installer for a Nix install.

Upstream installs CUDA, TensorRT and whisper runtimes with
``sys.executable -m pip`` into its own virtualenv. In a Nix build there is no
virtualenv and the store is read-only, so this patch:

* defines RUNTIME_SITE under XDG_DATA_HOME (user-writable) and puts it on
  sys.path and PYTHONPATH, so a restart picks up an installed runtime;
* lifts the "this environment is installer-managed" block, because the app
  should be able to install those optional pieces itself;
* points pip at RUNTIME_SITE with ``--target`` and at the pip from the store
  (``@pip@``), instead of ``sys.executable -m pip``.

Run from the unpacked upstream source tree. Fails loudly if upstream changed.
"""

from __future__ import annotations

import sys
from pathlib import Path

TARGET = Path("src/nvbroadcast/core/dependency_installer.py")

RUNTIME_SITE = '''RUNTIME_SITE = Path(
    os.environ.get(
        "NVBROADCAST_RUNTIME_SITE",
        Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
        / "nvbroadcast"
        / "runtime",
    )
)


def _activate_runtime_site() -> Path:
    """Put an installed optional runtime on sys.path and PYTHONPATH."""
    try:
        if RUNTIME_SITE.is_dir():
            runtime_site = str(RUNTIME_SITE)
            if runtime_site not in sys.path:
                sys.path.insert(0, runtime_site)
            paths = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
            if runtime_site not in paths:
                os.environ["PYTHONPATH"] = os.pathsep.join([runtime_site, *paths])
    except Exception:
        pass
    return RUNTIME_SITE


_activate_runtime_site()


CUDA_RUNTIME_PACKAGES = ['''

BLOCK_GUARD = '''def _runtime_install_block_reason() -> str | None:
    if os.environ.get("NVBROADCAST_RUNTIME_SITE"):
        # Nix build: optional runtimes go into the user's data directory.
        return None'''

PIP_CMD = '''            _activate_runtime_site().mkdir(parents=True, exist_ok=True)
            cmd = [
                "@pip@",
                *install_args,
                "--target",
                str(RUNTIME_SITE),
                "--no-input",
                "--progress-bar",
                "off",
            ]'''

REPLACEMENTS = [
    ("CUDA_RUNTIME_PACKAGES = [", RUNTIME_SITE),
    (
        "def _runtime_install_block_reason() -> str | None:",
        BLOCK_GUARD,
    ),
    (
        '            cmd = [sys.executable, "-m", "pip", *install_args, "--progress-bar", "off"]',
        PIP_CMD,
    ),
]


def main() -> int:
    text = TARGET.read_text()
    for old, new in REPLACEMENTS:
        count = text.count(old)
        if count != 1:
            print(f"error: {TARGET}: expected 1 match, found {count}: {old[:60]!r}", file=sys.stderr)
            return 1
        text = text.replace(old, new)
    TARGET.write_text(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
