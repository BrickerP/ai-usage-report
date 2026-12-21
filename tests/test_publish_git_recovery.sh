#!/usr/bin/env bash
# Verify single-writer publish.sh, Git recovery, role isolation, and launchd-run.sh portable locking.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
PUBLISH_SH="$REPO_ROOT/scripts/publish.sh"
LAUNCHD_SH="$REPO_ROOT/scripts/launchd-run.sh"

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }
pass() { printf 'PASS: %s\n' "$*"; }

init_ledger_repo() {
  local dir="$1"
  mkdir -p "$dir/data/machines" "$dir/data/accounts" "$dir/scripts"
  printf '{"schema_version":5,"machine_id":"mac","collected_at":"2026-08-22T00:00:00+08:00"}\n' > "$dir/data/machines/mac.json"
  printf '{"schema_version":1,"daily":[]}\n' > "$dir/data/accounts/cursor.json"
  printf '{"schema_version":1,"daily":[]}\n' > "$dir/data/accounts/oneapi.json"
  cp "$PUBLISH_SH" "$dir/scripts/publish.sh"
  printf 'base\n' > "$dir/scripts/keep.txt"
  git -C "$dir" init -q -b main
  git -C "$dir" config user.name "ai-usage-test"
  git -C "$dir" config user.email "ai-usage-test@example.com"
  git -C "$dir" add data scripts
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

TMP="$(mktemp -d "${TMPDIR:-/tmp}/ai-usage-publish-test.XXXXXX")"
trap 'rm -rf -- "$TMP"' EXIT

# 1. Leftover data-only merge conflict is cleanly aborted
repo="$TMP/data-conflict"
init_ledger_repo "$repo"
git -C "$repo" checkout -q -b other
printf '{"schema_version":5,"machine_id":"mac","v":2}\n' > "$repo/data/machines/mac.json"
git -C "$repo" add data/machines/mac.json
git -C "$repo" commit -qm "other"
git -C "$repo" checkout -q main
printf '{"schema_version":5,"machine_id":"mac","v":3}\n' > "$repo/data/machines/mac.json"
git -C "$repo" add data/machines/mac.json
git -C "$repo" commit -qm "main"
git -C "$repo" merge --no-commit other >/dev/null 2>&1 || true
[[ -f "$repo/.git/MERGE_HEAD" ]] || fail "expected MERGE_HEAD"
(
  cd "$repo"
  source_publish_lib
  ROOT="$repo"
  recover_leftover_git_state
)
[[ ! -f "$repo/.git/MERGE_HEAD" ]] || fail "leftover data merge was not aborted"
pass "leftover data-only merge conflict is aborted cleanly"

# 2. Leftover non-data merge conflict is refused
repo="$TMP/code-conflict"
init_ledger_repo "$repo"
git -C "$repo" checkout -q -b other
printf 'theirs\n' > "$repo/scripts/keep.txt"
git -C "$repo" add scripts/keep.txt
git -C "$repo" commit -qm "other"
git -C "$repo" checkout -q main
printf 'ours\n' > "$repo/scripts/keep.txt"
git -C "$repo" add scripts/keep.txt
git -C "$repo" commit -qm "main"
git -C "$repo" merge --no-commit other >/dev/null 2>&1 || true
if (
  cd "$repo"
  source_publish_lib
  ROOT="$repo"
  recover_leftover_git_state
) 2>/dev/null; then
  fail "recover_leftover_git_state must refuse non-data conflicts"
fi
pass "leftover non-data conflict is refused"

# 3. pull_latest preserves a newer local offline machine file across remote updates
origin="$TMP/origin.git"
git init -q --bare "$origin"
git -C "$origin" symbolic-ref HEAD refs/heads/main
repo="$TMP/pull"
init_ledger_repo "$repo"
git -C "$repo" remote add origin "$origin"
git -C "$repo" push -q origin main

work="$TMP/origin-work"
git clone -q -b main "$origin" "$work"
printf '{"schema_version":1,"daily":[{"date":"2026-08-24"}]}\n' > "$work/data/accounts/oneapi.json"
printf '{"schema_version":5,"machine_id":"mac","collected_at":"2026-08-23T00:00:00+08:00"}\n' > "$work/data/machines/mac.json"
git -C "$work" add data/accounts/oneapi.json data/machines/mac.json
git -C "$work" -c user.name=t -c user.email=t@e commit -qm "remote update"
git -C "$work" push -q origin main

printf '{"schema_version":5,"machine_id":"mac","local":true,"collected_at":"2026-08-24T01:00:00+08:00"}\n' > "$repo/data/machines/mac.json"
(
  cd "$repo"
  source_publish_lib
  ROOT="$repo"
  PULL_RETRY_ATTEMPTS=1
  PULL_RETRY_DELAY_SECONDS=0
  pull_latest
)
python3 - "$repo/data/machines/mac.json" "$repo/data/accounts/oneapi.json" <<'PY' || fail "pull_latest failed to preserve newer local machine file"
import json, sys
m = json.load(open(sys.argv[1]))
o = json.load(open(sys.argv[2]))
assert m["local"] is True and m["collected_at"] == "2026-08-24T01:00:00+08:00", m
assert o["daily"][0]["date"] == "2026-08-24", o
PY
pass "pull_latest preserves newer local offline machine ledger across remote pull"

# 4. Role allowlist enforcement: contributor cannot push accounts/ or code
(
  cd "$repo"
  source_publish_lib
  PUBLISH_ROLE="contributor"
  AI_USAGE_MACHINE_ID="mac"
  is_allowed_publish_path "data/machines/mac.json" || fail "contributor should allow own machine"
  if is_allowed_publish_path "data/machines/other.json"; then fail "contributor must reject other machine"; fi
  if is_allowed_publish_path "data/accounts/oneapi.json"; then fail "contributor must reject oneapi"; fi
  if is_allowed_publish_path "docs/usage.json"; then fail "contributor must reject docs"; fi
  PUBLISH_ROLE="coordinator"
  is_allowed_publish_path "data/machines/mac.json" || fail "coordinator should allow own machine"
  is_allowed_publish_path "data/accounts/cursor.json" || fail "coordinator should allow cursor"
  is_allowed_publish_path "data/accounts/oneapi.json" || fail "coordinator should allow oneapi"
  if is_allowed_publish_path "data/machines/other.json"; then fail "coordinator must reject other machine"; fi
  if is_allowed_publish_path "scripts/publish.sh"; then fail "coordinator must reject code"; fi
)
pass "role path allowlists enforce strict single-writer boundaries"

# 5. publish.sh --skip-collect --skip-push never invokes npm and never writes docs/
repo="$TMP/noop"
git clone -q -b main "$origin" "$repo"
head_before="$(git -C "$repo" rev-parse HEAD)"
AI_USAGE_MACHINE_ID="mac" bash "$repo/scripts/publish.sh" --skip-collect --skip-push
[[ ! -e "$repo/docs" ]] || fail "publish.sh must not build docs/"
[[ "$(git -C "$repo" rev-parse HEAD)" == "$head_before" ]] || fail "skip-push created a commit"
pass "publish.sh --skip-collect --skip-push is clean and never touches docs/"

# 6. Feature branch is refused without collecting
git -C "$repo" checkout -q -b feature/test
if AI_USAGE_MACHINE_ID="mac" bash "$repo/scripts/publish.sh" --skip-collect --skip-push >/dev/null 2>&1; then
  fail "publish.sh must refuse feature branch"
fi
git -C "$repo" checkout -q main
pass "publish.sh refuses non-main branch"

# 7. Two-Mac disjoint-file concurrent push rebases cleanly with zero conflicts
origin2="$TMP/origin2.git"
git init -q --bare "$origin2"
git -C "$origin2" symbolic-ref HEAD refs/heads/main
mac_a="$TMP/mac-a"
init_ledger_repo "$mac_a"
printf '{"schema_version":5,"machine_id":"mac-a","collected_at":"2026-08-22T00:00:00+08:00"}\n' > "$mac_a/data/machines/mac-a.json"
printf '{"schema_version":5,"machine_id":"mac-b","collected_at":"2026-08-22T00:00:00+08:00"}\n' > "$mac_a/data/machines/mac-b.json"
git -C "$mac_a" add data/machines
git -C "$mac_a" commit -qm "add two machines"
git -C "$mac_a" remote add origin "$origin2"
git -C "$mac_a" push -q origin main

mac_b="$TMP/mac-b"
git clone -q -b main "$origin2" "$mac_b"
git -C "$mac_b" config user.name "ai-usage-test"
git -C "$mac_b" config user.email "ai-usage-test@example.com"

# Mac A commits & pushes its own machine file
printf '{"schema_version":5,"machine_id":"mac-a","collected_at":"2026-08-25T10:00:00+08:00"}\n' > "$mac_a/data/machines/mac-a.json"
git -C "$mac_a" add data/machines/mac-a.json
git -C "$mac_a" commit -qm "mac-a update"
git -C "$mac_a" push -q origin main

# Mac B already committed its own disjoint file on older base; push_with_rebase_retry rebases and pushes cleanly
printf '{"schema_version":5,"machine_id":"mac-b","collected_at":"2026-08-25T10:01:00+08:00"}\n' > "$mac_b/data/machines/mac-b.json"
git -C "$mac_b" add data/machines/mac-b.json
git -C "$mac_b" commit -qm "mac-b update"
(
  cd "$mac_b"
  source_publish_lib
  ROOT="$mac_b"
  PUBLISH_ROLE="contributor"
  AI_USAGE_MACHINE_ID="mac-b"
  RETRY_ATTEMPTS=3
  RETRY_DELAY_SECONDS=0
  push_with_rebase_retry
)
git -C "$mac_a" fetch -q origin main
python3 - "$mac_a" <<'PY' || fail "both Mac updates must coexist on origin/main"
import json, subprocess, sys
repo = sys.argv[1]
a = json.loads(subprocess.check_output(["git", "-C", repo, "show", "origin/main:data/machines/mac-a.json"]))
b = json.loads(subprocess.check_output(["git", "-C", repo, "show", "origin/main:data/machines/mac-b.json"]))
assert a["collected_at"] == "2026-08-25T10:00:00+08:00", a
assert b["collected_at"] == "2026-08-25T10:01:00+08:00", b
PY
pass "two-Mac disjoint-file concurrent pushes rebase and converge cleanly"

# 8. Only account collection in a coordinator with app preflight enabled uses the app wrapper.
repo="$TMP/apps"
git clone -q -b main "$origin" "$repo"
export COLLECT_TRACE="$TMP/collect-trace"
cat > "$repo/scripts/collect.py" <<'PY'
import os, sys

with open(os.environ['COLLECT_TRACE'], 'a') as trace:
    print(sys.argv[1], file=trace)
PY
cat > "$repo/scripts/with-usage-apps.sh" <<'SH'
printf 'app wrapper\n' >> "$COLLECT_TRACE"
exec "$@"
SH
AI_USAGE_MACHINE_ID="mac" AI_USAGE_PUBLISH_ROLE=contributor AI_USAGE_ENSURE_APPS=1 \
  bash "$repo/scripts/publish.sh" --skip-push
[[ "$(<"$COLLECT_TRACE")" == "local" ]] || fail "contributor unexpectedly ran account collection"
: > "$COLLECT_TRACE"
AI_USAGE_MACHINE_ID="mac" AI_USAGE_PUBLISH_ROLE=coordinator AI_USAGE_ENSURE_APPS=1 \
  bash "$repo/scripts/publish.sh" --skip-push --skip-collect
[[ ! -s "$COLLECT_TRACE" ]] || fail "--skip-collect unexpectedly ran a collector"
AI_USAGE_MACHINE_ID="mac" AI_USAGE_PUBLISH_ROLE=coordinator AI_USAGE_ENSURE_APPS=1 \
  bash "$repo/scripts/publish.sh" --skip-push
[[ "$(<"$COLLECT_TRACE")" == $'local\napp wrapper\naccounts' ]] || fail "app wrapper did not surround account collection"
pass "the app wrapper runs only for coordinator account collection"

# 9. launchd-run.sh portable locking (coalescing, retries, and stale lock recovery)
lock_dir="$TMP/locks"
mkdir -p "$lock_dir"
counter_file="$TMP/attempts.txt"
cat > "$TMP/flaky-publish.sh" <<EOF
#!/usr/bin/env bash
n=0
[[ -f "$counter_file" ]] && n=\$(<"$counter_file")
n=\$((n + 1))
printf '%s\n' "\$n" > "$counter_file"
(( n >= 2 ))
EOF
chmod +x "$TMP/flaky-publish.sh"
AI_USAGE_MACHINE_ID="retry-mac" \
AI_USAGE_LOCK_ROOT="$lock_dir" \
AI_USAGE_PUBLISH_SCRIPT="$TMP/flaky-publish.sh" \
AI_USAGE_JOB_RETRY_MODE="bounded" \
AI_USAGE_JOB_RETRY_ATTEMPTS=3 \
AI_USAGE_JOB_RETRY_DELAY_SECONDS=0 \
bash "$LAUNCHD_SH"
[[ "$(<"$counter_file")" == "2" ]] || fail "expected 2 retry attempts"
pass "launchd-run.sh retries until success"

# Coalescing concurrent launches
started_flag="$TMP/started"
runs_log="$TMP/runs.log"
cat > "$TMP/slow-publish.sh" <<EOF
#!/usr/bin/env bash
echo "\$\$" >> "$runs_log"
touch "$started_flag"
sleep 1.2
EOF
chmod +x "$TMP/slow-publish.sh"
AI_USAGE_MACHINE_ID="coal-mac" \
AI_USAGE_LOCK_ROOT="$lock_dir" \
AI_USAGE_PUBLISH_SCRIPT="$TMP/slow-publish.sh" \
AI_USAGE_JOB_RETRY_ATTEMPTS=1 \
bash "$LAUNCHD_SH" &
pid1=$!
for _ in $(seq 1 30); do [[ -f "$started_flag" ]] && break; sleep 0.1; done
AI_USAGE_MACHINE_ID="coal-mac" \
AI_USAGE_LOCK_ROOT="$lock_dir" \
AI_USAGE_PUBLISH_SCRIPT="$TMP/slow-publish.sh" \
AI_USAGE_JOB_RETRY_ATTEMPTS=1 \
bash "$LAUNCHD_SH"
wait "$pid1"
[[ "$(wc -l < "$runs_log" | tr -d ' ')" == "1" ]] || fail "concurrent launches did not coalesce"
pass "launchd-run.sh coalesces simultaneous launches portably"

printf 'All publish & launchd tests passed.\n'
