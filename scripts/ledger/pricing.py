"""Thin Python adapter for the Lean 4 verified pricing ledger.

All JSONL parsing (including duplicate-key rejection), SHA-256 rule digests,
alias acyclicity checks, effective-date resolution, append planning, usage
auditing, and baseline comparisons execute inside `ledger-core` (Lean 4).
This module provides OS file locking (`flock` + `O_APPEND` + `fsync`) for
atomic appends and exposes the Python API used by `prices.py` and `price_watch.py`.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import math
import os
import tempfile
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable

from .common import PRICING_DATA_DIR, fsync_directory, write_json_atomic
from .core_bin import CoreBinaryError, run_core

DEFAULT_DATA_DIR = PRICING_DATA_DIR
RATES_FILE = "rates.jsonl"
ALIASES_FILE = "aliases.jsonl"
UNRESOLVED_FILE = "unresolved.jsonl"
RATE_KEYS = ("input", "output", "cache_read", "cache_create")
REQUIRED_RATE_KEYS = ("input", "output")
DEFAULT_STATUS = "official-regular"
DEFAULT_TIER = "standard"
DEFAULT_CURRENCY = "USD"
AUDIT_SCHEMA = "pricing-audit.v1"
BASELINE_SCHEMA = "pricing-alert-baseline.v1"


class PricingLedgerError(ValueError):
    """Invalid ledger input or a refused append."""


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _write_raw_line(path: Path, canonical_line: str) -> None:
    """Append one complete canonical JSON line under an exclusive lock and fsync file + dir."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = (canonical_line + "\n").encode("utf-8")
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
    fsync_directory(path.parent)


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


