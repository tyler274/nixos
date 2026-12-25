# Body of the `update-vodka` writeShellApplication in overlay.nix, which
# supplies the shebang, `set -euo pipefail`, the PATH, and runs ShellCheck.
#
#   Usage: nix run .#update-vodka [-- path/to/sources.json]
#
# Queries git.gtahub.st for the latest VODKA release, verifies the
# vodka-linux-x86_64.tar.gz checksum against both SHA256SUMS.txt and a Nix
# prefetch, and rewrites sources.json in place. Run from the checkout root.
# Leaves the file untouched when the pin is already current.

sources="${1:-overlays/vodka/sources.json}"
api_url="https://git.gtahub.st/api/v1/repos/github/git.vodka.build--skuza--vodka/releases/latest"
asset_name="vodka-linux-x86_64.tar.gz"

die() {
  echo "error: $*" >&2
  exit 1
}

[[ -f "$sources" ]] ||
  die "sources file not found: $sources (run from the checkout root or pass the path)"

echo "Fetching $api_url ..." >&2
json="$(curl -fsSL "$api_url")" || die "failed to fetch $api_url"

jq -e '.tag_name and (.assets | type == "array")' <<<"$json" >/dev/null ||
  die "unexpected release response: $(head -c 300 <<<"$json")"

tag="$(jq -r '.tag_name' <<<"$json")"
new_version="${tag#v}"
[[ -n "$new_version" ]] || die "empty version parsed from tag_name=$tag"

current_version="$(jq -r '.version' "$sources")"
if [[ "$new_version" == "$current_version" ]]; then
  echo "vodka is already up to date at $current_version"
  exit 0
fi

new_url="$(jq -r --arg n "$asset_name" '.assets[] | select(.name == $n) | .browser_download_url' <<<"$json")"
sums_url="$(jq -r '.assets[] | select(.name == "SHA256SUMS.txt") | .browser_download_url' <<<"$json")"

[[ -n "$new_url" && "$new_url" != "null" ]] || die "missing $asset_name asset in $tag"
[[ -n "$sums_url" && "$sums_url" != "null" ]] || die "missing SHA256SUMS.txt asset in $tag"

# The checksum file has CRLF line endings, so strip the carriage returns
# before matching the asset name.
sums="$(curl -fsSL "$sums_url" | tr -d '\r')" || die "failed to fetch $sums_url"
expected_hex="$(awk -v name="$asset_name" '$2 == name { print $1; exit }' <<<"$sums")"
[[ "$expected_hex" =~ ^[0-9a-f]{64}$ ]] ||
  die "could not find sha256 for $asset_name in SHA256SUMS.txt"

expected_sri="$(nix hash convert --hash-algo sha256 --to sri "$expected_hex")"

echo "Prefetching $new_url ..." >&2
prefetched_sri="$(nix store prefetch-file --json --hash-type sha256 "$new_url" | jq -r '.hash')"
[[ "$prefetched_sri" == "$expected_sri" ]] ||
  die "hash mismatch: SHA256SUMS.txt says $expected_sri, prefetch got $prefetched_sri"

tmp="$(mktemp "${sources}.XXXXXX")"
trap 'rm -f "$tmp"' EXIT

jq -n \
  --arg version "$new_version" \
  --arg url "$new_url" \
  --arg hash "$expected_sri" \
  '{ version: $version, url: $url, hash: $hash }' >"$tmp"

mv "$tmp" "$sources"
trap - EXIT
echo "Updated vodka: $current_version -> $new_version ($expected_sri)"
