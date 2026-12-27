# Body of the `update-vicelauncher` writeShellApplication in overlay.nix, which
# supplies the shebang and `set -euo pipefail`.
#
#   Usage: nix run .#update-vicelauncher [-- 3.0.0]
#
# Rewrites overlays/vicelauncher/sources.json for the given version (default:
# the latest GitHub release). Run from the checkout root.

version="${1:-}"
sources_file="overlays/vicelauncher/sources.json"

die() {
  echo "error: $*" >&2
  exit 1
}

[[ -f "$sources_file" ]] ||
  die "$sources_file not found (run from the checkout root)"

if [ -z "$version" ]; then
  tag="$(
    curl -fsSL https://api.github.com/repos/LuckyHead11/ViceLauncher/releases/latest |
      jq -r '.tag_name'
  )" || die "failed to query the latest release"
  version="${tag#v}"
fi

url="$(
  curl -fsSL "https://api.github.com/repos/LuckyHead11/ViceLauncher/releases/tags/v${version}" |
    jq -r '[.assets[].browser_download_url | select(endswith("-linux-x86_64.tar.gz"))][0] // empty'
)" || die "failed to query release v${version}"
[[ -n "$url" ]] || die "release v${version} has no -linux-x86_64.tar.gz asset"

hash="$(nix store prefetch-file --json --name src "$url" | jq -r '.hash')" ||
  die "failed to prefetch $url"

printf '{\n  "version": "%s",\n  "tag": "v%s",\n  "url": "%s",\n  "hash": "%s"\n}\n' \
  "$version" "$version" "$url" "$hash" >"$sources_file"
echo "sources.json: vicelauncher $version ($hash)" >&2
