# Append-only pricing ledger

Prices are checked-in facts validated, resolved, and audited by the Lean 4 verified core (`lean/LedgerCore/Pricing.lean` → `ledger-core`), not scraped at render time. No model or network call is used to load, update or audit them.

## Files

- `data/rates.jsonl`: immutable price facts. Append one line when a previously unpriced model gets an official rate, a regular price changes, or a historical mistake is explicitly corrected.
- `data/aliases.jsonl`: verified raw model/alias name → canonical priced model.
- `data/unresolved.jsonl`: date-stamped record that a model is officially unpriced. It never prices tokens; it only allowlists the *known* gap. It has no expiry timer: it stays allowlisted until an official rate is appended, at which point it stops being unresolved automatically (history is retained).
- `data/gateway_aliases.json`: OpenCode model IDs whose One API log name differs.

Each rate line carries `model`, `rates` (USD per million tokens: `input`, `output`, optional `cache_read`, `cache_create`), `effective_from` (which usage day starts using it), `recorded_at` (UTC time the fact was recorded), `source_url`, `status` and `tier`. `rule_id` is the SHA-256 of the fact.

## Rules

1. **Append only.** `prices.py append MODEL ...` / `update` adds one line. Existing lines are never edited or deleted.
2. **Dates decide.** Resolution canonicalizes the name, then on usage date D chooses the latest `effective_from <= D`; ties use latest `recorded_at`. A future price never reprices past usage.
3. **Normal updates move forward.** The new `effective_from` must be later than the existing latest one and `recorded_at` must increase. Retrying identical rates returns `unchanged` without writing.
4. **Corrections are explicit.** Rewriting an effective date in the past requires `--correction --reason "..."`; it still appends a new fact and wins by newer `recorded_at`.
5. **Aliases are immutable and acyclic.** A raw alias cannot point at an alias, a directly priced model cannot be an alias, and a conflicting re-map is rejected.
6. **Unresolved is explicit, not expiring.** Marking requires reason, official URL and date; it is rejected for priced models. Adding a rate later automatically removes it from the active unresolved set without deleting its history. No periodic re-confirmation is required.
7. **Fail closed.** Duplicate JSON keys, corrupt lines, decreasing record times, non-monotonic regular rates, invalid dates/rates/URLs, missing reasons and conflicting alias/unresolved records raise an error (CLI exit 1).

Writes lock the ledger directory with `flock`, append with `O_APPEND`, and fsync both file and directory.

## Commands

```bash
python3 scripts/prices.py validate
python3 scripts/prices.py append gpt-6.3-astra --effective-from 2027-01-08 \
  --rate input=10 --rate output=50 --rate cache_read=0.5 --rate cache_create=12.5 \
  --source-url https://developers.openai.com/api/docs/pricing
python3 scripts/prices.py alias --raw raw-name --canonical gpt-6.1-sol --reason "gateway response says gpt-6.1-sol"
python3 scripts/prices.py mark-unresolved some-model --reason "research preview, no API rate" --source-url https://developers.openai.com/codex/pricing
python3 scripts/prices.py resolve gpt-6.3-astra --date 2026-12-15
python3 scripts/prices.py history gpt-6.3-astra
python3 scripts/prices.py check-usage data [--baseline state.json --write-baseline state.json] [--fail-on-alert]
```

Global `--data-dir DIR` (or `AI_USAGE_PRICING_DIR`) overrides the default `scripts/pricing/data`.

`check-usage` accepts either the `data/` source directory (reduced directly via `scripts/ledger/reducer.py`) or a built `usage.json` file. It returns 0 for a valid audit even when gaps exist; `--fail-on-alert` returns 2 for any non-allowlisted gap; invalid inputs return 1.

## Daily official-price watcher

`python3 scripts/price_watch.py` fetches the official OpenAI, Anthropic, and Google AI Studio Markdown pricing pages with plain HTTP, parses the Standard text-token columns with fixed rules, compares them against today's effective rates and any unpriced models in `data/`, and with `--apply` appends dated facts for clear new prices or ordinary price changes.

- `--publish` commits only `rates.jsonl` and pushes from `main`.
- `scripts/install-launchd.sh --price-watch --repo <publisher-clone>` installs the daily launchd job pointing at the dedicated publisher clone (logs under `~/Library/Logs/ai-usage-report/`).
