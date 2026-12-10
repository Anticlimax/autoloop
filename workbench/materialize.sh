#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 1 || -e ${1:-} ]]; then
  printf 'Usage: %s <new-checkout-path>\n' "$0" >&2
  exit 2
fi

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
upstream=${T3_SOURCE_URL:-https://github.com/pingdotgg/t3code.git}
revision=4a68c84103da3859d8b363a009216590b1b795ed

git init -q "$1"
git -C "$1" fetch --no-tags --depth=1 "$upstream" "$revision"
git -C "$1" checkout --quiet --detach FETCH_HEAD
test "$(git -C "$1" rev-parse HEAD)" = "$revision"
cp -a "$root/overlay/." "$1/"
