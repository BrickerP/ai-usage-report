"""One API gateway primary-account collector via signed-in Chrome (chrome-use).

Fetches raw day x model x source rows from /api/mine/usage_statistics without
folding cache_write into cache_read or mixing external keys.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from ..common import DEFAULT_TZ, load_json, resolve_tz, write_json_atomic

ONEAPI_BASE = "https://oneapi-comate.baidu-int.com"
GATEWAY_TIMEZONE = "Asia/Shanghai"
DEFAULT_DAYS = 31
STATS_MAX_DAYS = 90
ACCOUNTING_VERSION = 2
STATUS_VERSION = 1
DEFAULT_STATUS_PATH = (
    Path.home() / "Library" / "Application Support" / "ai-usage-report" / "oneapi-status.json"
)

STATS_FIELDS = (
    ("requests", "request_count"),
    ("input", "prompt_tokens"),
    ("output", "completion_tokens"),
    ("cache_read", "cache_read_tokens"),
    ("cache_write", "cache_write_tokens"),
    ("quota", "quota"),
)


class OneApiCollectorError(RuntimeError):
    error_code = "oneapi_refresh_failed"
    exit_code = 1

    def __init__(self, message: str, *, metadata: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.metadata = dict(metadata or {})


class OneApiReauthRequired(OneApiCollectorError):
    error_code = "oneapi_reauth_required"
    exit_code = 20


class OneApiBrowserUnavailable(OneApiCollectorError):
    error_code = "oneapi_browser_unavailable"
    exit_code = 21


class OneApiNetworkUnavailable(OneApiCollectorError):
    error_code = "oneapi_network_unavailable"
    exit_code = 22


class OneApiAccountMismatch(OneApiCollectorError):
    error_code = "oneapi_account_mismatch"
    exit_code = 23


class OneApiRefreshFailed(OneApiCollectorError):
    error_code = "oneapi_refresh_failed"
    exit_code = 1


def stats_windows(start: dt.date, end: dt.date) -> list[tuple[dt.date, dt.date]]:
    """Split a date range into consecutive <=90-day chunks accepted by the gateway."""
    windows: list[tuple[dt.date, dt.date]] = []
    chunk_start = start
    while chunk_start <= end:
        chunk_end = min(end, chunk_start + dt.timedelta(days=STATS_MAX_DAYS - 1))
        windows.append((chunk_start, chunk_end))
        chunk_start = chunk_end + dt.timedelta(days=1)
    return windows


def _stats_count(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and value.is_integer() and value >= 0:
        return int(value)
    return None


def normalize_stats_rows(
    raw_rows: Any,
    *,
    window_start: str,
    window_end: str,
) -> list[dict[str, Any]]:
    """Validate raw day x model x source rows for one statistics window."""
    if not isinstance(raw_rows, list):
        raise OneApiRefreshFailed("One API usage statistics have no daily rows")
    rows: list[dict[str, Any]] = []
    for item in raw_rows:
        if not isinstance(item, dict):
            raise OneApiRefreshFailed("One API usage statistics contain an invalid row")
        try:
            day = dt.date.fromisoformat(str(item.get("day") or "")).isoformat()
        except ValueError as exc:
            raise OneApiRefreshFailed("One API usage statistics contain an invalid day") from exc
        if not (window_start <= day <= window_end):
            raise OneApiRefreshFailed(
                f"One API usage statistics row {day} falls outside {window_start}..{window_end}"
            )
        row: dict[str, Any] = {
            "date": day,
            "model": str(item.get("model_name") or "").strip(),
            "source": str(item.get("source") or "").strip(),
        }
        for field, source_field in STATS_FIELDS:
            count = _stats_count(item.get(source_field, 0))
            if count is None:
                raise OneApiRefreshFailed(f"One API usage statistics contain an invalid {source_field}")
            row[field] = count
        rows.append(row)
    return rows


def chrome_use_path() -> str:
    explicit = os.environ.get("CHROME_USE_BIN", "").strip()
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file() or not os.access(path, os.X_OK):
            raise RuntimeError(f"CHROME_USE_BIN is not executable: {path}")
        return str(path)
    candidate = shutil.which("chrome-use")
    if candidate and os.access(candidate, os.X_OK):
        return str(Path(candidate).expanduser())
    fallback = Path.home() / ".local" / "bin" / "chrome-use"
    if fallback.is_file() and os.access(fallback, os.X_OK):
        return str(fallback)
    raise RuntimeError(f"chrome-use executable not found (checked CHROME_USE_BIN, PATH, {fallback})")


def _chrome_failure_type(stderr: str) -> type[OneApiCollectorError]:
    lowered = stderr.lower()
    if any(m in lowered for m in ("failed to connect", "daemon", "socket", "no such file or directory", "connection refused")):
        return OneApiBrowserUnavailable
    if any(m in lowered for m in ("err_name_not_resolved", "err_connection_timed_out", "err_internet_disconnected", "dns", "network unreachable")):
        return OneApiNetworkUnavailable
    return OneApiBrowserUnavailable


def chrome_browser_profile() -> str:
    return os.environ.get("ONEAPI_CHROME_BROWSER", "").strip()


def _run_chrome_command(
    cu: str,
    session_name: str,
    args: list[str],
    *,
    phase: str,
    timeout: int,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [cu]
    browser = chrome_browser_profile()
    if browser:
        cmd.extend(["--browser", browser])
    cmd.extend(["--session", session_name, *args])
    try:
        proc = subprocess.run(
            cmd,
            input=input_text,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise OneApiBrowserUnavailable(f"chrome-use {phase} failed: {type(exc).__name__}") from exc
    if proc.returncode != 0:
        raise _chrome_failure_type(proc.stderr or "")(f"chrome-use {phase} failed")
    return proc


def _decode_browser_object(raw: str, *, phase: str) -> dict[str, Any]:
    if not raw.strip():
        raise OneApiRefreshFailed(f"One API {phase} returned no result")
    try:
        value: Any = json.loads(raw)
        if isinstance(value, str):
            value = json.loads(value)
    except json.JSONDecodeError as exc:
        raise OneApiRefreshFailed(f"One API {phase} returned invalid JSON") from exc
    if not isinstance(value, dict):
        raise OneApiRefreshFailed(f"One API {phase} returned an unexpected result")
    return value


def _evaluate_browser_object(
    cu: str,
    session_name: str,
    js: str,
    *,
    phase: str,
    timeout_ms: int,
    process_timeout: int,
) -> dict[str, Any]:
    proc = _run_chrome_command(
        cu,
        session_name,
        ["eval", "--stdin", "--timeout", str(timeout_ms)],
        phase=phase,
        timeout=process_timeout,
        input_text=js,
    )
    return _decode_browser_object(proc.stdout, phase=phase)


def _raise_browser_error(error_code: str, message: str) -> None:
    mapping: dict[str, type[OneApiCollectorError]] = {
        OneApiReauthRequired.error_code: OneApiReauthRequired,
        OneApiBrowserUnavailable.error_code: OneApiBrowserUnavailable,
        OneApiNetworkUnavailable.error_code: OneApiNetworkUnavailable,
        OneApiRefreshFailed.error_code: OneApiRefreshFailed,
    }
    raise mapping.get(error_code, OneApiRefreshFailed)(message)


AUTH_CHECK_JS = r"""
(async () => {
  const BASE = '%(base)s';
  if (window.location.origin !== BASE) {
    return JSON.stringify({_authenticated: false, _error_code: 'oneapi_reauth_required'});
  }
  try {
    const response = await fetch(BASE + '/api/user/self', {
      credentials: 'same-origin', mode: 'same-origin', redirect: 'manual', cache: 'no-store',
    });
    if (response.type === 'opaqueredirect' || response.status === 401 || response.status === 403) {
      return JSON.stringify({_authenticated: false, _error_code: 'oneapi_reauth_required'});
    }
    if (response.status >= 500) {
      return JSON.stringify({_authenticated: false, _error_code: 'oneapi_network_unavailable'});
    }
    if (!response.ok) {
      return JSON.stringify({_authenticated: false, _error_code: 'oneapi_refresh_failed'});
    }
    let payload;
    try { payload = await response.json(); }
    catch (_err) { return JSON.stringify({_authenticated: false, _error_code: 'oneapi_reauth_required'}); }
    if (!payload || payload.success !== true) {
      return JSON.stringify({_authenticated: false, _error_code: 'oneapi_reauth_required'});
    }
    const account = payload.data;
    if (!account || !account.id || typeof account.username !== 'string' || !account.username.trim()) {
      return JSON.stringify({_authenticated: false, _error_code: 'oneapi_refresh_failed'});
    }
    return JSON.stringify({_authenticated: true, id: account.id, username: account.username});
  } catch (_err) {
    return JSON.stringify({_authenticated: false, _error_code: 'oneapi_network_unavailable'});
  }
})()
"""

FETCH_STATS_JS = r"""
(async () => {
  if (window.location.origin !== '%(base)s') {
    return JSON.stringify({_error_code: 'oneapi_reauth_required'});
  }
  const URL_PATH = '%(base)s/api/mine/usage_statistics?start_time=%(start)s&end_time=%(end)s';
  const MAX_ATTEMPTS = 3;
  const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  let lastError = '';
  for (let attempt = 0; attempt < MAX_ATTEMPTS; attempt++) {
    try {
      const response = await fetch(URL_PATH, {
        credentials: 'same-origin', mode: 'same-origin', redirect: 'manual', cache: 'no-store',
      });
      if (response.type === 'opaqueredirect' || response.status === 401 || response.status === 403) {
        return JSON.stringify({_error_code: 'oneapi_reauth_required'});
      }
      if (response.status === 429 || response.status >= 500) {
        lastError = 'oneapi_network_unavailable';
      } else if (!response.ok) {
        return JSON.stringify({_error_code: 'oneapi_refresh_failed'});
      } else {
        let payload;
        try { payload = await response.json(); }
        catch (_err) { return JSON.stringify({_error_code: 'oneapi_reauth_required'}); }
        const data = payload && payload.data;
        if (!payload || payload.success !== true || !data || !Array.isArray(data.daily_model_stats)) {
          return JSON.stringify({_error_code: 'oneapi_refresh_failed'});
        }
        return JSON.stringify({_complete: true, _rows: data.daily_model_stats});
      }
    } catch (_err) {
      lastError = 'oneapi_network_unavailable';
    }
    if (attempt + 1 < MAX_ATTEMPTS) await delay(1000 * Math.pow(2, attempt));
  }
  return JSON.stringify({_error_code: lastError || 'oneapi_refresh_failed'});
})()
"""


def _check_authentication(cu: str, session_name: str) -> tuple[str, str]:
    result = _evaluate_browser_object(
        cu,
        session_name,
        AUTH_CHECK_JS % {"base": ONEAPI_BASE},
        phase="authentication check",
        timeout_ms=30_000,
        process_timeout=45,
    )
    if result.get("_authenticated") is not True:
        _raise_browser_error(
            str(result.get("_error_code") or OneApiRefreshFailed.error_code),
            "One API authentication check failed",
        )
    user_id = str(result.get("id") or "").strip()
    username = str(result.get("username") or "").strip()
    if not user_id or not username:
        raise OneApiRefreshFailed("One API account identity is unavailable")
    expected = os.environ.get("ONEAPI_EXPECTED_USERNAME", "").strip()
    if expected and username != expected:
        raise OneApiAccountMismatch("Unexpected One API account in Chrome")
    return user_id, username


def collect_oneapi_rows(
    *,
    timezone: str = DEFAULT_TZ,
    since: str = "",
    until: str = "",
    days: int = DEFAULT_DAYS,
) -> dict[str, Any]:
    """Fetch complete primary-account raw rows from One API for the requested window."""
    if days < 1:
        raise ValueError("days must be at least 1")
    if timezone != GATEWAY_TIMEZONE:
        raise ValueError(f"One API usage statistics use {GATEWAY_TIMEZONE} calendar days")
    tz = resolve_tz(timezone)
    end_date = dt.date.fromisoformat(until) if until else dt.datetime.now(tz=tz).date()
    start_date = dt.date.fromisoformat(since) if since else end_date - dt.timedelta(days=days - 1)
    if start_date > end_date:
        raise ValueError("since must not be after until")

    try:
        cu = chrome_use_path()
    except RuntimeError as exc:
        raise OneApiBrowserUnavailable("chrome-use executable is unavailable") from exc

    session_name = f"oneapi-usage-{secrets.token_hex(8)}"
    silent_sso_attempted = False
    try:
        _run_chrome_command(cu, session_name, ["open", ONEAPI_BASE + "/mine"], phase="open", timeout=60)
        try:
            identity = _check_authentication(cu, session_name)
        except OneApiReauthRequired:
            silent_sso_attempted = True
            _run_chrome_command(cu, session_name, ["open", ONEAPI_BASE + "/log"], phase="silent SSO", timeout=90)
            for attempt in range(5):
                try:
                    identity = _check_authentication(cu, session_name)
                    break
                except OneApiReauthRequired:
                    if attempt == 4:
                        raise
                    time.sleep(1)

        rows: list[dict[str, Any]] = []
        for chunk_start, chunk_end in stats_windows(start_date, end_date):
            browser_result = _evaluate_browser_object(
                cu,
                session_name,
                FETCH_STATS_JS
                % {
                    "base": ONEAPI_BASE,
                    "start": chunk_start.isoformat(),
                    "end": chunk_end.isoformat(),
                },
                phase="usage statistics fetch",
                timeout_ms=120_000,
                process_timeout=150,
            )
            error_code = str(browser_result.get("_error_code") or "")
            if error_code:
                _raise_browser_error(error_code, "One API usage statistics fetch failed")
            if browser_result.get("_complete") is not True:
                raise OneApiRefreshFailed("One API usage statistics response is incomplete")
            rows.extend(
                normalize_stats_rows(
                    browser_result.get("_rows"),
                    window_start=chunk_start.isoformat(),
                    window_end=chunk_end.isoformat(),
                )
            )
        if _check_authentication(cu, session_name) != identity:
            raise OneApiAccountMismatch("One API account changed during collection")
    except OneApiCollectorError as exc:
        exc.metadata.setdefault("silent_sso_attempted", silent_sso_attempted)
        raise
    finally:
        try:
            _run_chrome_command(cu, session_name, ["done"], phase="cleanup", timeout=30)
        except OneApiCollectorError:
            print("WARN: chrome-use done did not complete", file=sys.stderr)

    return {
        "window_start": start_date.isoformat(),
        "window_end": end_date.isoformat(),
        "timezone": timezone,
        "captured_at": dt.datetime.now(tz=tz).isoformat(timespec="seconds"),
        "rows": rows,
        "silent_sso_attempted": silent_sso_attempted,
    }


def write_status_and_notify(
    *,
    status_path: Path | None,
    timezone: str,
    error: OneApiCollectorError | None = None,
    silent_sso_attempted: bool = False,
    notify: bool = False,
) -> None:
    """Persist safe status metadata and optionally send a daily-deduped macOS alert."""
    observed = dt.datetime.now(tz=resolve_tz(timezone))
    if error is None:
        payload = {
            "version": STATUS_VERSION,
            "observed_at": observed.isoformat(timespec="seconds"),
            "status": "fresh",
            "error_code": "",
            "session": {"silent_sso_attempted": bool(silent_sso_attempted)},
            "notification": {"required": False, "dedupe_key": ""},
        }
    else:
        requires_reauth = isinstance(error, (OneApiReauthRequired, OneApiAccountMismatch))
        payload = {
            "version": STATUS_VERSION,
            "observed_at": observed.isoformat(timespec="seconds"),
            "status": "reauth_required" if requires_reauth else "failed",
            "error_code": error.error_code,
            "session": {"silent_sso_attempted": bool(error.metadata.get("silent_sso_attempted"))},
            "notification": {
                "required": True,
                "dedupe_key": f"{error.error_code}:{observed.date().isoformat()}",
            },
        }
    if status_path is not None:
        try:
            write_json_atomic(status_path, payload, mode=0o600)
        except OSError:
            print("WARN: could not write One API status metadata", file=sys.stderr)
            return
    if not notify or error is None or status_path is None:
        return
    if not Path("/usr/bin/osascript").is_file():
        return
    dedupe_key = payload["notification"]["dedupe_key"]
    marker_path = Path(str(status_path) + ".last-notification")
    try:
        if marker_path.is_file() and marker_path.read_text(encoding="utf-8").strip() == dedupe_key:
            return
    except OSError:
        pass
    messages = {
        "oneapi_account_mismatch": "Chrome 中的 One API 账号不匹配。请切换回报表账号，下次采集将自动补齐。",
        "oneapi_browser_unavailable": "One API 无法连接 Chrome，请检查浏览器和 chrome-use 扩展。历史数据已保留。",
        "oneapi_network_unavailable": "One API 采集失败（网络不可用）；本次发布沿用旧快照，今天的用量可能不完整。",
        "oneapi_refresh_failed": "One API 采集失败（数据刷新异常）；本次发布沿用旧快照，今天的用量可能不完整。",
    }
    message = messages.get(error.error_code, "请在日常 Chrome 中登录 One API。历史数据已保留，下次采集将自动补齐。")
    proc = subprocess.run(
        [
            "/usr/bin/osascript",
            "-e", "on run argv",
            "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
            "-e", "end run",
            "AI Usage · One API",
            message,
        ],
        capture_output=True,
        check=False,
    )
    if proc.returncode == 0:
        try:
            marker_path.write_text(dedupe_key + "\n", encoding="utf-8")
            os.chmod(marker_path, 0o600)
        except OSError:
            pass
