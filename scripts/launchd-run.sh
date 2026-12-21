#!/usr/bin/env bash
# Bounded or persistent whole-pipeline retry wrapper with portable single-instance lock.
set -u

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PUBLISH_SCRIPT="${AI_USAGE_PUBLISH_SCRIPT:-$ROOT/scripts/publish.sh}"
MODE="${AI_USAGE_JOB_RETRY_MODE:-bounded}"
ATTEMPTS="${AI_USAGE_JOB_RETRY_ATTEMPTS:-3}"
DELAY_SECONDS="${AI_USAGE_JOB_RETRY_DELAY_SECONDS:-${AI_USAGE_RETRY_DELAY_SECONDS:-300}}"
MAX_DELAY_SECONDS="${AI_USAGE_JOB_MAX_RETRY_DELAY_SECONDS:-900}"
LOCK_ROOT="${AI_USAGE_LOCK_ROOT:-${TMPDIR:-/tmp}}"

log() { printf '[%s] launchd-run: %s\n' "$(date '+%F %T')" "$*"; }

case "$ATTEMPTS" in
  ''|*[!0-9]*) log "ERROR: invalid retry attempts: $ATTEMPTS"; exit 2 ;;
esac
case "$DELAY_SECONDS" in
  ''|*[!0-9]*) log "ERROR: invalid retry delay: $DELAY_SECONDS"; exit 2 ;;
esac
if (( ATTEMPTS < 1 )); then
  log "ERROR: retry attempts must be at least 1"
  exit 2
fi
case "$MODE" in bounded|persistent) ;; *) log "ERROR: invalid retry mode: $MODE"; exit 2 ;; esac
case "$MAX_DELAY_SECONDS" in ''|*[!0-9]*) log "ERROR: invalid max retry delay: $MAX_DELAY_SECONDS"; exit 2 ;; esac
if (( MAX_DELAY_SECONDS < 1 )); then log "ERROR: max retry delay must be at least 1"; exit 2; fi

machine_key="$(printf '%s' "${AI_USAGE_MACHINE_ID:-default}" | tr -c 'A-Za-z0-9._-' '-')"
lock_path="${LOCK_ROOT%/}/ai-usage-report-${UID}-${machine_key}.lock"
lock_kind="shlock"
if ! mkdir -p "$LOCK_ROOT"; then
  log "ERROR: could not create lock root: $LOCK_ROOT"
  exit 1
fi
if [[ ! -x /usr/bin/shlock ]]; then
  lock_kind="mkdir"
  lock_path="${lock_path}.d"
fi

acquire_lock_shlock() {
  if /usr/bin/shlock -p "$$" -f "$lock_path"; then
    return 0
  fi
  local holder="unknown"
  [[ -r "$lock_path" ]] && holder="$(<"$lock_path")"
  if ! [[ "$holder" =~ ^[0-9]+$ ]] || ! kill -0 "$holder" 2>/dev/null; then
    sleep 1
    if /usr/bin/shlock -p "$$" -f "$lock_path"; then
      return 0
    fi
  fi
  holder="unknown"
  [[ -r "$lock_path" ]] && holder="$(<"$lock_path")"
  if [[ "$holder" =~ ^[0-9]+$ ]] && kill -0 "$holder" 2>/dev/null; then
    log "another publish is already running (pid=$holder); coalescing this trigger"
    return 1
  fi
  log "ERROR: could not acquire or validate publish lock: $lock_path"
  return 2
}

