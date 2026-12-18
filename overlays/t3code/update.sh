# Body of the `update-t3code` writeShellApplication in overlay.nix, which
# supplies the shebang, `set -euo pipefail`, the PATH, and runs ShellCheck.
#
#   Usage: nix run .#update-t3code [-- path/to/sources.json]
#
# Queries GitHub for the latest pingdotgg/t3code release, prefetches the
# amd64 and arm64 debs, and rewrites sources.json. Run from the checkout
# root. Leaves the file untouched when the pin is already current.

sources="${1:-overlays/t3code/sources.json}"
api_url="https://api.github.com/repos/pingdotgg/t3code/releases/latest"

[[ -f "$sources" ]] || {
  echo "error: $sources not found (run from the checkout root or pass the path)" >&2
  exit 1
}

json=$(curl -fsSL -H 'Accept: application/vnd.github+json' "$api_url") || {
  echo "error: failed to fetch $api_url" >&2
  exit 1
}

tag=$(jq -er '.tag_name' <<<"$json")
new_version="${tag#[vV]}"
[[ "$new_version" =~ ^[0-9]+(\.[0-9]+)+$ ]] || {
  echo "error: unexpected tag_name: $tag" >&2
  exit 1
}

current=$(jq -er '.version' "$sources")
if [[ "$new_version" == "$current" ]]; then
  echo "already up to date ($current)" >&2
  exit 0
fi

echo "t3code: $current -> $new_version" >&2

new_sources="{}"
for pair in x86_64-linux:amd64 aarch64-linux:arm64; do
  IFS=: read -r sys arch <<<"$pair"
  url=$(jq -er --arg arch "$arch" --arg ver "$new_version" '
    .assets[]
    | select(.name == ("T3-Code-" + $ver + "-" + $arch + ".deb"))
    | .browser_download_url
  ' <<<"$json")
  echo "  prefetching $url" >&2
  hash=$(nix --extra-experimental-features nix-command store prefetch-file --json "$url" | jq -er '.hash')
  [[ "$hash" == sha256-* ]] || {
    echo "error: prefetch did not yield an sha256 SRI hash: $hash" >&2
    exit 1
  }
  new_sources=$(jq --arg sys "$sys" --arg url "$url" --arg hash "$hash" \
    '. + {($sys): {url: $url, hash: $hash}}' <<<"$new_sources")
done

jq --arg v "$new_version" --argjson s "$new_sources" \
  '{version: $v, sources: $s}' <<<"$(cat "$sources")" >"$sources.tmp"
mv "$sources.tmp" "$sources"

echo "Updated $sources to $new_version"
