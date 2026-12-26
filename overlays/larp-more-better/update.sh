# Body of the `update-larp-more-better` writeShellApplication in overlay.nix,
# which supplies the shebang and `set -euo pipefail`.
#
#   Usage: nix run .#update-larp-more-better [-- 0.9.0]
#
# Rewrites overlays/larp-more-better/sources.json for the given version
# (default: the latest GitHub release). Run from the checkout root.

version="${1:-}"
sources_file="overlays/larp-more-better/sources.json"

die() {
  echo "error: $*" >&2
  exit 1
}

[[ -f "$sources_file" ]] ||
  die "$sources_file not found (run from the checkout root)"

if [ -z "$version" ]; then
  tag="$(
    curl -fsSL https://api.github.com/repos/larp-more-better/larp-more-better/releases/latest |
      jq -r '.tag_name'
  )" || die "failed to query the latest release"
  version="${tag#v}"
fi

url="$(
  curl -fsSL "https://api.github.com/repos/larp-more-better/larp-more-better/releases/tags/v${version}" |
    jq -r '[.assets[].browser_download_url | select(endswith(".zip"))][0] // empty'
)" || die "failed to query release v${version}"
[[ -n "$url" ]] || die "release v${version} has no .zip asset"

hash="$(nix store prefetch-file --json --name src "$url" | jq -r '.hash')" ||
  die "failed to prefetch $url"

printf '{\n  "version": "%s",\n  "tag": "v%s",\n  "url": "%s",\n  "hash": "%s"\n}\n' \
  "$version" "$version" "$url" "$hash" >"$sources_file"
echo "sources.json: larp-more-better $version ($hash)" >&2
