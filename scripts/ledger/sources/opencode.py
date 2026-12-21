"""OpenCode external One API key collector (SQLite + key-split JSONL ledger).

Uses month-file pruning and O(log M) binary search over per-session sorted
ledger timestamps instead of O(N * M) linear scans.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
import urllib.parse
from bisect import bisect_left, bisect_right
from collections import defaultdict
from pathlib import Path
from typing import Any

from ..common import PRICING_DATA_DIR, TOKEN_FIELDS, nonneg_int, resolve_tz, shift_day
from ..models import apply_gateway_alias, load_gateway_aliases

RECOMPUTE_DAYS = 40
COMPACTION_WINDOW_MS = 15 * 60_000
MONTH_FILE_RE = re.compile(r"^(?:requests|backfill)-(\d{4}-\d{2})\.jsonl$")

CALL_QUERY = """
select session_id, type, time_created,
  coalesce(json_extract(data, '$.time.streamed'), 0),
  coalesce(json_extract(data, '$.time.completed'), 0),
  coalesce(json_extract(data, '$.model.providerID'), ''),
  coalesce(json_extract(data, '$.model.id'), ''),
  coalesce(json_extract(data, '$.tokens.input'), 0),
  coalesce(json_extract(data, '$.tokens.output'), 0),
  coalesce(json_extract(data, '$.tokens.reasoning'), 0),
  coalesce(json_extract(data, '$.tokens.cache.read'), 0),
  coalesce(json_extract(data, '$.tokens.cache.write'), 0)
