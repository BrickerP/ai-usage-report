#!/usr/bin/env bash
#
# Single-writer data publisher for ai-usage-report.
#
# Every Mac writes only its own source files under data/:
#   contributor: data/machines/<AI_USAGE_MACHINE_ID>.json
#   coordinator: data/machines/<AI_USAGE_MACHINE_ID>.json
#                data/accounts/cursor.json
#                data/accounts/oneapi.json
#
# GitHub Actions deterministically reduces data/** -> docs/ and deploys Pages.
#
# Usage (from repo root):
#   export AI_USAGE_MACHINE_ID=mac-m4-local
#   bash scripts/publish.sh
#   bash scripts/publish.sh --skip-push     # collect locally without committing/pushing
#   bash scripts/publish.sh --skip-collect  # push pending allowlisted commits only
#
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PUBLISH_SOURCE_ONLY=0
if [[ "${AI_USAGE_PUBLISH_SOURCE_ONLY:-}" == "1" ]]; then
  PUBLISH_SOURCE_ONLY=1
else
  cd "$ROOT"
fi

SKIP_COLLECT=0
SKIP_PUSH=0
if (( PUBLISH_SOURCE_ONLY == 0 )); then
  for arg in "$@"; do
    case "$arg" in
      --skip-collect) SKIP_COLLECT=1 ;;
      --skip-push) SKIP_PUSH=1 ;;
      -h|--help)
        sed -n '2,18p' "$0"
        exit 0
        ;;
      *)
        printf 'ERROR: unknown option: %s\n' "$arg" >&2
        exit 2
        ;;
    esac
  done
fi

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"
GH_PUBLISH_ACCOUNT="${GH_PUBLISH_ACCOUNT:-BrickerP}"
REMOTE_NAME="${REMOTE_NAME:-origin}"
PUBLISH_BRANCH="${PUBLISH_BRANCH:-main}"
PUBLISH_ROLE="${AI_USAGE_PUBLISH_ROLE:-coordinator}"
case "$PUBLISH_ROLE" in
  coordinator|contributor) ;;
  *) printf 'ERROR: invalid AI_USAGE_PUBLISH_ROLE: %s (expected coordinator|contributor)\n' "$PUBLISH_ROLE" >&2; exit 2 ;;
esac
RETRY_ATTEMPTS="${AI_USAGE_RETRY_ATTEMPTS:-3}"
RETRY_DELAY_SECONDS="${AI_USAGE_RETRY_DELAY_SECONDS:-5}"
PULL_RETRY_ATTEMPTS="${AI_USAGE_PULL_RETRY_ATTEMPTS:-3}"
PULL_RETRY_DELAY_SECONDS="${AI_USAGE_PULL_RETRY_DELAY_SECONDS:-15}"
AI_USAGE_TIMEZONE="${AI_USAGE_TIMEZONE:-Asia/Shanghai}"
AI_USAGE_MACHINE_ID="${AI_USAGE_MACHINE_ID:-}"
ONEAPI_STATUS_PATH="${ONEAPI_STATUS_PATH:-${HOME}/Library/Application Support/ai-usage-report/oneapi-status.json}"
export ONEAPI_STATUS_PATH

log() { printf '[%s] %s\n' "$(date '+%F %T')" "$*"; }
die() { log "ERROR: $*"; exit 1; }

machine_rel_path() {
  [[ -n "${AI_USAGE_MACHINE_ID:-}" ]] || return 1
  printf 'data/machines/%s.json\n' "$AI_USAGE_MACHINE_ID"
}

