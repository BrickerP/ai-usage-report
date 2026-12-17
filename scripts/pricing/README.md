# Append-only pricing ledger

Prices are checked-in facts, not scraped at render time. No model or network call is used to load, update or audit them.

## Files

- `data/rates.jsonl`: immutable price facts. Append one line when a previously unpriced model gets an official rate, a regular price changes, or a historical mistake is explicitly corrected.
- `data/aliases.jsonl`: verified raw model/alias name → canonical priced model.
- `data/unresolved.jsonl`: date-stamped rechecks that a model is still officially unpriced. It never prices tokens; it only allowlists the *known* gap. Checks older than 14 days alert again.

Each rate line carries `model`, `rates` (USD per million tokens: `input`, `output`, optional `cache_read`, `cache_create`), `effective_from` (which usage day starts using it), `recorded_at` (UTC time the fact was recorded), `source_url`, `status` and `tier`. `rule_id` is the SHA-256 of the fact.

## Rules

1. **Append only.** `prices.py append MODEL ...` / `update` adds one line. Existing lines are never edited or deleted.
2. **Dates decide.** Resolution canonicalizes the name, then on usage date D chooses the latest `effective_from <= D`; ties use latest `recorded_at`. A future price never reprices past usage.
3. **Normal updates move forward.** The new `effective_from` must be later than the existing latest one and `recorded_at` must increase. Retrying identical rates returns `unchanged` without writing.
4. **Corrections are explicit.** Rewriting an effective date in the past requires `--correction --reason "...";` it still appends a new fact and wins by newer `recorded_at`.
5. **Aliases are immutable and acyclic.** A raw alias cannot point at an alias, a directly priced model cannot be an alias, and a conflicting re-map is rejected.
6. **Unresolved needs fresh evidence.** Marking requires reason, official URL and check date; it is rejected for priced models. Adding a rate later automatically removes it from the unresolved set without deleting its history.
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
python3 scripts/prices.py check-usage public/usage.json [--baseline state.json --write-baseline state.json] [--fail-on-alert]
```

Global `--data-dir DIR` (or `AI_USAGE_PRICING_DIR`) overrides the default `scripts/pricing/data`.

`check-usage` returns 0 for a valid audit even when gaps exist (inspect `summary.attentionRequired`/`comparison.notify`); `--fail-on-alert` returns 2 for any non-allowlisted gap; invalid inputs return 1. `--write-baseline` is atomic and only changes the derived alert state, never the ledger.

## Coverage audit

Every published ledger includes `pricingAudit` from `pricing_ledger.audit_usage`, recomputed every merge:

- Codex tokens split into local Codex (needs a pinned list rate for that usage date), gateway account (needs metered `gateway`), external-key (needs `external` estimate). Gateway coverage cannot mask unpriced local tokens.
- Claude tokens need the pinned rate or retain a nonzero recorded collector-legacy estimate when historical components are unavailable.
- One API residual families check metered gateway / estimated external portions separately; Cursor keeps dashboard charges.
- A rate missing a used token component yields `missing_rate_component`; incomplete component facts yield `token_components_incomplete`.
- Known unresolved gaps are allowlisted only while `checked_at` is within TTL; otherwise `unresolved_recheck_due`. Unknown models are `missing_rate`.

Output includes `summary` (priced/unpriced/known-unresolved/attention tokens, models, attentionRequired), `gaps` (model, canonical, reason, first/last date, days, token counts, fingerprint), and `alerts` (non-allowlisted gaps). The test suite audits the published ledger; a new unregistered unpriced model or stale unresolved check fails CI. Baseline comparison labels alerts `new`, `worsened`, `unchanged`, `resolved` and sets `notify` for new or worsened gaps.

## Scope

Implemented: append/update/alias/unresolved CLI, date-effective pricing integrated into `usage_pipeline.py`, migrated current rates, automatic audit in every published ledger, local tests.

Not implemented yet: daily fetching/parsing official pricing pages, automatic proposal creation, and email/IM issue delivery. Those can call the same validated `append`/alias/mark-unresolved entry points and are a separate deterministic script, not an Agent.
