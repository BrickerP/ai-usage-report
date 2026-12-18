# The Compute Ledger

<a href="https://brickerp.github.io/ai-usage-report/">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./public/ai-usage-card-dark.svg">
    <img alt="BrickerP AI Usage Chronicle with recorded token history and a weekly skyline" src="./public/ai-usage-card-light.svg" width="560">
  </picture>
</a>

[Open the yearbook](https://brickerp.github.io/ai-usage-report/) to explore
daily tokens and estimated cost by tool, family and model. The initial view
covers 90 days. All opens a monthly chart. Choose a bucket to inspect its dates,
or open the sortable breakdown and select a model.

The site reads `usage.json` on demand. Export an interactive HTML copy with the
complete snapshot and current view, or download only the filtered daily records
as CSV. See [DESIGN.md](DESIGN.md) for the ledger fields and interaction contract.

## Collect and publish

Each publisher needs a stable machine ID, its local session records, and a signed-in
Chrome profile for One API. Use a dedicated checkout of the main branch.

```bash
export AI_USAGE_MACHINE_ID=mac-home
export AI_USAGE_TIMEZONE=Asia/Shanghai
npm run collect
```

`npm run collect` updates the local fragment and the merged ledger. To collect
and publish in one operation, run `npm run publish:pages`. The publisher uses
Python and Node.js with their standard libraries. GitHub Actions installs the
locked Playwright dependency and generates the Pages artifact. The build
step is `npm run build`. To inspect a downloaded artifact, serve its directory
over HTTP. A downloaded HTML archive opens directly from disk.

## GitHub Profile card

The build emits fixed light and dark SVG files instead of running a dynamic card service. A GitHub Profile README can link the card to the full Chronicle:

```html
<a href="https://brickerp.github.io/ai-usage-report/">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://brickerp.github.io/ai-usage-report/ai-usage-card-dark.svg">
    <img alt="BrickerP AI Usage Chronicle with recorded token history and a weekly skyline" src="https://brickerp.github.io/ai-usage-report/ai-usage-card-light.svg" width="560">
  </picture>
</a>
```

The cards intentionally show only the dynamically computed recorded-token total, date span, cache disclosure, and a weekly stacked Skyline. Spend, models, machines, rankings, and runtime theme endpoints stay on the full page or out of the public card.

## Multiple Macs

1. Each Mac writes its Codex and external-key observations to
   `public/machines/<id>.json` before any network operations. Reconciliation keeps
   older finalized rows and higher prior values when a scan is incomplete.
2. The publisher pulls the latest remote data, then fetches a complete 31-day
   One API snapshot. It prices external-key calls in the same window and preserves
   older gateway observations.
3. Cursor refreshes from the earliest of the mutable boundary, the last verified
   date and yesterday. Initial collection and pricing upgrades request full history.
4. The collector writes `public/usage.json`. The publisher refreshes both README
   cards, commits the data and pushes. If a second Mac published first, it pulls,
   reconciles the latest window and regenerates the cards.
5. GitHub Actions verifies the collector and the browser UI before deploying
   main to Pages. A pull request produces a downloadable preview. Its build
   identity is in `build.json`. The `docs/` directory exists only as build output.

`sources` records the last attempt, last success, coverage end, lag and error
for each source independently of `generatedAt`. Failed requests preserve
known usage. Inspect Data coverage for the dates behind a comparison.

### Merge rules

| Tool | Rule |
|------|------|
| Codex | Per-machine durable fragment; dates before `mutable_from` are frozen, the open window is re-collected from `~/.codex` rollout JSONL; report = SUM across `machines/*.json` **plus the One API gateway's Codex model family** (additive append, no dedup). A fragment marked `retired` remains in historical totals but is excluded from active freshness and hostname checks |
| Claude Code | Account-level; rebuilt from the One API gateway's Claude model family (plus external-key rows). The payload keeps that family's daily series, so the One API window replaces only its own days and older gateway days keep their model tokens; days before the gateway series stay frozen; do not SUM across Macs |
| Cursor | Account-level; dates before `cursorMutableFrom` are frozen, the open window is refreshed; do not SUM across Macs |
| One API | Account-level residual gateway series; collect after pull, keep the GPT/Codex model family in a dedicated `codex` series and the Claude family in the `claude` series, replace only a complete 31-day statistics window, and keep prior history on authentication failure or an incomplete response. Local Comate history is retained here only for dates without gateway coverage |
| External One API keys | Slot 1 belongs to the account in Chrome. Each additional slot must belong to a different account from slot 1. Each Mac meters those calls locally (`oneapi_key2` in its fragment); the merge SUMs every Mac's rows for the One API window and adds them to the same model families, with quota estimated from this account's own quota per token for that model |

The non-overlap rule assumes Cursor reports its own cloud usage and
`use_openai_key=false`. This is the currently verified account configuration.
If Cursor is later pointed at a custom OpenAI-compatible gateway, revalidate the
boundary before combining Cursor and One API totals.

Use `--force-reseed` only to deliberately replace the chosen Mac’s fragment.

## Flags

`publish.sh`:

- `--skip-collect` — regenerate the cards from the existing ledger
- `--skip-push` — refresh data and cards without pushing
- `--backfill-codex-cache` — one-time migration for this Mac's frozen Codex cache-read breakdown

Collector (`npm run collect` / Python):

- `--machine-id` / `AI_USAGE_MACHINE_ID`
- `--machines-dir` (default `public/machines`)
- `--no-merge` — write this Mac’s fragment only
- `--merge-only` — re-merge existing fragments + Cursor API (used after push conflict)
- `--collect-local-only` — atomically capture this Mac before any GitHub work. Detailed local session indexes are available separately through `scripts/local_ai_usage_records.py`.
- `--cursor-full-history` — query the full Cursor event history for reconciliation, retaining the usual protections for frozen days
- `--today` — print today’s table
- `--out <path.html>` — write a self-contained copy of the same ledger UI
- `--png <path.png>` — capture the report supplied to `--out`
- `--backfill-codex-cache` — derive frozen cache read as `total - input - output`
- `--dry-run` — validate that migration without writing files

### One-time Codex cache backfill

Older fragments stored Codex totals correctly but wrote `codex_cache_read=0` because
the collector used the legacy `cachedInputTokens` field instead of ccusage's current
`cacheReadTokens`. The migration reconstructs the cache value from the same frozen
snapshot (`codex_tokens - codex_input - codex_output`). It changes no totals, costs,
dates, or Claude/Cursor fields and does not read mutable historical session logs.

Run it once on each Mac with that Mac's existing unique machine id. Publish Macs
strictly one at a time: do not start Mac B until Mac A reports a successful push.
The publish command also has a generated-file-only reconciliation path if two Macs
race accidentally; it preserves each machine fragment and rebuilds the shared aggregate.

```bash
export AI_USAGE_MACHINE_ID=mac-home
export AI_USAGE_TIMEZONE=Asia/Shanghai

# Validate first; does not write or publish.
python3 scripts/usage_pipeline.py \
  --json-out public/usage.json \
  --machines-dir public/machines \
  --machine-id "$AI_USAGE_MACHINE_ID" \
  --backfill-codex-cache \
  --dry-run

# Pull, migrate this machine fragment, rebuild, commit, and push.
bash scripts/publish.sh --backfill-codex-cache
```

The migration fails closed on missing components, duplicate dates, negative derived
cache, or an existing nonzero cache value that conflicts with the frozen snapshot.
Do not use `--force-reseed` for this migration.

## Layout

| Path | Role |
|------|------|
| `src/ledger/` | Shared HTML template, browser logic and styles |
| `public/usage.json` | Published calendar and model ledger |
| `scripts/ledger_site.py` | Assemble the Pages UI or embed the ledger for offline use |
| `public/ai-usage-card-{light,dark}.svg` | Generated static GitHub README cards |
| `public/machines/<id>.json` | Per-Mac Codex fragment, external-key OpenCode usage, and one-time local Comate history |
| `scripts/generate_readme_cards.mjs` | Dynamic summary + weekly Skyline SVG generator |
| `scripts/usage_pipeline.py` | Collect + merge |
| `scripts/ai_usage_comparison_image.py` | Compatibility CLI for the former collector name |
| `scripts/pricing/data/*.jsonl` | Append-only, effective-dated model rates, verified aliases, and reviewed unresolved models |
| `scripts/prices.py` | Price ledger CLI: append/update, alias, unresolved, resolve, history, validate, check-usage |
| `scripts/pricing_ledger.py` | Ledger validation/resolution and deterministic token-level coverage audit |
| `scripts/cursor_usage_api.py` | Cursor session, API, redaction, and event normalization library |
| `scripts/cursor_usage_api_probe.py` | Manual Cursor diagnostic export CLI |
| `scripts/oneapi_usage.py` | One API browser collection, model ownership filter, external-key pricing, and aggregation |
| `scripts/opencode_key2_usage.py` | External-key calls from OpenCode's database joined with the key-split request ledger |
| `scripts/opencode_oneapi_models.v1.json` | OpenCode model IDs whose One API log name differs |
| `scripts/comate_usage.py` | Local Comate session parser |
| `scripts/machine_fragments.py` | Fragment I/O + SUM merge |
| `scripts/publish.sh` | Capture, pull, merge, generate cards and push |
| `docs/` | Built GitHub Pages output |

## Data sources

- Codex: `~/.codex` rollout JSONL. Repeated reports of the same last request with unchanged cumulative usage count once. Equal-sized requests whose cumulative usage advances each count separately. Existing frozen days and protected higher ledger values require separate historical reconciliation.
- Claude Code: One API gateway's Claude model family (the One API window refreshes its days; older gateway days keep their stored series)
- Cursor: authenticated Dashboard API via local Cursor session. Cursor 3.29+
  stores that token encrypted (`cursor-safe-storage:v1`); the collector reads the
  key from the login-keychain item "Cursor Safe Storage" with `/usr/bin/security`
  and decrypts the token locally. macOS asks once per Mac to allow this; choose
  Always Allow so scheduled runs work unattended.
- Historical Comate: `~/.comate-engine/store/chat_session_*` (positive
  `contextUsed` deltas; cost always 0), migrated under One API only on dates
  without gateway coverage
- One API: the account's usage statistics (`/api/mine/usage_statistics`, day × model ×
  source totals of requests, tokens and quota) through the signed-in Chrome
  session. The GPT/Codex
  model families are split out into a dedicated `codex` series (appended onto the
  local Codex tool series); the Claude model family is split out into the
  Claude Code tool; other named models such as Grok,
  DeepSeek, GLM, Kimi, and MiniMax form the residual series. Billed calls with
  empty model names appear under Other. Ownership matching recognizes provider prefixes
  separated by `/`, `.`, `:`, `,`, or `\\`, so names such as
  `anthropic.claude-*`, `openai.gpt-*`, and `provider.o3` are classified
  deterministically. Each snapshot records its account scope, timezone-aware
  capture time, ownership-rule version, complete calendar window, and a stable
  SHA-256 content id; model rows retain canonical and raw labels.
