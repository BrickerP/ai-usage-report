#!/usr/bin/env python3
"""Append-only, effective-dated model price ledger and deterministic coverage audit.

The checked-in JSONL files are the source of truth.  Price facts are only ever
appended; a later fact becomes effective by date, and corrections are explicit
new facts that win by recorded_at.  Nothing here calls a model or the network.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import math
import os
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

SCRIPTS_DIR = Path(__file__).resolve().parent
DEFAULT_DATA_DIR = SCRIPTS_DIR / "pricing" / "data"
RATES_FILE = "rates.jsonl"
ALIASES_FILE = "aliases.jsonl"
UNRESOLVED_FILE = "unresolved.jsonl"
RATE_KEYS = ("input", "output", "cache_read", "cache_create")
REQUIRED_RATE_KEYS = ("input", "output")
STATUSES = {"official-regular", "official-promotional", "derived"}
TIERS = {"standard", "long_context", "fast", "batch", "flex", "priority"}
DEFAULT_STATUS = "official-regular"
DEFAULT_TIER = "standard"
DEFAULT_CURRENCY = "USD"
DEFAULT_UNRESOLVED_TTL_DAYS = 14
AUDIT_SCHEMA = "pricing-audit.v1"
BASELINE_SCHEMA = "pricing-alert-baseline.v1"


class PricingLedgerError(ValueError):
    """Invalid ledger input or a refused append."""


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise PricingLedgerError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _parse_json(line: str, where: str) -> dict[str, Any]:
    try:
        value = json.loads(line, object_pairs_hook=_no_duplicate_keys)
    except (json.JSONDecodeError, PricingLedgerError) as exc:
        raise PricingLedgerError(f"{where}: invalid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise PricingLedgerError(f"{where}: expected a JSON object")
    return value


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for number, raw in enumerate(handle, 1):
            line = raw.strip()
            if not line:
                continue
            records.append(_parse_json(line, f"{path.name}:{number}"))
    return records


def _write_line(path: Path, record: dict[str, Any]) -> None:
    """Append one complete line under an exclusive lock and fsync it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (canonical_json(record) + "\n").encode("utf-8")
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("short append to price ledger")
            view = view[written:]
        os.fsync(fd)
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    directory = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


class _LedgerLock:
    """Serialize read-check-append operations across processes."""

    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir / ".pricing.lock"

    def __enter__(self) -> "_LedgerLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("a+", encoding="utf-8")
        fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, *_exc: Any) -> None:
        try:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        finally:
            self.handle.close()


def _text(value: Any, field: str, *, max_len: int = 200) -> str:
    if not isinstance(value, str):
        raise PricingLedgerError(f"{field} must be a string")
    text = value.strip()
    if not text or len(text) > max_len or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise PricingLedgerError(f"{field} must be non-empty text up to {max_len} characters")
    return text


def normalize_date(value: Any, field: str) -> str:
    text = _text(value, field, max_len=10)
    try:
        parsed = dt.date.fromisoformat(text)
    except ValueError as exc:
        raise PricingLedgerError(f"{field} must be YYYY-MM-DD") from exc
    if parsed.isoformat() != text:
        raise PricingLedgerError(f"{field} must be YYYY-MM-DD")
    return text