acquire_lock_mkdir() {
  local pid_file="$lock_path/pid" holder="unknown"
  if mkdir "$lock_path" 2>/dev/null; then
    printf '%s\n' "$$" > "$pid_file"
    return 0
  fi
  [[ -r "$pid_file" ]] && holder="$(<"$pid_file")"
  if [[ "$holder" =~ ^[0-9]+$ ]] && kill -0 "$holder" 2>/dev/null; then
    log "another publish is already running (pid=$holder); coalescing this trigger"
    return 1
  fi
  # Reclaim stale lock directory from a dead owner, then race atomically.
  sleep 1
  holder="unknown"
  [[ -r "$pid_file" ]] && holder="$(<"$pid_file")"
  if [[ "$holder" =~ ^[0-9]+$ ]] && kill -0 "$holder" 2>/dev/null; then
    log "another publish is already running (pid=$holder); coalescing this trigger"
    return 1
  fi
  rm -rf "$lock_path" 2>/dev/null || true
  if mkdir "$lock_path" 2>/dev/null; then
    printf '%s\n' "$$" > "$pid_file"
    return 0
  fi
  holder="unknown"
  [[ -r "$pid_file" ]] && holder="$(<"$pid_file")"
  if [[ "$holder" =~ ^[0-9]+$ ]] && kill -0 "$holder" 2>/dev/null; then
    log "another publish is already running (pid=$holder); coalescing this trigger"
    return 1
  fi
  log "ERROR: could not acquire publish lock: $lock_path"
  return 2
}

if [[ "$lock_kind" == "shlock" ]]; then
  acquire_lock_shlock
else
  acquire_lock_mkdir
fi
lock_status=$?
if (( lock_status == 1 )); then
  exit 0
elif (( lock_status != 0 )); then
  exit 1
fi

cleanup() {
  if [[ "$lock_kind" == "shlock" ]]; then
    if [[ -r "$lock_path" && "$(<"$lock_path")" == "$$" ]]; then
      rm -f "$lock_path"
    fi
  else
    if [[ -r "$lock_path/pid" && "$(<"$lock_path/pid")" == "$$" ]]; then
      rm -rf "$lock_path"
    fi
  fi
}
child_pid=""
handle_signal() {
  local signal="$1" status="$2"
  if [[ "$child_pid" =~ ^[0-9]+$ ]] && kill -0 "$child_pid" 2>/dev/null; then
    kill -"$signal" "$child_pid" 2>/dev/null || true
    wait "$child_pid" 2>/dev/null || true
  fi
  exit "$status"
}
trap cleanup EXIT
trap 'handle_signal INT 130' INT
trap 'handle_signal TERM 143' TERM
trap 'handle_signal HUP 129' HUP

attempt=1
last_status=1
delay="$DELAY_SECONDS"
while true; do
  if [[ "$MODE" == bounded ]]; then
    log "whole-job attempt ${attempt}/${ATTEMPTS} (bounded)"
  else
    log "whole-job attempt ${attempt} (persistent until success)"
  fi
  if [[ "${AI_USAGE_PUBLISH_ROLE:-coordinator}" != "contributor" \
        && "${AI_USAGE_ENSURE_APPS:-0}" == "1" \
        && -x "$ROOT/scripts/ensure-apps.sh" ]]; then
    bash "$ROOT/scripts/ensure-apps.sh" || log "WARN: app preflight reported an issue; continuing"
    sleep 2
  fi
  bash "$PUBLISH_SCRIPT" &
  child_pid=$!
  if wait "$child_pid"; then
    child_pid=""
    log "publish completed"
    exit 0
  else
    last_status=$?
    child_pid=""
  fi
  if [[ "$MODE" == bounded ]] && (( attempt >= ATTEMPTS )); then
    break
  fi
  log "publish failed (status=$last_status); retrying in ${delay}s"
  sleep "$delay" &
  child_pid=$!
  wait "$child_pid" || true
  child_pid=""
  attempt=$((attempt + 1))
  if [[ "$MODE" == persistent ]]; then
    delay=$((delay * 2))
    if (( delay > MAX_DELAY_SECONDS )); then delay="$MAX_DELAY_SECONDS"; fi
  fi
done

log "ERROR: publish failed after ${ATTEMPTS} attempts (status=$last_status)"
exit "$last_status"