- External One API keys: OpenCode's `oneapi-key-split` plugin writes one line per response to
  `~/.local/state/oneapi-key-split/requests-YYYY-MM.jsonl` (time, session, request
  kind, numeric slot, status, no secret). Each publish joins those lines with the
  assistant and compaction rows of `~/.local/share/opencode/opencode.db` (read-only)
  and resolves retries across all slots before counting calls. The account already
  includes slot 1. Slots 2 and above contribute their metered tokens to
  `oneapi_key2`, grouped by day and model. Each slot has a call count in the
  fragment stats. Forked
  sessions copy their parent's messages, so identical copies count once.
  `backfill-YYYY-MM.jsonl` covers calls from before the plugin kept a ledger; it
  was derived once by matching local calls against this account's own log records
  (a call with no key-1 record used key 2). Override the paths with
  `OPENCODE_DB_PATH` and `ONEAPI_KEY_LEDGER_DIR`.
- DSH external One API keys: the DSH `dsh-oneapi-split` plugin appends one
  metadata-only event per completed upstream call to
  `~/.dsh/oneapi-split/usage-YYYY-MM.jsonl` (timestamp, profile, key slot, key
  fingerprint, model, purpose, disjoint token counts, success). The collector
  keeps only slots 2 and above, groups them by local day and model, and sums them
  into the same external-key series as OpenCode. Primary-account slot 1 events
  are ignored because the gateway already reports that account. Override the
  DSH home with `DSH_HOME`.
