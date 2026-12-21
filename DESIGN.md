# The Compute Ledger

## Reading order

Start with the selected scope and dates, then total tokens, estimated API value, metered
One API quota and cache share. Follow with a shared timeline, a sortable breakdown and
searchable daily records. Keep the paper background, ink rules, vermilion seal and serif
display figures. Use sans serif for controls and labels. At 390 px the masthead stays
on one line and the four metrics form a two-by-two grid. The color theme follows the
system by default. Light and dark overrides persist locally and travel with HTML exports.

Figures in the summary use compact units or whole currency values. Show cents in details,
with a less-than indicator for positive values below a cent. Compute shares, ranks,
comparisons and exports from the underlying values. Never infer a personal payment from
a token estimate or gateway quota.

## Calendar and navigation

The initial view is the latest 90 calendar days in the ledger. Presets include 7, 30,
90 and All. A custom window includes both endpoints. The previous and next controls
move by the current span. A historical link must still work after later publishes.

| Calendar span | Default | Available |
| --- | --- | --- |
| 1–90 days | Day | Day, Week, Month |
| 91–180 days | Week | Day, Week, Month |
| Over 180 days | Month | Week, Month |

- Weeks begin on Monday. Clip the first and last buckets to the selected window.
  Sum recorded values within each bucket. Keep both vertical scales linear and
  zero-based. On longer day axes, reserve the start and end labels, then place month starts
  and mid-month ticks where there is room.
- Stack token bars by model family, with a separate USD line sharing the date axis.
  Select a bar, either peak, or use Left, Right, Home, End and Enter. Weekly and
  monthly selections open their daily window with a way back. Switching to a
  grouped view clears the day inspector and its URL parameter. Escape closes it.
- Use one quiet baseline marker on the token pane for incomplete coverage.
  Break the cost line at missing days. A recorded zero is an observation.
  A missing date has no value. The coverage dialog shows the count, expandable
  missing dates, source status and timestamps in the ledger timezone.
- Compare equal calendar spans using only pairs with both dates observed.
  Do not present a percentage against a zero baseline. Omit the change column
  without a comparison period. Partial price coverage uses the same known-cost
  subtotal for KPI and row changes. Mark these comparisons with an asterisk and
  show their two amounts on hover. Skip the comparison when either period has
  only unpriced usage. Use a single pricing footnote marker per headline, with
  the comparison basis on hover. A partial final date is disclosed.
- The overview marks families that use retained data. When a delayed source is
  selected, keep one warning for the scope and pause both summary and row
  comparisons. Never label each model or date as retained.
- Usage details contain a pattern note for the selected period and token composition.
  Cache reads and writes partition cache. Reasoning is a subset of output. Display
  only measured components, using a lower bound for partial reasoning and a dash
  for unavailable values. Missing dates prevent a pattern classification.
- In Breakdown, switching between Tokens and Cost changes the order, share bars and
  deltas together. An insight compares the two shares directly. Select a legend
  entry or a row to drill into a family or model. A model without complete cache
  components shows a dash for cache share.
- Daily records stay daily at every granularity. Filter by date, family or model,
  display 50 results per page and export all matching rows to CSV.
- Hash links use `p` for presets, `a` and `b` for custom dates, optional `family`,
  `model`, `by=cost`, `day` and `g`. Only encode an explicit non-default
  granularity. An overlong `g=day` link opens Month and drops the invalid override.

## Source ledgers and derived publication contract

Source facts live under `data/machines/<id>.json` and `data/accounts/*.json`,
each with a single writer. The Lean 4 verified core (`lean/` → `ledger-core`)
is a pure deterministic reducer using exact base-10 decimal arithmetic that
builds the read model `docs/usage.json` during CI (`npm run build`), with 21
machine-checked invariants (token conservation, zero `cacheWrite` mixing,
historical pricing and external-quota immutability, alias acyclicity, high-water
monotonicity, and audit completeness) enforced at compile time (`AxiomCheck.lean`).
The published `docs/usage.json` contains only the fields read by the UI and SVG
card generator — no reverse-engineering state is stored in it.

| Field | Meaning |
| --- | --- |
| `generatedAt`, `timezone` | Latest capture timestamp across active sources (deterministic) and calendar timezone |
| `pricingVersion` | Content digest of `scripts/pricing/data/*.jsonl` |
| `sources` | Codex, Antigravity, Claude, Cursor and One API freshness, including the last attempt, success, coverage end, lag and allowlisted error |
| `gatewayStart` | Earliest gateway record in `data/accounts/oneapi.json` |
| `days[]` | Unique, ascending recorded dates with `models`, `cache`, `byFamilyCache`, `byFamilyCacheWrite`, `input`, `output`, `cacheRead`, `cacheWrite`, `reasoning`, `gateway` and `external` |
| `days[].models[]` | Family, model name, tokens, USD cost, nullable `input`/`output`/`cache`/`cacheRead`/`cacheWrite`/`reasoning`, `unpriced`, `requests`, and per-model metered (`gateway`) and estimated (`external`) amounts in CNY |

The metered CNY amount covers the primary account only. Additional keys are
separately estimated using each model's trailing 31-day primary-account rate
anchored at the usage date, so historical estimates remain stable as new days
arrive. Both overlap the USD view. A null amount signals unavailable attribution.
A day can have aggregate cache without cache attribution for every model.
Daily and per-model fields include `cacheRead`, `cacheWrite`, and `reasoning`.
The `reasoningPartial` flag identifies a known subset of reasoning tokens.
Use `byFamilyCacheWrite` with `byFamilyCache` for a family total.

A failed refresh retains known rows in `data/accounts/*.json`. A source that has
never succeeded can be Failed, and an older retained snapshot can be Delayed.
Show the state as text and in the accessible name of the status control. Keep its
mobile target at least 44 px. The stamp covers the whole snapshot. Limit warning
text to the selected source or affected usage in the active window. Identify
retained rows and show the last successful refresh time in the ledger timezone.

## Delivery

The hosted document reads the relative `usage.json`. The HTML download embeds the
full ledger with the selection and filter, removes the network loader and opens offline.
The HTML filename spans the full dataset. An explicit URL fragment overrides the
saved view. The CSV filename reflects the selected range. Both exports use
the same interface under `src/ledger/`. A CSV includes only
the filtered rows. Use the HTML download only when the recipient can see the full history.

GitHub Actions reduces `data/**` into `docs/`, verifies byte-for-byte build
determinism, runs collector, frontend, and Playwright browser checks on desktop
and mobile, and deploys to GitHub Pages only after all checks pass on `main`.
Use the published `build.json` to identify the running commit.
