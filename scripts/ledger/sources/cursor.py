"""Cursor Dashboard API collector with macOS Safe Storage decryption."""
from __future__ import annotations

import base64
import ctypes
import datetime as dt
import hashlib
import json
import math
import re
import sqlite3
import ssl
import subprocess
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib import error, request

from ..common import load_json, ms_to_calendar_date, safe_float, safe_int

BASE_URL = "https://api2.cursor.sh"
CURSOR_STATE_KEY = "src.vs.platform.reactivestorage.browser.reactiveStorageServiceImpl.persistentStorage.applicationUser"
CURSOR_START = dt.datetime(2025, 1, 1, tzinfo=dt.timezone.utc)
CURSOR_PRICING_VERSION = "cursor-charged-cents-v1"
SAFE_STORAGE_PREFIX = "cursor-safe-storage:v1:"
SAFE_STORAGE_SERVICE = "Cursor Safe Storage"
SAFE_STORAGE_ACCOUNT = "Cursor Key"
PAGINATION_SHIFT_RETRIES = 2


def sqlite_connect_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def cursor_product_version() -> str:
    data = load_json(Path("/Applications/Cursor.app/Contents/Resources/app/product.json")) or {}
    return str(data.get("version") or "desktop")


def safe_storage_key() -> bytes:
    """Derive the safeStorage key from the macOS login keychain."""
    proc = subprocess.run(
        [
            "/usr/bin/security",
            "find-generic-password",
            "-s",
            SAFE_STORAGE_SERVICE,
            "-a",
            SAFE_STORAGE_ACCOUNT,
            "-w",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError("the Cursor Safe Storage keychain secret is unavailable")
    secret = proc.stdout.rstrip("\n").encode("utf-8")
    return hashlib.pbkdf2_hmac("sha1", secret, b"saltysalt", 1003, 16)


def aes_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    """Decrypt AES-CBC with PKCS#7 padding through macOS CommonCrypto."""
    common_crypto = ctypes.CDLL("/usr/lib/system/libcommonCrypto.dylib")
    common_crypto.CCCrypt.restype = ctypes.c_int32
    common_crypto.CCCrypt.argtypes = [
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    output = ctypes.create_string_buffer(len(data) + 16)
    written = ctypes.c_size_t(0)
    status = common_crypto.CCCrypt(
        1,  # kCCDecrypt
        0,  # kCCAlgorithmAES
        1,  # kCCOptionPKCS7Padding
        key,
        len(key),
        iv,
        data,
        len(data),
        output,
        len(output),
        ctypes.byref(written),
    )
    if status != 0:
        raise ValueError(f"CommonCrypto decryption failed with status {status}")
    return output.raw[: written.value]


def decrypt_safe_storage(value: str) -> str:
    blob = base64.b64decode(value[len(SAFE_STORAGE_PREFIX) :], validate=True)
    if blob[:3] != b"v10":
        raise ValueError("unsupported Cursor safe storage version")
    return aes_cbc_decrypt(safe_storage_key(), b" " * 16, blob[3:]).decode("utf-8")


def read_cursor_state(home: Path) -> dict[str, Any]:
    db_path = home / "Library" / "Application Support" / "Cursor" / "User" / "globalStorage" / "state.vscdb"
    state: dict[str, Any] = {
        "db_path": str(db_path),
        "exists": db_path.exists(),
        "access_token": "",
        "email": "",
        "membership": "",
        "subscription_status": "",
        "dashboard_user_id": 0,
        "team_ids": [],
    }
    if not db_path.exists():
        return state
    with closing(sqlite_connect_ro(db_path)) as conn:
        def get_value(key: str) -> str:
            row = conn.execute("select value from ItemTable where key=?", (key,)).fetchone()
            if not row:
                return ""
            val = row[0]
            return val.decode("utf-8", "replace") if isinstance(val, bytes) else str(val)

        state["access_token"] = get_value("cursorAuth/accessToken")
        state["email"] = get_value("cursorAuth/cachedEmail")
        state["membership"] = get_value("cursorAuth/stripeMembershipType")
        state["subscription_status"] = get_value("cursorAuth/stripeSubscriptionStatus")
        raw_app = get_value(CURSOR_STATE_KEY)
    if raw_app:
        try:
            app_user = json.loads(raw_app)
        except json.JSONDecodeError:
            app_user = {}
        if isinstance(app_user, dict):
            ai_settings = app_user.get("aiSettings") if isinstance(app_user.get("aiSettings"), dict) else {}
            team_ids = ai_settings.get("teamIds")
            state["team_ids"] = team_ids if isinstance(team_ids, list) else []
            state["dashboard_user_id"] = safe_int(app_user.get("dashboardUserId"))
    if state["access_token"].startswith(SAFE_STORAGE_PREFIX):
        try:
            state["access_token"] = decrypt_safe_storage(state["access_token"])
        except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
            state["access_token"] = ""
            state["token_error"] = (
                f"local Cursor access token could not be decrypted ({type(exc).__name__}); "
                "allow security to read the Cursor Safe Storage keychain item"
            )
    return state


def _redact(value: Any, token: str, email: str) -> Any:
    if isinstance(value, dict):
        output = {}
        for key, child in value.items():
            lower = key.lower()
            if lower in {"authorization", "accesstoken", "refreshtoken", "paymentid", "authid", "workosid"}:
                output[key] = "<redacted>"
            elif lower == "email":
                output[key] = "<email>"
            elif lower == "userid":
                output[key] = "<user-id>"
            else:
                output[key] = _redact(child, token, email)
        return output
    if isinstance(value, list):
        return [_redact(item, token, email) for item in value]
    if isinstance(value, str):
        text = value
        if token:
            text = text.replace(token, "<access-token>")
        if email:
            text = text.replace(email, "<email>")
        text = re.sub(r"Bearer\s+[A-Za-z0-9._-]+", "Bearer <token>", text)
        text = re.sub(r"sk-[A-Za-z0-9_-]{20,}", "sk-<redacted>", text)
        return text
    return value


def redacted_error_summary(value: Any, token: str = "", email: str = "", *, limit: int = 800) -> str:
    redacted = _redact(value, token, email) if (token or email) else value
    code = str(redacted.get("code") or "") if isinstance(redacted, dict) else ""
    body = json.dumps(redacted, ensure_ascii=True, sort_keys=True)
    if len(body) > limit:
        body = body[:limit] + "..."
    return f"{code}: {body}" if code else body


def usable_proxies() -> dict[str, str]:
    """Keep proxies urllib supports; drop https:// proxy URLs urllib mishandles."""
    return {
        scheme: url
        for scheme, url in request.getproxies().items()
        if not str(url).lower().startswith("https://")
    }


class CursorClient:
    def __init__(self, token: str, version: str, email: str) -> None:
        self.token = token
        self.version = version
        self.email = email
        self.context = ssl.create_default_context()
        self.opener = request.build_opener(
            request.ProxyHandler(usable_proxies()),
            request.HTTPSHandler(context=self.context),
        )

    def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Connect-Protocol-Version": "1",
            "x-cursor-client-version": self.version,
            "x-cursor-client-type": "ide",
            "x-cursor-client-device-type": "desktop",
            "x-cursor-timezone": dt.datetime.now().astimezone().tzname() or "local",
            "User-Agent": f"Cursor/{self.version}",
        }

    def dashboard(self, method: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, str], bytes]:
        url = f"{BASE_URL}/aiserver.v1.DashboardService/{method}"
        data = json.dumps(body or {}, separators=(",", ":")).encode("utf-8")
        req = request.Request(url, data=data, headers=self.headers(), method="POST")
        try:
            with self.opener.open(req, timeout=30) as response:
                return response.status, dict(response.headers.items()), response.read()
        except error.HTTPError as exc:
            return exc.code, dict(exc.headers.items()), exc.read()


def decode_json(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        return raw.decode("utf-8", "replace")


def _call_dashboard(client: CursorClient, method: str, body: dict[str, Any]) -> dict[str, Any]:
    try:
        status, _headers, raw = client.dashboard(method, body)
    except Exception as exc:
        return {"_status": "exception", "_error": f"{type(exc).__name__}: {exc}"}
    decoded = decode_json(raw)
    if not (200 <= status < 300):
        summary = redacted_error_summary(decoded, client.token, client.email)
        return {"_status": status, "_error": f"HTTP {status} {summary}"}
    return decoded if isinstance(decoded, dict) else {}


def _fetch_paginated_events(
    client: CursorClient,
    *,
    team_id: int,
    user_id: int,
    start_ms: int,
    end_ms: int,
    page_size: int,
) -> tuple[list[dict[str, Any]], bool, bool, str]:
    """Fetch all GetFilteredUsageEvents pages.

    Returns ``(events, complete, count_shifted, error_message)``.
    """
    expected_count: int | None = None
    all_events: list[dict[str, Any]] = []
    page = 1
    while True:
        response = _call_dashboard(
            client,
            "GetFilteredUsageEvents",
            {
                "teamId": team_id,
                "userId": user_id,
                "startDate": start_ms,
                "endDate": end_ms,
                "page": page,
                "pageSize": page_size,
            },
        )
        if response.get("_status"):
            return all_events, False, False, f"GetFilteredUsageEvents failed: {response.get('_error')}"
        if not response:
            # Cursor returns literal `{}` when the requested window has zero events.
            if expected_count is None and not all_events:
                return [], True, False, ""
            return all_events, False, False, "empty page after non-empty start"

        raw_count = response.get("totalUsageEventsCount")
        page_count: int | None = None
        if isinstance(raw_count, int) and not isinstance(raw_count, bool) and raw_count >= 0:
            page_count = raw_count
        elif isinstance(raw_count, str) and raw_count.isdigit():
            page_count = int(raw_count)
        if page_count is None:
            return all_events, False, False, "missing totalUsageEventsCount"
        if expected_count is None:
            expected_count = page_count
        elif page_count != expected_count:
            return all_events, False, True, f"totalUsageEventsCount shifted ({expected_count} -> {page_count})"

        raw_rows = response.get("usageEventsDisplay") or []
        events = [item for item in raw_rows if isinstance(item, dict)]
        if not events:
            if expected_count > len(all_events):
                return all_events, False, False, "pagination ended before expected_count"
            break
        all_events.extend(events)
        if len(events) < page_size or page * page_size >= expected_count:
            break
        page += 1

    complete = expected_count is not None and len(all_events) == expected_count
    err = "" if complete else f"processed {len(all_events)} of {expected_count} events"
    return all_events, complete, False, err


def collect_cursor_daily(
    home: Path,
    timezone: str,
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
    page_size: int = 500,
) -> dict[str, Any]:
    """Collect Cursor daily×model usage via DashboardService/GetFilteredUsageEvents."""
    state = read_cursor_state(home)
    token = str(state.get("access_token") or "")
    if not token:
        return {
            "available": False,
            "complete": False,
            "daily": [],
            "window_end": "",
            "last_event_day": "",
            "error_code": "cursor_unavailable",
            "error": str(state.get("token_error") or "missing local Cursor access token"),
        }

    client = CursorClient(token, cursor_product_version(), str(state.get("email") or ""))
    user_id = safe_int(state.get("dashboard_user_id"))
    team_ids = state.get("team_ids") if isinstance(state.get("team_ids"), list) else []
    team_id = safe_int(team_ids[0]) if team_ids else 0
    resolved_end_ms = end_ms if end_ms is not None else int(dt.datetime.now(tz=dt.timezone.utc).timestamp() * 1000)
    resolved_start_ms = start_ms if start_ms is not None else int(CURSOR_START.timestamp() * 1000)

    events: list[dict[str, Any]] = []
    complete = False
    err_msg = ""
    for _attempt in range(1 + PAGINATION_SHIFT_RETRIES):
        events, complete, shifted, err_msg = _fetch_paginated_events(
            client,
            team_id=team_id,
            user_id=user_id,
            start_ms=resolved_start_ms,
            end_ms=resolved_end_ms,
            page_size=max(1, page_size),
        )
        if complete or not shifted:
            break

    by_day_model: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    last_event_day = ""
    invalid_cost_events = 0
    invalid_ts_events = 0
    for item in events:
        day_key = ms_to_calendar_date(item.get("timestamp"), timezone)
        if not day_key:
            invalid_ts_events += 1
            complete = False
            continue
        last_event_day = max(last_event_day, day_key)
        usage = item.get("tokenUsage") if isinstance(item.get("tokenUsage"), dict) else {}
        inp = safe_int(usage.get("inputTokens"))
        outp = safe_int(usage.get("outputTokens"))
        cw = safe_int(usage.get("cacheWriteTokens"))
        cr = safe_int(usage.get("cacheReadTokens"))
        raw_cents = item.get("chargedCents")
        try:
            if (
                raw_cents is None
                or isinstance(raw_cents, bool)
                or (isinstance(raw_cents, str) and not raw_cents.strip())
            ):
                raise ValueError("missing chargedCents")
            charged_cents = float(raw_cents)
            if not math.isfinite(charged_cents):
                raise ValueError("non-finite chargedCents")
        except (TypeError, ValueError):
            charged_cents = 0.0
            invalid_cost_events += 1
            complete = False

        model_name = str(item.get("model") or "Unattributed").strip() or "Unattributed"
        acc = by_day_model[day_key].setdefault(
            model_name,
            {"model": model_name, "input": 0, "output": 0, "cache_read": 0, "cache_write": 0, "tokens": 0, "cost": 0.0},
        )
        acc["input"] += inp
        acc["output"] += outp
        acc["cache_read"] += cr
        acc["cache_write"] += cw
        acc["tokens"] += inp + outp + cr + cw
        acc["cost"] += charged_cents / 100.0

    if invalid_cost_events:
        err_msg = f"missing or invalid chargedCents on {invalid_cost_events} event(s)"
    elif invalid_ts_events:
        err_msg = f"missing or invalid timestamp on {invalid_ts_events} event(s)"

    daily: list[dict[str, Any]] = []
    if complete:
        for day_key in sorted(by_day_model):
            models = sorted(
                by_day_model[day_key].values(),
                key=lambda row: (-row["tokens"], row["model"]),
            )
            daily.append(
                {
                    "date": day_key,
                    "input": sum(m["input"] for m in models),
                    "output": sum(m["output"] for m in models),
                    "cache_read": sum(m["cache_read"] for m in models),
                    "cache_write": sum(m["cache_write"] for m in models),
                    "tokens": sum(m["tokens"] for m in models),
                    "cost": sum(m["cost"] for m in models),
                    "models": models,
                }
            )

    window_end = ms_to_calendar_date(resolved_end_ms - 1, timezone) if complete else ""
    return {
        "available": True,
        "complete": complete,
        "daily": daily,
        "window_end": window_end,
        "last_event_day": last_event_day,
        "pricing_version": CURSOR_PRICING_VERSION,
        "error_code": "" if complete else "cursor_incomplete",
        "error": err_msg,
    }