- Costs: Codex and Claude Code are compared at official API list prices. The
  checked-in append-only ledger `scripts/pricing/data/` holds the OpenAI and
  Anthropic standard rates (short-context rates for GPT; GPT-5.6 Sol at its regular
  rate, not its temporary promotion). `rates.jsonl` is never rewritten: each new
  model or price change appends one fact with `effective_from` (first usage date
  it applies to) and `recorded_at` (when it was verified and written). Usage is
  priced by its own date, so a future change never reprices older days.
  `aliases.jsonl` stores verified raw-name mappings, and `unresolved.jsonl`
  stores dated rechecks of models known to lack an official API price.
  Each publish prices every Codex and Claude
  model that has persisted input, output, and cache tokens, on every stored day,
  from every Mac and the gateway. Days without component data retain their
  recorded estimate. `gpt-reserve` is Codex's Luna Reserve allowance bucket for
  the underlying GPT-5.6 Luna model, so it is priced at Luna's rate. The verified
  OpenCode alias `gpt-6.1-sol-满血版` resolves to `gpt-6.1-sol`, including in
  historical fragments from retired machines. `gpt-5.3-codex-spark` stays
  unpriced because OpenAI lists it as a ChatGPT Pro research preview without a
  stable public API list rate. Cursor uses dashboard charges. One API quota converts at
  250,000 units per yuan. The USD estimate for residual families uses a fixed
  0.14 USD/CNY rate.
  Each model stores `gateway` for primary-account quota and `external` for
  estimated external-key charges, both in CNY. The latter uses the primary
  account's OpenCode rate per token for that model in the same window, or
  the observed model rate across sources if no OpenCode rate exists.

