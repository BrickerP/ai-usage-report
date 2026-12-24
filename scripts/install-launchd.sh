#!/usr/bin/env bash
# Unified macOS LaunchAgent installer for coordinator, contributor, and price-watch.
#
# Usage:
#   bash scripts/install-launchd.sh --role coordinator --machine-id mac-m4-local [--repo PATH]
#   bash scripts/install-launchd.sh --role contributor --machine-id mac-m3-local [--repo PATH]
#   bash scripts/install-launchd.sh --price-watch [--repo PATH]
set -euo pipefail

ROLE=""
INSTALL_PRICE_WATCH=0
MACHINE_ID=""
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
TIMEZONE="${AI_USAGE_TIMEZONE:-Asia/Shanghai}"
GH_ACCOUNT="${GH_PUBLISH_ACCOUNT:-BrickerP}"
LABEL=""

while (( $# > 0 )); do
  case "$1" in
    --role) ROLE="${2:?}"; shift 2 ;;
    --machine-id) MACHINE_ID="${2:?}"; shift 2 ;;
    --repo) REPO_DIR="${2:?}"; shift 2 ;;
    --timezone) TIMEZONE="${2:?}"; shift 2 ;;
    --label) LABEL="${2:?}"; shift 2 ;;
    --price-watch) INSTALL_PRICE_WATCH=1; shift ;;
    -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
    *) printf 'ERROR: unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
done

REPO_DIR="$(cd "$REPO_DIR" && pwd)"
UID_NUM="$(id -u)"
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs/ai-usage-report"

bootstrap_plist() {
  local label="$1" plist="$2"
  plutil -lint "$plist" >/dev/null
  launchctl bootout "gui/$UID_NUM/$label" >/dev/null 2>&1 || true
  launchctl bootstrap "gui/$UID_NUM" "$plist"
}

if [[ -n "$ROLE" ]]; then
  case "$ROLE" in
    coordinator|contributor) ;;
    *) printf 'ERROR: --role must be coordinator or contributor\n' >&2; exit 2 ;;
  esac
  [[ -n "$MACHINE_ID" ]] || { printf 'ERROR: --machine-id is required with --role\n' >&2; exit 2; }
  PUBLISH_LABEL="${LABEL:-com.brickerp.ai-usage-report}"
  PLIST="$HOME/Library/LaunchAgents/${PUBLISH_LABEL}.plist"
  if [[ "$ROLE" == "coordinator" ]]; then
    ENSURE_APPS="1"
    RETRY_MODE="persistent"
    SCHEDULE_XML='    <dict><key>Hour</key><integer>0</integer><key>Minute</key><integer>5</integer></dict>
    <dict><key>Hour</key><integer>15</integer><key>Minute</key><integer>3</integer></dict>'
  else
    ENSURE_APPS="0"
    RETRY_MODE="bounded"
    SCHEDULE_XML='    <dict><key>Hour</key><integer>0</integer><key>Minute</key><integer>35</integer></dict>
    <dict><key>Hour</key><integer>15</integer><key>Minute</key><integer>33</integer></dict>'
  fi
  CHROME_BIN="${CHROME_USE_BIN:-$HOME/.local/bin/chrome-use}"
  ONEAPI_BROWSER_XML=""
  if [[ -n "${ONEAPI_CHROME_BROWSER:-}" ]]; then
    ONEAPI_BROWSER_XML=$'\n    <key>ONEAPI_CHROME_BROWSER</key><string>'"${ONEAPI_CHROME_BROWSER}"'</string>'
  fi
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>${PUBLISH_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/bin/bash</string>
    <string>${REPO_DIR}/scripts/launchd-run.sh</string>
  </array>
  <key>WorkingDirectory</key><string>${REPO_DIR}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>AI_USAGE_ENSURE_APPS</key><string>${ENSURE_APPS}</string>
    <key>AI_USAGE_JOB_MAX_RETRY_DELAY_SECONDS</key><string>900</string>
    <key>AI_USAGE_JOB_RETRY_DELAY_SECONDS</key><string>60</string>
    <key>AI_USAGE_JOB_RETRY_MODE</key><string>${RETRY_MODE}</string>
    <key>AI_USAGE_MACHINE_ID</key><string>${MACHINE_ID}</string>
    <key>AI_USAGE_PUBLISH_ROLE</key><string>${ROLE}</string>
    <key>AI_USAGE_TIMEZONE</key><string>${TIMEZONE}</string>
    <key>CHROME_USE_BIN</key><string>${CHROME_BIN}</string>${ONEAPI_BROWSER_XML}
    <key>GH_PUBLISH_ACCOUNT</key><string>${GH_ACCOUNT}</string>
    <key>HOME</key><string>${HOME}</string>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>Nice</key><integer>5</integer>
  <key>RunAtLoad</key><true/>
  <key>StartCalendarInterval</key>
  <array>
${SCHEDULE_XML}
  </array>
  <key>StandardOutPath</key><string>${HOME}/Library/Logs/ai-usage-report/publish.out.log</string>
  <key>StandardErrorPath</key><string>${HOME}/Library/Logs/ai-usage-report/publish.err.log</string>
</dict>
</plist>
EOF
  bootstrap_plist "$PUBLISH_LABEL" "$PLIST"
  echo "installed ${PUBLISH_LABEL} (${ROLE}, machine=${MACHINE_ID}) -> ${REPO_DIR}"
fi

if (( INSTALL_PRICE_WATCH == 1 )); then
  PW_LABEL="com.brickerp.ai-usage-price-watch"
  PW_PLIST="$HOME/Library/LaunchAgents/${PW_LABEL}.plist"
  PYTHON_BIN="${PRICE_WATCH_PYTHON:-$(command -v python3)}"
  HOUR="${PRICE_WATCH_HOUR:-9}"
  MINUTE="${PRICE_WATCH_MINUTE:-45}"
  cat > "$PW_PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>${PW_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>${PYTHON_BIN}</string>
    <string>${REPO_DIR}/scripts/price_watch.py</string>
    <string>--apply</string>
    <string>--publish</string>
    <string>--repo-root</string>
    <string>${REPO_DIR}</string>
  </array>
  <key>WorkingDirectory</key><string>${REPO_DIR}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>StartCalendarInterval</key>
  <dict><key>Hour</key><integer>${HOUR}</integer><key>Minute</key><integer>${MINUTE}</integer></dict>
  <key>RunAtLoad</key><false/>
  <key>StandardOutPath</key><string>${HOME}/Library/Logs/ai-usage-report/price-watch.out.log</string>
  <key>StandardErrorPath</key><string>${HOME}/Library/Logs/ai-usage-report/price-watch.err.log</string>
</dict>
</plist>
EOF
  bootstrap_plist "$PW_LABEL" "$PW_PLIST"
  echo "installed ${PW_LABEL} daily at ${HOUR}:${MINUTE} -> ${REPO_DIR}/scripts/price_watch.py"
fi

if [[ -z "$ROLE" && "$INSTALL_PRICE_WATCH" -eq 0 ]]; then
  printf 'ERROR: specify --role coordinator|contributor and/or --price-watch\n' >&2
  exit 2
fi
