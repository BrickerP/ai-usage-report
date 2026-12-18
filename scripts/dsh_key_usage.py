#!/usr/bin/env python3
"""Meter DSH OneAPI calls made with external key slots.

The DSH OneAPI split plugin appends one metadata-only event per upstream call
to `usage-YYYY-MM.jsonl`. Slot 1 belongs to the signed-in primary account and
is already present in OneAPI's own statistics. Slots >= 2 belong to external
accounts and are summed here by local day and model for the report.
"""
from __future__ import annotations

import datetime as dt
import json
import os
from collections import defaultdict
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


EVENT_VERSION = 1
TOKEN_FIELDS = ("input", "output", "cache_read", "cache_write")


def default_ledger_dir(home: Path) -> Path:
    explicit = os.environ.get("DSH_HOME", "").strip()
    root = Path(explicit).expanduser() if explicit else home / ".dsh"
    return root / "oneapi-split"


def _count(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(0, value)


def _event_tokens(event: dict[str, Any]) -> dict[str, int]:
    raw = event.get("tokens")
    if not isinstance(raw, dict):
        return {}
    tokens = {field: _count(raw.get(field)) for field in TOKEN_FIELDS}
    if sum(tokens.values()) <= 0:
        return {}
    return tokens


def collect_dsh_daily(
    *,
    home: Path,
    timezone: str,
    since: str,
    until: str,
    ledger_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Aggregate DSH external-slot calls into the shared external section shape."""
    directory = ledger_dir or default_ledger_dir(home)
    paths = sorted(directory.glob("usage-*.jsonl")) if directory.is_dir() else []
    if not paths:
        return None
    tz = ZoneInfo(timezone)
    by_day: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    stats: dict[str, Any] = {
        "files": len(paths),
        "events": 0,
        "external_calls": 0,
        "primary_calls": 0,
        "ignored": 0,
        "malformed": 0,
        "slots": {},
    }
    for path in paths:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            raise
        for raw in lines:
            if not raw.strip():
                continue
            try:
                event = json.loads(raw)
            except json.JSONDecodeError:
                stats["malformed"] += 1
                continue
            if not isinstance(event, dict):
                stats["malformed"] += 1
                continue
            if event.get("v") != EVENT_VERSION:
                stats["ignored"] += 1
                continue
            stamp = event.get("t")
            slot = event.get("slot")
            model = event.get("model")
            tokens = _event_tokens(event)
            if (
                isinstance(stamp, bool)
                or not isinstance(stamp, (int, float))
                or stamp <= 0
                or isinstance(slot, bool)
                or not isinstance(slot, int)
                or slot < 1
                or not isinstance(model, str)
                or not model.strip()
                or not tokens
            ):
                stats["ignored"] += 1
                continue
            day = dt.datetime.fromtimestamp(stamp / 1000, tz=tz).date().isoformat()
            if not (since <= day <= until):
                continue
            stats["events"] += 1
            slot_key = str(slot)
            stats["slots"][slot_key] = stats["slots"].get(slot_key, 0) + 1
            if slot == 1:
                stats["primary_calls"] += 1
                continue
            stats["external_calls"] += 1
            model = model.strip()
            entry = by_day[day].setdefault(
                model,
                {
                    "model": model,
                    "requests": 0,
                    **{field: 0 for field in TOKEN_FIELDS},
                    "tokens": 0,
                },
            )
            entry["requests"] += 1
            for field in TOKEN_FIELDS:
                entry[field] += tokens[field]
            entry["tokens"] += sum(tokens.values())
    daily = []
    for day in sorted(by_day):
        models = sorted(
            by_day[day].values(), key=lambda entry: (-entry["tokens"], entry["model"])
        )
        daily.append(
            {
                "date": day,
                "requests": sum(entry["requests"] for entry in models),
                "tokens": sum(entry["tokens"] for entry in models),
                "models": models,
            }
        )
    return {"daily": daily, "stats": stats}


def merge_fresh_sections(
    opencode: dict[str, Any] | None,
    dsh: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Combine fresh OpenCode and DSH external usage before one durable merge."""
    if opencode is None and dsh is None:
        return None
    by_day: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for section in (opencode, dsh):
        if not isinstance(section, dict):
            continue
        for point in section.get("daily") or []:
            day = str(point.get("date") or "")
            for entry in point.get("models") or []:
                model = str(entry.get("model") or "")
                if not day or not model:
                    continue
                target = by_day[day].setdefault(
                    model,
                    {
                        "model": model,
                        "requests": 0,
                        **{field: 0 for field in TOKEN_FIELDS},
                        "tokens": 0,
                    },
                )
                target["requests"] += _count(entry.get("requests"))
                for field in TOKEN_FIELDS:
                    target[field] += _count(entry.get(field))
                target["tokens"] += _count(entry.get("tokens"))
    daily = []
    for day in sorted(by_day):
        models = sorted(
            by_day[day].values(), key=lambda entry: (-entry["tokens"], entry["model"])
        )
        daily.append(
            {
                "date": day,
                "requests": sum(entry["requests"] for entry in models),
                "tokens": sum(entry["tokens"] for entry in models),
                "models": models,
            }
        )
    stats: dict[str, Any] = {}
    if isinstance(opencode, dict):
        stats.update(opencode.get("stats") or {})
    if isinstance(dsh, dict):
        stats["dsh"] = dict(dsh.get("stats") or {})
    return {"daily": daily, "stats": stats}
