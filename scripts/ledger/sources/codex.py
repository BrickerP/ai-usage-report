"""Local Codex rollout JSONL collector (~/.codex/sessions + archived_sessions).

Reads token_count.last_token_usage increments directly so inherited context in
spawned subagent threads is preserved, deduplicates repeated cumulative
snapshots within a session and copied events across parent/child rollouts, and
outputs canonical disjoint token components without premature pricing.
"""
from __future__ import annotations

import datetime as dt
import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from ..common import resolve_tz, safe_int

USAGE_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)
MTIME_BUFFER_SECONDS = 86_400


def iter_codex_jsonl(home: Path):
    """Yield every Codex rollout JSONL under ~/.codex (sessions + archived)."""
    roots = (
        home / ".codex" / "sessions",
        home / ".codex" / "archived_sessions",
    )
    seen: set[Path] = set()
    for root in roots:
        if not root.exists():
            continue
        for path in sorted(root.rglob("*.jsonl")):
            if path not in seen:
                seen.add(path)
                yield path


def _can_skip_response_line(line: str) -> bool:
    """Fast-skip huge valid response_item lines without hiding corrupt JSON."""
    if not (line.startswith("{") and line.endswith("}")):
        return False
    if '"token_count"' in line or '"turn_context"' in line or '"session_meta"' in line:
        return False
    return '"type":"response_item"' in line or '"type": "response_item"' in line


