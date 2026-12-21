"""Pure deterministic reducer: data/** + scripts/pricing/data/** -> docs/usage.json + pricing_audit.

Zero network calls, zero local filesystem side effects, zero mutation of inputs,
and deterministic timestamps so identical inputs yield byte-identical output.
"""
from __future__ import annotations

import datetime as dt
import math
from collections import defaultdict
from pathlib import Path
from typing import Any

from .common import (
    DEFAULT_TZ,
    PRICING_DATA_DIR,
    TOKEN_FIELDS,
    nonneg_int,
    parse_iso_timestamp,
    resolve_tz,
    safe_float,
    safe_int,
    shift_day,
    valid_iso_date,
)
from .models import (
    apply_gateway_alias,
    canonical_gateway_name,
    classify_gateway_owner,
    ledger_family,
    load_gateway_aliases,
    model_words,
    quota_to_cny,
    quota_to_usd,
)
from .pricing import Catalog, finalize_audit, load_catalog, _fingerprint
from .store import load_account_ledger, load_machine_ledgers

LEGACY_RESIDUAL_MODEL = "Legacy collector residual"
RATE_WINDOW_DAYS = 31


def _row_tokens(row: dict[str, Any]) -> int:
    return sum(nonneg_int(row.get(field)) for field in TOKEN_FIELDS)


class _ExternalQuotaEstimator:
    """Deterministic per-(date, model) quota/token estimator anchored at each usage day."""

    def __init__(self, primary_by_day: dict[str, list[dict[str, Any]]]) -> None:
        # Per canonical model: sorted list of (date, is_opencode, quota, tokens)
        self._records: dict[str, list[tuple[str, bool, int, int]]] = defaultdict(list)
        self._by_words: dict[tuple[str, ...], set[str]] = defaultdict(set)
        self._known_names: set[str] = set()
        for day, rows in sorted(primary_by_day.items()):
            for row in rows:
                name = canonical_gateway_name(row.get("model"))
                if not name:
                    continue
                self._known_names.add(name)
                self._by_words[model_words(name)].add(name)
                tokens = _row_tokens(row)
                if tokens <= 0:
                    continue
                is_opencode = not str(row.get("source") or "").strip()
                self._records[name].append((day, is_opencode, nonneg_int(row.get("quota")), tokens))
        self._rate_cache: dict[tuple[str, str], float | None] = {}

    def resolve_name(self, raw_model: str, gateway_aliases: dict[str, str]) -> str:
        aliased = apply_gateway_alias(raw_model, gateway_aliases)
        name = canonical_gateway_name(aliased)
        if not name:
            return "unknown"
        if name in self._known_names:
            return name
        matches = self._by_words.get(model_words(name), set())
        if len(matches) == 1:
            return next(iter(matches))
        return name

    def rate_for(self, date_key: str, model_name: str) -> float | None:
        cache_key = (date_key, model_name)
        if cache_key in self._rate_cache:
            return self._rate_cache[cache_key]
        entries = self._records.get(model_name)
        if not entries:
            self._rate_cache[cache_key] = None
            return None

        # Anchor to trailing 31-day window [date - 30d, date] so past days never drift.
        win_start = shift_day(date_key, -(RATE_WINDOW_DAYS - 1))
        oc_q = oc_t = all_q = all_t = 0
        for row_date, is_oc, quota, tokens in entries:
            if win_start <= row_date <= date_key:
                all_q += quota
                all_t += tokens
                if is_oc:
                    oc_q += quota
                    oc_t += tokens
        if oc_t > 0:
            rate = oc_q / oc_t
        elif all_t > 0:
            rate = all_q / all_t
        else:
            # Fallback to full primary history when a model had no primary calls inside the trailing window.
            hist_oc_q = hist_oc_t = hist_all_q = hist_all_t = 0
            for _row_date, is_oc, quota, tokens in entries:
                hist_all_q += quota
                hist_all_t += tokens
                if is_oc:
                    hist_oc_q += quota
                    hist_oc_t += tokens
            if hist_oc_t > 0:
                rate = hist_oc_q / hist_oc_t
            elif hist_all_t > 0:
                rate = hist_all_q / hist_all_t
            else:
                rate = None
        self._rate_cache[cache_key] = rate
        return rate