### Append-only pricing ledger

`public/usage.json` includes a deterministic `pricingAudit` computed during every
merge. It recalculates coverage per token/source instead of trusting the legacy
`unpriced` boolean, lists gaps with model, reason, days and token counts, and
allowlists explicitly registered `unresolved` models indefinitely until an
official rate is appended. Only an unknown model or a component without a rate
raises an alert. The check is local, takes milliseconds, and calls neither an
LLM nor the network.

```bash
python3 scripts/prices.py validate
python3 scripts/prices.py append MODEL --effective-from 2027-01-08 \
  --rate input=10 --rate output=50 --rate cache_read=0.5 --rate cache_create=12.5 \
  --source-url https://official.example/pricing
python3 scripts/prices.py resolve MODEL --date 2027-01-09
python3 scripts/prices.py history MODEL
python3 scripts/prices.py check-usage public/usage.json --fail-on-alert
```

Rates are USD per million tokens in the ledger and converted to per-token values
by the pipeline. Normal appends need an `effective_from` later than the previous
version; changing an already-effective date requires `--correction --reason`
and still only appends a new fact (newer `recorded_at` wins on that date).
Identical retries are no-ops. See `scripts/pricing/README.md` for the schema,
exit codes, audit reasons, and baseline deduplication.

`scripts/price_watch.py` is the deterministic official-page updater: it fetches
the official OpenAI and Anthropic Markdown pricing tables with plain HTTP,
parses the Standard text-token columns with fixed rules, compares them with the
rate effective today, and with `--apply` appends dated facts for clear new
prices or ordinary price changes. Ambiguous rows, incomplete rates and already
scheduled future rates are reported without guessing. It calls no LLM/Agent.
`--publish` commits only the appended rate facts and pushes from `main`. Install
`scripts/install-price-watch.sh` on a Mac to run it daily through launchd.

The collector resolves OpenCode names against model IDs observed in gateway
statistics across the ledger. Exact names win. Case, Unicode width, spaces, underscores and
hyphens can vary if precisely one ID matches. Version punctuation and suffixes
remain significant. The checked-in aliases cover verified name changes such as
an omitted provider or dated release. Ambiguous and unknown rows retain their
tokens and carry `unpriced` until a rate is available. If the last rate sample
leaves the rolling window, an existing estimate is retained only for the same
day, model and external token count.

### One API sign-in

