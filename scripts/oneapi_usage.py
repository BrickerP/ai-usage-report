#!/usr/bin/env python3
"""Collect LLM usage data from One API gateway.

/api/mine/usage_statistics returns the account's day x model x source totals
(requests, tokens, quota) for a calendar window of up to 90 days, so a single
run re-reads the whole window and recovers any days a failed run missed.
Longer windows are fetched as consecutive 90-day requests.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections import defaultdict
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo


ONEAPI_BASE = "https://oneapi-comate.baidu-int.com"
DEFAULT_TZ = "Asia/Shanghai"
# /api/mine/usage_statistics reports gateway calendar days in this zone.
GATEWAY_TIMEZONE = "Asia/Shanghai"
QUOTA_PER_CNY = 250_000
USD_PER_CNY = 0.14
ACCOUNTING_VERSION = 2
DEFAULT_DAYS = 31
STATUS_VERSION = 1
OWNERSHIP_RULE = "codex_family_to_codex_claude_family_to_claude_remainder_to_oneapi"
OWNERSHIP_RULE_VERSION = 3
ACCOUNT_SCOPE = {
    "kind": "account",
    "scope_id": "oneapi:self",
    "account_id": "self",
    "endpoint": "/api/mine/usage_statistics",
    "merge_strategy": "latest_complete_snapshot",
}


class OneApiCollectorError(RuntimeError):
    error_code = "oneapi_refresh_failed"
    exit_code = 1

    def __init__(
        self,
        message: str,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> None:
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

CLAUDE_MODEL_RE = re.compile(
    r"(?:^|[/,.:\\])claude(?=[-_.]|$)",
    re.IGNORECASE,
)
CODEX_MODEL_RE = re.compile(
    r"(?:^|[/,.:\\])(?:gpt|chatgpt|codex)(?=[-_.]|$)|"
    r"(?:^|[/,.:\\])o\d+(?=[-_.]|$)",
    re.IGNORECASE,
)
OWNED_MODEL_TOKEN_RE = re.compile(
    r"(?:^|[/,.:\\])(?P<model>(?:claude|gpt|chatgpt|codex|o\d+)(?:[-_.].*)?)$",
    re.IGNORECASE,
)


def resolve_tz(name: str) -> dt.tzinfo:
    try:
        return ZoneInfo(name)
    except Exception:
        return dt.timezone.utc


def safe_int(v: Any) -> int:
    if isinstance(v, bool) or v is None:
        return 0
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def quota_to_cny(quota: Any) -> float:
    return safe_int(quota) / QUOTA_PER_CNY


def quota_to_usd(quota: Any) -> float:
    return quota_to_cny(quota) * USD_PER_CNY


def canonical_model_name(model_name: Any) -> str:
    """Return a stable model label while removing ownership-provider prefixes."""
    raw = str(model_name or "").strip()
    if not raw:
        return ""
    normalized = re.sub(r"\s+", " ", raw.replace("\\", "/")).casefold()
    owned = OWNED_MODEL_TOKEN_RE.search(normalized)
    if owned:
        return owned.group("model")
    return normalized


def classify_model(model_name: Any) -> str:
    model = "-".join(str(model_name or "").split())
    if not model:
        return "unclassified"
    if CLAUDE_MODEL_RE.search(model):
        return "claude"
    if CODEX_MODEL_RE.search(model):
        return "codex"
    return "oneapi"


def window_calendar_days(start: str, end: str) -> int:
    try:
        first = dt.date.fromisoformat(start)
        last = dt.date.fromisoformat(end)
    except (TypeError, ValueError):
        return 0
    return max(0, (last - first).days + 1)


# /api/mine/usage_statistics rejects ranges longer than 90 calendar days.
STATS_MAX_DAYS = 90


def stats_windows(start: dt.date, end: dt.date) -> list[tuple[dt.date, dt.date]]:
    """Split a calendar window into consecutive requests the gateway accepts."""
    windows: list[tuple[dt.date, dt.date]] = []
    chunk_start = start
    while chunk_start <= end:
        chunk_end = min(end, chunk_start + dt.timedelta(days=STATS_MAX_DAYS - 1))
        windows.append((chunk_start, chunk_end))
        chunk_start = chunk_end + dt.timedelta(days=1)
    return windows


STATS_FIELDS = (
    ("requests", "request_count"),
    ("input", "prompt_tokens"),
    ("output", "completion_tokens"),
    ("cache_read", "cache_read_tokens"),
    ("cache_write", "cache_write_tokens"),
    ("quota", "quota"),
)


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
    """Validate the gateway's day x model x source rows for one window."""
    if not isinstance(raw_rows, list):
        raise OneApiRefreshFailed("One API usage statistics have no daily rows")
    rows: list[dict[str, Any]] = []
    for item in raw_rows:
        if not isinstance(item, dict):
            raise OneApiRefreshFailed("One API usage statistics contain an invalid row")
        try:
            day = dt.date.fromisoformat(str(item.get("day") or "")).isoformat()
        except ValueError as exc:
            raise OneApiRefreshFailed(
                "One API usage statistics contain an invalid day"
            ) from exc
        if not (window_start <= day <= window_end):
            raise OneApiRefreshFailed(
                f"One API usage statistics row {day} falls outside "
                f"{window_start}..{window_end}"
            )
        row: dict[str, Any] = {
            "date": day,
            "model_name": str(item.get("model_name") or "").strip(),
            "source": str(item.get("source") or "").strip(),
        }
        for field, source_field in STATS_FIELDS:
            count = _stats_count(item.get(source_field, 0))
            if count is None:
                raise OneApiRefreshFailed(
                    f"One API usage statistics contain an invalid {source_field}"
                )
            row[field] = count
        rows.append(row)
    return rows