def _collect_external_rows(machines: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """Gather all external-key daily model entries from opencode, dsh, and backfill across all Macs."""
    rows: list[tuple[str, dict[str, Any]]] = []
    for machine in machines:
        ext = machine.get("external")
        if not isinstance(ext, dict):
            continue
        for source_name in ("opencode", "dsh"):
            block = ext.get(source_name)
            if not isinstance(block, dict):
                continue
            for day_entry in block.get("daily") or []:
                if not isinstance(day_entry, dict):
                    continue
                day = valid_iso_date(day_entry.get("date"))
                if not day:
                    continue
                for model_entry in day_entry.get("models") or []:
                    if isinstance(model_entry, dict):
                        rows.append((day, model_entry))
        for day_entry in ext.get("backfill") or []:
            if not isinstance(day_entry, dict):
                continue
            day = valid_iso_date(day_entry.get("date"))
            if not day:
                continue
            for model_entry in day_entry.get("models") or []:
                if isinstance(model_entry, dict):
                    rows.append((day, model_entry))
    return rows


def _latest_timestamp(candidates: list[str], timezone: str) -> str:
    tz = resolve_tz(timezone)
    best: dt.datetime | None = None
    for raw in candidates:
        parsed = parse_iso_timestamp(raw, default_tz=tz)
        if parsed is None:
            continue
        if best is None or parsed > best:
            best = parsed
    if best is None:
        return dt.datetime.now(tz=tz).isoformat(timespec="seconds")
    return best.astimezone(tz).isoformat(timespec="seconds")


def _lag_days(reference_day: str, window_end: str) -> int | None:
    if not valid_iso_date(reference_day) or not valid_iso_date(window_end):
        return None
    delta = (dt.date.fromisoformat(reference_day) - dt.date.fromisoformat(window_end)).days
    return max(0, delta)


def _compute_sources(
    machines: list[dict[str, Any]],
    oneapi: dict[str, Any] | None,
    cursor: dict[str, Any] | None,
    *,
    reference_day: str,
    timezone: str,
) -> dict[str, dict[str, Any]]:
    tz = resolve_tz(timezone)
    active_machines = [m for m in machines if not m.get("retired")]

    # Local machine sources across active Macs (weakest/oldest active Mac sets window_end).
    def _local_source_status(field: str, incomplete_error: str) -> dict[str, Any]:
        if not active_machines:
            return {
                "status": "fresh",
                "attempted_at": "",
                "last_success_at": "",
                "window_end": reference_day,
                "lag_days": 0,
                "error": "",
            }
        parsed_stamps: list[tuple[dt.datetime, str]] = []
        any_incomplete = False
        for m in active_machines:
            raw_ts = str(m.get("collected_at") or "")
            parsed = parse_iso_timestamp(raw_ts, default_tz=tz)
            if parsed is not None:
                parsed_stamps.append((parsed, parsed.astimezone(tz).isoformat(timespec="seconds")))
            meta = m.get(field) if isinstance(m.get(field), dict) else {}
            if meta.get("scan_complete") is False:
                any_incomplete = True
        if parsed_stamps:
            oldest_dt, oldest_iso = min(parsed_stamps, key=lambda pair: pair[0])
            window_end = oldest_dt.astimezone(tz).date().isoformat()
        else:
            oldest_iso = ""
            window_end = ""
        lag = _lag_days(reference_day, window_end)
        status = (
            "stale"
            if (any_incomplete or not window_end or (lag is not None and lag > 0))
            else "fresh"
        )
        return {
            "status": status,
            "attempted_at": oldest_iso,
            "last_success_at": oldest_iso,
            "window_end": window_end,
            "lag_days": lag,
            "error": incomplete_error if any_incomplete else "",
        }

    codex_source = _local_source_status("codex", "codex_scan_incomplete")
    antigravity_source = _local_source_status("antigravity", "antigravity_scan_incomplete")

    def _normalize_account_status(account: dict[str, Any] | None, *, include_last_event: bool = False) -> dict[str, Any]:
        st = account.get("status") if isinstance(account, dict) and isinstance(account.get("status"), dict) else {}
        win_end = valid_iso_date(st.get("window_end"))
        lag = _lag_days(reference_day, win_end)
        raw_status = str(st.get("status") or ("fresh" if win_end else "failed"))
        if raw_status == "fresh" and (not win_end or (lag is not None and lag > 0)):
            raw_status = "stale"
        entry: dict[str, Any] = {
            "status": raw_status,
            "attempted_at": str(st.get("attempted_at") or ""),
            "last_success_at": str(st.get("last_success_at") or ""),
            "window_end": win_end,
            "lag_days": lag,
            "error": str(st.get("error") or ""),
        }
        if include_last_event and valid_iso_date(st.get("last_event_day")):
            entry["last_event_day"] = valid_iso_date(st.get("last_event_day"))
        return entry

    oneapi_source = _normalize_account_status(oneapi)
    claude_source = dict(oneapi_source)
    cursor_source = _normalize_account_status(cursor, include_last_event=True)
    return {
        "codex": codex_source,
        "antigravity": antigravity_source,
        "claude": claude_source,
        "cursor": cursor_source,
        "oneapi": oneapi_source,
    }


def reduce_ledger(
    data_dir: Path,
    pricing_dir: Path = PRICING_DATA_DIR,
    *,
    timezone: str = DEFAULT_TZ,
    generated_at: str | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Reduce durable source ledgers into ``(public_ledger, pricing_audit)``."""
    catalog = load_catalog(pricing_dir)
    gateway_aliases = load_gateway_aliases(pricing_dir)
    machines = load_machine_ledgers(data_dir)
    oneapi = load_account_ledger(data_dir, "oneapi")
    cursor = load_account_ledger(data_dir, "cursor")
    claude_legacy = load_account_ledger(data_dir, "claude-legacy")

    # 1. Local Codex + Antigravity per (date, model) across all machines (active + retired).
    local_codex: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    local_claude: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    local_gemini: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    local_other: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    legacy_residuals: dict[str, float] = defaultdict(float)

    def _add_local_entry(
        bucket: dict[str, dict[str, dict[str, Any]]],
        day: str,
        name: str,
        item: dict[str, Any],
        *,
        track_reasoning: bool = False,
    ) -> None:
        acc = bucket[day].setdefault(
            name,
            {
                "input": 0,
                "output": 0,
                "cache_read": 0,
                "cache_write": 0,
                "reasoning": 0,
                "has_reasoning": False,
                "reasoning_partial": False,
            },
        )
        acc["input"] += nonneg_int(item.get("input"))
        acc["output"] += nonneg_int(item.get("output"))
        acc["cache_read"] += nonneg_int(item.get("cache_read"))
        acc["cache_write"] += nonneg_int(item.get("cache_write"))
        if track_reasoning:
            if item.get("reasoning") is not None:
                acc["reasoning"] += nonneg_int(item.get("reasoning"))
                acc["has_reasoning"] = True
            elif nonneg_int(item.get("output")) > 0:
                acc["reasoning_partial"] = True
            if item.get("reasoning_partial"):
                acc["reasoning_partial"] = True

    for machine in machines:
        codex_block = machine.get("codex")
        if isinstance(codex_block, dict):
            for day_entry in codex_block.get("daily") or []:
                if not isinstance(day_entry, dict):
                    continue
                day = valid_iso_date(day_entry.get("date"))
                if not day:
                    continue
                for item in day_entry.get("models") or []:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("model") or "").strip()
                    if not name:
                        continue
                    if name == LEGACY_RESIDUAL_MODEL and _row_tokens(item) == 0:
                        legacy_residuals[day] += safe_float(item.get("legacy_cost"))
                        continue
                    if _row_tokens(item) <= 0:
                        continue
                    _add_local_entry(local_codex, day, name, item, track_reasoning=True)

        ag_block = machine.get("antigravity")
        if isinstance(ag_block, dict):
            for day_entry in ag_block.get("daily") or []:
                if not isinstance(day_entry, dict):
                    continue
                day = valid_iso_date(day_entry.get("date"))
                if not day:
                    continue
                for item in day_entry.get("models") or []:
                    if not isinstance(item, dict):
                        continue
                    name = canonical_gateway_name(item.get("model"))
                    if not name or _row_tokens(item) <= 0:
                        continue
                    owner = classify_gateway_owner(name)
                    if owner == "codex":
                        _add_local_entry(local_codex, day, name, item, track_reasoning=True)
                    elif owner == "claude":
                        _add_local_entry(local_claude, day, name, item)
                    elif owner == "gemini":
                        _add_local_entry(local_gemini, day, name, item)
                    else:
                        _add_local_entry(local_other, day, name, item)

    # 2. Primary gateway rows from data/accounts/oneapi.json.
    primary_by_day: dict[str, list[dict[str, Any]]] = {}
    for day_entry in (oneapi or {}).get("daily") or []:
        if not isinstance(day_entry, dict):
            continue
        day = valid_iso_date(day_entry.get("date"))
        if not day:
            continue
        rows = [row for row in (day_entry.get("rows") or []) if isinstance(row, dict)]
        if rows:
            primary_by_day[day] = rows

    estimator = _ExternalQuotaEstimator(primary_by_day)

    # Combine primary + external gateway rows per (date, owner, canonical_model).
    # owner in ("codex", "claude", "oneapi")
    gateway_by_day: dict[str, dict[tuple[str, str], dict[str, Any]]] = defaultdict(dict)

    def _gw_acc(day: str, owner: str, model: str) -> dict[str, Any]:
        return gateway_by_day[day].setdefault(
            (owner, model),
            {
                "input": 0,
                "output": 0,
                "cache_read": 0,
                "cache_write": 0,
                "requests": 0,
                "primary_requests": 0,
                "primary_tokens": 0,
                "primary_quota": 0,
                "external_tokens": 0,
                "external_quota": 0,
                "external_unpriced": False,
            },
        )

    for day, rows in primary_by_day.items():
        for row in rows:
            name = canonical_gateway_name(row.get("model"))
            if not name:
                continue
            owner = classify_gateway_owner(name)
            if owner == "unclassified":
                owner = "oneapi"
            tokens = _row_tokens(row)
            reqs = nonneg_int(row.get("requests"))
            quota = nonneg_int(row.get("quota"))
            if tokens <= 0 and reqs <= 0 and quota <= 0:
                continue
            acc = _gw_acc(day, owner, name)
            acc["input"] += nonneg_int(row.get("input"))
            acc["output"] += nonneg_int(row.get("output"))
            acc["cache_read"] += nonneg_int(row.get("cache_read"))
            acc["cache_write"] += nonneg_int(row.get("cache_write"))
            acc["requests"] += reqs
            acc["primary_requests"] += reqs
            acc["primary_tokens"] += tokens
            acc["primary_quota"] += quota

    for day, item in _collect_external_rows(machines):
        tokens = _row_tokens(item)
        if tokens <= 0:
            continue
        name = estimator.resolve_name(str(item.get("model") or ""), gateway_aliases)
        owner = classify_gateway_owner(name)
        if owner == "unclassified":
            owner = "oneapi"
        acc = _gw_acc(day, owner, name)
        acc["input"] += nonneg_int(item.get("input"))
        acc["output"] += nonneg_int(item.get("output"))
        acc["cache_read"] += nonneg_int(item.get("cache_read"))
        acc["cache_write"] += nonneg_int(item.get("cache_write"))
        acc["requests"] += nonneg_int(item.get("requests"))
        acc["external_tokens"] += tokens
        rate = estimator.rate_for(day, name)
        if rate is None:
            acc["external_unpriced"] = True
        else:
            acc["external_quota"] += round(tokens * rate)

    # 3. Pre-gateway Claude legacy + Cursor daily maps.
    claude_legacy_by_day: dict[str, dict[str, Any]] = {}
    for row in (claude_legacy or {}).get("daily") or []:
        if isinstance(row, dict) and valid_iso_date(row.get("date")):
            claude_legacy_by_day[row["date"]] = row

    cursor_by_day: dict[str, dict[str, Any]] = {}
    for row in (cursor or {}).get("daily") or []:
        if isinstance(row, dict) and valid_iso_date(row.get("date")):
            cursor_by_day[row["date"]] = row

    all_dates = sorted(
        set(local_codex)
        | set(local_claude)
        | set(local_gemini)
        | set(local_other)
        | set(gateway_by_day)
        | set(claude_legacy_by_day)
        | set(cursor_by_day)
    )
    gateway_start = min(gateway_by_day) if gateway_by_day else None

    # Audit accumulators (computed directly from unmixed components — zero guesswork).
    audit_gaps: dict[tuple[str, str, str, bool], dict[str, Any]] = {}
    audit_records = 0
    audit_tokens = 0
    audit_unpriced = 0

    def record_gap(
        date_key: str,
        raw: str,
        canonical: str,
        reason: str,
        tokens: int,
        unpriced: int,
        allowlisted: bool,
    ) -> None:
        key = (raw, canonical, reason, allowlisted)
        gap = audit_gaps.get(key)
        if gap is None:
            gap = {
                "model": raw,
                "canonicalModel": canonical,
                "reason": reason,
                "allowlisted": allowlisted,
                "tokens": 0,
                "unpricedTokens": 0,
                "days": 0,
                "dates": [],
                "firstSeen": date_key,
                "lastSeen": date_key,
                "alertFingerprint": _fingerprint(raw, canonical, reason),
            }
            audit_gaps[key] = gap
        gap["tokens"] += tokens
        gap["unpricedTokens"] += unpriced
        gap["days"] += 1
        gap["dates"].append(date_key)
        gap["lastSeen"] = max(gap["lastSeen"], date_key)

    days_out: list[dict[str, Any]] = []
    for day in all_dates:
        models_out: list[dict[str, Any]] = []
        by_family_cache: dict[str, int] = {"Codex": 0, "Claude": 0, "Cursor": 0}
        by_family_cache_write: dict[str, int] = {"Codex": 0, "Claude": 0, "Cursor": 0}
        day_input = 0
        day_output = 0
        day_complete = True

        gw_day = gateway_by_day.get(day, {})

        def _reduce_owned_family(
            family: str,
            owner: str,
            local_day: dict[str, dict[str, Any]],
            *,
            allow_gateway_usd_fallback: bool,
            include_reasoning: bool = False,
        ) -> tuple[list[dict[str, Any]], int]:
            nonlocal audit_records, audit_tokens, audit_unpriced, day_input, day_output
            names = sorted(
                set(local_day) | {name for (gw_owner, name) in gw_day if gw_owner == owner}
            )
            emitted: list[dict[str, Any]] = []
            unpriced_count = 0
            for name in names:
                loc = local_day.get(name)
                gw = gw_day.get((owner, name))
                inp = (loc["input"] if loc else 0) + (gw["input"] if gw else 0)
                outp = (loc["output"] if loc else 0) + (gw["output"] if gw else 0)
                cr = (loc["cache_read"] if loc else 0) + (gw["cache_read"] if gw else 0)
                cw = (loc["cache_write"] if loc else 0) + (gw["cache_write"] if gw else 0)
                tokens = inp + outp + cr + cw
                if tokens <= 0:
                    continue
                cache = cr + cw
                local_tokens = (
                    loc["input"] + loc["output"] + loc["cache_read"] + loc["cache_write"]
                    if loc
                    else 0
                )

                cost_usd, _entry, rate_problem = catalog.price_tokens(
                    name,
                    day,
                    input_tokens=inp,
                    output_tokens=outp,
                    cache_read=cr,
                    cache_write=cw,
                )
                canonical = catalog.canonical(name)
                unresolved_fresh = canonical in catalog.unresolved and catalog.resolve(canonical, day) is None

                gw_cny: float | None = None
                ext_cny: float | None = None
                unpriced = False
                unpriced_parts: list[tuple[int, str, bool]] = []

                if gw is not None:
                    if gw["primary_requests"] > 0 or gw["primary_tokens"] > 0:
                        gw_cny = quota_to_cny(gw["primary_quota"])
                    if gw["external_unpriced"]:
                        ext_cny = None
                        unpriced = True
                        unpriced_parts.append((gw["external_tokens"], "missing_external_rate", False))
                    else:
                        ext_cny = quota_to_cny(gw["external_quota"])

                if cost_usd is not None:
                    final_cost = cost_usd
                else:
                    if allow_gateway_usd_fallback and gw is not None and not gw["external_unpriced"]:
                        final_cost = quota_to_usd(gw["primary_quota"] + gw["external_quota"])
                    else:
                        final_cost = 0.0
                    reason = (
                        "known_unresolved"
                        if (rate_problem == "missing_rate" and unresolved_fresh)
                        else (rate_problem or "missing_rate")
                    )
                    if not allow_gateway_usd_fallback:
                        unpriced = True
                        unpriced_parts.append((tokens, reason, reason == "known_unresolved"))
                    elif local_tokens > 0 or gw is None:
                        unpriced = True
                        unpriced_parts.append(
                            (local_tokens if local_tokens > 0 else tokens, reason, reason == "known_unresolved")
                        )

                if unpriced:
                    unpriced_count += 1

                audit_records += 1
                audit_tokens += tokens
                if unpriced_parts:
                    part_total = min(tokens, sum(p[0] for p in unpriced_parts))
                    audit_unpriced += part_total
                    for count, reason, allowlisted in unpriced_parts:
                        record_gap(day, name, canonical, reason, tokens, count, allowlisted)

                reasoning: int | None = None
                reasoning_partial = False
                if include_reasoning and loc and loc["has_reasoning"]:
                    reasoning = loc["reasoning"]
                    if reasoning > outp:
                        raise ValueError(f"reasoning exceeds output on {day} for {name}")
                    if loc["reasoning_partial"] or (gw is not None and gw["output"] > 0):
                        reasoning_partial = True

                model_entry: dict[str, Any] = {
                    "family": family,
                    "name": name,
                    "tokens": tokens,
                    "cost": final_cost,
                    "cache": cache,
                    "input": inp,
                    "output": outp,
                    "cacheRead": cr,
                    "cacheWrite": cw,
                    "unpriced": unpriced,
                    "gateway": gw_cny,
                    "external": ext_cny,
                    "reasoning": reasoning,
                }
                if gw is not None:
                    model_entry["requests"] = gw["requests"]
                if reasoning_partial:
                    model_entry["reasoningPartial"] = True

                by_family_cache[family] = by_family_cache.get(family, 0) + cache
                by_family_cache_write[family] = by_family_cache_write.get(family, 0) + cw
                day_input += inp
                day_output += outp
                emitted.append(model_entry)

            emitted.sort(key=lambda m: (-m["tokens"], m["name"]))
            return emitted, unpriced_count

        # --- Codex (local + gateway combined, preserving unmixed cache_write) ---
        codex_models_day, codex_unpriced_count = _reduce_owned_family(
            "Codex",
            "codex",
            local_codex.get(day, {}),
            allow_gateway_usd_fallback=True,
            include_reasoning=True,
        )
        if codex_unpriced_count > 0 and legacy_residuals.get(day, 0.0) > 1e-9:
            codex_models_day.append(
                {
                    "family": "Codex",
                    "name": LEGACY_RESIDUAL_MODEL,
                    "tokens": 0,
                    "cost": legacy_residuals[day],
                    "cache": 0,
                    "input": 0,
                    "output": 0,
                    "cacheRead": 0,
                    "cacheWrite": 0,
                    "unpriced": False,
                    "gateway": None,
                    "external": None,
                    "reasoning": None,
                }
            )
        models_out.extend(codex_models_day)

        # --- Claude (pre-gateway legacy OR local Antigravity + gateway combined) ---
        claude_legacy_day = claude_legacy_by_day.get(day)
        claude_local_day = local_claude.get(day, {})
        has_live_claude = bool(claude_local_day) or any(
            owner == "claude" for (owner, _name) in gw_day
        )
        has_legacy_claude = False
        claude_models_day: list[dict[str, Any]] = []
        if claude_legacy_day is not None and not has_live_claude:
            has_legacy_claude = True
            c_inp = nonneg_int(claude_legacy_day.get("input"))
            c_out = nonneg_int(claude_legacy_day.get("output"))
            c_cr = nonneg_int(claude_legacy_day.get("cache_read"))
            c_cw = nonneg_int(claude_legacy_day.get("cache_write"))
            by_family_cache["Claude"] += c_cr + c_cw
            by_family_cache_write["Claude"] += c_cw
            day_input += c_inp
            day_output += c_out
            for m in claude_legacy_day.get("models") or []:
                m_tokens = nonneg_int(m.get("tokens"))
                m_cost = safe_float(m.get("cost"))
                if m_tokens <= 0 and m_cost <= 0:
                    continue
                if m_tokens > 0:
                    audit_records += 1
                    audit_tokens += m_tokens
                claude_models_day.append(
                    {
                        "family": "Claude",
                        "name": str(m.get("model") or "Legacy unknown"),
                        "tokens": m_tokens,
                        "cost": m_cost,
                        "cache": None,
                        "input": None,
                        "output": None,
                        "cacheRead": None,
                        "cacheWrite": None,
                        "unpriced": False,
                        "gateway": None,
                        "external": None,
                        "reasoning": None,
                    }
                )
            claude_models_day.sort(key=lambda m: (-m["tokens"], m["name"]))
        else:
            claude_models_day, _ = _reduce_owned_family(
                "Claude",
                "claude",
                claude_local_day,
                allow_gateway_usd_fallback=False,
            )
        models_out.extend(claude_models_day)

        # --- Gemini (local Antigravity + One API gateway combined, unified list pricing) ---
        gemini_models_day, _ = _reduce_owned_family(
            "Gemini",
            "gemini",
            local_gemini.get(day, {}),
            allow_gateway_usd_fallback=True,
        )
        models_out.extend(gemini_models_day)

        # --- Cursor ---
        cursor_day = cursor_by_day.get(day)
        cursor_models_day: list[dict[str, Any]] = []
        if cursor_day is not None:
            cur_inp = nonneg_int(cursor_day.get("input"))
            cur_out = nonneg_int(cursor_day.get("output"))
            cur_cr = nonneg_int(cursor_day.get("cache_read"))
            cur_cw = nonneg_int(cursor_day.get("cache_write"))
            by_family_cache["Cursor"] += cur_cr + cur_cw
            by_family_cache_write["Cursor"] += cur_cw
            day_input += cur_inp
            day_output += cur_out
            for m in cursor_day.get("models") or []:
                m_tokens = nonneg_int(m.get("tokens"))
                m_cost = safe_float(m.get("cost"))
                if m_tokens <= 0 and m_cost <= 0:
                    continue
                if m_tokens > 0:
                    audit_records += 1
                    audit_tokens += m_tokens
                has_parts = all(m.get(f) is not None for f in TOKEN_FIELDS) and (
                    sum(nonneg_int(m.get(f)) for f in TOKEN_FIELDS) == m_tokens
                )
                if has_parts:
                    mi = nonneg_int(m["input"])
                    mo = nonneg_int(m["output"])
                    mcr = nonneg_int(m["cache_read"])
                    mcw = nonneg_int(m["cache_write"])
                    mcache: int | None = mcr + mcw
                else:
                    mi = mo = mcr = mcw = mcache = None
                cursor_models_day.append(
                    {
                        "family": "Cursor",
                        "name": str(m.get("model") or "Legacy unknown"),
                        "tokens": m_tokens,
                        "cost": m_cost,
                        "cache": mcache,
                        "input": mi,
                        "output": mo,
                        "cacheRead": mcr,
                        "cacheWrite": mcw,
                        "unpriced": False,
                        "gateway": None,
                        "external": None,
                        "reasoning": None,
                    }
                )
        cursor_models_day.sort(key=lambda m: (-m["tokens"], m["name"]))
        models_out.extend(cursor_models_day)

        # --- Other models (One API residual families + any non-owned local Antigravity models) ---
        other_local_day = local_other.get(day, {})
        oneapi_names = sorted(
            set(other_local_day) | {name for (owner, name) in gw_day if owner == "oneapi"}
        )
        oneapi_models_day: list[dict[str, Any]] = []
        for name in oneapi_names:
            loc = other_local_day.get(name)
            gw = gw_day.get(("oneapi", name))
            inp = (loc["input"] if loc else 0) + (gw["input"] if gw else 0)
            outp = (loc["output"] if loc else 0) + (gw["output"] if gw else 0)
            cr = (loc["cache_read"] if loc else 0) + (gw["cache_read"] if gw else 0)
            cw = (loc["cache_write"] if loc else 0) + (gw["cache_write"] if gw else 0)
            tokens = inp + outp + cr + cw
            if tokens <= 0:
                continue
            cache = cr + cw
            family = ledger_family("oneapi", name)
            local_tokens = (
                loc["input"] + loc["output"] + loc["cache_read"] + loc["cache_write"]
                if loc
                else 0
            )
            gw_cny = (
                quota_to_cny(gw["primary_quota"])
                if gw is not None and (gw["primary_requests"] > 0 or gw["primary_tokens"] > 0)
                else None
            )
            ext_cny = (
                None
                if gw is None or gw["external_unpriced"]
                else quota_to_cny(gw["external_quota"])
            )
            unpriced = bool(gw and gw["external_unpriced"])
            unpriced_parts: list[tuple[int, str, bool]] = []
            canonical = catalog.canonical(name)
            if gw is not None and gw["external_unpriced"]:
                unpriced_parts.append((gw["external_tokens"], "missing_external_rate", False))

            if local_tokens > 0:
                cost_usd, _entry, rate_problem = catalog.price_tokens(
                    name,
                    day,
                    input_tokens=inp,
                    output_tokens=outp,
                    cache_read=cr,
                    cache_write=cw,
                )
                unresolved_fresh = canonical in catalog.unresolved and catalog.resolve(canonical, day) is None
                if cost_usd is not None:
                    final_cost = cost_usd
                else:
                    final_cost = (
                        quota_to_usd(gw["primary_quota"] + gw["external_quota"])
                        if gw is not None and not gw["external_unpriced"]
                        else 0.0
                    )
                    unpriced = True
                    reason = (
                        "known_unresolved"
                        if (rate_problem == "missing_rate" and unresolved_fresh)
                        else (rate_problem or "missing_rate")
                    )
                    unpriced_parts.append((local_tokens, reason, reason == "known_unresolved"))
            else:
                assert gw is not None
                final_cost = quota_to_usd(gw["primary_quota"] + gw["external_quota"])

            audit_records += 1
            audit_tokens += tokens
            if unpriced_parts:
                audit_unpriced += min(tokens, sum(p[0] for p in unpriced_parts))
                for count, reason, allowlisted in unpriced_parts:
                    record_gap(day, name, canonical, reason, tokens, count, allowlisted)

            by_family_cache[family] = by_family_cache.get(family, 0) + cache
            by_family_cache_write[family] = by_family_cache_write.get(family, 0) + cw
            day_input += inp
            day_output += outp
            entry: dict[str, Any] = {
                "family": family,
                "name": name,
                "tokens": tokens,
                "cost": final_cost,
                "cache": cache,
                "input": inp,
                "output": outp,
                "cacheRead": cr,
                "cacheWrite": cw,
                "unpriced": unpriced,
                "gateway": gw_cny,
                "external": ext_cny,
                "reasoning": None,
            }
            if gw is not None:
                entry["requests"] = gw["requests"]
            oneapi_models_day.append(entry)
        oneapi_models_day.sort(key=lambda m: (-m["tokens"], m["name"]))
        models_out.extend(oneapi_models_day)

        if not models_out:
            continue

        def _sum_opt(key: str) -> float | None:
            values = [m[key] for m in models_out if m[key] is not None]
            return round(math.fsum(values), 6) if values else None

        def _sum_int_opt(key: str) -> int | None:
            values = [m[key] for m in models_out if m[key] is not None]
            return sum(values) if values else None

        cache_total = sum(by_family_cache.values())
        cache_write_total = sum(by_family_cache_write.values())
        total_day_tokens = sum(m["tokens"] for m in models_out)
        if day_input + day_output + cache_total != total_day_tokens:
            day_complete = False

        day_obj: dict[str, Any] = {
            "date": day,
            "models": models_out,
            "cache": cache_total,
            "input": day_input if day_complete else None,
            "output": day_output if day_complete else None,
            "cacheRead": cache_total - cache_write_total,
            "cacheWrite": cache_write_total,
            "byFamilyCache": by_family_cache,
            "byFamilyCacheWrite": by_family_cache_write,
            "reasoning": _sum_int_opt("reasoning"),
            "gateway": _sum_opt("gateway"),
            "external": _sum_opt("external"),
        }
        if day_obj["reasoning"] is not None and any(
            m.get("reasoningPartial")
            or (m["reasoning"] is None and (m["output"] or (m["output"] is None and m["tokens"])))
            for m in models_out
        ):
            day_obj["reasoningPartial"] = True
        if has_legacy_claude and claude_legacy_day is not None:
            day_obj["claude"] = {
                "input": nonneg_int(claude_legacy_day.get("input")),
                "output": nonneg_int(claude_legacy_day.get("output")),
            }
        if cursor_day is not None:
            day_obj["cursor"] = {
                "input": nonneg_int(cursor_day.get("input")),
                "output": nonneg_int(cursor_day.get("output")),
            }
        days_out.append(day_obj)

    # 4. Deterministic generatedAt & source freshness.
    stamp_candidates: list[str] = []
    for m in machines:
        if not m.get("retired") and m.get("collected_at"):
            stamp_candidates.append(str(m["collected_at"]))
    for acc in (oneapi, cursor):
        st = acc.get("status") if isinstance(acc, dict) and isinstance(acc.get("status"), dict) else {}
        for field in ("attempted_at", "last_success_at"):
            if st.get(field):
                stamp_candidates.append(str(st[field]))

    resolved_generated_at = generated_at or _latest_timestamp(stamp_candidates, timezone)
    last_day = days_out[-1]["date"] if days_out else resolved_generated_at[:10]
    reference_day = max(resolved_generated_at[:10], last_day)
    sources = _compute_sources(
        machines,
        oneapi,
        cursor,
        reference_day=reference_day,
        timezone=timezone,
    )

    public_ledger: dict[str, Any] = {
        "generatedAt": resolved_generated_at,
        "timezone": timezone,
        "pricingVersion": catalog.version,
        "gatewayStart": gateway_start,
        "sources": sources,
        "days": days_out,
    }
    pricing_audit = finalize_audit(
        catalog,
        resolved_generated_at[:10],
        audit_records,
        audit_tokens,
        audit_unpriced,
        audit_gaps,
    )
    return public_ledger, pricing_audit
