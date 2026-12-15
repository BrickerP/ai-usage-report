#!/usr/bin/env bash
# Verify leftover generated-file git conflicts cannot stall publish.sh.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
PUBLISH_SH="$REPO_ROOT/scripts/publish.sh"

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }
pass() { printf 'PASS: %s\n' "$*"; }

setup_git_identity() {
  git config user.name "ai-usage-test"
  git config user.email "ai-usage-test@example.com"
}

init_report_repo() {
  local dir="$1"
  mkdir -p "$dir/public/machines" "$dir/scripts"
  printf '{"v":1}\n' > "$dir/public/machines/mac.json"
  printf '{"generatedAt":"2026-08-22T00:00:00+08:00","days":[]}\n' > "$dir/public/usage.json"
  cp "$PUBLISH_SH" "$dir/scripts/publish.sh"
  printf 'base\n' > "$dir/scripts/keep.txt"
  git -C "$dir" init -q -b main
  git -C "$dir" config user.name "ai-usage-test"
  git -C "$dir" config user.email "ai-usage-test@example.com"
  git -C "$dir" add public scripts
  git -C "$dir" commit -qm "seed"
}

source_publish_lib() {
  export AI_USAGE_PUBLISH_SOURCE_ONLY=1
  # shellcheck source=../scripts/publish.sh
  source "$PUBLISH_SH"
  AI_USAGE_MACHINE_ID="mac"
  REMOTE_NAME="origin"
  PUBLISH_BRANCH="main"
}

TMP="$(mktemp -d "${TMPDIR:-/tmp}/ai-usage-git-recovery.XXXXXX")"
trap 'rm -rf -- "$TMP"' EXIT

# --- leftover unmerged machine json keeps valid worktree ---
repo="$TMP/unmerged"
init_report_repo "$repo"
git -C "$repo" checkout -q -b other
printf '{"v":2}\n' > "$repo/public/machines/mac.json"
git -C "$repo" add public/machines/mac.json
git -C "$repo" commit -qm "other"
git -C "$repo" checkout -q main
printf '{"v":3}\n' > "$repo/public/machines/mac.json"
git -C "$repo" add public/machines/mac.json
git -C "$repo" commit -qm "main"
git -C "$repo" merge --no-commit other >/dev/null 2>&1 || true
printf '{"v":3,"kept":true}\n' > "$repo/public/machines/mac.json"
[[ -n "$(git -C "$repo" diff --name-only --diff-filter=U)" ]] || fail "expected unmerged machine json"

(
  cd "$repo"
  source_publish_lib
  ROOT="$repo"
  recover_leftover_generated_git_state
)
[[ -z "$(git -C "$repo" diff --name-only --diff-filter=U)" ]] || fail "unmerged machine json was not cleared"
python3 - "$repo/public/machines/mac.json" <<'PY' || fail "worktree machine json was not kept"
import json, sys
d=json.load(open(sys.argv[1]))
assert d=={"v":3,"kept":True}, d
PY
pass "leftover unmerged machine json is cleared and valid worktree is kept"

# --- leftover unmerged non-generated file is refused ---
repo="$TMP/unexpected"
init_report_repo "$repo"
git -C "$repo" checkout -q -b other
printf 'theirs\n' > "$repo/scripts/keep.txt"
git -C "$repo" add scripts/keep.txt
git -C "$repo" commit -qm "other"
git -C "$repo" checkout -q main
printf 'ours\n' > "$repo/scripts/keep.txt"
git -C "$repo" add scripts/keep.txt
git -C "$repo" commit -qm "main"
git -C "$repo" merge --no-commit other >/dev/null 2>&1 || true
[[ -n "$(git -C "$repo" diff --name-only --diff-filter=U)" ]] || fail "expected unmerged script"

if (
  cd "$repo"
  source_publish_lib
  ROOT="$repo"
  recover_leftover_generated_git_state
); then
  fail "recover should refuse non-generated unmerged paths"
fi
pass "leftover non-generated conflict is refused"

