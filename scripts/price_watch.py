#!/usr/bin/env python3
"""Deterministic watcher for official standard API list prices.

No LLM, no browser, no Agent: fetch the official Markdown pricing pages, parse
their fixed tables, compare with the append-only ledger's rate effective today,
and -- only with --apply -- append dated facts for clear standard-rate changes.
Unknown layouts, missing components, ambiguous duplicates or future-dated
schedules are reported and never guessed. Optional --publish commits/pushes
only the appended ledger files.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from ledger.common import DATA_DIR as REPO_DATA_DIR
from ledger.common import REPO_ROOT
from ledger.pricing import (
    DEFAULT_DATA_DIR,
    RATE_KEYS,
    RATES_FILE,
    PricingLedgerError,
    append_rate,
    canonical_json,
    load_catalog,
    normalize_rates,
    utc_now_timestamp,
    utc_today,
)
from ledger.reducer import reduce_ledger

OPENAI_URL = "https://developers.openai.com/api/docs/pricing.md"
ANTHROPIC_URL = "https://platform.claude.com/docs/en/about-claude/pricing.md"
GOOGLE_URL = "https://aistudio.google.com/docs/pricing.md.txt"
SOURCES = {"openai": OPENAI_URL, "anthropic": ANTHROPIC_URL, "google": GOOGLE_URL}


def fetch_text(url: str, timeout: float = 30.0) -> str:
    # macOS curl handles the system proxy/TLS setup reliably from launchd; urllib
    # may get its connection closed by the docs CDN in this environment.
    completed = subprocess.run(
        ["/usr/bin/curl", "-L", "--fail", "--silent", "--show-error", "--max-time", str(timeout), url],
        capture_output=True,
        timeout=timeout + 5,
    )
    if completed.returncode != 0:
        error = completed.stderr.decode("utf-8", "replace").strip()
        raise PricingLedgerError(f"failed to fetch {url}: {error[:300]}")
    return completed.stdout.decode("utf-8", "replace")


def _cells(line: str) -> list[str]:
    text = line.strip()
    if not text.startswith("|"):
        return []
    return [part.strip() for part in text.strip("|").split("|")]


def _parse_usd(cell: str) -> float | None:
    text = re.sub(r"<[^>]+>", "", cell).strip()
    match = re.search(r"\$\s*([0-9]+(?:\.[0-9]+)?)", text)
    if not match:
        return None
    value = float(match.group(1))
    if value < 0 or value != value:
        return None
    return value


def parse_openai(text: str) -> dict[str, dict[str, Any]]:
    """Extract Standard / short-context text-token columns keyed by model ID."""
    lines = text.splitlines()
    heading = ""
    parsed: dict[str, dict[str, Any]] = {}
    index = 0
    while index < len(lines):
        stripped = lines[index].strip()
        if stripped.startswith("### "):
            heading = stripped[4:].strip()
            index += 1
            continue
        if heading != "Standard pricing data" or not stripped.startswith("| Model |"):
            index += 1
            continue
        headers = _cells(stripped)
        index += 1
        if index < len(lines) and re.match(r"^\|\s*-+", lines[index].strip()):
            index += 1
        short_mode = "Short context input" in headers
        simple_mode = headers[:4] == ["Model", "Input", "Output", "Cached input"]
        if not (short_mode or simple_mode):
            continue
        column = {name: position for position, name in enumerate(headers)}
        while index < len(lines) and lines[index].strip().startswith("|"):
            cells = _cells(lines[index])
            index += 1
            if not cells or cells[0].startswith("---"):
                continue
            raw_model = re.sub(r"\s*\([^)]*\)\s*$", "", re.sub(r"<[^>]+>", "", cells[0])).strip()
            if not raw_model or len(cells) < len(headers):
                continue
            rates: dict[str, float] = {}
            if short_mode:
                mapping = {
                    "input": "Short context input",
                    "output": "Short context output",
                    "cache_read": "Short context cached input",
                    "cache_create": "Short context 30m write",
                }
            else:
                mapping = {"input": "Input", "output": "Output", "cache_read": "Cached input"}
            for key, name in mapping.items():
                value = _parse_usd(cells[column[name]])
                if value is not None:
                    rates[key] = value
            if "input" in rates and "output" in rates:
                parsed[raw_model] = {
                    "provider": "openai",
                    "raw_model": raw_model,
                    "rates_per_million": rates,
                    "basis": "standard-short-context" if short_mode else "standard-text",
                    "source_url": OPENAI_URL,
                }
        continue
    if not parsed:
        raise PricingLedgerError("OpenAI pricing markdown: no Standard pricing table parsed")
    return parsed


def _model_slug(display: str) -> str:
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", display)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"\s*\([^)]*\)\s*$", "", text).strip().lower()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def parse_anthropic(text: str) -> dict[str, dict[str, Any]]:
    """Extract the first-party Model pricing table (short-context 5m cache write)."""
    lines = text.splitlines()
    parsed: dict[str, dict[str, Any]] = {}
    in_section = False
    index = 0
    while index < len(lines):
        stripped = lines[index].strip()
        if stripped == "## Model pricing":
            in_section = True
            index += 1
            continue
        if in_section and stripped.startswith("## "):
            break
        if not in_section or not stripped.startswith("| Model | Base input tokens"):
            index += 1
            continue
        headers = _cells(stripped)
        column = {name: position for position, name in enumerate(headers)}
        index += 1
        if index < len(lines) and re.match(r"^\|\s*:?-+", lines[index].strip()):
            index += 1
        while index < len(lines) and lines[index].strip().startswith("|"):
            cells = _cells(lines[index])
            index += 1
            if not cells or len(cells) < len(headers):
                continue
            display = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", cells[0])
            if any(part in display.lower() for part in ("over 100,000", "retired")):
                continue
            raw_model = _model_slug(display)
            if not raw_model:
                continue
            rates = {}
            for key, name in (
                ("input", "Base input tokens"),
                ("cache_create", "5m cache writes"),
                ("cache_read", "Cache hits and refreshes"),
                ("output", "Output tokens"),
            ):
                value = _parse_usd(cells[column[name]])
                if value is not None:
                    rates[key] = value
            if "input" in rates and "output" in rates:
                parsed.setdefault(
                    raw_model,
                    {
                        "provider": "anthropic",
                        "raw_model": raw_model,
                        "rates_per_million": rates,
                        "basis": "standard-first-party-short-context-5m-cache",
                        "source_url": ANTHROPIC_URL,
                    },
                )
        break
    if not parsed:
        raise PricingLedgerError("Anthropic pricing markdown: Model pricing table not parsed")
    return parsed


_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")
_THROUGH_DATE_RE = re.compile(r"\bthrough\s+([A-Z][a-z]+\s+\d{1,2},\s+\d{4})\b")
_STARTING_DATE_RE = re.compile(r"\b(?:starting|from)\s+([A-Z][a-z]+\s+\d{1,2},\s+\d{4})\b")
_NON_TEXT_MODALITY_RE = re.compile(r"\((?:audio|images?|video)\)", re.IGNORECASE)
_AUX_PRICE_TERMS = (
    "storage price",
    "per hour",
    "per image",
    "per 1k",
    "per 2k",
    "per 4k",
    "per 8k",
    "per 10s",
    "equivalent to",
    "per min",
    "per second",
    "per frame",
)


def _strip_html(raw: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", raw, flags=re.IGNORECASE)
    text = _HTML_TAG_RE.sub("", text)
    return html.unescape(text)


def _parse_month_day_year(text: str) -> dt.date | None:
    try:
        return dt.datetime.strptime(text.strip(), "%B %d, %Y").date()
    except ValueError:
        return None


def _parse_google_usd_cell(cell_html: str, target_date: dt.date) -> float | None:
    cleaned = _strip_html(cell_html)
    raw_lines = [line.strip() for line in re.split(r"(?:\r?\n|\\{2,})", cleaned) if line.strip()]
    candidates: list[str] = []
    for line in raw_lines:
        lower = line.lower()
        if "$" not in line:
            continue
        if any(term in lower for term in _AUX_PRICE_TERMS):
            continue
        if _NON_TEXT_MODALITY_RE.search(lower) and "text" not in lower:
            continue
        candidates.append(line)
    if not candidates:
        return None

    # Prefer short-context tier (prompts <= 200k) when prompt-length tiers exist.
    short_tier = [line for line in candidates if "<=" in line or "≤" in line]
    if short_tier:
        candidates = short_tier
    else:
        non_long = [line for line in candidates if not re.search(r"(?:prompts?\s*)?>\s*\d", line, re.IGNORECASE)]
        if non_long:
            candidates = non_long

    scheduled_starting: list[tuple[dt.date, float]] = []
    scheduled_through: list[tuple[dt.date, float]] = []
    has_schedule = False
    for line in candidates:
        value = _parse_usd(line)
        if value is None:
            continue
        m_start = _STARTING_DATE_RE.search(line)
        m_through = _THROUGH_DATE_RE.search(line)
        if m_start or m_through:
            has_schedule = True
            if m_start:
                start_d = _parse_month_day_year(m_start.group(1))
                if start_d and target_date >= start_d:
                    scheduled_starting.append((start_d, value))
            if m_through:
                end_d = _parse_month_day_year(m_through.group(1))
                if end_d and target_date <= end_d:
                    scheduled_through.append((end_d, value))

    if has_schedule:
        if scheduled_starting:
            return max(scheduled_starting, key=lambda pair: pair[0])[1]
        if scheduled_through:
            return min(scheduled_through, key=lambda pair: pair[0])[1]
        return None

    for line in candidates:
        value = _parse_usd(line)
        if value is not None:
            return value
    return None


def parse_google(text: str, *, as_of: str | None = None) -> dict[str, dict[str, Any]]:
    """Extract Standard Paid Tier short-context text-token rates from Google AI Studio pricing markdown."""
    target_date = dt.date.fromisoformat(as_of) if as_of else dt.date.fromisoformat(utc_today())
    parsed: dict[str, dict[str, Any]] = {}
    for section in re.split(r"(?m)^(?=## )", text):
        lines = section.splitlines()
        if not lines:
            continue
        heading = re.match(r"^##\s+.*?\s*\{#([a-z0-9._-]+)\}\s*$", lines[0].strip())
        if not heading:
            continue
        slug = heading.group(1).strip().lower()
        backtick = re.search(r"\*\[`([a-z0-9._-]+)`\]", "\n".join(lines[:8]))
        raw_model = backtick.group(1).strip().lower() if backtick else slug

        std_match = re.search(r"(?m)^Standard\s*$", section)
        if not std_match:
            continue
        after_std = section[std_match.end() :]
        tier_end = re.search(r"(?m)^(?:Batch|Flex|Priority)\s*$", after_std)
        std_block = after_std[: tier_end.start()] if tier_end else after_std
        table_match = re.search(r"<table\b[^>]*>(.*?)</table>", std_block, re.DOTALL | re.IGNORECASE)
        if not table_match:
            continue

        row_htmls = re.findall(r"<tr\b[^>]*>(.*?)</tr>", table_match.group(1), re.DOTALL | re.IGNORECASE)
        paid_col: int | None = None
        rates: dict[str, float] = {}
        for row_html in row_htmls:
            cells = re.findall(r"<t[hd]\b[^>]*>(.*?)</t[hd]>", row_html, re.DOTALL | re.IGNORECASE)
            if not cells:
                continue
            if paid_col is None:
                headers = [re.sub(r"\s+", " ", _strip_html(cell)).strip().lower() for cell in cells]
                for idx, header in enumerate(headers):
                    if "paid tier" in header and ("per 1m tokens" in header or "usd" in header):
                        paid_col = idx
                        break
                continue
            if len(cells) <= paid_col:
                continue
            feat = re.sub(r"\s+", " ", _strip_html(cells[0])).strip().lower()
            rate_key: str | None = None
            if feat.startswith("input price"):
                rate_key = "input"
            elif feat.startswith("output price"):
                rate_key = "output"
            elif feat.startswith("context caching price") or feat.startswith("cache read"):
                rate_key = "cache_read"
            elif "cache write" in feat or "cache creation" in feat:
                rate_key = "cache_create"
            if rate_key is None or rate_key in rates:
                continue
            value = _parse_google_usd_cell(cells[paid_col], target_date)
            if value is not None:
                rates[rate_key] = value

        if "input" in rates and "output" in rates:
            parsed[raw_model] = {
                "provider": "google",
                "raw_model": raw_model,
                "rates_per_million": rates,
                "basis": "standard-paid-tier-short-context",
                "source_url": GOOGLE_URL,
            }
    if not parsed:
        raise PricingLedgerError("Google pricing markdown: no Standard pricing table parsed")
    return parsed


def parse_official(pages: dict[str, str], *, as_of: str | None = None) -> dict[str, dict[str, Any]]:
    parsed: dict[str, dict[str, Any]] = {}
    parsers: tuple[tuple[str, Any], ...] = (
        ("openai", lambda text: parse_openai(text)),
        ("anthropic", lambda text: parse_anthropic(text)),
        ("google", lambda text: parse_google(text, as_of=as_of)),
    )
    for provider, parser in parsers:
        if provider not in pages:
            continue
        for raw, observation in parser(pages[provider]).items():
            if raw in parsed and parsed[raw]["provider"] != provider:
                parsed[raw] = {**parsed[raw], "ambiguous": True}
            else:
                parsed[raw] = observation
    return parsed


def usage_targets(catalog: Any, usage: dict[str, Any] | None) -> tuple[set[str], dict[str, str]]:
    """Unpriced token-bearing models in the ledger plus their first usage date."""
    earliest: dict[str, str] = {}
    unpriced: set[str] = set()
    if not isinstance(usage, dict):
        return unpriced, earliest
    for day in usage.get("days") or []:
        if not isinstance(day, dict):
            continue
        date_key = day.get("date")
        for model in day.get("models") or []:
            if not isinstance(model, dict) or not isinstance(model.get("tokens"), (int, float)) or model.get("tokens", 0) <= 0:
                continue
            raw = str(model.get("name") or model.get("model") or "").strip()
            if not raw:
                continue
            canonical = catalog.canonical(raw)
            earliest[canonical] = min(earliest.get(canonical, str(date_key)), str(date_key))
            if catalog.resolve(raw, str(date_key)) is None:
                unpriced.add(canonical)
    return unpriced, earliest


def plan_updates(
    catalog: Any,
    observations: dict[str, dict[str, Any]],
    usage: dict[str, Any] | None,
    as_of: str,
) -> dict[str, Any]:
    direct = set(catalog.direct_models)
    unpriced, earliest = usage_targets(catalog, usage)
    watched = direct | unpriced
    grouped: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    ignored: list[str] = []
    for raw, observation in observations.items():
        if observation.get("ambiguous"):
            continue
        canonical = catalog.canonical(raw)
        if canonical not in watched and raw not in watched:
            ignored.append(raw)
            continue
        target = canonical if canonical in watched else raw
        grouped.setdefault(target, []).append((raw, observation))
    changes: list[dict[str, Any]] = []
    unchanged: list[str] = []
    attention: list[dict[str, Any]] = []
    for target in sorted(grouped):
        entries = grouped[target]
        signatures = {canonical_json(entry["rates_per_million"]) for _, entry in entries}
        if len(signatures) > 1:
            attention.append({"model": target, "reason": "ambiguous_official_rows", "rows": [raw for raw, _ in entries]})
            continue
        raw, observation = entries[0]
        observed = {key: float(value) for key, value in observation["rates_per_million"].items() if key in RATE_KEYS}
        event = catalog.resolve(target, as_of)
        if event is None and target in unpriced:
            effective_from = min(as_of, earliest.get(target, as_of))
            status_action = "add"
        elif event is not None:
            effective_from = as_of
            status_action = "update"
        else:
            attention.append({"model": target, "reason": "observed_but_not_direct_or_used", "raw_model": raw})
            continue
        future = [item for item in catalog.events if item["model"] == target and item["effective_from"] > as_of]
        current_rates = dict(event["rates"]) if event is not None else {}
        differences = {}
        for key, value in observed.items():
            old = current_rates.get(key)
            if old is None or abs(old - value) > 1e-9 * max(1.0, abs(old), abs(value)):
                differences[key] = {"old": old, "new": value}
        if not differences and event is not None:
            unchanged.append(target)
            continue
        if not differences and event is None:
            differences = {"*": {"old": None, "new": "no_rate"}}
        candidate = dict(current_rates)
        candidate.update(observed)
        try:
            normalized = normalize_rates(candidate)
        except PricingLedgerError as exc:
            attention.append({"model": target, "reason": "incomplete_official_rate", "detail": str(exc), "observed": observed})
            continue
        if future and status_action == "update":
            if any(item["rates"] == normalized for item in future):
                unchanged.append(target)
                continue
            attention.append({"model": target, "reason": "future_rate_already_scheduled", "future_from": future[0]["effective_from"]})
            continue
        changes.append({
            "model": target,
            "raw_model": raw,
            "action": status_action,
            "effective_from": effective_from,
            "recorded_at": utc_now_timestamp(),
            "previous_effective_from": event["effective_from"] if event else None,
            "differences": differences,
            "rates_per_million": normalized,
            "source_url": observation["source_url"],
            "basis": observation["basis"],
        })
    return {
        "changes": changes,
        "unchanged": unchanged,
        "attention": attention,
        "unlistedPricedModels": sorted(direct - grouped.keys()),
        "ignoredOfficialModels": sorted(ignored),
    }


def _git(repo: Path, *args: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.update({"GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "/usr/bin/false", "GCM_INTERACTIVE": "Never"})
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=timeout, env=env)


def publish_changes(repo: Path, data_dir: Path, as_of: str) -> dict[str, Any]:
    rel = os.path.relpath(data_dir / RATES_FILE, repo)
    status = _git(repo, "status", "--porcelain", "--", rel)
    if status.returncode != 0:
        raise PricingLedgerError(f"git status failed: {status.stderr.strip()}")
    if not status.stdout.strip():
        return {"committed": False, "reason": "no ledger diff"}
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    if branch != "main":
        raise PricingLedgerError(f"price watcher refuses to publish from branch {branch!r}; expected main")
    _git(repo, "add", "--", rel)
    commit = _git(
        repo,
        "commit",
        "-m",
        f"Update official model prices {as_of}",
        "-m",
        "Appended by scripts/price_watch.py from official standard pricing pages; prior rate facts remain unchanged.",
    )
    if commit.returncode != 0:
        raise PricingLedgerError(f"price watcher commit failed: {commit.stderr.strip() or commit.stdout.strip()}")
    last_error = ""
    for attempt in range(1, 4):
        pull = _git(repo, "pull", "--rebase", "origin", "main", timeout=120)
        if pull.returncode == 0:
            push = _git(repo, "push", "origin", "HEAD:main", timeout=120)
            if push.returncode == 0:
                return {
                    "committed": True,
                    "pushed": True,
                    "commit": _git(repo, "rev-parse", "--short", "HEAD").stdout.strip(),
                    "attempt": attempt,
                }
            last_error = push.stderr.strip() or push.stdout.strip()
        else:
            last_error = pull.stderr.strip() or pull.stdout.strip()
            _git(repo, "rebase", "--abort")
        if attempt < 3:
            time.sleep(2 * attempt)
    raise PricingLedgerError(f"price watcher committed locally but publish failed: {last_error[:400]}")


def _load_usage_for_watch(usage_arg: str | None, repo_root: Path, pricing_dir: Path) -> dict[str, Any] | None:
    if usage_arg:
        target = Path(usage_arg).expanduser()
        if target.is_dir():
            public_ledger, _audit = reduce_ledger(target, pricing_dir)
            return public_ledger
        if target.is_file():
            try:
                return json.loads(target.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise PricingLedgerError(f"cannot read usage for unpriced targets: {exc}") from exc
        return None
    default_source = repo_root / "data"
    if default_source.is_dir():
        public_ledger, _audit = reduce_ledger(default_source, pricing_dir)
        return public_ledger
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", default=os.environ.get("AI_USAGE_PRICING_DIR", str(DEFAULT_DATA_DIR)))
    parser.add_argument("--usage", default=None, help="optional path to data/ directory or built usage.json (defaults to <repo-root>/data)")
    parser.add_argument("--as-of", help="effective date for detected changes; defaults to today UTC")
    parser.add_argument("--apply", action="store_true", help="append clear additions/updates (default is report only)")
    parser.add_argument("--publish", action="store_true", help="with --apply, commit and push only rates.jsonl from main")
    parser.add_argument("--repo-root", default=str(REPO_ROOT))
    parser.add_argument("--fixture-dir", help="read openai.md / anthropic.md / google.md from a directory instead of fetching (tests/offline diagnostics)")
    args = parser.parse_args(argv)
    try:
        as_of = dt.date.fromisoformat(args.as_of).isoformat() if args.as_of else utc_today()
        repo_root = Path(args.repo_root).expanduser()
        pricing_dir = Path(args.data_dir).expanduser()
        pages: dict[str, str] = {}
        for provider, url in SOURCES.items():
            if args.fixture_dir:
                pages[provider] = (Path(args.fixture_dir) / f"{provider}.md").read_text(encoding="utf-8")
            else:
                pages[provider] = fetch_text(url)
        observations = parse_official(pages, as_of=as_of)
        catalog = load_catalog(pricing_dir)
        usage = _load_usage_for_watch(args.usage, repo_root, pricing_dir)
        plan = plan_updates(catalog, observations, usage, as_of)
        applied: list[dict[str, Any]] = []
        if args.apply:
            for change in plan["changes"]:
                result = append_rate(
                    pricing_dir,
                    change["model"],
                    change["rates_per_million"],
                    effective_from=change["effective_from"],
                    recorded_at=change["recorded_at"],
                    source_url=change["source_url"],
                    reason=f"automatic official price watcher ({change['basis']})",
                )
                applied.append({
                    "model": change["model"],
                    "status": result["status"],
                    "effective_from": change["effective_from"],
                    "differences": change["differences"],
                    "rule_id": result["event"]["rule_id"],
                })
        updated = bool(applied and any(item["status"] == "appended" for item in applied))
        publication = None
        if updated and args.publish:
            publication = publish_changes(repo_root, pricing_dir, as_of)
        report = {
            "schema": "price-watch.v1",
            "checkedAt": utc_now_timestamp(),
            "asOf": as_of,
            "mode": "apply" if args.apply else "dry-run",
            "status": "updated" if updated else ("attention" if plan["attention"] else "unchanged"),
            "sources": {provider: url for provider, url in SOURCES.items()},
            "catalogVersion": catalog.version,
            "changes": plan["changes"],
            "applied": applied,
            "unchanged": plan["unchanged"],
            "attention": plan["attention"],
            "unlistedPricedModels": plan["unlistedPricedModels"],
            "ignoredOfficialModels": plan["ignoredOfficialModels"],
            "publication": publication,
        }
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    except (PricingLedgerError, OSError, ValueError, KeyError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
