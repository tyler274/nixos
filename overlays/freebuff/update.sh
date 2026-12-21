# Body of the `update-freebuff` writeShellApplication in overlay.nix, which
# supplies the shebang, `set -euo pipefail`, the PATH, and runs ShellCheck.
#
#   Usage: nix run .#update-freebuff [-- path/to/sources.json]
#
# The community repo's /releases/latest is the Codebuff CLI, not the desktop
# app. This lists releases, picks the newest freebuff-desktop-v* tag,
# prefetches the amd64 and arm64 debs, and rewrites sources.json. Run from
# the checkout root. Leaves the file untouched when the pin is already current.

sources="${1:-overlays/freebuff/sources.json}"
api_url="https://api.github.com/repos/CodebuffAI/codebuff-community/releases"

[[ -f "$sources" ]] || {
  echo "error: $sources not found (run from the checkout root or pass the path)" >&2
  exit 1
}

# /releases is ordered by created_at, and every desktop tag shares one
# created_at, so the newest desktop release is not on the first page that
# contains a freebuff-desktop-v* tag. Page through the whole list, then
# pick the highest version. Desktop builds are published as prereleases.
releases="[]"
page=1
while ((page <= 30)); do
  json=$(curl -fsSL -H 'Accept: application/vnd.github+json' "$api_url?per_page=100&page=$page") || {
    echo "error: failed to fetch $api_url page $page" >&2
    exit 1
  }
  jq -e 'type == "array"' <<<"$json" >/dev/null || {
    echo "error: unexpected GitHub response on page $page" >&2
    exit 1
  }
  count=$(jq 'length' <<<"$json")
  releases=$(jq -s '.[0] + .[1]' <(printf '%s' "$releases") <(printf '%s' "$json"))
  if ((count < 100)); then
    break
  fi
  page=$((page + 1))
done

if ((page > 30)) && ((count == 100)); then
  echo "error: more than 30 pages of releases; refusing to pick a version from a partial list" >&2
  exit 1
fi

release=$(jq -c '
  [ .[]
    | select(.draft | not)
    | select(.tag_name | test("^freebuff-desktop-v[0-9]+(\\.[0-9]+)+$"))
  ]
  | sort_by(.tag_name | ltrimstr("freebuff-desktop-v") | split(".") | map(tonumber))
  | last
' <<<"$releases")

[[ "$release" != "null" && -n "$release" ]] || {
  echo "error: no freebuff-desktop-v* release found" >&2
  exit 1
}

tag=$(jq -er '.tag_name' <<<"$release")
new_version="${tag#freebuff-desktop-v}"
[[ "$new_version" =~ ^[0-9]+(\.[0-9]+)+$ ]] || {
  echo "error: unexpected tag_name: $tag" >&2
  exit 1
}

current=$(jq -er '.version' "$sources")
if [[ "$new_version" == "$current" ]]; then
  echo "already up to date ($current)" >&2
  exit 0
fi

echo "freebuff: $current -> $new_version" >&2

new_sources="{}"
for pair in x86_64-linux:amd64 aarch64-linux:arm64; do
  IFS=: read -r sys arch <<<"$pair"
  url=$(jq -er --arg arch "$arch" --arg ver "$new_version" '
    .assets[]
    | select(.name == ("Freebuff-" + $ver + "-linux-" + $arch + ".deb"))
    | .browser_download_url
  ' <<<"$release")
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