Use the chrome-use extension in your regular Chrome profile and sign in to
[One API](https://oneapi-comate.baidu-int.com/mine). Keep Chrome connected
during scheduled runs. With multiple profiles, set `ONEAPI_EXPECTED_USERNAME`
in the LaunchAgent environment to restrict collection to the report account.
The collector opens a separate background tab, checks the account before and
after fetching statistics, then closes its own session. It never exports cookies.
When SSO requires confirmation, sign in normally in Chrome. The next successful
run re-reads the full window. If the browser is unavailable, authentication
fails or the account changes, the publisher retains the previous snapshot and
reports the failure. The cache is replaced atomically after pulling remote data.

The statistics endpoint accepts at most 90 days per request; longer windows are
fetched as consecutive requests. To rebuild older gateway days once, collect a
longer window and merge it; later 31-day publishes keep those days:

```bash
python3 scripts/oneapi_usage.py --days 100 > /tmp/oneapi-100.json
python3 scripts/usage_pipeline.py --json-out public/usage.json \
  --machines-dir public/machines --machine-id "$AI_USAGE_MACHINE_ID" \
  --merge-only --oneapi-days 100 --oneapi-cache-path /tmp/oneapi-100.json
```

To share a selection, use a URL such as
[`#p=30&family=Gemini&model=gemini-4-neon`](https://brickerp.github.io/ai-usage-report/#p=30&family=Gemini&model=gemini-4-neon).
The archived HTML preserves the view even without the URL fragment.

## launchd

Point your LaunchAgent at the bounded retry wrapper, not directly at
`publish.sh`:

```bash
export AI_USAGE_MACHINE_ID=mac-home
export AI_USAGE_TIMEZONE=Asia/Shanghai
bash /path/to/ai-usage-report/scripts/launchd-run.sh
```

Recommended LaunchAgent settings:

- `RunAtLoad = true` for login/reboot catch-up.
- `KeepAlive` absent/false; this is a finite batch job.
- Two `StartCalendarInterval` entries: shortly after midnight to close yesterday,
  and one daytime snapshot (for example `00:05` and `15:03`). Stagger the
  second Mac by several minutes to reduce avoidable push races.

`publish.sh` captures the machine-local fragment **before** Git fetch/pull, then
pulls, collects the complete One API account window, refreshes Cursor, merges,
regenerates the cards and pushes. If GitHub is unavailable, `launchd-run.sh` retries the
complete pipeline without losing the local
snapshot. Every run refreshes at least today + yesterday, while an older persisted
boundary expands the recovery window across any missed days. Local source logs
must still be retained until at least one later successful reconciliation; no
collector can reconstruct records that were deleted before they were ever read.

Run the LaunchAgent from a dedicated publisher clone. The publisher refuses to
switch branches or abort an in-progress Git operation. After the local snapshot
is durable but before pulling and committing, it non-interactively reads the configured
Git credential for `origin` and verifies repository write access with a
no-mutation dry run to a unique probe ref. It does not infer authentication
identity from the credential username. The real push uses the ordinary Git
credential helper; the publisher does not invoke `gh` directly or print the
stored password.
The publisher stages only the ledger, machine fragments and README cards. Source-code releases should be
committed separately from scheduled data refreshes.

Required env:

- `AI_USAGE_MACHINE_ID` (required; use one stable, unique value per Mac)

Optional env:

- `AI_USAGE_TIMEZONE` (default `Asia/Shanghai`)
- `GH_PUBLISH_ACCOUNT` (default `BrickerP`; commit author/config label only, not authentication identity)
- `PUBLISH_BRANCH` (default `main`)
- `ONEAPI_EXPECTED_USERNAME` (restrict the signed-in One API account)
- `ONEAPI_STATUS_PATH` (default `~/Library/Application Support/ai-usage-report/oneapi-status.json`)
- `CHROME_USE_BIN` (optional explicit path to the `chrome-use` executable)
- `AI_USAGE_RETRY_ATTEMPTS` / `AI_USAGE_RETRY_DELAY_SECONDS`
- `AI_USAGE_JOB_RETRY_ATTEMPTS` / `AI_USAGE_JOB_RETRY_DELAY_SECONDS`

## License

[MIT](LICENSE) © 2026 Yupeng Lu (BrickerP)
