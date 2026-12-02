#!/usr/bin/env bash
# Print the latest non-draft, non-prerelease GitHub release version (without the
# leading "v") matching ^v[0-9]+\.[0-9]+\.[0-9]+$ that actually has the named
# asset attached. Used when upstream release CI can publish a tag/release whose
# goreleaser job timed out before uploading binaries.

set -euo pipefail

if [[ $# -ne 2 ]]; then
  echo "usage: $0 <owner/repo> <asset-name>" >&2
  exit 2
fi

repo="$1"
asset="$2"
token="${NVCHECKER_GITHUB_TOKEN:-${GH_TOKEN:-${GITHUB_TOKEN:-}}}"

curl_args=(
  -fsSL
  -H "Accept: application/vnd.github+json"
  -H "X-GitHub-Api-Version: 2022-11-28"
)
if [[ -n "$token" ]]; then
  curl_args+=(-H "Authorization: Bearer $token")
fi

version="$(
  curl "${curl_args[@]}" "https://api.github.com/repos/${repo}/releases?per_page=30" \
    | jq -er --arg asset "$asset" '
        [
          .[]
          | select(
              .draft == false
              and .prerelease == false
              and (.tag_name | test("^v[0-9]+\\.[0-9]+\\.[0-9]+$"))
              and ([.assets[].name] | index($asset))
            )
        ][0].tag_name
        | ltrimstr("v")
      '
)"

printf '%s\n' "$version"
