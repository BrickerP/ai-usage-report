#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TMP="$(mktemp -d "${TMPDIR:-/tmp}/ai-usage-apps-test.XXXXXX")"
trap 'rm -rf -- "$TMP"' EXIT
WRAPPER="$ROOT/scripts/with-usage-apps.sh"
CURSOR=com.todesktop.230313mzl4w4u92
CHROME=com.google.Chrome
export MOCK_APPS="$TMP/apps" WRAPPER CURSOR CHROME
mkdir -p "$MOCK_APPS" "$TMP/bin"
export PATH="$TMP/bin:$PATH"

cat > "$TMP/bin/osascript" <<'SH'
#!/usr/bin/env bash
set -eu
file="$MOCK_APPS/$5"
case "$4" in
  running)
    if [[ -f "$file" ]]; then echo running; else echo stopped; fi
    ;;
  quit-owned)
    if [[ -f "$file" && "$(<"$file")" == "$6" ]]; then
      [[ "${MOCK_REFUSE_QUIT:-}" != "$5" ]] || exit 1
      rm -- "$file"
      echo 1
    else
      echo 0
    fi
    ;;
  *) exit 2 ;;
esac
SH
cat > "$TMP/bin/open" <<'SH'
#!/usr/bin/env bash
set -eu
case "$3" in
  /Applications/Cursor.app) bundle="$CURSOR" ;;
  '/Applications/Google Chrome.app') bundle="$CHROME" ;;
  *) exit 2 ;;
esac
[[ "$4" == --env && "$5" == AI_USAGE_REPORT_APP_OWNER=* ]] || exit 2
if [[ "${MOCK_USER_RACE:-}" == "$bundle" ]]; then
  printf 'user\n' > "$MOCK_APPS/$bundle"
else
  printf '%s\n' "${5#*=}" > "$MOCK_APPS/$bundle"
fi
SH
printf '#!/bin/sh\necho test-run-id\n' > "$TMP/bin/uuidgen"
printf '#!/bin/sh\nexit 0\n' > "$TMP/bin/sleep"
chmod +x "$TMP/bin/"*

printf 'user\n' > "$MOCK_APPS/$CHROME"
bash "$WRAPPER" bash -ec '[[ -f "$MOCK_APPS/$CURSOR" && $(<"$MOCK_APPS/$CHROME") == user ]]'
[[ ! -e "$MOCK_APPS/$CURSOR" && "$(<"$MOCK_APPS/$CHROME")" == user ]]
printf 'PASS: only this run’s app was closed after successful collection\n'

rm -- "$MOCK_APPS/$CHROME"
if bash "$WRAPPER" bash -ec '[[ -f "$MOCK_APPS/$CURSOR" && -f "$MOCK_APPS/$CHROME" ]]; exit 17'; then
  printf 'FAIL: expected the collector to fail\n' >&2
  exit 1
else
  [[ "$?" == 17 ]]
fi
[[ ! -e "$MOCK_APPS/$CURSOR" && ! -e "$MOCK_APPS/$CHROME" ]]
printf 'PASS: both apps were closed and the collector’s failure status was preserved\n'

MOCK_USER_RACE="$CURSOR" AI_USAGE_REQUIRE_CHROME=0 bash "$WRAPPER" true
[[ "$(<"$MOCK_APPS/$CURSOR")" == user && ! -e "$MOCK_APPS/$CHROME" ]]
rm -- "$MOCK_APPS/$CURSOR"
printf 'PASS: a user launch racing with preflight was left running\n'

MOCK_REFUSE_QUIT="$CHROME" bash "$WRAPPER" true > "$TMP/quit-refused.log" 2>&1
[[ ! -e "$MOCK_APPS/$CURSOR" && -e "$MOCK_APPS/$CHROME" ]]
grep -q "WARN: could not finish closing $CHROME" "$TMP/quit-refused.log"
rm -- "$MOCK_APPS/$CHROME"
printf 'PASS: a refused quit was logged without failing collection or forcing the app to close\n'

export COLLECT_STARTED="$TMP/collect-started"
cat > "$TMP/stoppable-publisher.sh" <<'SH'
trap 'exit 143' TERM
bash "$WRAPPER" bash -ec 'touch "$COLLECT_STARTED"; exec /bin/sleep 10'
SH
AI_USAGE_LOCK_ROOT="$TMP" AI_USAGE_PUBLISH_SCRIPT="$TMP/stoppable-publisher.sh" \
  bash "$ROOT/scripts/launchd-run.sh" &
runner=$!
for _ in $(seq 1 50); do
  [[ ! -e "$COLLECT_STARTED" ]] || break
  /bin/sleep 0.05
done
[[ -f "$COLLECT_STARTED" ]]
kill -s TERM "$runner"
if wait "$runner"; then
  printf 'FAIL: expected the publisher to exit after SIGTERM\n' >&2
  exit 1
else
  [[ "$?" == 143 ]]
fi
[[ ! -e "$MOCK_APPS/$CURSOR" && ! -e "$MOCK_APPS/$CHROME" ]]
printf 'PASS: stopping the launchd wrapper waits for the collector’s app cleanup\n'
