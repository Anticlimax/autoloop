#!/usr/bin/env bash
set -euo pipefail

fail() {
  printf '%s\n' "$*" >&2
  exit 1
}

limit=
if (( $# )); then
  if [[ $# != 2 || $1 != --assert-modified-below || ! ${2:-} =~ ^[0-9]+$ ]]; then
    printf 'Usage: %s [--assert-modified-below N]\n' "$0" >&2
    exit 2
  fi
  limit=$2
fi

repo=$(git -C "$(dirname "$0")" rev-parse --show-toplevel)
ancestor=$(git -C "$repo" rev-parse --verify '4a68c841^{commit}')
integration=$(git -C "$repo" rev-parse --verify '"${AUTOLOOP_INTEGRATION_REF:-HEAD}^{commit}"')
upstream=$(git -C "$repo" rev-parse --verify 'refs/remotes/upstream/main^{commit}')
registry="$repo/docs/operations/autoloop-upstream.md"

scratch=$(mktemp -d "$(dirname "$repo")/.autoloop-upstream-check.XXXXXX")
worktree="$scratch/merge"
worktree_added=false
cleanup() {
  local status=$?
  if $worktree_added && ! git -C "$repo" worktree remove --force "$worktree"; then
    printf 'Could not remove trial worktree: %s\n' "$worktree" >&2
    exit 1
  fi
  rm -rf "$scratch" || exit 1
  exit "$status"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

export LC_ALL=C
git -C "$repo" diff --name-status "$ancestor" "$integration" > "$scratch/diff"
awk -F '\t' '$1 == "M" { print $2 }' "$scratch/diff" | sort > "$scratch/modified"
modified_count=$(awk 'END { print NR }' "$scratch/modified")
printf 'modified_upstream_files: %s\n' "$modified_count"

awk -F '`' '/^- `[^`]+` — / { print $2 }' "$registry" | sort > "$scratch/registered"
if ! diff -u "$scratch/modified" "$scratch/registered"; then
  printf 'Review the registry differences above against the selected baseline.\n'
fi
if [[ -n $limit ]] && ! awk -v count="$modified_count" -v limit="$limit" 'BEGIN { exit !(count < limit) }'; then
  fail "Expected fewer than $limit modified upstream files, found $modified_count."
fi

printf 'integration: %s\nupstream: %s\n' "$integration" "$upstream"
git -C "$repo" -c core.hooksPath=/dev/null worktree add --quiet --detach "$worktree" "$integration"
worktree_added=true

if ! git -C "$worktree" -c core.hooksPath=/dev/null -c rerere.enabled=false \
  merge --no-commit --no-ff "$upstream" > "$scratch/merge.log" 2>&1; then
  git -C "$worktree" diff --name-only --diff-filter=U > "$scratch/conflicts"
  if [[ ! -s "$scratch/conflicts" ]]; then
    cat "$scratch/merge.log" >&2
    fail 'Trial merge failed without recording conflicted files.'
  fi
  printf 'Trial merge conflicts:\n'
  while IFS= read -r path; do
    label=unregistered
    if grep -Fxq -- "$path" "$scratch/registered"; then
      label=registered
    fi
    printf '  [%s] %s\n' "$label" "$path"
  done < "$scratch/conflicts"
  printf 'Typecheck and AutoLoop tests skipped because the merge has unresolved conflicts.\n'
  exit 1
fi

printf 'Trial merge completed without conflicts.\n'
vp=$(command -v vp) || fail 'Vite+ (vp) is required to check a clean trial merge.'
cd "$worktree"
"$vp" i --frozen-lockfile -- --yes

check_status=0
"$vp" run --filter t3 --filter @t3tools/web --filter @t3tools/mobile \
  --filter @t3tools/client-runtime typecheck || check_status=1
"$vp" test run \
  apps/server/src/autoloop/ \
  apps/server/src/mcp/toolkits/autoloop/ \
  apps/server/src/orchestration-v2/ThreadLaunchService.test.ts \
  packages/client-runtime/src/state/autoloop.test.ts \
  apps/web/src/components/autoloop/ || check_status=1
exit "$check_status"
