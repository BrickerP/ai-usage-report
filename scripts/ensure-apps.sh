#!/bin/bash
# Idempotently bring up desktop apps needed by coordinator account collectors.
# Contributors only read local files and never launch desktop apps.
# Usage: ensure-apps.sh [--dry-run]
set -u
DRY=0
[[ "${1:-}" == "--dry-run" ]] && DRY=1

if [[ "${AI_USAGE_PUBLISH_ROLE:-coordinator}" == "contributor" ]]; then
  exit 0
fi

log() { printf '[%s] ensure-apps: %s\n' "$(date '+%F %T')" "$*"; }
ensure() {
  local app="$1" pattern="$2"
  if pgrep -f "$pattern" >/dev/null 2>&1; then
    return 0
  fi
  if (( DRY )); then
    log "would launch $app"
    return 0
  fi
  if [[ ! -d "/Applications/$app.app" ]]; then
    log "WARN: /Applications/$app.app is not installed"
    return 1
  fi
  if open -g -a "$app" >/dev/null 2>&1; then
    log "launched $app"
  else
    log "WARN: failed to launch $app"
    return 1
  fi
}

rc=0
if [[ "${AI_USAGE_ENSURE_APPS:-1}" == "1" ]]; then
  ensure "Cursor" "/Applications/Cursor.app/Contents/MacOS/Cursor" || rc=1
  if [[ "${AI_USAGE_REQUIRE_CHROME:-1}" == "1" ]]; then
    ensure "Google Chrome" "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" || rc=1
  fi
fi
exit "$rc"
