"""Single-writer durable source ledger storage under data/machines/ and data/accounts/.

Each Mac only ever writes its own data/machines/<machine_id>.json.
Only the coordinator writes data/accounts/cursor.json and data/accounts/oneapi.json.
data/accounts/claude-legacy.json is immutable historical archive data.
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any, Callable

from .common import (
    DEFAULT_TZ,
    PRICING_DATA_DIR,
    TOKEN_FIELDS,
    local_now,
    nonneg_int,
    previous_day,
    resolve_tz,
    safe_float,
    safe_int,
    shift_day,
    valid_iso_date,
    valid_iso_timestamp,
    write_json_atomic,
)
from .sources import antigravity as antigravity_src
from .sources import codex as codex_src
from .sources import cursor as cursor_src
from .sources import dsh as dsh_src
from .sources import oneapi as oneapi_src
from .sources import opencode as opencode_src

MACHINE_SCHEMA_VERSION = 5
ACCOUNT_SCHEMA_VERSION = 1
MAX_INCOMPLETE_LOOKBACK_DAYS = 14
EXTERNAL_RECOMPUTE_DAYS = 40


def _model_tokens(entry: dict[str, Any]) -> int:
    return sum(nonneg_int(entry.get(field)) for field in TOKEN_FIELDS)


def _read_strict_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"expected JSON object in {path}")
    return payload


def load_machine_ledgers(data_dir: Path) -> list[dict[str, Any]]:
    """Load and validate all machine ledgers under data/machines/*.json."""
    machines_dir = data_dir / "machines"
    if not machines_dir.is_dir():
        return []
    ledgers: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    active_hostnames: dict[str, str] = {}
    for path in sorted(machines_dir.glob("*.json")):
        payload = _read_strict_json(path)
        if payload.get("schema_version") != MACHINE_SCHEMA_VERSION:
            raise ValueError(
                f"{path}: unsupported machine schema_version {payload.get('schema_version')!r}"
            )
        machine_id = str(payload.get("machine_id") or "").strip()
        if not machine_id or machine_id != path.stem:
            raise ValueError(f"{path}: machine_id {machine_id!r} must match filename {path.stem!r}")
        if machine_id in seen_ids:
            raise ValueError(f"duplicate machine_id: {machine_id}")
        seen_ids.add(machine_id)
        timezone = str(payload.get("timezone") or "").strip()
        resolve_tz(timezone)
        retired = bool(payload.get("retired", False))
        hostname = str(payload.get("hostname") or "").strip()
        if not retired and hostname:
            prior = active_hostnames.get(hostname)
            if prior and prior != machine_id:
                raise ValueError(
                    f"duplicate active hostname {hostname!r} across {prior!r} and {machine_id!r}"
                )
            active_hostnames[hostname] = machine_id
        ledgers.append(payload)
    return ledgers


def load_account_ledger(data_dir: Path, name: str) -> dict[str, Any] | None:
    """Load one account ledger under data/accounts/<name>.json if present."""
    path = data_dir / "accounts" / f"{name}.json"
    if not path.is_file():
        return None
    payload = _read_strict_json(path)
    if payload.get("schema_version") != ACCOUNT_SCHEMA_VERSION:
        raise ValueError(
            f"{path}: unsupported account schema_version {payload.get('schema_version')!r}"
        )
    return payload


def _merge_local_day_models(
    existing_models: list[dict[str, Any]],
    fresh_models: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """High-water per-model merge so deleted local logs never shrink stored totals."""
    by_name: dict[str, dict[str, Any]] = {}
    for item in existing_models:
        if not isinstance(item, dict):
            continue
        name = str(item.get("model") or "").strip()
        if name:
            by_name[name] = dict(item)

    for item in fresh_models:
        if not isinstance(item, dict):
            continue
        name = str(item.get("model") or "").strip()
        if not name:
            continue
        prev = by_name.get(name)
        if prev is None:
            by_name[name] = dict(item)
            continue
        fresh_tok = _model_tokens(item)
        prev_tok = _model_tokens(prev)
        if fresh_tok > prev_tok:
            merged = dict(item)
            if "legacy_cost" in prev and "legacy_cost" not in merged:
                merged["legacy_cost"] = prev["legacy_cost"]
            by_name[name] = merged
        elif fresh_tok == prev_tok:
            merged = dict(item)
            if "reasoning" not in merged and "reasoning" in prev:
                merged["reasoning"] = prev["reasoning"]
            if "legacy_cost" in prev and "legacy_cost" not in merged:
                merged["legacy_cost"] = prev["legacy_cost"]
            by_name[name] = merged
        # When fresh_tok < prev_tok, retain prev (deleted/archived local JSONL protection).

    result = list(by_name.values())
    result.sort(key=lambda m: (-_model_tokens(m), str(m.get("model") or "")))
    return result


def _merge_local_daily(
    existing_daily: list[dict[str, Any]],
    fresh_daily: list[dict[str, Any]],
    *,
    scan_since: str,
) -> list[dict[str, Any]]:
    existing_by_date: dict[str, list[dict[str, Any]]] = {}
    for row in existing_daily:
        if not isinstance(row, dict):
            continue
        day = valid_iso_date(row.get("date"))
        if day:
            existing_by_date[day] = [dict(m) for m in (row.get("models") or []) if isinstance(m, dict)]

    fresh_by_date: dict[str, list[dict[str, Any]]] = {}
    for row in fresh_daily:
        if not isinstance(row, dict):
            continue
        day = valid_iso_date(row.get("date"))
        if day:
            fresh_by_date[day] = [dict(m) for m in (row.get("models") or []) if isinstance(m, dict)]

    all_dates = sorted(set(existing_by_date) | set(fresh_by_date))
    merged: list[dict[str, Any]] = []
    for day in all_dates:
        if scan_since and day < scan_since:
            models = existing_by_date.get(day, [])
        else:
            models = _merge_local_day_models(
                existing_by_date.get(day, []),
                fresh_by_date.get(day, []),
            )
        if models:
            merged.append({"date": day, "models": models})
    return merged


def _refresh_local_source_block(
    prev_block: dict[str, Any],
    *,
    skip: bool,
    resolved_home: Path,
    timezone: str,
    resolved_today: str,
    collector: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    """Incrementally scan and high-water-merge a local per-machine token source."""
    prev_daily = prev_block.get("daily") if isinstance(prev_block.get("daily"), list) else []
    prev_mutable = valid_iso_date(prev_block.get("mutable_from"))
    prev_scan_complete = bool(prev_block.get("scan_complete", True))
    default_errors = {"unreadable_files": 0, "invalid_json_lines": 0, "invalid_timestamps": 0}

    if skip:
        return {
            "mutable_from": prev_mutable,
            "scan_complete": prev_scan_complete,
            "scan_errors": dict(prev_block.get("scan_errors") or default_errors),
            "daily": prev_daily,
        }

    if prev_mutable and prev_mutable <= resolved_today:
        if not prev_scan_complete:
            # Never stay stuck scanning months of old history because of an old corrupt file.
            scan_since = max(prev_mutable, shift_day(resolved_today, -MAX_INCOMPLETE_LOOKBACK_DAYS))
        else:
            scan_since = prev_mutable
    elif prev_daily:
        scan_since = previous_day(resolved_today)
    else:
        scan_since = ""

    scanned = collector(
        resolved_home,
        timezone,
        since=scan_since,
        until=resolved_today,
    )
    merged_daily = _merge_local_daily(
        prev_daily,
        scanned["daily"],
        scan_since=scan_since,
    )
    if scanned["scan_complete"]:
        # Always advance mutable_from on a clean scan; per-day high-water protects deleted logs.
        next_mutable = previous_day(resolved_today)
    else:
        floor = shift_day(resolved_today, -MAX_INCOMPLETE_LOOKBACK_DAYS)
        next_mutable = max(scan_since or floor, floor)
    return {
        "mutable_from": next_mutable,
        "scan_complete": bool(scanned["scan_complete"]),
        "scan_errors": scanned["scan_errors"],
        "daily": merged_daily,
    }


def _merge_external_source_daily(
    existing_daily: list[dict[str, Any]],
    fresh_daily: list[dict[str, Any]],
    *,
    recompute_since: str,
) -> list[dict[str, Any]]:
    """Per-source high-water merge for external.opencode or external.dsh."""
    existing_by_date: dict[str, dict[str, dict[str, Any]]] = {}
    for row in existing_daily:
        if not isinstance(row, dict):
            continue
        day = valid_iso_date(row.get("date"))
        if not day:
            continue
        existing_by_date[day] = {
            str(m.get("model") or "").strip(): dict(m)
            for m in (row.get("models") or [])
            if isinstance(m, dict) and str(m.get("model") or "").strip()
        }

    fresh_by_date: dict[str, dict[str, dict[str, Any]]] = {}
    for row in fresh_daily:
        if not isinstance(row, dict):
            continue
        day = valid_iso_date(row.get("date"))
        if not day:
            continue
        fresh_by_date[day] = {
            str(m.get("model") or "").strip(): dict(m)
            for m in (row.get("models") or [])
            if isinstance(m, dict) and str(m.get("model") or "").strip()
        }

    all_dates = sorted(set(existing_by_date) | set(fresh_by_date))
    merged: list[dict[str, Any]] = []
    for day in all_dates:
        if recompute_since and day < recompute_since:
            models_map = existing_by_date.get(day, {})
        else:
            models_map = dict(existing_by_date.get(day, {}))
            for name, fresh_item in fresh_by_date.get(day, {}).items():
                prev_item = models_map.get(name)
                if prev_item is None or _model_tokens(fresh_item) >= _model_tokens(prev_item):
                    models_map[name] = dict(fresh_item)
        models = sorted(
            models_map.values(),
            key=lambda m: (-_model_tokens(m), str(m.get("model") or "")),
        )
        if models:
            merged.append({"date": day, "models": models})
    return merged


def _machine_semantic_fingerprint(payload: dict[str, Any]) -> dict[str, Any]:
    """Fields whose change warrants a commit even on the same calendar day."""
    codex = payload.get("codex") if isinstance(payload.get("codex"), dict) else {}
    antigravity = payload.get("antigravity") if isinstance(payload.get("antigravity"), dict) else None
    ext = payload.get("external") if isinstance(payload.get("external"), dict) else {}
    ext_sig: dict[str, Any] = {}
    for key in ("opencode", "dsh"):
        block = ext.get(key)
        if isinstance(block, dict):
            ext_sig[key] = block.get("daily") or []
    if "backfill" in ext:
        ext_sig["backfill"] = ext["backfill"]
    return {
        "hostname": payload.get("hostname"),
        "timezone": payload.get("timezone"),
        "codex": {
            "mutable_from": codex.get("mutable_from"),
            "scan_complete": codex.get("scan_complete"),
            "scan_errors": codex.get("scan_errors"),
            "daily": codex.get("daily") or [],
        },
        "antigravity": (
            {
                "mutable_from": antigravity.get("mutable_from"),
                "scan_complete": antigravity.get("scan_complete"),
                "scan_errors": antigravity.get("scan_errors"),
                "daily": antigravity.get("daily") or [],
            }
            if antigravity is not None
            else None
        ),
        "external": ext_sig,
    }


def update_machine_ledger(
    data_dir: Path,
    *,
    machine_id: str,
    hostname: str,
    timezone: str = DEFAULT_TZ,
    home: Path | None = None,
    today: str | None = None,
    now_iso: str | None = None,
    pricing_dir: Path = PRICING_DATA_DIR,
    skip_codex: bool = False,
    skip_antigravity: bool = False,
    skip_external: bool = False,
) -> dict[str, Any]:
    """Collect local Codex, Antigravity, and external-key sources and atomically update data/machines/<id>.json."""
    resolved_home = (home or Path.home()).expanduser()
    now_dt = local_now(timezone)
    resolved_today = valid_iso_date(today) or now_dt.date().isoformat()
    resolved_now = valid_iso_timestamp(now_iso) or now_dt.isoformat(timespec="seconds")

    machines_dir = data_dir / "machines"
    path = machines_dir / f"{machine_id}.json"
    existing = _read_strict_json(path) if path.is_file() else None
    if existing is not None:
        if existing.get("schema_version") != MACHINE_SCHEMA_VERSION:
            raise ValueError(
                f"{path}: unsupported machine schema_version {existing.get('schema_version')!r}"
            )
        if existing.get("retired"):
            raise ValueError(f"refusing to write retired machine ledger: {machine_id}")

    prev_codex = existing.get("codex") if isinstance(existing, dict) and isinstance(existing.get("codex"), dict) else {}
    codex_block = _refresh_local_source_block(
        prev_codex,
        skip=skip_codex,
        resolved_home=resolved_home,
        timezone=timezone,
        resolved_today=resolved_today,
        collector=codex_src.collect_codex_daily,
    )

    prev_antigravity = (
        existing.get("antigravity")
        if isinstance(existing, dict) and isinstance(existing.get("antigravity"), dict)
        else {}
    )
    antigravity_block = _refresh_local_source_block(
        prev_antigravity,
        skip=skip_antigravity,
        resolved_home=resolved_home,
        timezone=timezone,
        resolved_today=resolved_today,
        collector=antigravity_src.collect_antigravity_daily,
    )

    prev_external = (
        dict(existing.get("external"))
        if isinstance(existing, dict) and isinstance(existing.get("external"), dict)
        else {}
    )
    external_block: dict[str, Any] = {}
    if not skip_external:
        recompute_since = shift_day(resolved_today, -(EXTERNAL_RECOMPUTE_DAYS - 1))

        # OpenCode external-key slot (isolated from DSH)
        prev_oc = prev_external.get("opencode") if isinstance(prev_external.get("opencode"), dict) else None
        oc_result = opencode_src.collect_opencode_daily(
            home=resolved_home,
            timezone=timezone,
            since=recompute_since,
            until=resolved_today,
            pricing_dir=pricing_dir,
        )
        if oc_result is not None:
            oc_daily = _merge_external_source_daily(
                (prev_oc or {}).get("daily") or [],
                oc_result["daily"],
                recompute_since=recompute_since,
            )
            external_block["opencode"] = {
                "collected_at": resolved_now,
                "recomputed_from": recompute_since,
                "stats": oc_result["stats"],
                "daily": oc_daily,
            }
        elif prev_oc is not None:
            external_block["opencode"] = prev_oc

        # DSH external-key slots (isolated from OpenCode)
        prev_dsh = prev_external.get("dsh") if isinstance(prev_external.get("dsh"), dict) else None
        dsh_result = dsh_src.collect_dsh_daily(
            home=resolved_home,
            timezone=timezone,
            since=recompute_since,
            until=resolved_today,
        )
        if dsh_result is not None:
            dsh_daily = _merge_external_source_daily(
                (prev_dsh or {}).get("daily") or [],
                dsh_result["daily"],
                recompute_since=recompute_since,
            )
            external_block["dsh"] = {
                "collected_at": resolved_now,
                "recomputed_from": recompute_since,
                "stats": dsh_result["stats"],
                "daily": dsh_daily,
            }
        elif prev_dsh is not None:
            external_block["dsh"] = prev_dsh
    else:
        for key in ("opencode", "dsh"):
            if key in prev_external:
                external_block[key] = prev_external[key]

    if "backfill" in prev_external:
        external_block["backfill"] = prev_external["backfill"]

    updated: dict[str, Any] = {
        "schema_version": MACHINE_SCHEMA_VERSION,
        "machine_id": machine_id,
        "hostname": hostname,
        "timezone": timezone,
        "collected_at": resolved_now,
        "retired": False,
        "codex": codex_block,
        "antigravity": antigravity_block,
        "external": external_block,
    }
    overall_scan_complete = bool(codex_block["scan_complete"]) and bool(antigravity_block["scan_complete"])

    if existing is not None:
        prev_collected_day = str(existing.get("collected_at") or "")[:10]
        if (
            prev_collected_day == resolved_today
            and _machine_semantic_fingerprint(existing) == _machine_semantic_fingerprint(updated)
        ):
            return {
                "changed": False,
                "path": str(path),
                "machine_id": machine_id,
                "collected_at": existing["collected_at"],
                "scan_complete": overall_scan_complete,
                "codex_scan_complete": codex_block["scan_complete"],
                "antigravity_scan_complete": antigravity_block["scan_complete"],
            }

    write_json_atomic(path, updated)
    return {
        "changed": True,
        "path": str(path),
        "machine_id": machine_id,
        "collected_at": resolved_now,
        "scan_complete": overall_scan_complete,
        "codex_scan_complete": codex_block["scan_complete"],
        "antigravity_scan_complete": antigravity_block["scan_complete"],
    }


def _cursor_semantic_fingerprint(payload: dict[str, Any]) -> dict[str, Any]:
    st = payload.get("status") if isinstance(payload.get("status"), dict) else {}
    return {
        "mutable_from": payload.get("mutable_from"),
        "pricing_version": payload.get("pricing_version"),
        "status": {
            "status": st.get("status"),
            "window_end": st.get("window_end"),
            "last_event_day": st.get("last_event_day"),
            "error": st.get("error"),
        },
        "daily": payload.get("daily") or [],
    }


def update_cursor_ledger(
    data_dir: Path,
    *,
    home: Path | None = None,
    timezone: str = DEFAULT_TZ,
    today: str | None = None,
    now_iso: str | None = None,
    end_ms: int | None = None,
) -> dict[str, Any]:
    """Collect Cursor account usage and atomically update data/accounts/cursor.json."""
    resolved_home = (home or Path.home()).expanduser()
    tz = resolve_tz(timezone)
    now_dt = local_now(timezone)
    resolved_today = valid_iso_date(today) or now_dt.date().isoformat()
    resolved_now = valid_iso_timestamp(now_iso) or now_dt.isoformat(timespec="seconds")

    path = data_dir / "accounts" / "cursor.json"
    existing = _read_strict_json(path) if path.is_file() else None
    prev_daily = existing.get("daily") if isinstance(existing, dict) and isinstance(existing.get("daily"), list) else []
    prev_status = existing.get("status") if isinstance(existing, dict) and isinstance(existing.get("status"), dict) else {}
    prev_mutable = valid_iso_date((existing or {}).get("mutable_from"))
    prev_pricing = str((existing or {}).get("pricing_version") or "")

    start_ms: int | None = None
    fetch_since = ""
    if prev_mutable and prev_mutable <= resolved_today and prev_pricing == cursor_src.CURSOR_PRICING_VERSION:
        fetch_since = prev_mutable
        start_dt = dt.datetime.combine(dt.date.fromisoformat(fetch_since), dt.time.min, tzinfo=tz)
        start_ms = int(start_dt.timestamp() * 1000)

    result = cursor_src.collect_cursor_daily(
        resolved_home,
        timezone,
        start_ms=start_ms,
        end_ms=end_ms,
    )

    if result["complete"]:
        existing_by_date = {
            valid_iso_date(row.get("date")): dict(row)
            for row in prev_daily
            if isinstance(row, dict) and valid_iso_date(row.get("date"))
        }
        fresh_by_date = {
            valid_iso_date(row.get("date")): dict(row)
            for row in (result.get("daily") or [])
            if isinstance(row, dict) and valid_iso_date(row.get("date"))
        }
        merged_daily: list[dict[str, Any]] = []
        for day in sorted(set(existing_by_date) | set(fresh_by_date)):
            if fetch_since and day < fetch_since:
                row = existing_by_date.get(day)
            else:
                prev_row = existing_by_date.get(day)
                fresh_row = fresh_by_date.get(day)
                if fresh_row is not None and (
                    prev_row is None or safe_int(fresh_row.get("tokens")) >= safe_int(prev_row.get("tokens"))
                ):
                    row = fresh_row
                else:
                    row = prev_row
            if row and (safe_int(row.get("tokens")) > 0 or safe_float(row.get("cost")) > 0):
                merged_daily.append(row)

        last_event_day = max(
            valid_iso_date(prev_status.get("last_event_day")),
            valid_iso_date(result.get("last_event_day")),
            max((row["date"] for row in merged_daily), default=""),
        )
        window_end = valid_iso_date(result.get("window_end")) or resolved_today
        updated = {
            "schema_version": ACCOUNT_SCHEMA_VERSION,
            "timezone": timezone,
            "pricing_version": cursor_src.CURSOR_PRICING_VERSION,
            "mutable_from": previous_day(resolved_today),
            "status": {
                "status": "fresh",
                "attempted_at": resolved_now,
                "last_success_at": resolved_now,
                "window_end": window_end,
                "last_event_day": last_event_day,
                "error": "",
            },
            "daily": merged_daily,
        }
    else:
        prior_success = str(prev_status.get("last_success_at") or "")
        updated = {
            "schema_version": ACCOUNT_SCHEMA_VERSION,
            "timezone": timezone,
            "pricing_version": prev_pricing or cursor_src.CURSOR_PRICING_VERSION,
            "mutable_from": prev_mutable,
            "status": {
                "status": "stale" if prior_success else "failed",
                "attempted_at": resolved_now,
                "last_success_at": prior_success,
                "window_end": str(prev_status.get("window_end") or ""),
                "last_event_day": str(prev_status.get("last_event_day") or ""),
                "error": str(result.get("error_code") or result.get("error") or "cursor_incomplete"),
            },
            "daily": prev_daily,
        }

    if existing is not None:
        prev_attempt_day = str(prev_status.get("attempted_at") or "")[:10]
        if (
            prev_attempt_day == resolved_today
            and _cursor_semantic_fingerprint(existing) == _cursor_semantic_fingerprint(updated)
        ):
            return {
                "changed": False,
                "path": str(path),
                "status": updated["status"]["status"],
                "error": updated["status"]["error"],
            }

    write_json_atomic(path, updated)
    return {
        "changed": True,
        "path": str(path),
        "status": updated["status"]["status"],
        "error": updated["status"]["error"],
    }


def _oneapi_semantic_fingerprint(payload: dict[str, Any]) -> dict[str, Any]:
    st = payload.get("status") if isinstance(payload.get("status"), dict) else {}
    return {
        "status": {
            "status": st.get("status"),
            "window_start": st.get("window_start"),
            "window_end": st.get("window_end"),
            "error": st.get("error"),
        },
        "daily": payload.get("daily") or [],
    }


def _group_oneapi_rows(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    by_day: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        day = valid_iso_date(row.get("date"))
        if not day:
            continue
        item = {
            "model": str(row.get("model") or "").strip(),
            "source": str(row.get("source") or "").strip(),
            "requests": nonneg_int(row.get("requests")),
            "input": nonneg_int(row.get("input")),
            "output": nonneg_int(row.get("output")),
            "cache_read": nonneg_int(row.get("cache_read")),
            "cache_write": nonneg_int(row.get("cache_write")),
            "quota": nonneg_int(row.get("quota")),
        }
        if sum(item[f] for f in TOKEN_FIELDS) <= 0 and item["requests"] <= 0 and item["quota"] <= 0:
            continue
        by_day.setdefault(day, []).append(item)
    for items in by_day.values():
        items.sort(
            key=lambda item: (
                -sum(item[f] for f in TOKEN_FIELDS),
                item["model"],
                item["source"],
            )
        )
    return by_day


def update_oneapi_ledger(
    data_dir: Path,
    *,
    timezone: str = DEFAULT_TZ,
    days: int = oneapi_src.DEFAULT_DAYS,
    since: str = "",
    until: str = "",
    status_path: Path | None = None,
    notify: bool = False,
    today: str | None = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Collect One API primary account rows and atomically update data/accounts/oneapi.json."""
    now_dt = local_now(timezone)
    resolved_today = valid_iso_date(today) or now_dt.date().isoformat()
    resolved_now = valid_iso_timestamp(now_iso) or now_dt.isoformat(timespec="seconds")

    path = data_dir / "accounts" / "oneapi.json"
    existing = _read_strict_json(path) if path.is_file() else None
    prev_daily = existing.get("daily") if isinstance(existing, dict) and isinstance(existing.get("daily"), list) else []
    prev_status = existing.get("status") if isinstance(existing, dict) and isinstance(existing.get("status"), dict) else {}

    collected: dict[str, Any] | None = None
    caught: oneapi_src.OneApiCollectorError | None = None
    try:
        collected = oneapi_src.collect_oneapi_rows(
            timezone=timezone,
            since=since,
            until=until,
            days=days,
        )
    except oneapi_src.OneApiCollectorError as exc:
        caught = exc

    oneapi_src.write_status_and_notify(
        status_path=status_path,
        timezone=timezone,
        error=caught,
        silent_sso_attempted=bool((collected or {}).get("silent_sso_attempted")),
        notify=notify,
    )

    if collected is not None:
        win_start = collected["window_start"]
        win_end = collected["window_end"]
        captured_at = valid_iso_timestamp(collected.get("captured_at")) or resolved_now
        fresh_by_day = _group_oneapi_rows(collected["rows"])
        retained_by_day: dict[str, list[dict[str, Any]]] = {}
        for day_row in prev_daily:
            if not isinstance(day_row, dict):
                continue
            day = valid_iso_date(day_row.get("date"))
            if not day:
                continue
            if win_start <= day <= win_end:
                continue
            rows_list = day_row.get("rows")
            if isinstance(rows_list, list) and rows_list:
                retained_by_day[day] = rows_list
        merged_by_day = {**retained_by_day, **fresh_by_day}
        merged_daily = [
            {"date": day, "rows": merged_by_day[day]}
            for day in sorted(merged_by_day)
            if merged_by_day[day]
        ]
        updated = {
            "schema_version": ACCOUNT_SCHEMA_VERSION,
            "accounting_version": oneapi_src.ACCOUNTING_VERSION,
            "timezone": timezone,
            "status": {
                "status": "fresh",
                "attempted_at": captured_at,
                "last_success_at": captured_at,
                "window_start": win_start,
                "window_end": win_end,
                "error": "",
            },
            "daily": merged_daily,
        }
    else:
        assert caught is not None
        prior_success = str(prev_status.get("last_success_at") or "")
        updated = {
            "schema_version": ACCOUNT_SCHEMA_VERSION,
            "accounting_version": oneapi_src.ACCOUNTING_VERSION,
            "timezone": timezone,
            "status": {
                "status": "stale" if prior_success else "failed",
                "attempted_at": resolved_now,
                "last_success_at": prior_success,
                "window_start": str(prev_status.get("window_start") or ""),
                "window_end": str(prev_status.get("window_end") or ""),
                "error": caught.error_code,
            },
            "daily": prev_daily,
        }

    if existing is not None:
        prev_attempt_day = str(prev_status.get("attempted_at") or "")[:10]
        if (
            prev_attempt_day == resolved_today
            and _oneapi_semantic_fingerprint(existing) == _oneapi_semantic_fingerprint(updated)
        ):
            return {
                "changed": False,
                "path": str(path),
                "status": updated["status"]["status"],
                "error": updated["status"]["error"],
            }

    write_json_atomic(path, updated)
    return {
        "changed": True,
        "path": str(path),
        "status": updated["status"]["status"],
        "error": updated["status"]["error"],
    }