def row_tokens(row: dict[str, Any]) -> int:
    return (
        safe_int(row.get("input"))
        + safe_int(row.get("output"))
        + safe_int(row.get("cache_read"))
        + safe_int(row.get("cache_write"))
    )


def snapshot_id_for_rows(
    rows: list[dict[str, Any]],
    *,
    timezone: str,
    window_start: str,
    window_end: str,
) -> str:
    """Hash stable accounting inputs; browser/session details never enter it."""
    normalized_rows = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_model = str(row.get("model_name") or "").strip()
        normalized_rows.append(
            {
                "date": str(row.get("date") or ""),
                "raw_model": row.get("raw_model") or raw_model,
                "canonical_model": canonical_model_name(raw_model),
                "owner": classify_model(raw_model),
                "source": str(row.get("source") or ""),
                "estimated": bool(row.get("estimated")),
                "requests": safe_int(row.get("requests")),
                "input_tokens": safe_int(row.get("input")),
                "output_tokens": safe_int(row.get("output")),
                "cache_read_tokens": safe_int(row.get("cache_read")),
                "cache_write_tokens": safe_int(row.get("cache_write")),
                "quota": safe_int(row.get("quota")),
            }
        )
    normalized_rows.sort(
        key=lambda item: json.dumps(
            item,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    content = {
        "snapshot_schema": 2,
        "accounting_version": ACCOUNTING_VERSION,
        "ownership_rule_version": OWNERSHIP_RULE_VERSION,
        "scope": ACCOUNT_SCOPE,
        "timezone": timezone,
        "window": {"start": window_start, "end": window_end},
        "rows": normalized_rows,
    }
    encoded = json.dumps(
        content,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _new_model_acc() -> dict[str, Any]:
    return {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "unknown_cache_split": False,
        "total_tokens": 0,
        "count": 0,
        "quota_total": 0,
        "estimated_tokens": 0,
        "estimated_quota": 0,
        "account_requests": 0,
        "unpriced_tokens": 0,
        "raw_models": set(),
    }


def _model_breakdown(
    model_name: str,
    model_totals: dict[str, Any],
    ownership: str,
    *,
    merge_cache: bool = False,
) -> dict[str, Any]:
    """Build a per-model series breakdown.

    Codex's historical price table charges both cache components at the read
    rate. Keep the reported writes independently for display and reconciliation.
    """
    cache_read = model_totals["cache_read_tokens"]
    cache_write = model_totals["cache_write_tokens"]
    if merge_cache:
        cache_read = cache_read + cache_write
        cache_write = 0
    breakdown = {
        "model": model_name,
        "canonical_model": model_name,
        "raw_model": sorted(model_totals["raw_models"])[0],
        "raw_models": sorted(model_totals["raw_models"]),
        "ownership": ownership,
        "ownership_rule_version": OWNERSHIP_RULE_VERSION,
        "input_tokens": model_totals["input_tokens"],
        "output_tokens": model_totals["output_tokens"],
        "cache_read_tokens": cache_read,
        "cache_write_tokens": cache_write,
        "total_tokens": model_totals["total_tokens"],
        "count": model_totals["count"],
        "quota_total": model_totals["quota_total"],
        "account_requests": model_totals["account_requests"],
        "cost_usd": quota_to_usd(model_totals["quota_total"]),
    }
    if merge_cache or model_totals["unknown_cache_split"]:
        breakdown["gateway_cache_write_tokens"] = (
            None if model_totals["unknown_cache_split"] else model_totals["cache_write_tokens"]
        )
    if model_totals["estimated_tokens"]:
        # The fragment field covers every key outside the signed-in account.
        breakdown["key2_tokens"] = model_totals["estimated_tokens"]
        breakdown["key2_quota"] = model_totals["estimated_quota"]
        breakdown["pricing_provenance"] = (
            "unpriced" if model_totals["unpriced_tokens"] else "oneapi-estimated"
        )
    return breakdown


# Per-owner shape of a daily point: residual One API keeps cache read/write,
# Claude reports cache write as cache create, Codex folds both into cache read.
SERIES_CACHE_FIELDS = {
    "oneapi": (("cache_read", "cache_read_tokens"), ("cache_write", "cache_write_tokens")),
    "claude": (("cache_read", "cache_read_tokens"), ("cache_create", "cache_write_tokens")),
    "codex": (("cache_read", ("cache_read_tokens", "cache_write_tokens")),),
}


def _series(
    by_date_model: dict[str, dict[str, dict[str, Any]]],
    owner: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    daily: list[dict[str, Any]] = []
    totals: dict[str, Any] = {"input_tokens": 0, "output_tokens": 0}
    for field, _sources in SERIES_CACHE_FIELDS[owner]:
        totals[f"{field}_tokens"] = 0
    totals.update({"total_tokens": 0, "quota": 0, "requests": 0})
    for date_key in sorted(by_date_model):
        models = by_date_model[date_key]
        point: dict[str, Any] = {
            "date": date_key,
            "tokens": sum(model["total_tokens"] for model in models.values()),
            "input": sum(model["input_tokens"] for model in models.values()),
            "output": sum(model["output_tokens"] for model in models.values()),
        }
        for field, sources in SERIES_CACHE_FIELDS[owner]:
            names = sources if isinstance(sources, tuple) else (sources,)
            point[field] = sum(
                model[name] for model in models.values() for name in names
            )
        point["requests"] = sum(model["count"] for model in models.values())
        point["quota"] = sum(model["quota_total"] for model in models.values())
        point["cost_cny"] = quota_to_cny(point["quota"])
        point["cost_usd"] = quota_to_usd(point["quota"])
        point["model_breakdowns"] = [
            _model_breakdown(
                model_name,
                model_totals,
                owner,
                merge_cache=owner == "codex",
            )
            for model_name, model_totals in sorted(
                models.items(),
                key=lambda item: (-item[1]["total_tokens"], item[0]),
            )
        ]
        daily.append(point)
        totals["input_tokens"] += point["input"]
        totals["output_tokens"] += point["output"]
        for field, _sources in SERIES_CACHE_FIELDS[owner]:
            totals[f"{field}_tokens"] += point[field]
        totals["total_tokens"] += point["tokens"]
        totals["quota"] += point["quota"]
        totals["requests"] += point["requests"]
    totals["cost_cny"] = quota_to_cny(totals["quota"])
    totals["cost_usd"] = quota_to_usd(totals["quota"])
    ordered = {key: totals[key] for key in totals if key != "requests"}
    ordered["requests"] = totals["requests"]
    return daily, ordered


def aggregate_rows(
    rows: list[dict[str, Any]],
    *,
    timezone: str = DEFAULT_TZ,
    window_start: str = "",
    window_end: str = "",
) -> dict[str, Any]:
    """Aggregate One API day x model rows by ownership.

    The GPT/Codex model family is split out into a dedicated ``codex`` series
    (destined to append onto the local Codex "Codex" tool series) rather than
    being excluded.  Claude model family traffic is split out into a dedicated
    ``claude`` series destined for the "Claude Code" tool; every other model
    remains the residual "One API" series.  Rows marked ``estimated`` are the
    locally metered external keys and are summed with the account rows.
    """
    tz = resolve_tz(timezone)
    targets: dict[str, dict[str, dict[str, dict[str, Any]]]] = {
        owner: defaultdict(lambda: defaultdict(_new_model_acc))
        for owner in ("oneapi", "claude", "codex")
    }
    unclassified = {"requests": 0, "tokens": 0, "quota": 0}
    raw_tokens = 0
    raw_quota = 0
    raw_requests = 0
    included_requests = 0

    for row in rows:
        if not isinstance(row, dict):
            continue
        tokens = row_tokens(row)
        quota = safe_int(row.get("quota"))
        requests = safe_int(row.get("requests"))
        raw_tokens += tokens
        raw_quota += quota
        raw_requests += requests
        raw_model = str(row.get("model_name") or "").strip()
        owner = classify_model(raw_model)
        date_key = str(row.get("date") or "")
        if owner == "unclassified" or not date_key:
            unclassified["requests"] += requests
            unclassified["tokens"] += tokens
            unclassified["quota"] += quota
            if not date_key:
                continue
            # A billed request without a model still belongs in the ledger.
            raw_model, owner = "unclassified", "oneapi"
        included_requests += requests
        acc = targets[owner][date_key][canonical_model_name(raw_model)]
        acc["raw_models"].add(row.get("raw_model") or raw_model)
        acc["input_tokens"] += safe_int(row.get("input"))
        acc["output_tokens"] += safe_int(row.get("output"))
        acc["cache_read_tokens"] += safe_int(row.get("cache_read"))
        acc["cache_write_tokens"] += safe_int(row.get("cache_write"))
        acc["unknown_cache_split"] |= bool(row.get("unknown_cache_split"))
        acc["total_tokens"] += tokens
        acc["count"] += requests
        acc["quota_total"] += quota
        # A retained day already has a measured/estimated split. A fresh row
        # comes from exactly one of the two sources.
        external = bool(row.get("estimated"))
        external_tokens = tokens if external else safe_int(row.get("external_tokens"))
        acc["estimated_tokens"] += external_tokens
        acc["estimated_quota"] += quota if external else safe_int(row.get("external_quota"))
        if not external:
            acc["account_requests"] += safe_int(row.get("account_requests", requests))
        if row.get("unpriced"):
            acc["unpriced_tokens"] += external_tokens

    daily, totals = _series(targets["oneapi"], "oneapi")
    claude_daily, claude_totals = _series(targets["claude"], "claude")
    codex_daily, codex_totals = _series(targets["codex"], "codex")
    calendar_days = window_calendar_days(window_start, window_end)
    window_complete = bool(window_start and window_end and calendar_days)
    window = {
        "start": window_start,
        "end": window_end,
        "timezone": timezone,
        "calendar_days": calendar_days,
        "complete": window_complete,
    }

    def history(points: list[dict[str, Any]]) -> dict[str, str]:
        return {
            "first": points[0]["date"] if points else "",
            "last": points[-1]["date"] if points else "",
        }

    def family(points: list[dict[str, Any]], family_totals: dict[str, Any]) -> dict[str, Any]:
        return {
            "available": True,
            "complete": window_complete,
            "timezone": timezone,
            "window": dict(window),
            "history": history(points),
            "totals": family_totals,
            "daily_timeline": points,
        }

    return {
        "available": True,
        "complete": window_complete,
        "accounting_version": ACCOUNTING_VERSION,
        "captured_at": dt.datetime.now(tz=tz).isoformat(timespec="microseconds"),
        "snapshot_id": snapshot_id_for_rows(
            rows,
            timezone=timezone,
            window_start=window_start,
            window_end=window_end,
        ),
        "scope": dict(ACCOUNT_SCOPE),
        "ownership_rule": OWNERSHIP_RULE,
        "ownership_rule_version": OWNERSHIP_RULE_VERSION,
        "timezone": timezone,
        "request_count": raw_requests,
        "included_request_count": included_requests,
        "window": window,
        "history": history(daily),
        "raw_totals": {
            "total_tokens": raw_tokens,
            "quota": raw_quota,
            "requests": raw_requests,
        },
        "excluded": {},
        "unclassified": unclassified,
        "totals": totals,
        "daily_timeline": daily,
        "claude": family(claude_daily, claude_totals),
        "codex": family(codex_daily, codex_totals),
    }


# External-account calls metered by OpenCode on each Mac.
KEY2_SOURCE = "opencode-key2"


def key2_rates(account_rows: list[dict[str, Any]]) -> dict[str, float]:
    """Quota per token for each model, from this account's own calls.

    Rows without a source header are OpenCode's key-1 calls: the key split
    sends the same request stream to the external keys, so their token mix and
    price match. A model without such rows uses its calls from any source.
    """
    opencode: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    every: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for row in account_rows:
        if not isinstance(row, dict):
            continue
        model = canonical_model_name(row.get("model_name"))
        tokens = row_tokens(row)
        if not model or tokens <= 0:
            continue
        targets = (every,) if row.get("source") else (every, opencode)
        for target in targets:
            target[model][0] += safe_int(row.get("quota"))
            target[model][1] += tokens
    rates: dict[str, float] = {}
    for model, (quota, tokens) in every.items():
        own_quota, own_tokens = opencode.get(model, (0, 0))
        rates[model] = own_quota / own_tokens if own_tokens else quota / tokens
    return rates


def model_words(name: str) -> tuple[str, ...]:
    """Match formatting variants without losing versions or suffixes."""
    text = unicodedata.normalize("NFKC", name).casefold()
    return tuple(text.replace("-", " ").replace("_", " ").split())


def price_key2_rows(
    account_rows: list[dict[str, Any]],
    key2_points: dict[str, dict[str, dict[str, int]]],
    *,
    prior: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Resolve OpenCode names against observed gateway models.

    Use the same identity for pricing and grouping. Exact IDs win. Never
    choose a rate by family or guess between multiple gateway spellings.
    """
    rates = key2_rates(account_rows)
    candidates: dict[tuple[str, ...], set[str]] = defaultdict(set)
    # The last account sample can age out before the last external call.
    # Keep its observed ID and only reuse a prior estimate for the same
    # day, model and token count, never as a rate for new usage.
    prior = prior or {}
    estimates: dict[tuple[str, str, int], int] = {}
    for series in (prior, prior.get("codex") or {}, prior.get("claude") or {}):
        for day in series.get("daily_timeline") or []:
            if day.get("source") == "comate-local":
                continue
            for entry in day.get("model_breakdowns") or []:
                name = entry.get("canonical_model")
                if not name:
                    continue
                tokens = safe_int(entry.get("total_tokens"))
                if tokens > safe_int(entry.get("key2_tokens")):
                    candidates[model_words(name)].add(name)
                elif entry.get("pricing_provenance") == "oneapi-estimated" and entry.get("quota_total"):
                    estimates[day["date"], name, tokens] = entry["quota_total"]
    for raw in account_rows:
        name = canonical_model_name(raw.get("model_name"))
        if name:
            candidates[model_words(name)].add(name)
    rows: list[dict[str, Any]] = []
    unpriced: set[str] = set()
    for date_key in sorted(key2_points):
        for model in sorted(key2_points[date_key]):
            counts = key2_points[date_key][model]
            name = canonical_model_name(model)
            matches = candidates.get(model_words(name), set())
            if len(matches) == 1:
                name = next(iter(matches))
            row: dict[str, Any] = {
                "date": date_key,
                "model_name": name,
                "raw_model": model,
                "source": KEY2_SOURCE,
                "requests": safe_int(counts.get("requests")),
                "input": safe_int(counts.get("input")),
                "output": safe_int(counts.get("output")),
                "cache_read": safe_int(counts.get("cache_read")),
                "cache_write": safe_int(counts.get("cache_write")),
                "estimated": True,
            }
            rate = rates.get(name)
            tokens = row_tokens(row)
            quota = round(tokens * rate) if rate is not None else estimates.get((date_key, name, tokens))
            if quota is None:
                unpriced.add(model)
                row["unpriced"] = True
            row["quota"] = quota or 0
            rows.append(row)
    return rows, sorted(unpriced)


def retained_gateway(ledger: dict[str, Any]) -> dict[str, Any]:
    """Recover gateway-only facts for rolling-window reconciliation.

    Never seed account usage with a whole Codex model. It may also contain
    local traffic, which is always read afresh from the machine fragments.
    """
    rows = []
    for day in ledger.get("days", []):
        for model in day["models"]:
            if "requests" not in model:
                continue
            tokens = model.get("gatewayTokens", model["tokens"])
            cache = model.get("gatewayCache", model["cache"])
            output = model.get("gatewayOutput", model["output"])
            writes = model.get("gatewayCacheWrite") if "gatewayCache" in model else model.get("cacheWrite")
            if cache is None or output is None or not 0 <= (writes or 0) <= cache <= tokens - output:
                raise ValueError(f"invalid gateway components on {day['date']}")
            external = round((model["external"] or 0) * QUOTA_PER_CNY)
            rows.append({
                "date": day["date"],
                "model_name": model["name"],
                "requests": model["requests"],
                "account_requests": model["requests"] if model["gateway"] is not None else 0,
                "input": tokens - cache - output,
                "output": output,
                "cache_read": cache - (writes or 0),
                "cache_write": writes or 0,
                "unknown_cache_split": writes is None and cache > 0,
                "quota": round((model["gateway"] or 0) * QUOTA_PER_CNY) + external,
                "external_tokens": model.get("externalTokens", 0),
                "external_quota": external,
                "unpriced": model["external"] is None,
            })
    if not rows:
        return {}
    return aggregate_rows(
        rows, timezone=ledger["timezone"],
        window_start=ledger["gatewayStart"], window_end=ledger["gatewayEnd"],
    )



def chrome_use_path() -> str:
    explicit = os.environ.get("CHROME_USE_BIN", "").strip()
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_file() or not os.access(path, os.X_OK):
            raise RuntimeError(f"CHROME_USE_BIN is not executable: {path}")
        return str(path)

    path_candidate = shutil.which("chrome-use")
    if path_candidate:
        path = Path(path_candidate).expanduser()
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)

    fallback = Path.home() / ".local" / "bin" / "chrome-use"
    if fallback.is_file() and os.access(fallback, os.X_OK):
        return str(fallback)

    raise RuntimeError(
        "chrome-use executable not found or not executable; set CHROME_USE_BIN, "
        "add chrome-use to PATH, or install it at "
        f"{fallback}"
    )


def _chrome_failure_type(stderr: str) -> type[OneApiCollectorError]:
    lowered = stderr.lower()
    browser_markers = (
        "failed to connect",
        "daemon",
        "socket",
        "no such file or directory",
        "connection refused",
    )
    network_markers = (
        "err_name_not_resolved",
        "err_connection_timed_out",
        "err_internet_disconnected",
        "dns",
        "network unreachable",
    )
    if any(marker in lowered for marker in browser_markers):
        return OneApiBrowserUnavailable
    if any(marker in lowered for marker in network_markers):
        return OneApiNetworkUnavailable
    return OneApiBrowserUnavailable


def _run_chrome_command(
    cu: str,
    session_name: str,
    args: list[str],
    *,
    phase: str,
    timeout: int,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        proc = subprocess.run(
            [cu, "--session", session_name, *args],
            input=input_text,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise OneApiBrowserUnavailable(
            f"chrome-use {phase} timed out"
        ) from exc
    except OSError as exc:
        raise OneApiBrowserUnavailable(
            f"chrome-use {phase} could not start"
        ) from exc
    if proc.returncode != 0:
        failure_type = _chrome_failure_type(proc.stderr or "")
        raise failure_type(f"chrome-use {phase} failed")
    return proc


def _decode_browser_object(raw: str, *, phase: str) -> dict[str, Any]:
    if not raw.strip():
        raise OneApiRefreshFailed(f"One API {phase} returned no result")
    try:
        value: Any = json.loads(raw)
        if isinstance(value, str):
            value = json.loads(value)
    except json.JSONDecodeError as exc:
        raise OneApiRefreshFailed(
            f"One API {phase} returned invalid JSON"
        ) from exc
    if not isinstance(value, dict):
        raise OneApiRefreshFailed(
            f"One API {phase} returned an unexpected result"
        )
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
    error_types: dict[str, type[OneApiCollectorError]] = {
        OneApiReauthRequired.error_code: OneApiReauthRequired,
        OneApiBrowserUnavailable.error_code: OneApiBrowserUnavailable,
        OneApiNetworkUnavailable.error_code: OneApiNetworkUnavailable,
        OneApiRefreshFailed.error_code: OneApiRefreshFailed,
    }
    raise error_types.get(error_code, OneApiRefreshFailed)(message)


AUTH_CHECK_JS = r"""
(async () => {
  const BASE = '%(base)s';
  if (window.location.origin !== BASE) {
    return JSON.stringify({
      _authenticated: false,
      _error_code: 'oneapi_reauth_required',
    });
  }
  try {
    const response = await fetch(BASE + '/api/user/self', {
      credentials: 'same-origin', mode: 'same-origin', redirect: 'manual', cache: 'no-store',
    });
    if (response.type === 'opaqueredirect' || response.status === 401 || response.status === 403) {
      return JSON.stringify({
        _authenticated: false,
        _error_code: 'oneapi_reauth_required',
      });
    }
    if (response.status >= 500) {
      return JSON.stringify({
        _authenticated: false,
        _error_code: 'oneapi_network_unavailable',
      });
    }
    if (!response.ok) {
      return JSON.stringify({
        _authenticated: false,
        _error_code: 'oneapi_refresh_failed',
      });
    }
    let payload;
    try {
      payload = await response.json();
    } catch (_error) {
      return JSON.stringify({
        _authenticated: false,
        _error_code: 'oneapi_reauth_required',
      });
    }
    if (!payload || payload.success !== true) {
      return JSON.stringify({
        _authenticated: false,
        _error_code: 'oneapi_reauth_required',
      });
    }
    const account = payload.data;
    if (!account || !account.id || typeof account.username !== 'string' || !account.username.trim()) {
      return JSON.stringify({_authenticated: false, _error_code: 'oneapi_refresh_failed'});
    }
    return JSON.stringify({_authenticated: true, id: account.id, username: account.username});
  } catch (_error) {
    return JSON.stringify({
      _authenticated: false,
      _error_code: 'oneapi_network_unavailable',
    });
  }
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
    # Only compare identities locally. Never persist them in the status or snapshot.
    user_id = str(result.get("id") or "").strip()
    username = str(result.get("username") or "").strip()
    if not user_id or not username:
        raise OneApiRefreshFailed("One API account identity is unavailable")
    expected = os.environ.get("ONEAPI_EXPECTED_USERNAME", "").strip()
    if expected and username != expected:
        raise OneApiAccountMismatch("Unexpected One API account in Chrome")
    return user_id, username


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
        try {
          payload = await response.json();
        } catch (_error) {
          return JSON.stringify({_error_code: 'oneapi_reauth_required'});
        }
        const data = payload && payload.data;
        if (!payload || payload.success !== true || !data
            || !Array.isArray(data.daily_model_stats)) {
          return JSON.stringify({_error_code: 'oneapi_refresh_failed'});
        }
        return JSON.stringify({_complete: true, _rows: data.daily_model_stats});
      }
    } catch (_error) {
      lastError = 'oneapi_network_unavailable';
    }
    if (attempt + 1 < MAX_ATTEMPTS) {
      await delay(1000 * Math.pow(2, attempt));
    }
  }
  return JSON.stringify({_error_code: lastError || 'oneapi_refresh_failed'});
})()
"""


def collect_oneapi(
    timezone: str = DEFAULT_TZ,
    since: str = "",
    until: str = "",
    days: int = DEFAULT_DAYS,
) -> dict[str, Any]:
    if days < 1:
        raise ValueError("days must be at least 1")
    if timezone != GATEWAY_TIMEZONE:
        raise ValueError(
            f"One API usage statistics use {GATEWAY_TIMEZONE} calendar days"
        )
    tz = resolve_tz(timezone)
    now = dt.datetime.now(tz=tz)
    end_date = dt.date.fromisoformat(until) if until else now.date()
    start_date = (
        dt.date.fromisoformat(since)
        if since
        else end_date - dt.timedelta(days=days - 1)
    )
    if start_date > end_date:
        raise ValueError("since must not be after until")

    try:
        cu = chrome_use_path()
    except RuntimeError as exc:
        raise OneApiBrowserUnavailable(
            "chrome-use executable is unavailable"
        ) from exc
    # A unique tab group in the signed-in browser shares normal SSO renewals.
    # Never save browser cookies or adopt an existing tab.
    session_name = f"oneapi-usage-{secrets.token_hex(8)}"
    silent_sso_attempted = False
    try:
        _run_chrome_command(
            cu,
            session_name,
            ["open", ONEAPI_BASE + "/mine"],
            phase="open",
            timeout=60,
        )
        try:
            identity = _check_authentication(cu, session_name)
        except OneApiReauthRequired:
            silent_sso_attempted = True
            _run_chrome_command(
                cu,
                session_name,
                ["open", ONEAPI_BASE + "/log"],
                phase="silent SSO",
                timeout=90,
            )
            # Let the console's ordinary SSO redirects finish. Do not interact
            # with a sign-in form or retry a network/identity failure.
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
                _raise_browser_error(
                    error_code,
                    "One API usage statistics fetch failed",
                )
            if browser_result.get("_complete") is not True:
                raise OneApiRefreshFailed(
                    "One API usage statistics response is incomplete"
                )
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
            print("warning: chrome-use done did not complete", file=sys.stderr)

    result = aggregate_rows(
        rows,
        timezone=timezone,
        window_start=start_date.isoformat(),
        window_end=end_date.isoformat(),
    )
    # Raw account rows let the merge add the other keys' local rows and price
    # them with this account's own per-model rates. They are not published.
    result["rows"] = rows
    result["session_health"] = {"silent_sso_attempted": silent_sso_attempted}
    return result


def _atomic_write_json(path: str, payload: dict[str, Any]) -> None:
    destination = Path(path).expanduser()
    destination.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.",
        suffix=".tmp",
        dir=str(destination.parent),
    )
    temporary = Path(temporary_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
        os.chmod(destination, 0o600)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def successful_status_metadata(
    result: dict[str, Any],
    *,
    timezone: str,
) -> dict[str, Any]:
    observed = dt.datetime.now(tz=resolve_tz(timezone))
    health = (
        result.get("session_health")
        if isinstance(result.get("session_health"), dict)
        else {}
    )
    return {
        "version": STATUS_VERSION,
        "observed_at": observed.isoformat(timespec="seconds"),
        "status": "fresh",
        "error_code": "",
        "session": {"silent_sso_attempted": bool(health.get("silent_sso_attempted"))},
        "notification": {"required": False, "dedupe_key": ""},
    }


def failed_status_metadata(
    error: OneApiCollectorError,
    *,
    timezone: str,
) -> dict[str, Any]:
    observed = dt.datetime.now(tz=resolve_tz(timezone))
    requires_reauth = isinstance(error, (OneApiReauthRequired, OneApiAccountMismatch))
    return {
        "version": STATUS_VERSION,
        "observed_at": observed.isoformat(timespec="seconds"),
        "status": "reauth_required" if requires_reauth else "failed",
        "error_code": error.error_code,
        "session": {
            "silent_sso_attempted": bool(error.metadata.get("silent_sso_attempted")),
        },
        "notification": {
            "required": True,
            "dedupe_key": f"{error.error_code}:{observed.date().isoformat()}",
        },
    }


def _write_status_best_effort(path: str, payload: dict[str, Any]) -> None:
    if not path:
        return
    try:
        _atomic_write_json(path, payload)
    except OSError:
        print(
            "WARN: could not write One API status metadata",
            file=sys.stderr,
        )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--timezone", default=DEFAULT_TZ)
    p.add_argument("--since", default="")
    p.add_argument("--until", default="")
    p.add_argument(
        "--days",
        type=int,
        default=DEFAULT_DAYS,
        help=(
            "Lookback calendar days from today (default 31). "
            "Ignored when --since is set."
        ),
    )
    p.add_argument(
        "--status-out",
        default="",
        help="Optional safe status JSON path for a rate-limited outer notifier.",
    )
    a = p.parse_args()
    try:
        r = collect_oneapi(a.timezone, since=a.since, until=a.until, days=a.days)
        _write_status_best_effort(
            a.status_out,
            successful_status_metadata(r, timezone=a.timezone),
        )
        print(json.dumps(r, ensure_ascii=False, indent=2))
    except OneApiCollectorError as e:
        _write_status_best_effort(
            a.status_out,
            failed_status_metadata(e, timezone=a.timezone),
        )
        print(f"ERROR[{e.error_code}]: {e}", file=sys.stderr)
        sys.exit(e.exit_code)
    except ValueError:
        error = OneApiRefreshFailed("One API collector arguments are invalid")
        _write_status_best_effort(
            a.status_out,
            failed_status_metadata(error, timezone=a.timezone),
        )
        print(f"ERROR[{error.error_code}]: {error}", file=sys.stderr)
        sys.exit(error.exit_code)
    except Exception:
        error = OneApiRefreshFailed("One API collector failed unexpectedly")
        _write_status_best_effort(
            a.status_out,
            failed_status_metadata(error, timezone=a.timezone),
        )
        print(f"ERROR[{error.error_code}]: {error}", file=sys.stderr)
        sys.exit(error.exit_code)
