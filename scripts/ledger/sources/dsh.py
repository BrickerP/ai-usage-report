"""DSH external One API key collector (~/.dsh/oneapi-split/usage-YYYY-MM.jsonl)."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from ..common import TOKEN_FIELDS, resolve_tz, shift_day

EVENT_VERSION = 1
USAGE_FILE_RE = re.compile(r"^usage-(\d{4}-\d{2})\.jsonl$")


def default_ledger_dir(home: Path) -> Path:
    explicit = os.environ.get("DSH_HOME", "").strip()
    root = Path(explicit).expanduser() if explicit else home / ".dsh"
    return root / "oneapi-split"


def _strict_count(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(0, value)


def _event_tokens(event: dict[str, Any]) -> dict[str, int]:
    raw = event.get("tokens")
    if not isinstance(raw, dict):
        return {}
    tokens = {field: _strict_count(raw.get(field)) for field in TOKEN_FIELDS}
    return tokens if sum(tokens.values()) > 0 else {}


def collect_dsh_daily(
    *,
    home: Path,
    timezone: str,
    since: str,
    until: str,
    ledger_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Aggregate DSH external-slot (>=2) calls by local day and model."""
    directory = ledger_dir or default_ledger_dir(home)
    paths = sorted(directory.glob("usage-*.jsonl")) if directory.is_dir() else []
    if not paths:
        return None
    tz = resolve_tz(timezone)
    min_month = shift_day(since, -1)[:7] if since else ""
    max_month = shift_day(until, 1)[:7] if until else ""

    by_day: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    stats: dict[str, Any] = {
        "files": 0,
        "events": 0,
        "external_calls": 0,
        "primary_calls": 0,
        "ignored": 0,
        "malformed": 0,
        "slots": {},
    }

    for path in paths:
        match = USAGE_FILE_RE.match(path.name)
        if match:
            month = match.group(1)
            if (min_month and month < min_month) or (max_month and month > max_month):
                continue
        stats["files"] += 1
        for raw in path.read_text(encoding="utf-8").splitlines():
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
            model_name = model.strip()
            entry = by_day[day].setdefault(
                model_name,
                {
                    "model": model_name,
                    "requests": 0,
                    **{field: 0 for field in TOKEN_FIELDS},
                },
            )
            entry["requests"] += 1
            for field in TOKEN_FIELDS:
                entry[field] += tokens[field]

    daily: list[dict[str, Any]] = []
    for day in sorted(by_day):
        models = sorted(
            by_day[day].values(),
            key=lambda item: (-sum(item[f] for f in TOKEN_FIELDS), item["model"]),
        )
        daily.append({"date": day, "models": models})
    return {"daily": daily, "stats": stats}
