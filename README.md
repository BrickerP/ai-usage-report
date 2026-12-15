# The Compute Ledger

<a href="https://brickerp.github.io/ai-usage-report/">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="./public/ai-usage-card-dark.svg">
    <img alt="BrickerP AI Usage Chronicle with recorded token history and a weekly skyline" src="./public/ai-usage-card-light.svg" width="560">
  </picture>
</a>

A personal AI usage yearbook for **Codex, Claude Code, Cursor and the model families used through One API**, backed by the existing multi-Mac collector. The Svelte 5 + TypeScript interface uses native SVG and D3 scales/shapes, with an editorial paper-and-ink layout. It loads the complete published `usage.json` at runtime; no date range or usage snapshot is baked into the page.

Explore All, 7/30/90 calendar days, or custom dates; select tools and exact models; inspect dates with the chart, keyboard or date index. Token categories, estimated costs, model details, source freshness and the paginated exact ledger remain available. Missing records remain unavailable rather than zero. See [DESIGN.md](DESIGN.md) for the UI contract.

Live site: https://brickerp.github.io/ai-usage-report/

Supports **multiple Macs**: each machine writes `public/machines/<id>.json`; publish merges them (SUM for local tools; Cursor from account API).

## Quick start (one Mac)

```bash
git clone https://github.com/BrickerP/ai-usage-report.git
cd ai-usage-report
npm install

# Dev UI against public/usage.json
npm run dev

# Refresh data from this machine (needs Codex rollout logs + Cursor session + signed-in Chrome)
export AI_USAGE_MACHINE_ID=mac-home          # unique per Mac
export AI_USAGE_TIMEZONE=Asia/Shanghai
npm run collect

# Build the static site and both README SVG cards into docs/
npm run build
npm run preview
```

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

## Two Macs (recommended)

On **each** Mac, set a different machine id (launchd / shell profile):

```bash
export AI_USAGE_MACHINE_ID=mac-home     # other Mac: mac-office
export AI_USAGE_TIMEZONE=Asia/Shanghai
```

Then either:

```bash
bash scripts/publish.sh
# or
npm run publish:pages
```

What happens:

1. Collect this Mac into the durable ledger `public/machines/<your-id>.json`
   (Codex rollouts, plus OpenCode calls made with external One API keys)
   - **First run** on a machine: seed full local history once
   - **Later runs**: re-read `mutable_from` through today, then keep yesterday + today open
   - If the Mac was off for days, the old boundary remains and every missed day is recovered
   - A lower source snapshot is never allowed to overwrite the stored high-water value
2. `git pull --rebase` — pick up the other Mac’s fragment and latest account snapshots
3. After the pull, fetch and atomically cache the One API account's usage
   statistics for the last 31 calendar days (one request; a login outage shorter
   than the window heals on the next successful run). Add every Mac's external-key
   rows for the same window, then keep the Codex model family and Claude model
   family in their own series (Codex appends onto the local Codex series; Claude
   rebuilds the Claude Code series), and retain only residual non-GPT/Codex and
   non-Claude models in the One API series; preserve the complete prior model
   timeline outside that window
4. Refresh Cursor from the earliest of its open reconciliation date, last verified coverage date, and yesterday in the report timezone. Initial collection and pricing upgrades fetch full history. Complete queries cover days with zero events. The latest activity date is tracked separately.
5. SUM local tools across all fragments and reconcile each account-level source by
   its latest complete snapshot → write `public/usage.json`
6. Build + commit + push
7. If push races the other Mac: pull → **re-merge** → rebuild → push again

`usage.json.source_status` records refresh health separately from the aggregate
`generated_at`. A failed account-level refresh keeps the last known good values,
but the page shows the affected source as stale or failed instead of implying that
every source was refreshed successfully.

The GitHub Actions pipeline runs the collector regression suite, frontend data tests,
Svelte/TypeScript checks, production build and Playwright browser checks before
deploying the main branch to GitHub Pages. Browser checks cover desktop and mobile,
scope totals, date ranges, models, deep links and exact records. Production build
artifacts and failed-browser evidence are retained for seven days. Agent code changes
are pushed through a CR for remote compilation; no local build is required.

Same launchd schedule on both Macs is fine; a push collision just triggers re-merge.

### Merge rules

| Tool | Rule |
|------|------|
| Codex | Per-machine durable fragment; dates before `mutable_from` are frozen, the open window is re-collected from `~/.codex` rollout JSONL; report = SUM across `machines/*.json` **plus the One API gateway's Codex model family** (additive append, no dedup). A fragment marked `retired` remains in historical totals but is excluded from active freshness and hostname checks |
| Claude Code | Account-level; rebuilt from the One API gateway's Claude model family (plus external-key rows). The payload keeps that family's daily series, so the One API window replaces only its own days and older gateway days keep their model tokens; days before the gateway series stay frozen; do not SUM across Macs |
| Cursor | Account-level; dates before `cursor_mutable_from` are frozen, the open window is refreshed; do not SUM across Macs |
| One API | Account-level residual gateway series; collect after pull, keep the GPT/Codex model family in a dedicated `codex` series and the Claude family in the `claude` series, replace only a complete 31-day statistics window, and keep prior history on authentication failure or an incomplete response. Local Comate history is retained here only for dates without gateway coverage |
| External One API keys | Slot 1 belongs to the account in Chrome. Each additional slot must belong to a different account from slot 1. Each Mac meters those calls locally (`oneapi_key2` in its fragment); the merge SUMs every Mac's rows for the One API window and adds them to the same model families, with quota estimated from this account's own quota per token for that model |

The non-overlap rule assumes Cursor reports its own cloud usage and
`use_openai_key=false`. This is the currently verified account configuration.
If Cursor is later pointed at a custom OpenAI-compatible gateway, revalidate the
boundary before combining Cursor and One API totals.