def collect_codex_daily(
    home: Path,
    timezone: str,
    *,
    since: str = "",
    until: str = "",
) -> dict[str, Any]:
    """Collect local Codex usage grouped by local calendar day and model.

    Returns ``{"daily": [{"date": ..., "models": [...]}], "scan_complete": bool, "scan_errors": {...}}``.
    Each model entry has disjoint ``input`` (uncached), ``cache_read``, ``cache_write`` (0),
    ``output``, and optional ``reasoning`` / ``reasoning_partial``.
    """
    tz = resolve_tz(timezone)
    since_dt: dt.datetime | None = None
    until_dt: dt.datetime | None = None
    since_mtime_cutoff: float | None = None
    if since:
        since_dt = dt.datetime.strptime(since, "%Y-%m-%d").replace(tzinfo=tz)
        since_mtime_cutoff = since_dt.timestamp() - MTIME_BUFFER_SECONDS
    if until:
        until_dt = (
            dt.datetime.strptime(until, "%Y-%m-%d").replace(tzinfo=tz)
            + dt.timedelta(days=1)
        )

    # Rollout filenames carry UTC creation timestamps (rollout-YYYY-MM-DDTHH-MM-SS...).
    # Add a +1 day buffer so UTC-ahead zones never skip in-window files.
    earliest_skip = (
        (until_dt.astimezone(dt.timezone.utc) + dt.timedelta(days=1)).strftime("%Y-%m-%dT")
        if until_dt
        else ""
    )

    scan_errors = {
        "unreadable_files": 0,
        "invalid_json_lines": 0,
        "invalid_timestamps": 0,
    }
    sessions_by_id: dict[str, dict[str, Any]] = {}
    prior_snapshots: dict[str, tuple[dt.datetime, Any]] = {}

    for path in iter_codex_jsonl(home):
        if earliest_skip:
            basename = path.name
            if basename.startswith("rollout-"):
                stamp = basename[len("rollout-") : len("rollout-") + 19]
                if stamp and stamp >= earliest_skip:
                    continue
        if since_mtime_cutoff is not None:
            try:
                if path.stat().st_mtime < since_mtime_cutoff:
                    continue
            except OSError:
                scan_errors["unreadable_files"] += 1
                continue

        file_model = ""
        first_file_model = ""
        session_id = f"file:{path}"
        parent_thread_id = ""
        events: list[dict[str, Any]] = []
        before_window: tuple[dt.datetime, Any] | None = None
        file_errors: dict[str, int] = defaultdict(int)

        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for raw_line in handle:
                    line = raw_line.strip()
                    if not line or _can_skip_response_line(line):
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        file_errors["invalid_json_lines"] += 1
                        continue
                    if not isinstance(obj, dict):
                        continue
                    typ = obj.get("type") or ""
                    payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                    if typ == "session_meta":
                        session_id = str(
                            payload.get("id") or payload.get("session_id") or session_id
                        ).strip()
                        parent_thread_id = str(payload.get("parent_thread_id") or "").strip()
                        continue
                    if typ == "turn_context":
                        new_model = str(payload.get("model") or "").strip()
                        if new_model:
                            file_model = new_model
                            if not first_file_model:
                                first_file_model = new_model
                        continue
                    if typ != "event_msg" or payload.get("type") != "token_count":
                        continue
                    raw_ts = obj.get("timestamp") or payload.get("timestamp")
                    if not isinstance(raw_ts, str):
                        file_errors["invalid_timestamps"] += 1
                        continue
                    try:
                        event_dt = dt.datetime.fromisoformat(raw_ts.strip().replace("Z", "+00:00"))
                    except (TypeError, ValueError):
                        file_errors["invalid_timestamps"] += 1
                        continue
                    if event_dt.tzinfo is None:
                        event_dt = event_dt.replace(tzinfo=dt.timezone.utc)
                    event_dt = event_dt.astimezone(dt.timezone.utc)
                    if until_dt and event_dt >= until_dt:
                        continue
                    info = payload.get("info")
                    if not isinstance(info, dict):
                        continue
                    last = info.get("last_token_usage")
                    if not isinstance(last, dict):
                        continue
                    last_counts = tuple(safe_int(last.get(key)) for key in USAGE_FIELDS)
                    cumulative = info.get("total_token_usage")
                    snapshot = None
                    if isinstance(cumulative, dict):
                        counters = tuple(safe_int(cumulative.get(key)) for key in USAGE_FIELDS)
                        if any(counters):
                            snapshot = (counters, last_counts)
                    if since_dt and event_dt < since_dt:
                        if before_window is None or event_dt >= before_window[0]:
                            before_window = (event_dt, snapshot)
                        continue
                    events.append(
                        {
                            "event_dt": event_dt,
                            "snapshot": snapshot,
                            "last_counts": last_counts,
                            "reasoning_reported": last.get("reasoning_output_tokens") is not None,
                            "model": file_model,
                        }
                    )
        except OSError:
            file_errors["unreadable_files"] += 1

        if first_file_model:
            for event in events:
                if not event["model"]:
                    event["model"] = first_file_model
        for error_name, count in file_errors.items():
            scan_errors[error_name] += count
        if before_window is not None and (
            session_id not in prior_snapshots or before_window[0] >= prior_snapshots[session_id][0]
        ):
            prior_snapshots[session_id] = before_window
        if session_id in sessions_by_id:
            session = sessions_by_id[session_id]
            session["events"].extend(events)
            session["needs_sort"] = True
            if parent_thread_id:
                session["parent_thread_id"] = parent_thread_id
        else:
            sessions_by_id[session_id] = {
                "session_id": session_id,
                "parent_thread_id": parent_thread_id,
                "events": events,
                "needs_sort": False,
                "order": len(sessions_by_id),
            }

    for session in sessions_by_id.values():
        if session["needs_sort"]:
            session["events"].sort(key=lambda ev: ev["event_dt"])

    def root_and_depth(session: dict[str, Any]) -> tuple[str, int]:
        current_id = session["session_id"]
        root_id = current_id
        depth = 0
        visited: set[str] = set()
        while current_id not in visited:
            visited.add(current_id)
            current = sessions_by_id.get(current_id)
            parent_id = str((current or {}).get("parent_thread_id") or "").strip()
            if not parent_id:
                break
            root_id = parent_id
            depth += 1
            current_id = parent_id
        return root_id, depth

    ordered_sessions = [
        (*root_and_depth(session), session)
        for session in sessions_by_id.values()
    ]
    ordered_sessions.sort(key=lambda item: (item[0], item[1], item[2]["order"]))

    model_usage: dict[str, dict[str, dict[str, Any]]] = {}
    seen_candidates: dict[str, dict[tuple[Any, ...], set[str]]] = defaultdict(dict)
    for root_id, _depth, session in ordered_sessions:
        session_key = session["session_id"]
        previous_snapshot = prior_snapshots.get(session_key, (None, None))[1]
        for event in session["events"]:
            snapshot = event["snapshot"]
            replay = snapshot is not None and snapshot == previous_snapshot
            previous_snapshot = snapshot
            input_tokens, cached_input, output_tokens, reasoning, _ = event["last_counts"]
            if not (input_tokens or cached_input or output_tokens or reasoning):
                continue
            candidate_key = (
                event["event_dt"],
                input_tokens,
                cached_input,
                output_tokens,
                reasoning,
            )
            candidate_sessions = seen_candidates[root_id].setdefault(candidate_key, set())
            if candidate_sessions and session_key not in candidate_sessions:
                continue
            candidate_sessions.add(session_key)
            if replay:
                continue

            day = event["event_dt"].astimezone(tz).date().isoformat()
            model_key = event["model"] or "unknown"
            macc = model_usage.setdefault(day, {}).setdefault(
                model_key,
                {"full_input": 0, "cache_read": 0, "output": 0},
            )
            macc["full_input"] += input_tokens
            macc["cache_read"] += cached_input
            macc["output"] += output_tokens
            if event["reasoning_reported"]:
                macc["reasoning"] = macc.get("reasoning", 0) + reasoning
            elif output_tokens:
                macc["reasoning_partial"] = True

    daily: list[dict[str, Any]] = []
    for day in sorted(model_usage):
        models: list[dict[str, Any]] = []
        for name, macc in model_usage[day].items():
            uncached_input = macc["full_input"] - macc["cache_read"]
            cache_read = macc["cache_read"]
            output_tokens = macc["output"]
            if uncached_input + cache_read + output_tokens <= 0:
                continue
            entry: dict[str, Any] = {
                "model": name,
                "input": uncached_input,
                "output": output_tokens,
                "cache_read": cache_read,
                "cache_write": 0,
            }
            if "reasoning" in macc:
                entry["reasoning"] = macc["reasoning"]
            if macc.get("reasoning_partial"):
                entry["reasoning_partial"] = True
            models.append(entry)
        if models:
            models.sort(
                key=lambda item: (
                    -(item["input"] + item["output"] + item["cache_read"] + item["cache_write"]),
                    item["model"],
                )
            )
            daily.append({"date": day, "models": models})

    scan_complete = not any(scan_errors.values())
    return {
        "daily": daily,
        "scan_complete": scan_complete,
        "scan_errors": scan_errors,
    }
