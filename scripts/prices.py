#!/usr/bin/env python3
"""Manage the append-only pricing ledger and audit usage coverage.

Usage:
  python3 scripts/prices.py validate
  python3 scripts/prices.py append|update MODEL --effective-from DATE --rate input=8 --rate output=40 --source-url URL
  python3 scripts/prices.py alias --raw RAW --canonical CANONICAL --reason TEXT
  python3 scripts/prices.py mark-unresolved MODEL --reason TEXT --source-url URL
  python3 scripts/prices.py resolve MODEL --date YYYY-MM-DD
  python3 scripts/prices.py history MODEL
  python3 scripts/prices.py check-usage [data|docs/usage.json] --fail-on-alert
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from ledger.common import DATA_DIR as REPO_DATA_DIR
from ledger.pricing import (
    DEFAULT_DATA_DIR,
    DEFAULT_STATUS,
    DEFAULT_TIER,
    PricingLedgerError,
    append_alias,
    append_rate,
    append_unresolved,
    audit_usage,
    build_baseline,
    compare_with_baseline,
    load_catalog,
    normalize_date,
    parse_rate_arguments,
    read_baseline,
    write_baseline,
)
from ledger.reducer import reduce_ledger


def _print(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("AI_USAGE_PRICING_DIR", str(DEFAULT_DATA_DIR)),
        help="append-only pricing ledger directory",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("validate", help="validate all ledger files and print their content digest")

    for name in ("append", "update"):
        cmd = commands.add_parser(name, help="append a new dated price fact (identical retries are no-ops)")
        cmd.add_argument("model")
        cmd.add_argument("--effective-from", required=True, help="first usage date this price applies to (YYYY-MM-DD)")
        cmd.add_argument("--rate", action="append", required=True, metavar="KEY=PER_MILLION", help="input, output, cache_read, cache_create")
        cmd.add_argument("--source-url", required=True)
        cmd.add_argument("--recorded-at", help="when the fact was recorded; defaults to now (UTC)")
        cmd.add_argument("--status", default=DEFAULT_STATUS)
        cmd.add_argument("--tier", default=DEFAULT_TIER)
        cmd.add_argument("--currency", default="USD")
        cmd.add_argument("--correction", action="store_true", help="append a historical correction; requires --reason")
        cmd.add_argument("--reason", default="")

    alias = commands.add_parser("alias", help="append a verified raw-name to canonical-model mapping")
    alias.add_argument("--raw", required=True)
    alias.add_argument("--canonical", required=True)
    alias.add_argument("--verified-at", help="defaults to today UTC")
    alias.add_argument("--reason", required=True)
    alias.add_argument("--source-url")

    for name in ("mark-unresolved", "unresolved"):
        cmd = commands.add_parser(name, help="record a fresh check that a model still has no official regular price")
        cmd.add_argument("model")
        cmd.add_argument("--reason", required=True)
        cmd.add_argument("--checked-at", help="defaults to today UTC")
        cmd.add_argument("--source-url", required=True)

    resolve = commands.add_parser("resolve", help="resolve a model/alias to the rate active on a date")
    resolve.add_argument("model")
    resolve.add_argument("--date", required=True)
    resolve.add_argument("--status", default=DEFAULT_STATUS)
    resolve.add_argument("--tier", default=DEFAULT_TIER)

    history = commands.add_parser("history", help="show immutable price facts for a model")
    history.add_argument("model")

    check = commands.add_parser("check-usage", help="audit token coverage in data/ or a built usage.json")
    check.add_argument("usage", nargs="?", default=str(REPO_DATA_DIR), help="path to data/ directory or usage.json")
    check.add_argument("--as-of", help="audit date; defaults to ledger generatedAt date")
    check.add_argument("--baseline", help="previous pricing alert baseline JSON")
    check.add_argument("--write-baseline", help="atomically save current alert baseline after the audit")
    check.add_argument("--fail-on-alert", action="store_true", help="exit 2 when any non-allowlisted gap exists")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    pricing_dir = Path(args.data_dir).expanduser()
    try:
        if args.command == "validate":
            catalog = load_catalog(pricing_dir)
            _print({
                "status": "ok",
                "catalogVersion": catalog.version,
                "ledgerDigest": catalog.digest,
                "rateEvents": len(catalog.events),
                "models": len({event["model"] for event in catalog.events}),
                "aliases": len(catalog.aliases),
                "unresolved": catalog.unresolved_models,
            })
            return 0
        if args.command in {"append", "update"}:
            result = append_rate(
                pricing_dir,
                args.model,
                parse_rate_arguments(args.rate),
                effective_from=args.effective_from,
                recorded_at=args.recorded_at,
                source_url=args.source_url,
                status=args.status,
                tier=args.tier,
                currency=args.currency,
                correction=args.correction,
                reason=args.reason,
            )
            _print(result)
            return 0
        if args.command == "alias":
            _print(
                append_alias(
                    pricing_dir,
                    args.raw,
                    args.canonical,
                    verified_at=args.verified_at,
                    reason=args.reason,
                    source_url=args.source_url,
                )
            )
            return 0
        if args.command in {"mark-unresolved", "unresolved"}:
            _print(
                append_unresolved(
                    pricing_dir,
                    args.model,
                    reason=args.reason,
                    checked_at=args.checked_at,
                    source_url=args.source_url,
                )
            )
            return 0
        if args.command == "resolve":
            catalog = load_catalog(pricing_dir)
            event = catalog.resolve(args.model, args.date, status=args.status, tier=args.tier)
            if event is None:
                raise PricingLedgerError(f"no {args.status}/{args.tier} rate for {args.model!r} on {args.date}")
            _print({
                "model": args.model,
                "canonicalModel": catalog.canonical(args.model),
                "date": args.date,
                "rate": event,
                "catalogVersion": catalog.version,
            })
            return 0
        if args.command == "history":
            catalog = load_catalog(pricing_dir)
            canonical = catalog.canonical(args.model)
            events = [event for event in catalog.events if event["model"] == canonical]
            _print({
                "model": args.model,
                "canonicalModel": canonical,
                "alias": catalog.aliases.get(args.model),
                "events": events,
                "catalogVersion": catalog.version,
            })
            return 0
        if args.command == "check-usage":
            target = Path(args.usage).expanduser()
            if target.is_dir():
                _ledger, audit = reduce_ledger(target, pricing_dir)
                if args.as_of:
                    audit["asOf"] = normalize_date(args.as_of, "as_of")
            else:
                catalog = load_catalog(pricing_dir)
                try:
                    payload = json.loads(target.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    raise PricingLedgerError(f"cannot read usage payload: {exc}") from exc
                if not isinstance(payload, dict) or not isinstance(payload.get("days"), list):
                    raise PricingLedgerError("usage payload must be an object with days[]")
                audit = audit_usage(catalog, payload, as_of=args.as_of)
            result: dict[str, object] = dict(audit)
            if args.baseline:
                comparison = compare_with_baseline(audit, read_baseline(args.baseline))
                result["comparison"] = comparison
            if args.write_baseline:
                write_baseline(args.write_baseline, build_baseline(audit))
            _print(result)
            if args.fail_on_alert and audit["summary"]["attentionRequired"]:
                return 2
            return 0
        raise PricingLedgerError(f"unknown command {args.command}")
    except PricingLedgerError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