# --- leftover generated-only auto-stash is dropped ---
repo="$TMP/stash"
init_report_repo "$repo"
printf '{"v":9}\n' > "$repo/public/machines/mac.json"
git -C "$repo" stash push -u -m "publish.sh auto-stash 2026-08-22T16:06Z" -- public/machines/mac.json >/dev/null
[[ -n "$(git -C "$repo" stash list)" ]] || fail "expected auto-stash"
(
  cd "$repo"
  source_publish_lib
  ROOT="$repo"
  recover_leftover_generated_git_state
)
[[ -z "$(git -C "$repo" stash list)" ]] || fail "generated auto-stash was not dropped"
pass "leftover generated auto-stash is dropped"

# --- pull_latest restores local machine fragment across a remote update ---
origin="$TMP/origin.git"
git init -q --bare "$origin"
git -C "$origin" symbolic-ref HEAD refs/heads/main
repo="$TMP/pull"
init_report_repo "$repo"
git -C "$repo" remote add origin "$origin"
git -C "$repo" push -q origin main
# remote advances usage.json
work="$TMP/origin-work"
git clone -q -b main "$origin" "$work"
printf '{"generatedAt":"2026-08-24T00:00:00+08:00","days":[],"from":"remote"}\n' > "$work/public/usage.json"
printf '{"v":1,"collected_at":"2026-08-23T00:00:00+00:00"}\n' > "$work/public/machines/mac.json"
git -C "$work" add public/usage.json public/machines/mac.json
git -C "$work" -c user.name=ai-usage-test -c user.email=ai-usage-test@example.com commit -qm "remote usage"
git -C "$work" push -q origin main

printf '{"v":42,"local":true,"collected_at":"2026-08-24T01:00:00+00:00"}\n' > "$repo/public/machines/mac.json"
git -C "$repo" fetch -q origin
(
  cd "$repo"
  source_publish_lib
  ROOT="$repo"
  AI_USAGE_MACHINE_ID="mac"
  PULL_RETRY_ATTEMPTS=1
  PULL_RETRY_DELAY_SECONDS=0
  pull_latest
)
python3 - "$repo/public/machines/mac.json" "$repo/public/usage.json" <<'PY' || fail "pull_latest did not restore fragment and usage"
import json, sys
machine=json.load(open(sys.argv[1]))
usage=json.load(open(sys.argv[2]))
assert machine=={
    "v":42,
    "local":True,
    "collected_at":"2026-08-24T01:00:00+00:00",
}, machine
assert usage["from"]=="remote", usage
PY
pass "pull_latest restores local machine fragment after remote pull"

# --- A local card refresh needs only a checkout and the published ledger. ---
repo="$TMP/cards"
git clone -q -b main "$origin" "$repo"
head_before="$(git -C "$repo" rev-parse HEAD)"
export TEST_NPM_CALLS="$TMP/npm-events.log"
cat > "$TMP/cards-env.sh" <<'SH'
npm() {
  printf '%s\n' "$*" >> "$TEST_NPM_CALLS"
  [[ "$*" == "run generate:readme-cards" ]] || return 99
  for theme in light dark; do
    printf '<svg/>\n' > "public/ai-usage-card-$theme.svg"
  done
}
SH
BASH_ENV="$TMP/cards-env.sh" bash "$repo/scripts/publish.sh" --skip-collect --skip-push
[[ "$(cat "$TEST_NPM_CALLS")" == "run generate:readme-cards" ]] || fail "unexpected publisher npm calls"
[[ ! -e "$repo/docs" && ! -e "$repo/node_modules" ]] || fail "publisher created a frontend build"
[[ -s "$repo/public/ai-usage-card-dark.svg" && -s "$repo/public/ai-usage-card-light.svg" ]] || fail "missing cards"
[[ "$(git -C "$repo" rev-parse HEAD)" == "$head_before" ]] || fail "skip-push created a commit"
pass "skip-collect and skip-push only refresh local cards"

printf 'All publish git recovery tests passed.\n'
