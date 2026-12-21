"""Shared primitives for date/time handling, coercion, atomic I/O, and IDs."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import re
import tempfile
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

SCRIPTS_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = SCRIPTS_DIR.parent
DATA_DIR = REPO_ROOT / "data"
PRICING_DATA_DIR = SCRIPTS_DIR / "pricing" / "data"
PUBLIC_DIR = REPO_ROOT / "public"
DOCS_DIR = REPO_ROOT / "docs"
SRC_LEDGER_DIR = REPO_ROOT / "src" / "ledger"

DEFAULT_TZ = "Asia/Shanghai"
TOKEN_FIELDS = ("input", "output", "cache_read", "cache_write")


def safe_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def nonneg_int(value: Any) -> int:
    return max(0, safe_int(value))


def safe_float(value: Any) -> float:
    if isinstance(value, bool) or value is None:
        return 0.0
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return 0.0
    return parsed if math.isfinite(parsed) else 0.0


def resolve_tz(name: str) -> dt.tzinfo:
    try:
        return ZoneInfo(name)
    except Exception as exc:
        raise ValueError(f"invalid timezone: {name}") from exc


def local_now(timezone: str = DEFAULT_TZ) -> dt.datetime:
    return dt.datetime.now(tz=resolve_tz(timezone))


def local_today(timezone: str = DEFAULT_TZ) -> str:
    return local_now(timezone).date().isoformat()


def shift_day(date_key: str, delta_days: int) -> str:
    return (dt.date.fromisoformat(date_key) + dt.timedelta(days=delta_days)).isoformat()


def previous_day(date_key: str) -> str:
    return shift_day(date_key, -1)


def valid_iso_date(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parsed = dt.date.fromisoformat(raw)
    except ValueError:
        return ""
    return parsed.isoformat() if parsed.isoformat() == raw else ""


def valid_iso_timestamp(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return ""
    return raw


def parse_iso_timestamp(value: Any, default_tz: dt.tzinfo | None = None) -> dt.datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        if default_tz is None:
            return None
        parsed = parsed.replace(tzinfo=default_tz)
    return parsed


def local_day_window(timezone: str, target: dt.date | None = None) -> tuple[str, int, int]:
    tz = resolve_tz(timezone)
    day = target or dt.datetime.now(tz=tz).date()
    start = dt.datetime.combine(day, dt.time.min, tzinfo=tz)
    end = start + dt.timedelta(days=1)
    return day.isoformat(), int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def ms_to_calendar_date(ms_val: Any, tz_name: str) -> str:
    ms = safe_int(ms_val)
    if ms <= 0:
        return ""
    utc = dt.datetime.fromtimestamp(ms / 1000, tz=dt.timezone.utc)
    return utc.astimezone(resolve_tz(tz_name)).date().isoformat()


def sanitize_machine_id(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value.strip()).strip("-._")
    return cleaned[:80] or "machine"


def resolve_machine_id(explicit: str | None = None) -> str:
    if explicit and explicit.strip():
        return sanitize_machine_id(explicit)
    env = os.environ.get("AI_USAGE_MACHINE_ID", "").strip()
    if env:
        return sanitize_machine_id(env)
    raise ValueError("stable machine id is required; pass --machine-id or set AI_USAGE_MACHINE_ID")


def stable_sha256(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def load_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def fsync_directory(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def write_bytes_atomic(path: Path, data: bytes, mode: int | None = None) -> None:
    """Write bytes beside destination, fsync file and parent dir, and replace atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    target_mode = mode if mode is not None else (path.stat().st_mode & 0o777 if path.exists() else 0o644)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "wb",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temp_path = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, target_mode)
        os.replace(temp_path, path)
        fsync_directory(path.parent)
    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink(missing_ok=True)


def write_json_atomic(
    path: Path,
    payload: Any,
    *,
    compact: bool = False,
    mode: int | None = None,
) -> None:
    text = (
        json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        if compact
        else json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False)
    ) + "\n"
    write_bytes_atomic(path, text.encode("utf-8"), mode=mode)