One-time migration: `public/machines/legacy-other-mac.json` holds pre-multi-mac Codex/Claude history from the old single-Mac `usage.json`. After the other Mac publishes its own `machines/<id>.json`, delete the legacy file and re-publish once.

`--force-reseed` rebuilds a machine fragment from scratch (breaks freeze — only use if you intentionally want to replace that Mac’s ledger).

## Flags

`publish.sh`:

- `--skip-collect` — rebuild UI only
- `--skip-push` — local build only
- `--backfill-codex-cache` — one-time migration for this Mac's frozen Codex cache-read breakdown

Collector (`npm run collect` / Python):

- `--machine-id` / `AI_USAGE_MACHINE_ID`
- `--machines-dir` (default `public/machines`)
- `--no-merge` — write this Mac’s fragment only
- `--merge-only` — re-merge existing fragments + Cursor API (used after push conflict)
- `--collect-local-only` — atomically capture this Mac before any GitHub/build work. Detailed local session indexes are available separately through `scripts/local_ai_usage_records.py`.
- `--cursor-full-history` — query the full Cursor event history for reconciliation, retaining the usual protections for frozen days
- `--today` — print today’s table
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
| `src/` | Astryx + React report UI |
| `public/usage.json` | Merged daily series for the UI |
| `src/App.svelte` | Editorial interface, selection state and canonical URLs |
| `src/components/UsageChart.svelte` | Responsive SVG token/cost charts with D3 scales |
| `src/lib/report.ts` | Calendar ranges, tool/model scopes, token parts and exact records |
| `src/lib/pattern.ts` | Data-derived usage patterns and first/record/last bookmarks |
| `public/ai-usage-card-{light,dark}.svg` | Generated static GitHub README cards |
| `public/machines/<id>.json` | Per-Mac Codex fragment, external-key OpenCode usage, and one-time local Comate history |
| `scripts/generate_readme_cards.mjs` | Dynamic summary + weekly Skyline SVG generator |
| `scripts/usage_pipeline.py` | Collect + merge |
| `scripts/ai_usage_comparison_image.py` | Compatibility CLI for the former collector name |
| `scripts/model_prices.v1.json` | Versioned list-price ledger for Codex and Claude Code |
| `scripts/cursor_usage_api.py` | Cursor session, API, redaction, and event normalization library |
| `scripts/cursor_usage_api_probe.py` | Manual Cursor diagnostic export CLI |
| `scripts/oneapi_usage.py` | One API browser collection, model ownership filter, external-key pricing, and aggregation |
| `scripts/opencode_key2_usage.py` | External-key calls from OpenCode's database joined with the key-split request ledger |
| `scripts/opencode_oneapi_models.v1.json` | OpenCode model IDs whose One API log name differs |
| `scripts/comate_usage.py` | Local Comate session parser |
| `scripts/machine_fragments.py` | Fragment I/O + SUM merge |
| `scripts/legacy_report_renderer.py` | Legacy `--out` / `--png` report rendering |
| `scripts/publish.sh` | Pull → collect → build → push (+ re-merge on conflict) |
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
- Costs: Codex and Claude Code are compared at official API list prices. The
  checked-in, versioned ledger `scripts/model_prices.v1.json` holds the OpenAI and
  Anthropic standard rates (short-context rates for GPT; GPT-5.6 Sol at its regular
  rate, not its temporary promotion). Each publish prices every Codex and Claude
  model that has persisted input, output, and cache tokens, on every stored day,
  from every Mac and the gateway. Cache pricing uses the components returned by the gateway. Models without a list price, and days stored without
  per-model tokens, keep their recorded collector estimate or gateway charge with
  explicit `legacy`/`unpriced` provenance.
  Cursor uses its account API. One API shows the gateway's actual charge for its
  other models: quota converted at 250,000 units/CNY and estimated at the pinned
  0.14 USD/CNY rate. The `oneapi` payload keeps the gateway charge for the Claude
  and Codex families too, and the cost note states the latest window's total.
  External-key quota is an estimate: tokens times this account's quota per token for
  the same model in the same window (OpenCode's own key-1 calls, which carry no
  source header, else the model's calls from any source); gateway model rows that
  include it carry `pricing_provenance: oneapi-estimated`.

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

The overview groups the residual One API models by family, including new
model prefixes as they appear. Use `?family=gemini&range=30` for one family
or append `&model=gemini-4-neon` for a specific model. The `?tool=oneapi`
subtotal covers the same families once, excluding the GPT and Claude series.

Each published daily row carries model breakdowns. The yearbook aggregates the
selected calendar window; tool and model selection updates the chart, precise totals,
URL and accessible status together. The complete model index retains exact tokens,
share and cost. Model token parts are not fabricated: classification remains at tool
level, with Codex reasoning explicitly treated as a subset of output.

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
builds, and pushes. If GitHub or the build is down, `launchd-run.sh` retries the
complete pipeline without losing the local
snapshot. Every run refreshes at least today + yesterday, while an older persisted
boundary expands the recovery window across any missed days. Local source logs
must still be retained until at least one later successful reconciliation; no
collector can reconstruct records that were deleted before they were ever read.

Run the LaunchAgent from a dedicated publisher clone. The publisher refuses to
switch branches or abort an in-progress Git operation. After the local snapshot
is durable but before pull/build/commit, it non-interactively reads the configured
Git credential for `origin` and verifies repository write access with a
no-mutation dry run to a unique probe ref. It does not infer authentication
identity from the credential username. The real push uses the ordinary Git
credential helper; the publisher does not invoke `gh` directly or print the
stored password.
Only generated report artifacts are staged. Source-code releases should be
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