from session_message
where type in ('assistant', 'compaction') and time_created >= ?
order by time_created
"""


def default_db_path(home: Path) -> Path:
    explicit = os.environ.get("OPENCODE_DB_PATH", "").strip()
    return Path(explicit).expanduser() if explicit else home / ".local" / "share" / "opencode" / "opencode.db"


def default_ledger_dir(home: Path) -> Path:
    explicit = os.environ.get("ONEAPI_KEY_LEDGER_DIR", "").strip()
    return Path(explicit).expanduser() if explicit else home / ".local" / "state" / "oneapi-key-split"


def recompute_from(today: str) -> str:
    return shift_day(today, -(RECOMPUTE_DAYS - 1))


def read_calls(db_path: Path, since_ms: int) -> list[dict[str, Any]]:
    uri = "file:" + urllib.parse.quote(str(db_path)) + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=30)
    try:
        records = connection.execute(CALL_QUERY, (since_ms,)).fetchall()
    finally:
        connection.close()
    calls: list[dict[str, Any]] = []
    for record in records:
        (
            session, kind, created, streamed, completed, provider, model,
            prompt, output, reasoning, cache_read, cache_write,
        ) = record
        created_ms = nonneg_int(created)
        streamed_ms = nonneg_int(streamed) or max(created_ms, nonneg_int(completed))
        calls.append(
            {
                "session": str(session),
                "kind": str(kind),
                "created": created_ms,
                "streamed": streamed_ms,
                "provider": str(provider),
                "model": str(model),
                "input": nonneg_int(prompt),
                # Gateway completion tokens include reasoning tokens.
                "output": nonneg_int(output) + nonneg_int(reasoning),
                "cache_read": nonneg_int(cache_read),
                "cache_write": nonneg_int(cache_write),
            }
        )
    return calls


class _SessionIndex:
    """Sorted timestamp index per session separated by request kind for O(log M) lookup."""

    __slots__ = ("primary_t", "primary_rows", "compaction_t", "compaction_rows")

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        rows.sort(key=lambda item: item["t"])
        self.primary_t: list[int] = []
        self.primary_rows: list[dict[str, Any]] = []
        self.compaction_t: list[int] = []
        self.compaction_rows: list[dict[str, Any]] = []
        for row in rows:
            if row["kind"] == "primary":
                self.primary_t.append(row["t"])
                self.primary_rows.append(row)
            elif row["kind"] == "compaction":
                self.compaction_t.append(row["t"])
                self.compaction_rows.append(row)

    def match(self, call: dict[str, Any]) -> dict[str, Any] | None:
        low = call["created"]
        if call["kind"] == "compaction":
            high = low + COMPACTION_WINDOW_MS
            idx = bisect_left(self.compaction_t, low)
            if idx < len(self.compaction_t) and self.compaction_t[idx] <= high:
                return self.compaction_rows[idx]
            return None
        high = call["streamed"]
        idx = bisect_right(self.primary_t, high) - 1
        if idx >= 0 and self.primary_t[idx] >= low:
            return self.primary_rows[idx]
        return None


def _min_ledger_month(since: str) -> str:
    if not since:
        return ""
    # Buffer by 1 day before `since` so late-night month-boundary sessions are included.
    return shift_day(since, -1)[:7]


def read_ledger(
    directory: Path,
    *,
    since: str = "",
) -> tuple[dict[str, _SessionIndex], dict[str, Any]]:
    by_session_raw: dict[str, list[dict[str, Any]]] = defaultdict(list)
    stats: dict[str, Any] = {
        "lines": 0,
        "backfill_lines": 0,
        "first_line_at": 0,
        "ledger_active_before_window": False,
    }
    min_month = _min_ledger_month(since)
    if directory.is_dir():
        paths = sorted(directory.glob("requests-*.jsonl")) + sorted(directory.glob("backfill-*.jsonl"))
        for path in paths:
            backfill = path.name.startswith("backfill-")
            match = MONTH_FILE_RE.match(path.name)
            if min_month and match and match.group(1) < min_month:
                if not backfill and path.stat().st_size > 0:
                    stats["ledger_active_before_window"] = True
                continue
            for raw in path.read_text(encoding="utf-8").splitlines():
                if not raw.strip():
                    continue
                try:
                    line = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if not isinstance(line, dict) or not 200 <= nonneg_int(line.get("st")) < 300:
                    continue
                key = line.get("key")
                if type(key) is not int or key < 1:
                    continue
                item = {"t": nonneg_int(line.get("t")), "kind": str(line.get("k") or ""), "key": key}
                by_session_raw[str(line.get("s") or "")].append(item)
                if backfill:
                    stats["backfill_lines"] += 1
                else:
                    stats["lines"] += 1
                    if not stats["first_line_at"] or item["t"] < stats["first_line_at"]:
                        stats["first_line_at"] = item["t"]
    indexed = {session: _SessionIndex(rows) for session, rows in by_session_raw.items()}
    return indexed, stats


def collect_opencode_daily(
    *,
    home: Path,
    timezone: str,
    since: str,
    until: str,
    aliases: dict[str, str] | None = None,
    pricing_dir: Path = PRICING_DATA_DIR,
) -> dict[str, Any] | None:
    """Aggregate external-slot OpenCode calls for ``since``..``until``.

    Returns ``None`` when this Mac has no OpenCode database.
    """
    db = default_db_path(home)
    if not db.is_file():
        return None
    tz = resolve_tz(timezone)
    since_ms = int(
        dt.datetime.combine(dt.date.fromisoformat(since), dt.time.min, tzinfo=tz).timestamp() * 1000
    )
    calls = read_calls(db, since_ms)
    by_session, ledger_stats = read_ledger(default_ledger_dir(home), since=since)
    model_aliases = aliases if aliases is not None else load_gateway_aliases(pricing_dir)

    # Forked sessions copy parent messages with identical times & tokens: count once.
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    for call in calls:
        signature = (
            call["kind"],
            call["created"],
            call["streamed"],
            call["provider"],
            call["model"],
            *(call[field] for field in TOKEN_FIELDS),
        )
        groups[signature].append(call)

    stats: dict[str, Any] = {
        "calls": 0,
        "key1_calls": 0,
        "key2_calls": 0,
        "unattributed_calls": 0,
        "unattributed_after_ledger": 0,
        "fork_copies": 0,
        "ledger_lines": ledger_stats["lines"],
        "backfill_lines": ledger_stats["backfill_lines"],
        "ledger_since": (
            dt.datetime.fromtimestamp(ledger_stats["first_line_at"] / 1000, tz=tz).isoformat(timespec="seconds")
            if ledger_stats["first_line_at"]
            else ""
        ),
    }
    by_day: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for members in groups.values():
        call = members[0]
        stats["fork_copies"] += len(members) - 1
        tokens = sum(call[field] for field in TOKEN_FIELDS)
        if tokens <= 0:
            continue
        day = dt.datetime.fromtimestamp(call["created"] / 1000, tz=tz).date().isoformat()
        if not (since <= day <= until):
            continue
        stats["calls"] += 1
        line = None
        for member in members:
            session_idx = by_session.get(member["session"])
            if session_idx is not None:
                found = session_idx.match(member)
                if found is not None:
                    line = found
                    break
        if line is None:
            stats["unattributed_calls"] += 1
            if ledger_stats["ledger_active_before_window"] or (
                ledger_stats["first_line_at"] and call["created"] >= ledger_stats["first_line_at"]
            ):
                stats["unattributed_after_ledger"] += 1
            continue
        counter = f"key{line['key']}_calls"
        stats[counter] = stats.get(counter, 0) + 1
        if line["key"] == 1:
            continue
        model = apply_gateway_alias(call["model"], model_aliases)
        entry = by_day[day].setdefault(
            model,
            {
                "model": model,
                "raw_models": [],
                "requests": 0,
                **{field: 0 for field in TOKEN_FIELDS},
            },
        )
        if call["model"] and call["model"] not in entry["raw_models"]:
            entry["raw_models"].append(call["model"])
        entry["requests"] += 1
        for field in TOKEN_FIELDS:
            entry[field] += call[field]

    daily: list[dict[str, Any]] = []
    for day in sorted(by_day):
        models = sorted(
            by_day[day].values(),
            key=lambda item: (-sum(item[f] for f in TOKEN_FIELDS), item["model"]),
        )
        for item in models:
            item["raw_models"].sort()
        daily.append({"date": day, "models": models})
    return {"daily": daily, "stats": stats}