def normalize_date(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise PricingLedgerError(f"{field} must be YYYY-MM-DD")
    text = value.strip()
    if len(text) != 10:
        raise PricingLedgerError(f"{field} must be YYYY-MM-DD")
    try:
        parsed = dt.date.fromisoformat(text)
    except ValueError as exc:
        raise PricingLedgerError(f"{field} must be YYYY-MM-DD") from exc
    if parsed.isoformat() != text:
        raise PricingLedgerError(f"{field} must be YYYY-MM-DD")
    return text


def utc_now_timestamp() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_today() -> str:
    return dt.datetime.now(dt.timezone.utc).date().isoformat()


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


def _normalize_event_rates(event: dict[str, Any]) -> dict[str, Any]:
    out = dict(event)
    if isinstance(out.get("rates"), dict):
        out["rates"] = {k: float(v) for k, v in out["rates"].items()}
    return out


class Catalog:
    """Read-only view of a Lean-validated pricing catalog."""

    def __init__(self, data_dir: Path, dump: dict[str, Any]) -> None:
        self.data_dir = data_dir
        self._version = str(dump["catalogVersion"])
        self.digest = str(dump["ledgerDigest"])
        self.events = [_normalize_event_rates(e) for e in dump.get("events") or []]
        self.alias_events = list(dump.get("aliasEvents") or [])
        self.unresolved_events = list(dump.get("unresolvedEvents") or [])
        self.aliases = dict(dump.get("aliases") or {})
        self.unresolved = dict(dump.get("unresolved") or {})
        self._direct_models = set(dump.get("directModels") or [])
        self._unresolved_models = list(dump.get("unresolvedModels") or [])

    @property
    def version(self) -> str:
        return self._version

    @property
    def direct_models(self) -> set[str]:
        return set(self._direct_models)

    @property
    def unresolved_models(self) -> list[str]:
        return list(self._unresolved_models)

    def canonical(self, name: Any) -> str:
        text = str(name or "").strip()
        return str(self.aliases[text]["canonical"]) if text in self.aliases else text

    def resolve(
        self,
        name: Any,
        on_date: str | None = None,
        *,
        status: str = DEFAULT_STATUS,
        tier: str = DEFAULT_TIER,
        currency: str = DEFAULT_CURRENCY,
    ) -> dict[str, Any] | None:
        """Resolve an effective-dated rate via the Lean 4 `ledger-core` kernel."""
        args = [
            "--pricing-dir",
            str(self.data_dir),
            "--model",
            str(name or ""),
            "--status",
            status,
            "--tier",
            tier,
            "--currency",
            currency,
        ]
        if on_date is not None:
            args.extend(["--date", normalize_date(on_date, "date")])
        try:
            res = run_core("resolve", args)
        except CoreBinaryError as exc:
            msg = str(exc)
            if msg.startswith("no ") and " rate for " in msg:
                return None
            raise PricingLedgerError(msg) from exc
        return _normalize_event_rates(res["rate"])

    def resolve_entry(
        self,
        name: Any,
        on_date: str | None = None,
        *,
        status: str = DEFAULT_STATUS,
        tier: str = DEFAULT_TIER,
        currency: str = DEFAULT_CURRENCY,
    ) -> dict[str, Any] | None:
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


def load_catalog(data_dir: Path | str = DEFAULT_DATA_DIR) -> Catalog:
    directory = Path(data_dir)
    try:
        dump = run_core("catalog-dump", ["--pricing-dir", str(directory)])
    except CoreBinaryError as exc:
        raise PricingLedgerError(str(exc)) from exc
    return Catalog(directory, dump)


def append_rate(
    data_dir: Path | str,
    model: str,
    rates: dict[str, Any],
    *,
    effective_from: str,
    recorded_at: str | None = None,
    source_url: str,
    status: str = DEFAULT_STATUS,
    tier: str = DEFAULT_TIER,
    currency: str = DEFAULT_CURRENCY,
    correction: bool = False,
    reason: str = "",
) -> dict[str, Any]:
    directory = Path(data_dir)
    with _LedgerLock(directory):
        req = {
            "model": model,
            "rates": normalize_rates(rates),
            "effective_from": effective_from,
            "recorded_at": recorded_at or utc_now_timestamp(),
            "source_url": source_url,
            "status": status,
            "tier": tier,
            "currency": currency,
            "correction": bool(correction),
            "reason": reason,
        }
        try:
            plan = run_core("plan-append-rate", ["--pricing-dir", str(directory)], stdin_payload=req)
        except CoreBinaryError as exc:
            raise PricingLedgerError(str(exc)) from exc
        if plan["status"] == "appended":
            _write_raw_line(directory / RATES_FILE, plan["line"])
        return {
            "status": plan["status"],
            "event": _normalize_event_rates(plan["event"]),
            "catalogVersion": plan["catalogVersion"],
        }


def append_alias(
    data_dir: Path | str,
    raw: str,
    canonical: str,
    *,
    verified_at: str | None = None,
    reason: str,
    source_url: str | None = None,
) -> dict[str, Any]:
    directory = Path(data_dir)
    with _LedgerLock(directory):
        req: dict[str, Any] = {
            "raw": raw,
            "canonical": canonical,
            "verified_at": verified_at or utc_today(),
            "reason": reason,
        }
        if source_url is not None:
            req["source_url"] = source_url
        try:
            plan = run_core("plan-append-alias", ["--pricing-dir", str(directory)], stdin_payload=req)
        except CoreBinaryError as exc:
            raise PricingLedgerError(str(exc)) from exc
        if plan["status"] == "appended":
            _write_raw_line(directory / ALIASES_FILE, plan["line"])
        return {
            "status": plan["status"],
            "event": plan["event"],
            "catalogVersion": plan["catalogVersion"],
        }


def append_unresolved(
    data_dir: Path | str,
    model: str,
    *,
    reason: str,
    checked_at: str | None = None,
    source_url: str,
) -> dict[str, Any]:
    directory = Path(data_dir)
    with _LedgerLock(directory):
        req = {
            "model": model,
            "reason": reason,
            "checked_at": checked_at or utc_today(),
            "source_url": source_url,
        }
        try:
            plan = run_core("plan-append-unresolved", ["--pricing-dir", str(directory)], stdin_payload=req)
        except CoreBinaryError as exc:
            raise PricingLedgerError(str(exc)) from exc
        if plan["status"] == "appended":
            _write_raw_line(directory / UNRESOLVED_FILE, plan["line"])
        return {
            "status": plan["status"],
            "event": plan["event"],
            "catalogVersion": plan["catalogVersion"],
        }


def audit_usage(catalog: Catalog, payload: dict[str, Any], *, as_of: str | None = None) -> dict[str, Any]:
    """Audit a usage.json payload against `catalog` via Lean 4 `ledger-core`."""
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as tmp:
        tmp_path = Path(tmp.name)
        json.dump(payload, tmp, ensure_ascii=False, allow_nan=False)
    try:
        args = ["--pricing-dir", str(catalog.data_dir), "--usage-json", str(tmp_path)]
        if as_of is not None:
            args.extend(["--as-of", normalize_date(as_of, "as_of")])
        try:
            return run_core("audit-usage", args)
        except CoreBinaryError as exc:
            raise PricingLedgerError(str(exc)) from exc
    finally:
        tmp_path.unlink(missing_ok=True)


def usage_targets_via_core(catalog: Catalog, payload: dict[str, Any] | None) -> tuple[set[str], dict[str, str]]:
    """Compute unpriced models and earliest usage dates in one Lean 4 call."""
    if not isinstance(payload, dict) or not payload.get("days"):
        return set(), {}
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as tmp:
        tmp_path = Path(tmp.name)
        json.dump(payload, tmp, ensure_ascii=False, allow_nan=False)
    try:
        res = run_core("usage-targets", ["--pricing-dir", str(catalog.data_dir), "--usage-json", str(tmp_path)])
        return set(res.get("unpriced") or []), dict(res.get("earliest") or {})
    except CoreBinaryError as exc:
        raise PricingLedgerError(str(exc)) from exc
    finally:
        tmp_path.unlink(missing_ok=True)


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
    write_json_atomic(Path(path), baseline)


def compare_with_baseline(audit: dict[str, Any], baseline: dict[str, Any]) -> dict[str, Any]:
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as fa:
        audit_path = Path(fa.name)
        json.dump(audit, fa, ensure_ascii=False, allow_nan=False)
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as fb:
        base_path = Path(fb.name)
        json.dump(baseline, fb, ensure_ascii=False, allow_nan=False)
    try:
        return run_core(
            "compare-baseline",
            ["--audit-json", str(audit_path), "--baseline-json", str(base_path)],
        )
    except CoreBinaryError as exc:
        raise PricingLedgerError(str(exc)) from exc
    finally:
        audit_path.unlink(missing_ok=True)
        base_path.unlink(missing_ok=True)
