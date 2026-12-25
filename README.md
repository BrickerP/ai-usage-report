# The Compute Ledger

<a href="https://brickerp.github.io/ai-usage-report/">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://brickerp.github.io/ai-usage-report/ai-usage-card-dark.svg">
    <img alt="BrickerP AI Usage Chronicle with recorded token history and a weekly skyline" src="https://brickerp.github.io/ai-usage-report/ai-usage-card-light.svg" width="560">
  </picture>
</a>

[Open the yearbook](https://brickerp.github.io/ai-usage-report/) to explore
daily tokens and estimated cost by tool, family and model. The initial view
covers 90 days. All opens a monthly chart. Choose a bucket to inspect its dates,
or open the sortable breakdown and select a model.

The site reads `usage.json` built deterministically from the single-writer source
ledgers under `data/`. Export an interactive HTML copy with the complete snapshot
and current view, or download only the filtered daily records as CSV. See
[DESIGN.md](DESIGN.md) for the ledger fields and interaction contract, and
[Technical Sheet № 02 — Lean 4 Verified Accounting Core](https://brickerp.github.io/work/lean-ledger/)
for the engineering writeup, proof catalog, cutover receipts, and TCB boundary.

## Architecture

Source facts and derived read models are strictly separated:

- **Single-writer source ledgers (`data/**`)** — committed to `main` by each Mac:
  - `data/machines/<id>.json` — written exclusively by that Mac (Codex local
    rollouts, Antigravity App / `agy` CLI / IDE transcripts, and isolated
    `external.opencode`, `external.dsh`, and immutable `external.backfill`).
  - `data/accounts/cursor.json` and `data/accounts/oneapi.json` — written
    exclusively by the coordinator Mac (Cursor Dashboard events and raw One API
    primary-account day × model × source rows with unmixed `cache_read` and
    `cache_write`).
  - `data/accounts/claude-legacy.json` — immutable pre-gateway Claude Code
    history (`2026-04-08..2026-06-27`).
- **Append-only pricing ledger (`scripts/pricing/data/*.jsonl`)** — effective-dated
  official USD rates, verified aliases, unresolved allowlist, and gateway alias
  mappings (`gateway_aliases.json`).
- **Verified Lean 4 Core (`lean/` → `ledger-core`)** — pure-stdlib Lean 4
  executable (zero Mathlib) that owns pricing ledger validation/resolution,
  deterministic reduction (`data/**` → `docs/usage.json`), and pricing audits
  using exact base-10 decimal arithmetic. The same compiled source proves 21
  accounting and immutability theorems (`LedgerCore/Theorems.lean`) enforced at
  build time by a zero-`sorry`, standard-axioms-only gate
  (`LedgerCore/AxiomCheck.lean`). Full architecture & TCB writeup:
  [brickerp.github.io/work/lean-ledger/](https://brickerp.github.io/work/lean-ledger/).
- **Deterministic build output (`docs/**`, never committed)** — `npm run build`
  (`python3 scripts/collect.py build --fail-on-pricing-alert`) invokes the
  verified `ledger-core` binary to emit `docs/usage.json`, renders
  `docs/index.html`, `docs/favicon.svg`, and `docs/ai-usage-card-{light,dark}.svg`.
  GitHub Actions compiles & proves `lean-core`, verifies byte-for-byte
  determinism, runs all collector/frontend/Playwright tests on `ubuntu-24.04`,
  and deploys `docs/` to GitHub Pages on every push to `main`.

Because no two writers ever touch the same file, contributor and coordinator
pushes rebase cleanly without merge conflicts, and contributor Macs need only
Python 3 (no Lean 4, no Node.js, no browser, no card generation).

## Collect and publish

Each Mac needs a stable `AI_USAGE_MACHINE_ID` in a dedicated checkout of `main`:

```bash
export AI_USAGE_MACHINE_ID=mac-m4-local
export AI_USAGE_TIMEZONE=Asia/Shanghai

# Refresh local machine ledger only
npm run collect:local

# Refresh account ledgers (coordinator only)
npm run collect:accounts

# Build Lean 4 verified core (requires elan / Lean 4)
npm run build:core

# Build docs/ locally and preview
npm run dev

# Full pull → collect → commit → push (coordinator or contributor)
npm run publish:pages
```

To generate a self-contained offline HTML or PNG snapshot directly from `data/`:

```bash
python3 scripts/collect.py build --html-out /tmp/ledger.html --png-out /tmp/ledger.png
```

## GitHub Profile card

The build emits fixed light and dark SVG files served from GitHub Pages:

```html
<a href="https://brickerp.github.io/ai-usage-report/">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://brickerp.github.io/ai-usage-report/ai-usage-card-dark.svg">
    <img alt="BrickerP AI Usage Chronicle with recorded token history and a weekly skyline" src="https://brickerp.github.io/ai-usage-report/ai-usage-card-light.svg" width="560">
  </picture>
</a>
```

The cards show only the dynamically computed recorded-token total, date span,
cache disclosure, and a weekly stacked Skyline.

## Merge and pricing rules

| Source | Storage & Reduction Rule |
|--------|--------------------------|
| Codex (local) | Per-machine `data/machines/<id>.json`. Incremental scan from `mutable_from` with per-day high-water protection; advances `mutable_from` to yesterday on clean scans (capped at 14-day lookback on incomplete scans). Reducer sums across all machines (including `retired` historical snapshots) and adds One API gateway Codex traffic without folding `cache_write` into `cache_read`. |
| Antigravity (`agy`, `duagy`, App, IDE) | Per-machine `data/machines/<id>.json` under `antigravity`. Scans `~/.gemini/{antigravity,antigravity-cli,antigravity-ide}/brain/*/.system_generated/logs/transcript.jsonl` and `~/.duagy/gemini/{antigravity,antigravity-cli,antigravity-ide}/brain/*/.system_generated/logs/transcript.jsonl` with the same incremental `mutable_from` and high-water merge as Codex; strips thinking-effort suffixes (`-xhigh`, `-high`, etc.), attributes `CHECKPOINT` steps to the conversation's active model, skips unattributed legacy sessions, and routes models by owner (`gemini-*` → `Gemini`, `claude-*` → `Claude`, `gpt-*` → `Codex`) alongside One API gateway traffic. |
| Claude Code | Pre-gateway days (`2026-04-08..2026-06-27`) live in immutable `data/accounts/claude-legacy.json`; gateway days are reduced from `data/accounts/oneapi.json` + machine external-key ledgers. |
| Cursor | Account-level `data/accounts/cursor.json` refreshed incrementally via DashboardService API with macOS Keychain Safe Storage decryption and pagination-shift retry. |
| One API (primary) | Account-level `data/accounts/oneapi.json` storing raw day × model × source rows via signed-in Chrome (`chrome-use`). Each 31-day refresh replaces only its window while keeping all older days permanently. |
| External One API keys | Metered per Mac in isolated `external.opencode` (SQLite + key-split JSONL with `O(log M)` bisect matching) and `external.dsh` (`~/.dsh/oneapi-split/usage-YYYY-MM.jsonl`) blocks. Reducer sums external rows across all Macs and estimates CNY quota from each model's trailing 31-day primary-account rate anchored at the usage date so historical estimates never drift. |
| List pricing | Effective-dated official rates in `scripts/pricing/data/` applied once during reduction to all Codex, Claude, and Gemini token components (`input`, `output`, `cache_read`, `cache_write`). Legacy gateway-only Gemini/Codex models without published rates and residual One API families convert quota at 250,000 units/CNY and 0.14 USD/CNY. |

### Append-only pricing ledger

```bash
python3 scripts/prices.py validate
python3 scripts/prices.py append MODEL --effective-from 2027-01-08 \
  --rate input=10 --rate output=50 --rate cache_read=0.5 --rate cache_create=12.5 \
  --source-url https://official.example/pricing
python3 scripts/prices.py resolve MODEL --date 2027-01-09
python3 scripts/prices.py history MODEL
python3 scripts/prices.py check-usage data --fail-on-alert
```

See [scripts/pricing/README.md](scripts/pricing/README.md) for ledger rules and
`scripts/price_watch.py` (deterministic daily official-page updater).

## Layout

| Path | Role |
|------|------|
| `data/machines/<id>.json` | Per-Mac Codex + Antigravity + isolated `external.{opencode,dsh,backfill}` source ledger |
| `data/accounts/{oneapi,cursor,claude-legacy}.json` | Account-level source ledgers (coordinator-owned or immutable) |
| `lean/` | Pure-stdlib Lean 4 verified core (`LedgerCore/{Exact,Date,Sha256,JsonStrict,Models,Pricing,Merge,Reducer,Theorems,AxiomCheck}.lean` → `ledger-core` binary) |
| `scripts/ledger/` | Python collectors & thin wrappers (`core_bin`, `pricing`, `reducer`, `store`, `site`, `sources/*`) |
| `scripts/collect.py` | Unified CLI (`local`, `accounts`, `build`) |
| `scripts/prices.py` | Append-only pricing ledger CLI & coverage audit |
| `scripts/price_watch.py` | Deterministic official pricing page watcher |
| `scripts/pricing/data/` | `rates.jsonl`, `aliases.jsonl`, `unresolved.jsonl`, `gateway_aliases.json` |
| `scripts/generate_readme_cards.mjs` | Light & dark SVG card generator |
| `scripts/publish.sh` | Single-writer pull → collect → commit → push publisher |
| `scripts/launchd-run.sh` | Bounded/persistent retry wrapper with portable lock (`shlock` / `mkdir`) |
| `scripts/with-usage-apps.sh` | Opens Cursor and Chrome as needed for coordinator account collection and quits the instances it started |
| `scripts/install-launchd.sh` | Unified macOS LaunchAgent installer (`--role`, `--price-watch`) |
| `src/ledger/` | Dependency-free UI template, CSS, and browser modules |
| `docs/` | CI-built GitHub Pages output (gitignored) |

## launchd

Install scheduled LaunchAgents from a dedicated publisher clone (never a dev checkout):

```bash
# Coordinator Mac (e.g. M5 with machine_id mac-m4-local)
bash scripts/install-launchd.sh --role coordinator --machine-id mac-m4-local --price-watch

# Contributor Mac (e.g. M3 with machine_id mac-m3-local)
bash scripts/install-launchd.sh --role contributor --machine-id mac-m3-local
```

The coordinator opens Cursor and Chrome if needed for account collection. When
collection finishes, the script requests a normal quit for the instances it
started. Apps that were already running stay open. If an app does not quit, the
script logs a warning and leaves it open.

Required env: `AI_USAGE_MACHINE_ID`. Optional env: `AI_USAGE_PUBLISH_ROLE`
(`coordinator` | `contributor`), `AI_USAGE_TIMEZONE` (`Asia/Shanghai`),
`GH_PUBLISH_ACCOUNT` (`BrickerP`), `ONEAPI_EXPECTED_USERNAME`,
`ONEAPI_STATUS_PATH`, `CHROME_USE_BIN`, `OPENCODE_DB_PATH`,
`ONEAPI_KEY_LEDGER_DIR`, `DSH_HOME`, `ANTIGRAVITY_BRAIN_DIRS`.

## License

[MIT](LICENSE) © 2026 Yupeng Lu (BrickerP)
