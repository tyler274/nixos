# Body of the `update-nvbroadcast` writeShellApplication in overlay.nix, which
# supplies the shebang, `set -euo pipefail`, the PATH, and runs ShellCheck.
#
#   Usage: nix run .#update-nvbroadcast [-- 1.5.5]
#
# Rewrites overlays/nvbroadcast/sources.json and wheels.json for the given tag
# (default: the latest GitHub release). Run from the checkout root. Needs
# network access: upstream pulls mediapipe, onnxruntime and OpenCV from PyPI,
# so the wheels are pinned by hash instead of built from source.

version="${1:-}"
sources_file="overlays/nvbroadcast/sources.json"
wheels_file="overlays/nvbroadcast/wheels.json"

die() {
  echo "error: $*" >&2
  exit 1
}

[[ -f "$sources_file" ]] ||
  die "$sources_file not found (run from the checkout root)"

if [ -z "$version" ]; then
  tag="$(
    curl -fsSL https://api.github.com/repos/Hkshoonya/nvidia-broadcast-linux/releases/latest |
      jq -r '.tag_name'
  )" || die "failed to query the latest release"
  version="${tag#v}"
fi

tarball="https://github.com/Hkshoonya/nvidia-broadcast-linux/archive/refs/tags/v${version}.tar.gz"
hash="$(nix store prefetch-file --json --unpack --name src "$tarball" | jq -r '.hash')" ||
  die "failed to prefetch $tarball"

printf '{\n  "version": "%s",\n  "tag": "v%s",\n  "hash": "%s"\n}\n' \
  "$version" "$version" "$hash" >"$sources_file"
echo "sources.json: nvbroadcast $version ($hash)" >&2

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# The wheel set is the project dependencies minus the macOS-only ones, plus the
# CPU ONNX Runtime extra. A dry-run install resolves the closure for CPython
# 3.13 on x86_64-linux; the report gives every wheel URL and sha256.
python - "$tarball" >"$work/requirements.txt" <<'PY'
import io
import sys
import tarfile
import tomllib
import urllib.request

with urllib.request.urlopen(sys.argv[1]) as response:
    data = response.read()
with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
    member = next(m for m in tar.getmembers() if m.name.endswith("/pyproject.toml"))
    project = tomllib.loads(tar.extractfile(member).read().decode())["project"]

for dep in project["dependencies"]:
    if "sys_platform == 'darwin'" in dep:
        continue
    print(dep)
print("onnxruntime>=1.24.4,<1.25")
PY

pip install --dry-run --ignore-installed \
  --report "$work/report.json" --target "$work/target" \
  --only-binary=:all: \
  --platform manylinux_2_28_x86_64 --platform manylinux_2_27_x86_64 \
  --platform manylinux_2_24_x86_64 --platform manylinux_2_17_x86_64 \
  --platform manylinux2014_x86_64 --platform linux_x86_64 \
  --python-version 3.13 --implementation cp --abi cp313 \
  -r "$work/requirements.txt" >&2 || die "pip could not resolve the wheel set"

python - "$work/report.json" "$wheels_file" <<'PY'
import base64
import json
import os
import sys
from urllib.parse import urlparse

report = json.load(open(sys.argv[1]))
skip = {"setuptools", "wheel"}
wheels = []
for item in report["install"]:
    info = item["download_info"]
    name = os.path.basename(urlparse(info["url"]).path)
    if name.split("-")[0].replace("_", "-").lower() in skip:
        continue
    sha = info["archive_info"]["hashes"]["sha256"]
    wheels.append(
        {
            "name": name,
            "url": info["url"],
            "hash": "sha256-" + base64.b64encode(bytes.fromhex(sha)).decode(),
        }
    )
wheels.sort(key=lambda w: w["name"])

data = {
    "_comment": [
        "Pinned wheels for the nvbroadcast Python environment (CPython 3.13,",
        "x86_64-linux, manylinux). The upstream app pulls mediapipe, onnxruntime",
        "and OpenCV from PyPI at install time; Nix cannot build mediapipe from",
        "source cheaply, so the exact wheel set is pinned here with hashes and",
        "pip installs it offline from the Nix store.",
        "Regenerate with `nix run .#update-nvbroadcast`.",
    ],
    "pythonVersion": "3.13",
    "packages": wheels,
}
with open(sys.argv[2], "w") as handle:
    json.dump(data, handle, indent=2)
    handle.write("\n")
print(f"wheels.json: {len(wheels)} wheels", file=sys.stderr)
PY
