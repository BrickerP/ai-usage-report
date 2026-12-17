#!/bin/bash
# Install/update the daily deterministic official-price watcher for this Mac.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LABEL="com.brickerp.ai-usage-price-watch"
UID_NUM="$(id -u)"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
PYTHON_BIN="${PRICE_WATCH_PYTHON:-$(command -v python3)}"
HOUR="${PRICE_WATCH_HOUR:-9}"
MINUTE="${PRICE_WATCH_MINUTE:-45}"
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs/ai-usage-report"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PYTHON_BIN</string>
    <string>$ROOT/scripts/price_watch.py</string>
    <string>--apply</string>
    <string>--publish</string>
    <string>--repo-root</string>
    <string>$ROOT</string>
    <string>--usage</string>
    <string>$ROOT/public/usage.json</string>
  </array>
  <key>WorkingDirectory</key><string>$ROOT</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>StartCalendarInterval</key>
  <dict><key>Hour</key><integer>$HOUR</integer><key>Minute</key><integer>$MINUTE</integer></dict>
  <key>RunAtLoad</key><false/>
  <key>StandardOutPath</key><string>$HOME/Library/Logs/ai-usage-report/price-watch.out.log</string>
  <key>StandardErrorPath</key><string>$HOME/Library/Logs/ai-usage-report/price-watch.err.log</string>
</dict>
</plist>
EOF
plutil -lint "$PLIST" >/dev/null
launchctl bootout "gui/$UID_NUM/$LABEL" >/dev/null 2>&1 || true
launchctl bootstrap "gui/$UID_NUM" "$PLIST"
echo "installed $LABEL daily at $HOUR:$MINUTE -> $ROOT/scripts/price_watch.py"