is_any_ledger_data_path() {
  case "$1" in
    data/machines/*.json|data/accounts/cursor.json|data/accounts/oneapi.json) return 0 ;;
    *) return 1 ;;
  esac
}

is_allowed_publish_path() {
  local rel
  rel="$(machine_rel_path)" || return 1
  if [[ "$1" == "$rel" ]]; then
    return 0
  fi
  if [[ "$PUBLISH_ROLE" == "coordinator" ]]; then
    case "$1" in
      data/accounts/cursor.json|data/accounts/oneapi.json) return 0 ;;
    esac
  fi
  return 1
}

allowed_publish_paths() {
  local rel
  rel="$(machine_rel_path)" || return 1
  printf '%s\n' "$rel"
  if [[ "$PUBLISH_ROLE" == "coordinator" ]]; then
    printf '%s\n' "data/accounts/cursor.json"
    printf '%s\n' "data/accounts/oneapi.json"
  fi
}

list_unmerged_paths() {
  git diff --name-only --diff-filter=U
}

unmerged_paths_are_data_only() {
  local path
  while IFS= read -r path; do
    [[ -n "$path" ]] || continue
    if ! is_any_ledger_data_path "$path"; then
      log "ERROR: refusing to auto-abort conflict on non-data path: $path"
      return 1
    fi
  done <<< "$1"
  return 0
}

recover_leftover_git_state() {
  local conflicts
  if [ -d "$ROOT/.git/rebase-merge" ] || [ -d "$ROOT/.git/rebase-apply" ]; then
    conflicts="$(list_unmerged_paths)"
    if [[ -n "$conflicts" ]] && ! unmerged_paths_are_data_only "$conflicts"; then
      die "refusing to auto-abort leftover rebase with non-data conflicts"
    fi
    log "WARN: aborting leftover publish rebase"
    git rebase --abort || die "failed to abort leftover rebase"
  fi
  if [ -f "$ROOT/.git/MERGE_HEAD" ]; then
    conflicts="$(list_unmerged_paths)"
    if [[ -n "$conflicts" ]] && ! unmerged_paths_are_data_only "$conflicts"; then
      die "refusing to auto-abort leftover merge with non-data conflicts"
    fi
    log "WARN: aborting leftover merge"
    git merge --abort || die "failed to abort leftover merge"
  fi
  if [ -f "$ROOT/.git/CHERRY_PICK_HEAD" ] || [ -d "$ROOT/.git/cherry-pick-head" ]; then
    die "refusing to publish during an in-progress cherry-pick"
  fi
  if [[ -n "$(list_unmerged_paths)" ]]; then
    die "refusing to publish with unmerged paths"
  fi
}

ensure_on_publish_branch() {
  local current
  current="$(git rev-parse --abbrev-ref HEAD 2>/dev/null || true)"
  if [[ "$current" == "HEAD" || -z "$current" ]]; then
    die "refusing to publish from detached HEAD"
  fi
  if [[ "$current" != "$PUBLISH_BRANCH" ]]; then
    die "refusing to publish from branch ${current}; expected ${PUBLISH_BRANCH}"
  fi
  if ! git symbolic-ref -q HEAD >/dev/null; then
    die "refusing to publish without a symbolic branch"
  fi
}

backup_local_machine_file() {
  local rel src dest
  rel="$(machine_rel_path)" || return 0
  src="$ROOT/$rel"
  [[ -f "$src" ]] || return 0
  dest="$(mktemp "${TMPDIR:-/tmp}/ai-usage-machine.${AI_USAGE_MACHINE_ID}.XXXXXX")"
  cp "$src" "$dest" || die "could not backup local machine ledger"
  printf '%s\n' "$dest"
}

restore_newer_machine_file() {
  local backup="$1" rel dest
  [[ -n "$backup" && -f "$backup" ]] || return 0
  rel="$(machine_rel_path)" || { rm -f -- "$backup"; return 0; }
  dest="$ROOT/$rel"
  if [[ -f "$dest" ]]; then
    if python3 - "$backup" "$dest" <<'PY'
import datetime as dt, json, sys

def load(p):
    try:
        v = json.load(open(p, encoding="utf-8"))
    except (OSError, ValueError):
        return "invalid"
    return v if isinstance(v, dict) else None

def ts(v):
    raw = v.get("collected_at") if isinstance(v, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(dt.timezone.utc)

b, c = load(sys.argv[1]), load(sys.argv[2])
bt, ct = ts(b), ts(c)
restore = isinstance(b, dict) and (c == "invalid" or (bt is not None and ct is not None and bt > ct))
raise SystemExit(0 if restore else 1)
PY
    then
      mkdir -p "$(dirname "$dest")"
      cp "$backup" "$dest" || die "could not restore newer local machine ledger"
    fi
  else
    mkdir -p "$(dirname "$dest")"
    cp "$backup" "$dest" || die "could not restore local machine ledger"
  fi
  rm -f -- "$backup"
}

reset_owned_data_to_head() {
  local path
  while IFS= read -r path; do
    [[ -n "$path" ]] || continue
    if git ls-files --error-unmatch -- "$path" >/dev/null 2>&1; then
      git restore --source=HEAD --staged --worktree -- "$path" || return 1
    elif [[ -f "$ROOT/$path" ]]; then
      rm -f -- "$ROOT/$path"
    fi
  done < <(allowed_publish_paths)
}

git_noninteractive() {
  GIT_TERMINAL_PROMPT=0 GIT_ASKPASS=/usr/bin/false GCM_INTERACTIVE=Never git "$@"
}

require_publish_auth() {
  local remote_url probe_ref attempt=1
  remote_url="$(git remote get-url --push "$REMOTE_NAME")" || die "could not resolve Git remote $REMOTE_NAME"
  case "$remote_url" in
    http://*|https://*)
      if ! printf 'url=%s\n\n' "$remote_url" | git_noninteractive credential fill >/dev/null 2>&1; then
        die "could not read a stored Git credential for $REMOTE_NAME"
      fi
      ;;
  esac
  while (( attempt <= PULL_RETRY_ATTEMPTS )); do
    probe_ref="refs/heads/ai-usage-auth-probe/$(date -u '+%Y%m%dT%H%M%SZ')-$$-${attempt}"
    log "verifying Git push access (attempt ${attempt})"
    if git_noninteractive push --dry-run --no-verify "$REMOTE_NAME" "HEAD:${probe_ref}" >/dev/null 2>&1; then
      return 0
    fi
    if (( attempt < PULL_RETRY_ATTEMPTS )); then
      sleep "$PULL_RETRY_DELAY_SECONDS"
    fi
    ((attempt += 1))
  done
  die "Git push access probe failed after ${PULL_RETRY_ATTEMPTS} attempts"
}

pull_latest() {
  local attempt=1 backup=""
  backup="$(backup_local_machine_file || true)"
  trap '[[ -n "${backup:-}" ]] && rm -f -- "$backup"' RETURN

  reset_owned_data_to_head || die "could not reset dirty owned data files before pull"

  while (( attempt <= PULL_RETRY_ATTEMPTS )); do
    log "git fetch & pull --rebase ${REMOTE_NAME} ${PUBLISH_BRANCH} (attempt ${attempt})"
    if git_noninteractive fetch "$REMOTE_NAME" "$PUBLISH_BRANCH" \
        && git_noninteractive pull --rebase "$REMOTE_NAME" "$PUBLISH_BRANCH"; then
      restore_newer_machine_file "$backup"
      backup=""
      return 0
    fi
    if [ -d "$ROOT/.git/rebase-merge" ] || [ -d "$ROOT/.git/rebase-apply" ]; then
      git rebase --abort >/dev/null 2>&1 || true
    fi
    if (( attempt < PULL_RETRY_ATTEMPTS )); then
      log "WARN: git pull failed; retrying in ${PULL_RETRY_DELAY_SECONDS}s"
      sleep "$PULL_RETRY_DELAY_SECONDS"
    fi
    ((attempt += 1))
  done

  restore_newer_machine_file "$backup"
  backup=""
  return 1
}

collect_local() {
  log "collecting local usage -> data/machines/${AI_USAGE_MACHINE_ID}.json"
  python3 "$ROOT/scripts/collect.py" local \
    --machine-id "$AI_USAGE_MACHINE_ID" \
    --timezone "$AI_USAGE_TIMEZONE"
}

collect_accounts() {
  log "collecting account usage -> data/accounts/{cursor,oneapi}.json"
  local cmd=(python3 "$ROOT/scripts/collect.py" accounts
    --timezone "$AI_USAGE_TIMEZONE"
    --oneapi-status-path "$ONEAPI_STATUS_PATH"
    --notify)
  if [[ "${AI_USAGE_ENSURE_APPS:-0}" == "1" ]]; then
    bash "$ROOT/scripts/with-usage-apps.sh" "${cmd[@]}"
  else
    "${cmd[@]}"
  fi
}

validate_unpublished_paths() {
  local upstream="${REMOTE_NAME}/${PUBLISH_BRANCH}"
  local commits commit path invalid=0
  commits="$(git rev-list "${upstream}..HEAD")" || die "could not inspect unpublished commits"
  while IFS= read -r commit; do
    [[ -n "$commit" ]] || continue
    while IFS= read -r -d '' path; do
      if ! is_allowed_publish_path "$path"; then
        log "ERROR: refusing to push unauthorized path for role=${PUBLISH_ROLE}: $path"
        invalid=1
      fi
    done < <(git diff-tree --root -m --no-commit-id --name-only --no-renames -r -z "$commit")
  done <<< "$commits"
  (( invalid == 0 )) || die "unpublished commits contain paths outside the ${PUBLISH_ROLE} allowlist"
}

stage_allowed_paths() {
  local path
  while IFS= read -r path; do
    [[ -n "$path" && -f "$ROOT/$path" ]] || continue
    git add -- "$path" || die "could not stage $path"
  done < <(allowed_publish_paths)
}

push_with_rebase_retry() {
  local attempt=1
  while (( attempt <= RETRY_ATTEMPTS )); do
    ensure_on_publish_branch
    validate_unpublished_paths
    log "pushing ${PUBLISH_ROLE} data (attempt ${attempt}/${RETRY_ATTEMPTS})"
    if git_noninteractive push "$REMOTE_NAME" "HEAD:refs/heads/${PUBLISH_BRANCH}"; then
      return 0
    fi
    if (( attempt == RETRY_ATTEMPTS )); then
      break
    fi
    log "WARN: push rejected; fetching and rebasing onto ${REMOTE_NAME}/${PUBLISH_BRANCH}"
    if ! git_noninteractive fetch "$REMOTE_NAME" "$PUBLISH_BRANCH" \
        || ! git_noninteractive pull --rebase "$REMOTE_NAME" "$PUBLISH_BRANCH"; then
      git rebase --abort >/dev/null 2>&1 || true
      die "rebase onto ${REMOTE_NAME}/${PUBLISH_BRANCH} failed during push retry"
    fi
    sleep "$RETRY_DELAY_SECONDS"
    ((attempt += 1))
  done
  die "git push failed after ${RETRY_ATTEMPTS} attempts"
}

if (( PUBLISH_SOURCE_ONLY == 1 )); then
  return 0
fi

# When the job is stopped, Bash waits for the foreground collector to finish its cleanup.
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

command -v python3 >/dev/null || die "python3 not found"
[[ -n "$AI_USAGE_MACHINE_ID" ]] || die "AI_USAGE_MACHINE_ID is required"

recover_leftover_git_state
ensure_on_publish_branch

if (( SKIP_PUSH == 0 )); then
  # Pull first so we always run the latest collector code. If GitHub is offline,
  # still capture local usage to preserve this Mac's high-water ledger before failing.
  if ! pull_latest; then
    if (( SKIP_COLLECT == 0 )); then
      log "WARN: remote pull failed; capturing local high-water snapshot before exiting"
      collect_local || true
    fi
    die "git pull --rebase ${REMOTE_NAME}/${PUBLISH_BRANCH} failed"
  fi
fi

if (( SKIP_COLLECT == 0 )); then
  collect_local
  if [[ "$PUBLISH_ROLE" == "coordinator" ]]; then
    collect_accounts
  fi
else
  log "skip collect (--skip-collect)"
fi

if (( SKIP_PUSH == 1 )); then
  log "skip push (--skip-push); local source ledgers refreshed"
  log "=== publish OK (local only) ==="
  exit 0
fi

if [[ "$PUBLISH_ROLE" == "contributor" ]]; then
  changed_tracked="$(git diff --name-only HEAD --)"
  rel="$(machine_rel_path)"
  if [[ -n "$changed_tracked" && "$changed_tracked" != "$rel" ]]; then
    die "contributor role refuses tracked modifications outside ${rel}: ${changed_tracked//$'\n'/, }"
  fi
fi

stage_allowed_paths
staged="$(git diff --cached --name-only)"
ahead="$(git rev-list --count "${REMOTE_NAME}/${PUBLISH_BRANCH}..HEAD")"

if [[ -z "$staged" && "$ahead" -eq 0 ]]; then
  log "no source ledger changes; nothing to publish"
  log "=== publish OK (no-op) ==="
  exit 0
fi

require_publish_auth

if [[ -n "$staged" ]]; then
  while IFS= read -r path; do
    [[ -n "$path" ]] || continue
    is_allowed_publish_path "$path" || die "unexpected staged path for ${PUBLISH_ROLE}: $path"
  done <<< "$staged"

  if [[ "$PUBLISH_ROLE" == "contributor" ]]; then
    commit_msg="Update machine usage ${AI_USAGE_MACHINE_ID} $(date -u '+%Y-%m-%dT%H:%MZ')"
  else
    commit_msg="Update usage ledgers $(date -u '+%Y-%m-%dT%H:%MZ')"
  fi
  git -c "user.email=${GH_PUBLISH_ACCOUNT}@users.noreply.github.com" \
    -c "user.name=${GH_PUBLISH_ACCOUNT}" \
    commit -m "$commit_msg" || die "git commit failed"
fi

push_with_rebase_retry
ensure_on_publish_branch
log "=== publish OK (${PUBLISH_ROLE}) ==="
