# Body of the `update-codex` writeShellApplication in overlay.nix, which
# supplies the shebang, `set -euo pipefail`, the PATH, and runs ShellCheck.
#
#   Usage: nix run .#update-codex [-- path/to/sources.json]
#
# Queries GitHub for the latest non-prerelease openai/codex release (rust-v*),
# prefetches the x86_64 and aarch64 musl package bundles (cross-checking GitHub's
# digest when present), and rewrites sources.json. Run from the checkout root.
# Leaves the file untouched when the pin is already current.

sources="${1:-overlays/codex/sources.json}"
api_url="https://api.github.com/repos/openai/codex/releases/latest"

die() {
  echo "error: $*" >&2
  exit 1
}

[[ -f "$sources" ]] ||
  die "sources file not found: $sources (run from the checkout root or pass the path)"

echo "Fetching $api_url ..." >&2
json="$(curl -fsSL -H 'Accept: application/vnd.github+json' "$api_url")" ||
  die "failed to fetch $api_url"

jq -e '.tag_name and (.assets | type == "array")' <<<"$json" >/dev/null ||
  die "unexpected GitHub response: $(head -c 300 <<<"$json")"

tag="$(jq -r '.tag_name' <<<"$json")"
version="${tag#rust-v}"
[[ -n "$version" && "$version" != "$tag" ]] ||
  die "unexpected tag_name (expected rust-v*): $tag"

current_version="$(jq -r '.version' "$sources")"
if [[ "$version" == "$current_version" ]]; then
  echo "codex is already up to date at $current_version"
  exit 0
fi

new_sources="{}"
for pair in \
  x86_64-linux:codex-package-x86_64-unknown-linux-musl.tar.gz \
  aarch64-linux:codex-package-aarch64-unknown-linux-musl.tar.gz; do
  IFS=: read -r sys asset <<<"$pair"
  url="$(jq -r --arg n "$asset" '.assets[] | select(.name == $n) | .browser_download_url' <<<"$json")"
  digest="$(jq -r --arg n "$asset" '.assets[] | select(.name == $n) | .digest // ""' <<<"$json")"
  [[ -n "$url" && "$url" != "null" ]] || die "missing $asset in $tag"

  echo "Prefetching $url ..." >&2
  hash="$(nix store prefetch-file --json --hash-type sha256 "$url" | jq -r '.hash')"
  if [[ "$digest" == sha256:* ]]; then
    expected_sri="$(nix hash convert --hash-algo sha256 --to sri "${digest#sha256:}")"
    [[ "$hash" == "$expected_sri" ]] ||
      die "hash mismatch for $asset: GitHub digest says $expected_sri, prefetch got $hash"
  fi

  new_sources="$(jq --arg sys "$sys" --arg url "$url" --arg hash "$hash" \
    '. + {($sys): {url: $url, hash: $hash}}' <<<"$new_sources")"
done

tmp="$(mktemp "${sources}.XXXXXX")"
trap 'rm -f "$tmp"' EXIT

jq -n \
  --arg version "$version" \
  --arg tag "$tag" \
  --argjson sources "$new_sources" \
  '{ version: $version, tag: $tag, sources: $sources }' >"$tmp"

mv "$tmp" "$sources"
trap - EXIT
echo "Updated codex: $current_version -> $version ($tag)"