def normalize_timestamp(value: Any, field: str = "recorded_at") -> str:
    text = _text(value, field, max_len=64)
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise PricingLedgerError(f"{field} must be an ISO-8601 timestamp with timezone") from exc
    if parsed.tzinfo is None:
        raise PricingLedgerError(f"{field} must include a timezone")
    return parsed.astimezone(dt.timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_now_timestamp() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_today() -> str:
    return dt.datetime.now(dt.timezone.utc).date().isoformat()


def _source_url(value: Any, field: str = "source_url") -> str:
    text = _text(value, field, max_len=500)
    parsed = urlparse(text)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise PricingLedgerError(f"{field} must be an absolute http(s) URL")
    return text


def _rate_value(value: Any, key: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PricingLedgerError(f"rate {key} must be a number")
    number = float(value)
    if not math.isfinite(number) or number < 0:
        raise PricingLedgerError(f"rate {key} must be finite and non-negative")
    return number


def normalize_rates(values: Any) -> dict[str, float]:
    if not isinstance(values, dict):
        raise PricingLedgerError("rates must be an object")
    unknown = set(values) - set(RATE_KEYS)
    if unknown:
        raise PricingLedgerError(f"unknown rate keys: {sorted(unknown)}")
    missing = [key for key in REQUIRED_RATE_KEYS if key not in values]
    if missing:
        raise PricingLedgerError(f"missing required rate keys: {missing}")
    return {key: _rate_value(values[key], key) for key in RATE_KEYS if key in values}


def parse_rate_arguments(values: Iterable[str]) -> dict[str, float]:
    rates: dict[str, Any] = {}
    for raw in values:
        if "=" not in raw:
            raise PricingLedgerError(f"rate must be key=value: {raw!r}")
        key, text = raw.split("=", 1)
        key = key.strip()
        if key in rates:
            raise PricingLedgerError(f"duplicate rate argument: {key}")
        try:
            rates[key] = float(Decimal(text.strip()))
        except (InvalidOperation, ValueError) as exc:
            raise PricingLedgerError(f"invalid rate value for {key}: {text!r}") from exc
    return normalize_rates(rates)


def _rate_event_digest(record: dict[str, Any]) -> str:
    return _sha256_text(canonical_json({k: v for k, v in record.items() if k != "rule_id"}))


def _normalize_rate_record(raw: dict[str, Any], where: str) -> dict[str, Any]:
    allowed = {
        "schema", "model", "currency", "unit", "tier", "status", "rates",
        "effective_from", "recorded_at", "source_url", "correction", "reason", "rule_id",
    }
    unknown = set(raw) - allowed
    if unknown:
        raise PricingLedgerError(f"{where}: unknown fields {sorted(unknown)}")
    if raw.get("schema") != 1:
        raise PricingLedgerError(f"{where}: schema must be 1")
    model = _text(raw.get("model"), f"{where}.model")
    currency = _text(raw.get("currency", DEFAULT_CURRENCY), f"{where}.currency", max_len=8)
    if raw.get("unit") != "per_million_tokens":
        raise PricingLedgerError(f"{where}: unit must be per_million_tokens")
    tier = str(raw.get("tier", DEFAULT_TIER))
    status = str(raw.get("status", DEFAULT_STATUS))
    if tier not in TIERS:
        raise PricingLedgerError(f"{where}: unsupported tier {tier!r}")
    if status not in STATUSES:
        raise PricingLedgerError(f"{where}: unsupported status {status!r}")
    correction = raw.get("correction", False)
    if not isinstance(correction, bool):
        raise PricingLedgerError(f"{where}: correction must be boolean")
    reason = raw.get("reason", "")
    if not isinstance(reason, str):
        raise PricingLedgerError(f"{where}: reason must be a string")
    record: dict[str, Any] = {
        "schema": 1,
        "model": model,
        "currency": currency,
        "unit": "per_million_tokens",
        "tier": tier,
        "status": status,
        "rates": normalize_rates(raw.get("rates")),
        "effective_from": normalize_date(raw.get("effective_from"), f"{where}.effective_from"),
        "recorded_at": normalize_timestamp(raw.get("recorded_at"), f"{where}.recorded_at"),
        "source_url": _source_url(raw.get("source_url"), f"{where}.source_url"),
        "correction": correction,
    }
    if reason.strip():
        record["reason"] = reason.strip()
    if correction and not record.get("reason"):
        raise PricingLedgerError(f"{where}: correction requires reason")
    digest = _rate_event_digest(record)
    if "rule_id" in raw and raw["rule_id"] != digest:
        raise PricingLedgerError(f"{where}: rule_id does not match record content")
    record["rule_id"] = digest
    return record


def _normalize_alias_record(raw: dict[str, Any], where: str) -> dict[str, Any]:
    allowed = {"schema", "raw", "canonical", "verified_at", "reason", "source_url"}
    unknown = set(raw) - allowed
    if unknown:
        raise PricingLedgerError(f"{where}: unknown fields {sorted(unknown)}")
    if raw.get("schema") != 1:
        raise PricingLedgerError(f"{where}: schema must be 1")
    record = {
        "schema": 1,
        "raw": _text(raw.get("raw"), f"{where}.raw"),
        "canonical": _text(raw.get("canonical"), f"{where}.canonical"),
        "verified_at": normalize_date(raw.get("verified_at"), f"{where}.verified_at"),
        "reason": _text(raw.get("reason"), f"{where}.reason", max_len=500),
    }
    if record["raw"] == record["canonical"]:
        raise PricingLedgerError(f"{where}: alias cannot point to itself")
    if raw.get("source_url") is not None:
        record["source_url"] = _source_url(raw["source_url"], f"{where}.source_url")
    return record


def _normalize_unresolved_record(raw: dict[str, Any], where: str) -> dict[str, Any]:
    allowed = {"schema", "model", "since", "reason", "checked_at", "source_url"}
    unknown = set(raw) - allowed
    if unknown:
        raise PricingLedgerError(f"{where}: unknown fields {sorted(unknown)}")
    if raw.get("schema") != 1:
        raise PricingLedgerError(f"{where}: schema must be 1")
    since = normalize_date(raw.get("since"), f"{where}.since")
    checked = normalize_date(raw.get("checked_at"), f"{where}.checked_at")
    if checked < since:
        raise PricingLedgerError(f"{where}: checked_at cannot precede since")
    return {
        "schema": 1,
        "model": _text(raw.get("model"), f"{where}.model"),
        "since": since,
        "reason": _text(raw.get("reason"), f"{where}.reason", max_len=500),
        "checked_at": checked,
        "source_url": _source_url(raw.get("source_url"), f"{where}.source_url"),
    }


def _stream(event: dict[str, Any]) -> tuple[str, str, str, str]:
    return event["model"], event["currency"], event["tier"], event["status"]


class Catalog:
    def __init__(
        self,
        events: list[dict[str, Any]],
        alias_events: list[dict[str, Any]],
        unresolved_events: list[dict[str, Any]],
        aliases: dict[str, dict[str, Any]],
        unresolved: dict[str, dict[str, Any]],
        digest: str,
    ) -> None:
        self.events = events
        self.alias_events = alias_events
        self.unresolved_events = unresolved_events
        self.aliases = aliases
        self.unresolved = unresolved
        self.digest = digest

    @property
    def version(self) -> str:
        return "ledger-" + self.digest[:12]

    @property
    def direct_models(self) -> set[str]:
        return {event["model"] for event in self.events}

    @property
    def unresolved_models(self) -> list[str]:
        return sorted(self.unresolved)

    def canonical(self, name: Any) -> str:
        text = str(name or "").strip()
        return str(self.aliases[text]["canonical"]) if text in self.aliases else text

    def resolve(self, name: Any, on_date: str | None = None, *, status: str = DEFAULT_STATUS, tier: str = DEFAULT_TIER, currency: str = DEFAULT_CURRENCY) -> dict[str, Any] | None:
        canonical = self.canonical(name)
        if on_date is not None:
            on_date = normalize_date(on_date, "date")
        candidates = [
            event for event in self.events
            if event["model"] == canonical and event["currency"] == currency
            and event["tier"] == tier and event["status"] == status
            and (on_date is None or event["effective_from"] <= on_date)
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda event: (event["effective_from"], event["recorded_at"]))

    def resolve_entry(self, name: Any, on_date: str | None = None, *, status: str = DEFAULT_STATUS, tier: str = DEFAULT_TIER, currency: str = DEFAULT_CURRENCY) -> dict[str, Any] | None:
        """Resolve a date-effective rate into the per-token shape used by the pipeline."""
        event = self.resolve(name, on_date, status=status, tier=tier, currency=currency)
        if event is None:
            return None
        entry: dict[str, Any] = {"model": event["model"], "canonical_model": event["model"]}
        for key, value in event["rates"].items():
            entry[key] = float(Decimal(str(value)) / Decimal(1_000_000))
        entry["rule_id"] = event["rule_id"]
        entry["effective_from"] = event["effective_from"]
        entry["recorded_at"] = event["recorded_at"]
        return entry

    def pinned_index(self) -> dict[str, dict[str, Any]]:
        """Latest per-token view for the existing pricing engine and price accessors."""
        latest: dict[str, dict[str, Any]] = {}
        for event in self.events:
            if event["status"] != DEFAULT_STATUS or event["tier"] != DEFAULT_TIER or event["currency"] != DEFAULT_CURRENCY:
                continue
            current = latest.get(event["model"])
            if current is None or (event["effective_from"], event["recorded_at"]) > (current["effective_from"], current["recorded_at"]):
                latest[event["model"]] = event
        index: dict[str, dict[str, Any]] = {}
        for model, event in latest.items():
            entry: dict[str, Any] = {"model": model, "canonical_model": model}
            for key, value in event["rates"].items():
                entry[key] = float(Decimal(str(value)) / Decimal(1_000_000))
            entry["rule_id"] = event["rule_id"]
            entry["effective_from"] = event["effective_from"]
            index[model] = entry
            for raw, alias in self.aliases.items():
                if alias["canonical"] == model:
                    index[raw] = entry
        return index

    def legacy_payload(self) -> dict[str, Any]:
        direct: dict[str, dict[str, Any]] = {}
        for event in self.events:
            if event["status"] != DEFAULT_STATUS or event["tier"] != DEFAULT_TIER or event["currency"] != DEFAULT_CURRENCY:
                continue
            current = direct.get(event["model"])
            if current is None or (event["effective_from"], event["recorded_at"]) > (current["effective_from"], current["recorded_at"]):
                direct[event["model"]] = event
        models = []
        for model in sorted(direct):
            event = direct[model]
            row = {"model": model, "aliases": sorted(raw for raw, alias in self.aliases.items() if alias["canonical"] == model)}
            row.update({key: float(Decimal(str(value)) / Decimal(1_000_000)) for key, value in event["rates"].items()})
            models.append(row)
        return {
            "pricing_version": self.version,
            "currency": DEFAULT_CURRENCY,
            "unit": "per_token",
            "pinned_at": max((event["recorded_at"][:10] for event in self.events), default=""),
            "application": "effective_dated",
            "models": models,
            "unresolved_models": self.unresolved_models,
        }


def load_catalog(data_dir: Path | str = DEFAULT_DATA_DIR) -> Catalog:
    directory = Path(data_dir)
    raw_rates = _read_jsonl(directory / RATES_FILE)
    raw_aliases = _read_jsonl(directory / ALIASES_FILE)
    raw_unresolved = _read_jsonl(directory / UNRESOLVED_FILE)
    events: list[dict[str, Any]] = []
    streams: dict[tuple[str, str, str, str], list[dict[str, Any]]] = {}
    for number, raw in enumerate(raw_rates, 1):
        event = _normalize_rate_record(raw, f"{RATES_FILE}:{number}")
        previous = streams.setdefault(_stream(event), [])
        if previous:
            last = previous[-1]
            if event["recorded_at"] <= last["recorded_at"]:
                raise PricingLedgerError(f"{RATES_FILE}:{number}: recorded_at must increase within a stream")
            latest_effective = max(item["effective_from"] for item in previous)
            if event["correction"]:
                if event["effective_from"] > latest_effective:
                    raise PricingLedgerError(f"{RATES_FILE}:{number}: correction cannot introduce a future-dated rate")
            elif event["effective_from"] <= latest_effective:
                raise PricingLedgerError(f"{RATES_FILE}:{number}: effective_from must be later than previous rates unless correction=true")
        elif event["correction"]:
            raise PricingLedgerError(f"{RATES_FILE}:{number}: correction requires a prior rate")
        previous.append(event)
        events.append(event)
    direct = {event["model"] for event in events}
    aliases: dict[str, dict[str, Any]] = {}
    alias_events: list[dict[str, Any]] = []
    for number, raw in enumerate(raw_aliases, 1):
        alias = _normalize_alias_record(raw, f"{ALIASES_FILE}:{number}")
        raw_name, canonical = alias["raw"], alias["canonical"]
        if raw_name in direct:
            raise PricingLedgerError(f"{ALIASES_FILE}:{number}: alias raw name has a direct rate: {raw_name}")
        if canonical not in direct:
            raise PricingLedgerError(f"{ALIASES_FILE}:{number}: alias target has no direct rate: {canonical}")
        if canonical in aliases:
            raise PricingLedgerError(f"{ALIASES_FILE}:{number}: alias chains are not allowed: {canonical}")
        if raw_name in aliases:
            raise PricingLedgerError(f"{ALIASES_FILE}:{number}: alias already defined: {raw_name}")
        aliases[raw_name] = alias
        alias_events.append(alias)
    unresolved_events: list[dict[str, Any]] = []
    unresolved: dict[str, dict[str, Any]] = {}
    for number, raw in enumerate(raw_unresolved, 1):
        event = _normalize_unresolved_record(raw, f"{UNRESOLVED_FILE}:{number}")
        previous = unresolved.get(event["model"])
        if previous is not None:
            if event["checked_at"] < previous["checked_at"]:
                raise PricingLedgerError(f"{UNRESOLVED_FILE}:{number}: checked_at moved backwards")
            if event["checked_at"] == previous["checked_at"] and canonical_json(event) != canonical_json(previous):
                raise PricingLedgerError(f"{UNRESOLVED_FILE}:{number}: conflicting recheck on the same date")
        if event["model"] not in direct:
            unresolved[event["model"]] = event
        unresolved_events.append(event)
    digest_source = "\n".join(
        [canonical_json(event) for event in events]
        + [canonical_json(event) for event in alias_events]
        + [canonical_json(event) for event in unresolved_events]
    )
    return Catalog(events, alias_events, unresolved_events, aliases, unresolved, _sha256_text(digest_source))


def append_rate(data_dir: Path | str, model: str, rates: dict[str, Any], *, effective_from: str, recorded_at: str | None = None, source_url: str, status: str = DEFAULT_STATUS, tier: str = DEFAULT_TIER, currency: str = DEFAULT_CURRENCY, correction: bool = False, reason: str = "") -> dict[str, Any]:
    directory = Path(data_dir)
    with _LedgerLock(directory):
        catalog = load_catalog(directory)
        name = _text(model, "model")
        if name in catalog.aliases:
            raise PricingLedgerError(f"{name} is an alias; append to canonical model {catalog.aliases[name]['canonical']}")
        normalized_rates = normalize_rates(rates)
        when = normalize_timestamp(recorded_at or utc_now_timestamp())
        effective = normalize_date(effective_from, "effective_from")
        url = _source_url(source_url)
        stream = [event for event in catalog.events if (event["model"], event["currency"], event["tier"], event["status"]) == (name, currency, tier, status)]
        if stream:
            latest = stream[-1]
            if normalized_rates == latest["rates"]:
                return {"status": "unchanged", "event": latest, "catalogVersion": catalog.version}
            latest_effective = max(event["effective_from"] for event in stream)
            if latest["recorded_at"] >= when:
                raise PricingLedgerError("recorded_at must be later than the previous record in this stream")
            if effective > latest_effective:
                if correction:
                    raise PricingLedgerError("correction cannot be used for a future-dated regular rate")
            else:
                if not correction:
                    raise PricingLedgerError("effective_from is not later than existing rates; historical change requires correction=true and a reason")
                if not reason.strip():
                    raise PricingLedgerError("historical correction requires a non-empty reason")
                active = catalog.resolve(name, effective, status=status, tier=tier, currency=currency)
                if active is not None and normalized_rates == active["rates"]:
                    return {"status": "unchanged", "event": active, "catalogVersion": catalog.version}
        elif correction:
            raise PricingLedgerError("correction requires a prior rate")
        record = {
            "schema": 1, "model": name, "currency": currency, "unit": "per_million_tokens",
            "tier": tier, "status": status, "rates": normalized_rates,
            "effective_from": effective, "recorded_at": when, "source_url": url,
            "correction": bool(correction),
        }
        if reason.strip():
            record["reason"] = reason.strip()
        record["rule_id"] = _rate_event_digest(record)
        _write_line(directory / RATES_FILE, record)
        updated = load_catalog(directory)
        return {"status": "appended", "event": record, "catalogVersion": updated.version}


def append_alias(data_dir: Path | str, raw: str, canonical: str, *, verified_at: str | None = None, reason: str, source_url: str | None = None) -> dict[str, Any]:
    directory = Path(data_dir)
    with _LedgerLock(directory):
        catalog = load_catalog(directory)
        raw_name = _text(raw, "raw")
        canonical_name = _text(canonical, "canonical")
        existing = catalog.aliases.get(raw_name)
        if existing is not None:
            if existing["canonical"] == canonical_name:
                return {"status": "unchanged", "event": existing, "catalogVersion": catalog.version}
            raise PricingLedgerError(f"alias {raw_name} already maps to {existing['canonical']}")
        if raw_name == canonical_name:
            raise PricingLedgerError("alias cannot point to itself")
        if canonical_name in catalog.aliases:
            raise PricingLedgerError("alias chains are not allowed")
        if raw_name in catalog.direct_models:
            raise PricingLedgerError(f"{raw_name} already has direct rates")
        if canonical_name not in catalog.direct_models:
            raise PricingLedgerError(f"alias target has no direct rates: {canonical_name}")
        record = {
            "schema": 1, "raw": raw_name, "canonical": canonical_name,
            "verified_at": normalize_date(verified_at or utc_today(), "verified_at"),
            "reason": _text(reason, "reason", max_len=500),
        }
        if source_url is not None:
            record["source_url"] = _source_url(source_url)
        _write_line(directory / ALIASES_FILE, record)
        updated = load_catalog(directory)
        return {"status": "appended", "event": record, "catalogVersion": updated.version}


def append_unresolved(data_dir: Path | str, model: str, *, reason: str, checked_at: str | None = None, source_url: str) -> dict[str, Any]:
    directory = Path(data_dir)
    with _LedgerLock(directory):
        catalog = load_catalog(directory)
        name = _text(model, "model")
        if name in catalog.aliases:
            raise PricingLedgerError(f"use canonical model {catalog.aliases[name]['canonical']}, not alias {name}")
        if name in catalog.direct_models:
            raise PricingLedgerError(f"{name} has direct rates and cannot be marked unresolved")
        checked = normalize_date(checked_at or utc_today(), "checked_at")
        reason_text = _text(reason, "reason", max_len=500)
        url = _source_url(source_url)
        existing = catalog.unresolved.get(name)
        if existing is not None:
            if checked < existing["checked_at"]:
                raise PricingLedgerError("checked_at moved backwards")
            if checked == existing["checked_at"]:
                if existing["reason"] == reason_text and existing["source_url"] == url:
                    return {"status": "unchanged", "event": existing, "catalogVersion": catalog.version}
                raise PricingLedgerError("conflicting unresolved recheck on the same date")
        earliest = next((event for event in reversed(catalog.unresolved_events) if event["model"] == name), None)
        record = {
            "schema": 1, "model": name, "since": earliest["since"] if earliest else checked,
            "reason": reason_text, "checked_at": checked, "source_url": url,
        }
        _write_line(directory / UNRESOLVED_FILE, record)
        updated = load_catalog(directory)
        return {"status": "appended", "event": record, "catalogVersion": updated.version}


def _safe_tokens(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(0, int(value))


def _safe_money(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return max(0.0, float(value)) if math.isfinite(float(value)) else 0.0


def _pinned_rate_problem(rate: dict[str, Any], model: dict[str, Any]) -> str | None:
    """Return a reason when token components cannot be fully priced by this rate."""
    used = {
        "input": model.get("input"),
        "output": model.get("output"),
        "cache_read": model.get("cacheRead"),
        "cache_create": model.get("cacheWrite"),
    }
    tokens = _safe_tokens(model.get("tokens"))
    if any(value is None for value in used.values()):
        return "token_components_incomplete"
    if sum(_safe_tokens(value) for value in used.values()) != tokens:
        return "token_components_incomplete"
    rates = rate["rates"]
    for key, value in used.items():
        if _safe_tokens(value) > 0 and key not in rates:
            return "missing_rate_component"
    return None


def _fingerprint(raw: str, canonical: str, reason: str) -> str:
    return _sha256_text(canonical_json({"model": raw, "canonicalModel": canonical, "reason": reason}))[:16]


def audit_usage(catalog: Catalog, payload: dict[str, Any], *, as_of: str | None = None, unresolved_ttl_days: int = DEFAULT_UNRESOLVED_TTL_DAYS) -> dict[str, Any]:
    """Recompute per-token price coverage from actual ledger rows.

    Codex tokens are split into local (requires a pinned list rate), gateway
    account (requires a metered gateway charge) and external-key (requires an
    external estimate).  This intentionally does not trust the legacy
    model.unpriced boolean, which cannot represent partial coverage.
    """
    if unresolved_ttl_days < 0:
        raise PricingLedgerError("unresolved_ttl_days must be non-negative")
    generated = payload.get("generatedAt") if isinstance(payload, dict) else None
    if as_of is None:
        as_of = str(generated)[:10] if generated else utc_today()
    as_of = normalize_date(as_of, "as_of")
    as_of_date = dt.date.fromisoformat(as_of)
    gaps: dict[tuple[str, str, str, bool], dict[str, Any]] = {}
    total_tokens = 0
    total_unpriced = 0
    records = 0

    def add_gap(date_key: str, raw: str, canonical: str, reason: str, tokens: int, unpriced: int, allowlisted: bool) -> None:
        key = (raw, canonical, reason, allowlisted)
        gap = gaps.get(key)
        if gap is None:
            gap = {
                "model": raw, "canonicalModel": canonical, "reason": reason,
                "allowlisted": allowlisted, "tokens": 0, "unpricedTokens": 0,
                "days": 0, "dates": [], "firstSeen": date_key, "lastSeen": date_key,
                "alertFingerprint": _fingerprint(raw, canonical, reason),
            }
            gaps[key] = gap
        gap["tokens"] += tokens
        gap["unpricedTokens"] += unpriced
        gap["days"] += 1
        gap["dates"].append(date_key)
        gap["lastSeen"] = max(gap["lastSeen"], date_key)

    for day in payload.get("days") or []:
        if not isinstance(day, dict):
            continue
        date_key = normalize_date(day.get("date"), "days[].date")
        for model in day.get("models") or []:
            if not isinstance(model, dict):
                continue
            tokens = _safe_tokens(model.get("tokens"))
            if tokens <= 0:
                continue
            records += 1
            total_tokens += tokens
            raw = str(model.get("name") or model.get("model") or "unknown").strip() or "unknown"
            canonical = catalog.canonical(raw)
            family = str(model.get("family") or "")
            unpriced_parts: list[tuple[int, str, bool]] = []

            unresolved = catalog.unresolved.get(canonical)
            unresolved_fresh = False
            unresolved_due = False
            if unresolved is not None and catalog.resolve(canonical, date_key) is None:
                age = (as_of_date - dt.date.fromisoformat(unresolved["checked_at"])).days
                unresolved_fresh = age <= unresolved_ttl_days
                unresolved_due = not unresolved_fresh

            if family == "Codex":
                gateway_total = _safe_tokens(model.get("gatewayTokens")) if model.get("gatewayTokens") is not None else 0
                external_tokens = min(_safe_tokens(model.get("externalTokens")), gateway_total)
                local_tokens = max(0, tokens - gateway_total)
                account_tokens = max(0, gateway_total - external_tokens)
                if tokens - gateway_total < 0:
                    unpriced_parts.append((tokens, "inconsistent_source_split", False))
                if local_tokens:
                    rate = catalog.resolve(raw, date_key)
                    if rate is None:
                        if unresolved_fresh:
                            unpriced_parts.append((local_tokens, "known_unresolved", True))
                        elif unresolved_due:
                            unpriced_parts.append((local_tokens, "unresolved_recheck_due", False))
                        else:
                            unpriced_parts.append((local_tokens, "missing_rate", False))
                    else:
                        problem = _pinned_rate_problem(rate, model)
                        if problem:
                            unpriced_parts.append((local_tokens, problem, False))
                if account_tokens and model.get("gateway") is None:
                    unpriced_parts.append((account_tokens, "missing_gateway_charge", False))
                if external_tokens and model.get("external") is None:
                    unpriced_parts.append((external_tokens, "missing_external_rate", False))
            elif family == "Claude":
                rate = catalog.resolve(raw, date_key)
                if rate is None:
                    if unresolved_fresh:
                        unpriced_parts.append((tokens, "known_unresolved", True))
                    elif unresolved_due:
                        unpriced_parts.append((tokens, "unresolved_recheck_due", False))
                    elif not _safe_money(model.get("cost")) or model.get("unpriced") is True:
                        unpriced_parts.append((tokens, "missing_rate", False))
                    # Historical Claude rows without component facts keep their recorded
                    # collector-legacy estimate; they are not a newly missing rate.
                else:
                    problem = _pinned_rate_problem(rate, model)
                    if problem and (not _safe_money(model.get("cost")) or model.get("unpriced") is True):
                        unpriced_parts.append((tokens, problem, False))
            elif model.get("requests") is not None:
                # One API residual families: account traffic is metered, external keys are estimated.
                external_tokens = min(_safe_tokens(model.get("externalTokens")), tokens)
                account_tokens = tokens - external_tokens
                if model.get("unpriced") is True and model.get("external") is None and external_tokens == 0:
                    # Legacy rows with no usable split are reported instead of guessed.
                    unpriced_parts.append((tokens, "inconsistent_source_split", False))
                if external_tokens and model.get("external") is None:
                    unpriced_parts.append((external_tokens, "missing_external_rate", False))
                if account_tokens and model.get("gateway") is None and not (model.get("cost") or 0):
                    unpriced_parts.append((account_tokens, "missing_gateway_charge", False))
            # Cursor and local legacy rows keep their recorded dashboard/ledger cost.
            if unpriced_parts:
                unpriced_total = sum(item[0] for item in unpriced_parts)
                # Guard against overlapping classifications.
                if unpriced_total > tokens:
                    unpriced_parts = [(tokens, "inconsistent_source_split", False)]
                    unpriced_total = tokens
                total_unpriced += unpriced_total
                for count, reason, allowlisted in unpriced_parts:
                    add_gap(date_key, raw, canonical, reason, tokens, count, allowlisted)

    gap_list = sorted(gaps.values(), key=lambda gap: (-gap["unpricedTokens"], gap["model"], gap["reason"]))
    alerts = []
    for gap in gap_list:
        gap["dates"] = sorted(set(gap["dates"]))
        if not gap["allowlisted"]:
            alerts.append(gap)
    allowlisted = [gap for gap in gap_list if gap["allowlisted"]]
    priced_tokens = total_tokens - total_unpriced
    return {
        "schema": AUDIT_SCHEMA,
        "catalogVersion": catalog.version,
        "ledgerDigest": catalog.digest,
        "asOf": as_of,
        "unresolvedTtlDays": unresolved_ttl_days,
        "summary": {
            "records": records,
            "tokens": total_tokens,
            "pricedTokens": priced_tokens,
            "unpricedTokens": total_unpriced,
            "knownUnresolvedTokens": sum(gap["unpricedTokens"] for gap in allowlisted),
            "attentionTokens": sum(gap["unpricedTokens"] for gap in alerts),
            "unpricedModels": sorted({gap["model"] for gap in gap_list}),
            "alertModels": sorted({gap["model"] for gap in alerts}),
            "attentionRequired": bool(alerts),
        },
        "gaps": gap_list,
        "alerts": alerts,
    }


def build_baseline(audit: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema": BASELINE_SCHEMA,
        "asOf": audit.get("asOf"),
        "alerts": [
            {key: alert[key] for key in ("alertFingerprint", "model", "canonicalModel", "reason", "tokens", "unpricedTokens")}
            for alert in audit.get("alerts") or []
        ],
    }


def read_baseline(path: Path | str) -> dict[str, Any]:
    file = Path(path)
    if not file.exists():
        return {"schema": BASELINE_SCHEMA, "alerts": []}
    try:
        payload = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PricingLedgerError(f"invalid pricing baseline: {file}: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("schema") != BASELINE_SCHEMA or not isinstance(payload.get("alerts"), list):
        raise PricingLedgerError(f"invalid pricing baseline: {file}")
    return payload


def write_baseline(path: Path | str, baseline: dict[str, Any]) -> None:
    file = Path(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    temp = file.with_name(file.name + f".tmp.{os.getpid()}")
    with temp.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(baseline, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, file)


def compare_with_baseline(audit: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    previous = {alert["alertFingerprint"]: alert for alert in baseline.get("alerts") or [] if isinstance(alert, dict) and alert.get("alertFingerprint")}
    current = {alert["alertFingerprint"]: alert for alert in audit.get("alerts") or []}
    new = [current[key] for key in sorted(set(current) - set(previous))]
    resolved = [previous[key] for key in sorted(set(previous) - set(current))]
    worsened, unchanged = [], []
    for key in sorted(set(current) & set(previous)):
        old, now = previous[key], current[key]
        old_tokens = _safe_tokens(old.get("unpricedTokens"))
        now_tokens = _safe_tokens(now.get("unpricedTokens"))
        old_total = max(1, _safe_tokens(old.get("tokens")))
        now_total = max(1, _safe_tokens(now.get("tokens")))
        if now_tokens > old_tokens or (now_tokens > 0 and now_tokens * old_total > old_tokens * now_total):
            worsened.append({**now, "previousUnpricedTokens": old_tokens})
        else:
            unchanged.append(now)
    return {
        "new": new,
        "worsened": worsened,
        "unchanged": unchanged,
        "resolved": resolved,
        "notify": bool(new or worsened),
    }
