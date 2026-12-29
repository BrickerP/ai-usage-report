"""Local Antigravity transcript JSONL collector (App + agy CLI + IDE).

Reads per-step token telemetry from:
  - ~/.gemini/antigravity/brain/<conv_id>/.system_generated/logs/transcript.jsonl
  - ~/.gemini/antigravity-cli/brain/<conv_id>/.system_generated/logs/transcript.jsonl
  - ~/.gemini/antigravity-ide/brain/<conv_id>/.system_generated/logs/transcript.jsonl
  - ~/.duagy/gemini/antigravity/brain/<conv_id>/.system_generated/logs/transcript.jsonl
  - ~/.duagy/gemini/antigravity-cli/brain/<conv_id>/.system_generated/logs/transcript.jsonl
  - ~/.duagy/gemini/antigravity-ide/brain/<conv_id>/.system_generated/logs/transcript.jsonl

Token semantics (verified against real transcript progression):
  - input_tokens is uncached new input (disjoint from cache_read_tokens).
  - output_tokens already includes thinking tokens.
  - cache_read_tokens is cached input read.
  - cache_write_tokens defaults to 0 unless explicitly reported.

Model attribution & deduplication rules:
  - Effort suffixes (-extra-low, -none, -minimal, -low, -medium, -high, -xhigh, -max on
    Gemini and Claude), Antigravity's internal -tiered Gemini routing suffix (e.g.
    gemini-4-hydrogen-tiered-high -> gemini-4-hydrogen), and known protobuf enum
    placeholders (e.g. MODEL_PLACEHOLDER_M535 -> gemini-4-neon) are normalized to
    canonical IDs.
  - SYSTEM/CHECKPOINT steps (and transient unknown MODEL_PLACEHOLDER_M* steps in a
    conversation that already declared a canonical model) inherit the conversation's
    active model (or first declared model).
  - Conversations that never declared any model are skipped cleanly rather than emitting
    unattributed rows.
  - Intra-conversation duplicate step_index rows keep the highest-token snapshot.
  - Cross-conversation forked transcripts copy the parent's transcript.jsonl prefix verbatim;
    identical indexed steps across conversations (same step_index, UTC timestamp, normalized
    model, and 4-tuple of token counts) are counted once.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from ..common import nonneg_int, resolve_tz

MTIME_BUFFER_SECONDS = 86_400

_GEMINI_EFFORT_RE = re.compile(
    r"-(?:extra-low|none|minimal|low|medium|high|xhigh|max)$",
    re.IGNORECASE,
)
_GEMINI_TIERED_RE = re.compile(r"-tiered$", re.IGNORECASE)
_CLAUDE_EFFORT_RE = re.compile(
    r"-(?:extra-low|none|minimal|low|medium|high|xhigh|max)$",
    re.IGNORECASE,
)
_UNKNOWN_PLACEHOLDER_RE = re.compile(r"^model_placeholder_m\d+$", re.IGNORECASE)

# Verified Antigravity protobuf Model enum placeholders (1000 + N -> MODEL_PLACEHOLDER_M<N>).
_ANTIGRAVITY_PLACEHOLDER_MODELS: dict[str, str] = {
    "model_placeholder_m318": "gemini-3.8-flash",
    "model_placeholder_m402": "claude-opus-5-5",
    "model_placeholder_m404": "claude-sonnet-5-5",
    "model_placeholder_m525": "gemini-4-hydrogen",
    "model_placeholder_m526": "gemini-4-hydrogen",
    "model_placeholder_m527": "gemini-4-hydrogen",
    "model_placeholder_m528": "gemini-4-hydrogen",
    "model_placeholder_m532": "gemini-4-neon",
    "model_placeholder_m533": "gemini-4-neon",
    "model_placeholder_m534": "gemini-4-neon",
    "model_placeholder_m535": "gemini-4-neon",
    "model_placeholder_m537": "gemini-4-neon",
}


def normalize_antigravity_model(raw: Any) -> str:
    """Normalize an Antigravity transcript model identifier to its canonical API ID."""
    name = str(raw or "").strip()
    if not name:
        return ""
    normalized = re.sub(r"\s+", " ", name.replace("\\", "/")).casefold()
    if normalized.startswith("models/"):
        normalized = normalized[len("models/") :]
    mapped_placeholder = _ANTIGRAVITY_PLACEHOLDER_MODELS.get(normalized)
    if mapped_placeholder:
        return mapped_placeholder
    if normalized.startswith("gemini-"):
        normalized = _GEMINI_EFFORT_RE.sub("", normalized)
        normalized = _GEMINI_TIERED_RE.sub("", normalized)
    elif normalized.startswith("claude-"):
        normalized = _CLAUDE_EFFORT_RE.sub("", normalized)
    return normalized


_ANTIGRAVITY_APP_DIRS = ("antigravity", "antigravity-cli", "antigravity-ide")


def _brain_roots(home: Path) -> tuple[Path, ...]:
    override = os.environ.get("ANTIGRAVITY_BRAIN_DIRS", "").strip()
    if override:
        return tuple(
            Path(part).expanduser()
            for part in override.split(os.pathsep)
            if part.strip()
        )
    gemini_roots = (
        home / ".gemini",
        home / ".duagy" / "gemini",
    )
    return tuple(
        root / app_dir / "brain"
        for root in gemini_roots
        for app_dir in _ANTIGRAVITY_APP_DIRS
    )


def iter_antigravity_transcripts(home: Path):
    """Yield every Antigravity transcript.jsonl under App, CLI (agy), and IDE brain dirs."""
    seen: set[Path] = set()
    for root in _brain_roots(home):
        if not root.is_dir():
            continue
        for path in sorted(root.glob("*/.system_generated/logs/transcript.jsonl")):
            resolved = path.resolve()
            if resolved not in seen:
                seen.add(resolved)
                yield path


def _parse_utc_timestamp(raw_ts: Any) -> dt.datetime | None:
    if not isinstance(raw_ts, str):
        return None
    text = raw_ts.strip()
    if not text:
        return None
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def collect_antigravity_daily(
    home: Path,
    timezone: str,
    *,
    since: str = "",
    until: str = "",
) -> dict[str, Any]:
    """Collect local Antigravity usage grouped by local calendar day and normalized model.

    Returns ``{"daily": [{"date": ..., "models": [...]}], "scan_complete": bool, "scan_errors": {...}}``.
    Each model entry has disjoint ``input`` (uncached), ``output`` (includes thinking),
    ``cache_read``, and ``cache_write``.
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

    scan_errors = {
        "unreadable_files": 0,
        "invalid_json_lines": 0,
        "invalid_timestamps": 0,
    }

    # Deduplicate by (conv_id, step_index) across files when step_index is an integer.
    deduped_steps: dict[tuple[str, int], dict[str, Any]] = {}
    unindexed_events: list[dict[str, Any]] = []

    for path in iter_antigravity_transcripts(home):
        if since_mtime_cutoff is not None:
            try:
                if path.stat().st_mtime < since_mtime_cutoff:
                    continue
            except OSError:
                scan_errors["unreadable_files"] += 1
                continue

        conv_id = path.parents[2].name if len(path.parents) >= 3 else str(path)
        file_model = ""
        first_file_model = ""
        file_events: list[dict[str, Any]] = []
        file_errors: dict[str, int] = defaultdict(int)

        try:
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for raw_line in handle:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError:
                        file_errors["invalid_json_lines"] += 1
                        continue
                    if not isinstance(obj, dict):
                        continue

                    step_model = normalize_antigravity_model(obj.get("model"))
                    is_placeholder = bool(
                        step_model and _UNKNOWN_PLACEHOLDER_RE.match(step_model)
                    )
                    if step_model and not is_placeholder:
                        file_model = step_model
                        if not first_file_model:
                            first_file_model = step_model

                    inp = nonneg_int(obj.get("input_tokens"))
                    outp = nonneg_int(obj.get("output_tokens"))
                    cr = nonneg_int(obj.get("cache_read_tokens"))
                    cw = nonneg_int(
                        obj.get("cache_write_tokens")
                        if obj.get("cache_write_tokens") is not None
                        else obj.get("cache_creation_input_tokens")
                    )
                    if inp + outp + cr + cw <= 0:
                        continue

                    event_dt = _parse_utc_timestamp(obj.get("created_at"))
                    if event_dt is None:
                        file_errors["invalid_timestamps"] += 1
                        continue
                    if until_dt and event_dt >= until_dt:
                        continue
                    if since_dt and event_dt < since_dt:
                        continue

                    raw_step_idx = obj.get("step_index")
                    step_idx = (
                        raw_step_idx
                        if isinstance(raw_step_idx, int) and not isinstance(raw_step_idx, bool)
                        else None
                    )
                    file_events.append(
                        {
                            "conv_id": conv_id,
                            "step_index": step_idx,
                            "event_dt": event_dt,
                            "model": (file_model or step_model)
                            if is_placeholder
                            else (step_model or file_model),
                            "input": inp,
                            "output": outp,
                            "cache_read": cr,
                            "cache_write": cw,
                        }
                    )
        except OSError:
            file_errors["unreadable_files"] += 1

        for error_name, count in file_errors.items():
            scan_errors[error_name] += count

        # Skip conversations that never declared any model (e.g. legacy unattributed Nov logs).
        # If a conversation only ever emitted an unknown placeholder, keep it so pricing audit fails closed.
        if not first_file_model:
            first_unknown = next((e["model"] for e in file_events if e["model"]), "")
            if not first_unknown:
                continue
            first_file_model = first_unknown

        for event in file_events:
            if not event["model"] or (
                _UNKNOWN_PLACEHOLDER_RE.match(event["model"])
                and not _UNKNOWN_PLACEHOLDER_RE.match(first_file_model)
            ):
                event["model"] = first_file_model
            step_idx = event["step_index"]
            if step_idx is None:
                unindexed_events.append(event)
                continue
            key = (event["conv_id"], step_idx)
            prev = deduped_steps.get(key)
            if prev is None:
                deduped_steps[key] = event
            else:
                prev_total = prev["input"] + prev["output"] + prev["cache_read"] + prev["cache_write"]
                curr_total = event["input"] + event["output"] + event["cache_read"] + event["cache_write"]
                if curr_total >= prev_total:
                    deduped_steps[key] = event

    # Deduplicate copied fork prefixes across conversations.
    # When Antigravity forks a conversation, the child transcript.jsonl often copies
    # the parent's steps verbatim with identical step_index, created_at, model, and
    # token counts. Because every summed field is part of the key, deduplication is
    # invariant to conversation iteration order.
    seen_cross_fork: set[tuple[int, dt.datetime, str, int, int, int, int]] = set()
    unique_indexed_events: list[dict[str, Any]] = []
    for event in deduped_steps.values():
        fork_key = (
            event["step_index"],
            event["event_dt"],
            event["model"],
            event["input"],
            event["output"],
            event["cache_read"],
            event["cache_write"],
        )
        if fork_key in seen_cross_fork:
            continue
        seen_cross_fork.add(fork_key)
        unique_indexed_events.append(event)

    model_usage: dict[str, dict[str, dict[str, int]]] = {}
    for event in (*unique_indexed_events, *unindexed_events):
        day = event["event_dt"].astimezone(tz).date().isoformat()
        model_key = event["model"]
        acc = model_usage.setdefault(day, {}).setdefault(
            model_key,
            {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0},
        )
        acc["input"] += event["input"]
        acc["output"] += event["output"]
        acc["cache_read"] += event["cache_read"]
        acc["cache_write"] += event["cache_write"]

    daily: list[dict[str, Any]] = []
    for day in sorted(model_usage):
        models: list[dict[str, Any]] = []
        for name, acc in model_usage[day].items():
            total = acc["input"] + acc["output"] + acc["cache_read"] + acc["cache_write"]
            if total <= 0:
                continue
            models.append(
                {
                    "model": name,
                    "input": acc["input"],
                    "output": acc["output"],
                    "cache_read": acc["cache_read"],
                    "cache_write": acc["cache_write"],
                }
            )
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
