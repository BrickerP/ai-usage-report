#!/usr/bin/env bash
# Run account collection with the desktop apps it needs on macOS.
set -u

if (( $# == 0 )); then
  printf 'Usage: %s COMMAND [ARG ...]\n' "$0" >&2
  exit 2
fi

ROOT="$(cd "$(dirname "$0")" && pwd)"
APP_SCRIPT="$ROOT/usage-apps.js"
apps=()
starting=0

log() { printf '[%s] usage-apps: %s\n' "$(date '+%F %T')" "$*" >&2; }

start_app() {
  local name="$1" bundle="$2" state
  if ! state="$(osascript -l JavaScript "$APP_SCRIPT" running "$bundle")"; then
    log "WARN: could not check whether $name is running; skipping launch"
    return
  fi
  [[ "$state" == "stopped" ]] || return 0

  # Register before requesting launch so the EXIT trap can clean up on a signal.
  apps+=("$bundle")
  starting=1
  if open -g -a "/Applications/$name.app" --env "AI_USAGE_REPORT_APP_OWNER=$owner"; then
    log "requested launch of $name"
  else
    log "WARN: failed to launch $name"
  fi
}

close_apps() {
  local bundle closed
  trap '' HUP INT TERM
  # A signal can interrupt the launch or the wait for the app to register.
  if (( starting )); then sleep 2; fi
  for bundle in "${apps[@]+${apps[@]}}"; do
    if closed="$(osascript -l JavaScript "$APP_SCRIPT" quit-owned "$bundle" "$owner")"; then
      if [[ "$closed" != "0" ]]; then log "closed $bundle"; fi
    else
      log "WARN: could not finish closing $bundle; leaving it running"
    fi
  done
}

if owner="$(uuidgen)" && [[ -n "$owner" ]]; then
  trap close_apps EXIT
  trap 'exit 129' HUP
  trap 'exit 130' INT
  trap 'exit 143' TERM
  start_app "Cursor" "com.todesktop.230313mzl4w4u92"
  if [[ "${AI_USAGE_REQUIRE_CHROME:-1}" == "1" ]]; then
    start_app "Google Chrome" "com.google.Chrome"
  fi
  # Give freshly opened apps time to initialize before the collectors attach.
  if (( starting )); then sleep 2; fi
  starting=0
else
  log "WARN: could not identify this run; skipping app launches"
fi

"$@"
