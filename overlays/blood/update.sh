# Body of the `update-blood` writeShellApplication in overlay.nix, which
# supplies the shebang, `set -euo pipefail`, the PATH, and runs ShellCheck.
#
#   Usage: nix run .#update-blood [-- path/to/sources.json]
#
# Queries GitHub for the latest non-draft, non-prerelease anomalyco/blood
# compiler release matching ^v[0-9]+\.[0-9]+\.[0-9]+$ (ignoring separate tool
# releases like blood-tools-v* or btoml-v*), prefetches the x86_64 and arm64
# Linux tarballs, cross-checks SHA256SUMS.txt and GitHub's digest when present,
# and rewrites sources.json. Run from the checkout root. Leaves the file
# untouched when the pin is already current.

sources="${1:-overlays/blood/sources.json}"
repo_api="https://api.github.com/repos/anomalyco/blood/releases"
tag_re='^v[0-9]+\.[0-9]+\.[0-9]+$'

die() {
  echo "error: $*" >&2
  exit 1
}

is_compiler_release() {
  local rel_json="$1"
  local tag ver asset
  tag="$(jq -r '.tag_name // ""' <<<"$rel_json")"
  [[ "$tag" =~ $tag_re ]] || return 1
  ver="${tag#v}"
  asset="blood-${ver}-linux-x86_64.tar.gz"
  jq -e --arg n "$asset" '(.assets // []) | any(.name == $n)' <<<"$rel_json" >/dev/null
}

[[ -f "$sources" ]] ||
  die "sources file not found: $sources (run from the checkout root or pass the path)"

echo "Fetching ${repo_api}/latest ..." >&2
json="$(curl -fsSL -H 'Accept: application/vnd.github+json' "${repo_api}/latest")" ||
  die "failed to fetch ${repo_api}/latest"

if ! is_compiler_release "$json"; then
  echo "Latest release is not a Blood compiler release; scanning ${repo_api}?per_page=100 ..." >&2
  releases="$(curl -fsSL -H 'Accept: application/vnd.github+json' "${repo_api}?per_page=100")" ||
    die "failed to fetch ${repo_api}?per_page=100"
  json="$(jq -c '
    [ .[]
      | select((.draft | not) and (.prerelease | not))
      | select((.tag_name // "") | test("^v[0-9]+\\.[0-9]+\\.[0-9]+$"))
      | select((.tag_name | ltrimstr("v")) as $v | (.assets // []) | any(.name == ("blood-" + $v + "-linux-x86_64.tar.gz")))
    ] | .[0] // empty
  ' <<<"$releases")"
  [[ -n "$json" ]] || die "no compiler release matching $tag_re found in recent releases"
fi

tag="$(jq -r '.tag_name' <<<"$json")"
version="${tag#v}"
[[ -n "$version" && "$version" != "$tag" ]] ||
  die "unexpected tag_name (expected vX.Y.Z): $tag"

current_version="$(jq -r '.version' "$sources")"
if [[ "$version" == "$current_version" ]]; then
  echo "blood is already up to date at $current_version"
  exit 0
fi

tmpdir="$(mktemp -d)"
trap 'rm -rf "$tmpdir"' EXIT

sums_url="$(jq -r '.assets[] | select(.name == "SHA256SUMS.txt") | .browser_download_url' <<<"$json")"
sums_file=""
if [[ -n "$sums_url" && "$sums_url" != "null" ]]; then
  echo "Fetching $sums_url ..." >&2
  sums_file="$tmpdir/SHA256SUMS.txt"
  curl -fsSL -o "$sums_file" "$sums_url" || die "failed to fetch $sums_url"
fi

new_sources="{}"
for pair in \
  "x86_64-linux:blood-${version}-linux-x86_64.tar.gz" \
  "aarch64-linux:blood-${version}-linux-arm64.tar.gz"; do
  IFS=: read -r sys asset <<<"$pair"
  url="$(jq -r --arg n "$asset" '.assets[] | select(.name == $n) | .browser_download_url' <<<"$json")"
  digest="$(jq -r --arg n "$asset" '.assets[] | select(.name == $n) | .digest // ""' <<<"$json")"
  [[ -n "$url" && "$url" != "null" ]] || die "missing $asset in $tag"

  echo "Prefetching $url ..." >&2
  hash="$(nix store prefetch-file --json --hash-type sha256 "$url" | jq -r '.hash')"

  if [[ -n "$sums_file" ]]; then
    sums_hex="$(awk -v a="$asset" '$2 == a { print $1; exit }' "$sums_file")"
    [[ -n "$sums_hex" ]] || die "missing checksum for $asset in SHA256SUMS.txt"
    expected_sri="$(nix hash convert --hash-algo sha256 --to sri "$sums_hex")"
    [[ "$hash" == "$expected_sri" ]] ||
      die "hash mismatch for $asset: SHA256SUMS.txt says $expected_sri, prefetch got $hash"
  fi

  if [[ "$digest" == sha256:* ]]; then
    expected_sri="$(nix hash convert --hash-algo sha256 --to sri "${digest#sha256:}")"
    [[ "$hash" == "$expected_sri" ]] ||
      die "hash mismatch for $asset: GitHub digest says $expected_sri, prefetch got $hash"
  fi

  new_sources="$(jq --arg sys "$sys" --arg url "$url" --arg hash "$hash" \
    '. + {($sys): {url: $url, hash: $hash}}' <<<"$new_sources")"
done

tmp="$(mktemp "${sources}.XXXXXX")"
trap 'rm -rf "$tmpdir"; rm -f "$tmp"' EXIT

jq -n \
  --arg version "$version" \
  --arg tag "$tag" \
  --argjson sources "$new_sources" \
  '{ version: $version, tag: $tag, sources: $sources }' >"$tmp"

mv "$tmp" "$sources"
rm -rf "$tmpdir"
trap - EXIT
echo "Updated blood: $current_version -> $version ($tag)"
