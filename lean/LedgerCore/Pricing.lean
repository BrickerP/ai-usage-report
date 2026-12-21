/-
Append-only effective-dated pricing ledger, exact token pricing, and audit engine.

All pure resolution, pricing, and audit partition functions are written directly
in structural Lean 4 so `LedgerCore/Theorems.lean` proves invariants on the exact
executable code shipped in `ledger-core`.
-/
import Lean.Data.Json
import LedgerCore.Exact
import LedgerCore.Date
import LedgerCore.Sha256
import LedgerCore.JsonStrict

namespace LedgerCore

def defaultCurrency : String := "USD"
def defaultTier : String := "standard"
def defaultStatus : String := "official-regular"
def auditSchema : String := "pricing-audit.v1"
def baselineSchema : String := "pricing-alert-baseline.v1"

private def validStatuses : List String :=
  ["official-regular", "official-promotional", "derived"]

private def validTiers : List String :=
  ["standard", "long_context", "fast", "batch", "flex", "priority"]

/-- USD per 1,000,000 tokens rate vector (`input` and `output` required). -/
structure RateSpec where
  input : Decimal
  output : Decimal
  cacheRead : Option Decimal := none
  cacheCreate : Option Decimal := none
  deriving Repr, BEq, Inhabited

namespace RateSpec

def toCanonicalJson (r : RateSpec) : String :=
  let fields : List (String × String) :=
    [("input", r.input.toPythonFloatString), ("output", r.output.toPythonFloatString)]
    ++ (match r.cacheRead with | some v => [("cache_read", v.toPythonFloatString)] | none => [])
    ++ (match r.cacheCreate with | some v => [("cache_create", v.toPythonFloatString)] | none => [])
  canonicalRawObject fields

def toJson (r : RateSpec) : Lean.Json :=
  let base : List (String × Lean.Json) :=
    [("input", Lean.Json.num r.input.toJsonNumber), ("output", Lean.Json.num r.output.toJsonNumber)]
    ++ (match r.cacheRead with | some v => [("cache_read", Lean.Json.num v.toJsonNumber)] | none => [])
    ++ (match r.cacheCreate with | some v => [("cache_create", Lean.Json.num v.toJsonNumber)] | none => [])
  Lean.Json.mkObj base

end RateSpec

/-- Compute exact USD list price for disjoint token components against a `RateSpec`.
    Never mixes `cacheWrite` into `cacheRead`. -/
def priceTokensWithRate (spec : RateSpec) (t : TokenVec) : Except String Decimal :=
  if t.cacheRead > 0 && spec.cacheRead.isNone then
    .error "missing_rate_component"
  else if t.cacheWrite > 0 && spec.cacheCreate.isNone then
    .error "missing_rate_component"
  else
    let crRate := spec.cacheRead.getD Decimal.zero
    let cwRate := spec.cacheCreate.getD Decimal.zero
    let sumPerMillion :=
      Decimal.ofNat t.input * spec.input +
      Decimal.ofNat t.output * spec.output +
      Decimal.ofNat t.cacheRead * crRate +
      Decimal.ofNat t.cacheWrite * cwRate
    .ok (Decimal.divPow10 sumPerMillion 6).normalize

/-- Immutable rate fact line in `rates.jsonl`. -/
structure RateEvent where
  model : String
  currency : String := defaultCurrency
  tier : String := defaultTier
  status : String := defaultStatus
  rates : RateSpec
  effectiveFrom : String
  recordedAt : String
  sourceUrl : String
  correction : Bool := false
  reason : String := ""
  ruleId : String := ""
  deriving Repr, BEq, Inhabited

namespace RateEvent

def streamKey (e : RateEvent) : String × String × String × String :=
  (e.model, e.currency, e.tier, e.status)

def toCanonicalJson (e : RateEvent) (includeRuleId : Bool := true) : String :=
  let base : List (String × String) := [
    ("correction", if e.correction then "true" else "false"),
    ("currency", escapeJsonString e.currency),
    ("effective_from", escapeJsonString e.effectiveFrom),
    ("model", escapeJsonString e.model),
    ("rates", e.rates.toCanonicalJson),
    ("recorded_at", escapeJsonString e.recordedAt),
    ("schema", "1"),
    ("source_url", escapeJsonString e.sourceUrl),
    ("status", escapeJsonString e.status),
    ("tier", escapeJsonString e.tier),
    ("unit", escapeJsonString "per_million_tokens")
  ]
  let withReason :=
    if e.reason.isEmpty then base else ("reason", escapeJsonString e.reason) :: base
  let withRule :=
    if includeRuleId then ("rule_id", escapeJsonString e.ruleId) :: withReason else withReason
  canonicalRawObject withRule

def computeRuleId (e : RateEvent) : String :=
  Sha256.hashString (e.toCanonicalJson false)

def toJson (e : RateEvent) : Lean.Json :=
  let base : List (String × Lean.Json) := [
    ("schema", Lean.Json.num 1),
    ("model", Lean.Json.str e.model),
    ("currency", Lean.Json.str e.currency),
    ("unit", Lean.Json.str "per_million_tokens"),
    ("tier", Lean.Json.str e.tier),
    ("status", Lean.Json.str e.status),
    ("rates", e.rates.toJson),
    ("effective_from", Lean.Json.str e.effectiveFrom),
    ("recorded_at", Lean.Json.str e.recordedAt),
    ("source_url", Lean.Json.str e.sourceUrl),
    ("correction", Lean.Json.bool e.correction),
    ("rule_id", Lean.Json.str e.ruleId)
  ]
  let full := if e.reason.isEmpty then base else ("reason", Lean.Json.str e.reason) :: base
  Lean.Json.mkObj full

end RateEvent

/-- Verified raw-name → canonical-model alias line in `aliases.jsonl`. -/
structure AliasEvent where
  raw : String
  canonical : String
  verifiedAt : String
  reason : String
  sourceUrl : Option String := none
  deriving Repr, BEq, Inhabited

namespace AliasEvent

def toCanonicalJson (a : AliasEvent) : String :=
  let base : List (String × String) := [
    ("canonical", escapeJsonString a.canonical),
    ("raw", escapeJsonString a.raw),
    ("reason", escapeJsonString a.reason),
    ("schema", "1"),
    ("verified_at", escapeJsonString a.verifiedAt)
  ]
  let full := match a.sourceUrl with
    | some url => ("source_url", escapeJsonString url) :: base
    | none => base
  canonicalRawObject full

def toJson (a : AliasEvent) : Lean.Json :=
  let base : List (String × Lean.Json) := [
    ("schema", Lean.Json.num 1),
    ("raw", Lean.Json.str a.raw),
    ("canonical", Lean.Json.str a.canonical),
    ("verified_at", Lean.Json.str a.verifiedAt),
    ("reason", Lean.Json.str a.reason)
  ]
  let full := match a.sourceUrl with
    | some url => ("source_url", Lean.Json.str url) :: base
    | none => base
  Lean.Json.mkObj full

end AliasEvent

/-- Explicit unresolved-model allowlist line in `unresolved.jsonl`. -/
structure UnresolvedEvent where
  model : String
  since : String
  reason : String
  checkedAt : String
  sourceUrl : String
  deriving Repr, BEq, Inhabited

namespace UnresolvedEvent

def toCanonicalJson (u : UnresolvedEvent) : String :=
  canonicalRawObject [
    ("checked_at", escapeJsonString u.checkedAt),
    ("model", escapeJsonString u.model),
    ("reason", escapeJsonString u.reason),
    ("schema", "1"),
    ("since", escapeJsonString u.since),
    ("source_url", escapeJsonString u.sourceUrl)
  ]

def toJson (u : UnresolvedEvent) : Lean.Json :=
  Lean.Json.mkObj [
    ("schema", Lean.Json.num 1),
    ("model", Lean.Json.str u.model),
    ("since", Lean.Json.str u.since),
    ("reason", Lean.Json.str u.reason),
    ("checked_at", Lean.Json.str u.checkedAt),
    ("source_url", Lean.Json.str u.sourceUrl)
  ]

end UnresolvedEvent

/-- Compare two rate events by precedence: `(effectiveFrom, recordedAt)`.
    Returns `true` if `candidate` beats `current` (strictly later effective date, or
    equal effective date with later or equal `recordedAt`). -/
def eventBeats (candidate current : RateEvent) : Bool :=
  candidate.effectiveFrom > current.effectiveFrom ||
  (candidate.effectiveFrom == current.effectiveFrom && candidate.recordedAt >= current.recordedAt)

/-- Pure effective-date resolution over a list of rate events for one stream.
    If `onDate = some d`, selects the winning event with `effectiveFrom <= d`.
    If `onDate = none`, selects the overall winning event. -/
def resolveInEvents (events : List RateEvent) (onDate : Option String) : Option RateEvent :=
  events.foldl (fun best? ev =>
    let eligible := match onDate with
      | none => true
      | some d => ev.effectiveFrom <= d
    if !eligible then
      best?
    else
      match best? with
      | none => some ev
      | some cur => if eventBeats ev cur then some ev else some cur
  ) none

/-- Pure single-hop alias lookup over an alias association list. -/
def canonicalLookup (aliases : List (String × String)) (t : String) : String :=
  match aliases.find? (fun pair => pair.1 == t) with
  | some (_, canon) => canon
  | none => t

/-- Pure single-hop alias canonicalization over an alias association list. -/
def canonicalFromList (aliases : List (String × String)) (name : String) : String :=
  canonicalLookup aliases name.trimAscii.toString

/-- Validated pricing catalog. -/
structure Catalog where
  events : List RateEvent
  aliasEvents : List AliasEvent
  unresolvedEvents : List UnresolvedEvent
  aliases : Std.TreeMap.Raw String AliasEvent compare
  unresolved : Std.TreeMap.Raw String UnresolvedEvent compare
  digest : String
  deriving Inhabited

namespace Catalog

def version (c : Catalog) : String :=
  "ledger-" ++ String.ofList (c.digest.toList.take 12)

def directModels (c : Catalog) : List String :=
  let set := c.events.foldl (fun acc ev => acc.insert ev.model ()) ({} : Std.TreeMap.Raw String Unit compare)
  set.toList.map Prod.fst

def unresolvedModels (c : Catalog) : List String :=
  c.unresolved.toList.map Prod.fst

def canonical (c : Catalog) (name : String) : String :=
  let t := name.trimAscii.toString
  match c.aliases.get? t with
  | some a => a.canonical
  | none => t

def streamEvents (c : Catalog) (model : String)
    (status : String := defaultStatus)
    (tier : String := defaultTier)
    (currency : String := defaultCurrency) : List RateEvent :=
  c.events.filter fun ev =>
    ev.model == model && ev.currency == currency && ev.tier == tier && ev.status == status

def resolve (c : Catalog) (name : String) (onDate : Option String := none)
    (status : String := defaultStatus)
    (tier : String := defaultTier)
    (currency : String := defaultCurrency) : Option RateEvent :=
  let canon := c.canonical name
  let stream := c.streamEvents canon status tier currency
  resolveInEvents stream onDate

/-- Resolve and price a disjoint token vector on `onDate`.
    Returns `(some cost, some event, none)` on success or `(none, event?, some reason)`. -/
def priceTokens (c : Catalog) (name : String) (onDate : Option String) (t : TokenVec) :
    Option Decimal × Option RateEvent × Option String :=
  match c.resolve name onDate with
  | none => (none, none, some "missing_rate")
  | some ev =>
      match priceTokensWithRate ev.rates t with
      | .ok cost => (some cost, some ev, none)
      | .error reason => (none, some ev, some reason)

end Catalog

-- ───────────────────────────────────────────────────────────────────────────
-- Strict Validation & JSONL Loading (fail-closed)
-- ───────────────────────────────────────────────────────────────────────────

private def validateText (value? : Option Lean.Json) (field : String) (maxLen : Nat := 200) : Except String String := do
  match value? with
  | some (.str s) =>
      let t := s.trimAscii.toString
      let badCtrl := t.toList.any fun c => c.toNat < 32 || c.toNat == 127
      if t.isEmpty || t.length > maxLen || badCtrl then
        throw s!"{field} must be non-empty text up to {maxLen} characters"
      return t
  | _ => throw s!"{field} must be a string"

def normalizeDateStrict (raw : String) (field : String) : Except String String := do
  let t := raw.trimAscii.toString
  if t.length != 10 then
    throw s!"{field} must be YYYY-MM-DD"
  match IsoDate.parse? t with
  | some d =>
      if d.toString != t then
        throw s!"{field} must be YYYY-MM-DD"
      return t
  | none => throw s!"{field} must be YYYY-MM-DD"

def normalizeTimestampStrict (raw : String) (field : String := "recorded_at") : Except String String := do
  let t := raw.trimAscii.toString
  if t.isEmpty || t.length > 64 then
    throw s!"{field} must be an ISO-8601 timestamp with timezone"
  match Instant.parse? t none with
  | some inst => return inst.formatUtc
  | none => throw s!"{field} must be an ISO-8601 timestamp with timezone"

private def validateSourceUrl (value? : Option Lean.Json) (field : String := "source_url") : Except String String := do
  let t ← validateText value? field 500
  let afterScheme? : Option String :=
    if t.startsWith "https://" then some (String.ofList (t.toList.drop 8))
    else if t.startsWith "http://" then some (String.ofList (t.toList.drop 7))
    else none
  match afterScheme? with
  | none => throw s!"{field} must be an absolute http(s) URL"
  | some rest =>
      let host := String.ofList (rest.toList.takeWhile fun c => c != '/' && c != '?' && c != '#')
      if host.isEmpty then
        throw s!"{field} must be an absolute http(s) URL"
      return t

private def parseRateDecimal (value : Lean.Json) (key : String) : Except String Decimal := do
  match value with
  | .num n =>
      let d := Decimal.ofJsonNumber n
      if !d.isNonNeg then
        throw s!"rate {key} must be finite and non-negative"
      return d.normalize
  | _ => throw s!"rate {key} must be a number"

def parseRateSpecJson (value? : Option Lean.Json) : Except String RateSpec := do
  match value? with
  | some (.obj m) =>
      let allowed := ["input", "output", "cache_read", "cache_create"]
      for (k, _) in m.toList do
        if !allowed.contains k then
          throw s!"unknown rate keys: [{k}]"
      let inp ← match m.get? "input" with
        | some v => parseRateDecimal v "input"
        | none => throw "missing required rate keys: [input]"
      let outp ← match m.get? "output" with
        | some v => parseRateDecimal v "output"
        | none => throw "missing required rate keys: [output]"
      let cr ← match m.get? "cache_read" with
        | some v => some <$> parseRateDecimal v "cache_read"
        | none => pure none
      let cw ← match m.get? "cache_create" with
        | some v => some <$> parseRateDecimal v "cache_create"
        | none => pure none
      return { input := inp, output := outp, cacheRead := cr, cacheCreate := cw }
  | _ => throw "rates must be an object"

private def checkAllowedKeys (obj : Std.TreeMap.Raw String Lean.Json compare) (allowed : List String) (where_ : String) : Except String Unit := do
  for (k, _) in obj.toList do
    if !allowed.contains k then
      throw s!"{where_}: unknown fields [{k}]"

private def normalizeRateObject (obj : Std.TreeMap.Raw String Lean.Json compare) (where_ : String) : Except String RateEvent := do
  checkAllowedKeys obj [
    "schema", "model", "currency", "unit", "tier", "status", "rates",
    "effective_from", "recorded_at", "source_url", "correction", "reason", "rule_id"
  ] where_
  if obj.get? "schema" != some (Lean.Json.num 1) then
    throw s!"{where_}: schema must be 1"
  let model ← validateText (obj.get? "model") s!"{where_}.model"
  let currency ← match obj.get? "currency" with
    | some v => validateText (some v) s!"{where_}.currency" 8
    | none => pure defaultCurrency
  if obj.get? "unit" != some (Lean.Json.str "per_million_tokens") then
    throw s!"{where_}: unit must be per_million_tokens"
  let tier ← match obj.get? "tier" with
    | some (.str s) => pure s
    | none => pure defaultTier
    | _ => throw s!"{where_}: invalid tier"
  let status ← match obj.get? "status" with
    | some (.str s) => pure s
    | none => pure defaultStatus
    | _ => throw s!"{where_}: invalid status"
  if !validTiers.contains tier then
    throw s!"{where_}: unsupported tier '{tier}'"
  if !validStatuses.contains status then
    throw s!"{where_}: unsupported status '{status}'"
  let correction ← match obj.get? "correction" with
    | some (.bool b) => pure b
    | none => pure false
    | _ => throw s!"{where_}: correction must be boolean"
  let reason ← match obj.get? "reason" with
    | some (.str s) => pure s.trimAscii.toString
    | none => pure ""
    | _ => throw s!"{where_}: reason must be a string"
  if correction && reason.isEmpty then
    throw s!"{where_}: correction requires reason"
  let rates ← parseRateSpecJson (obj.get? "rates")
  let effRaw ← validateText (obj.get? "effective_from") s!"{where_}.effective_from" 10
  let effectiveFrom ← normalizeDateStrict effRaw s!"{where_}.effective_from"
  let recRaw ← validateText (obj.get? "recorded_at") s!"{where_}.recorded_at" 64
  let recordedAt ← normalizeTimestampStrict recRaw s!"{where_}.recorded_at"
  let sourceUrl ← validateSourceUrl (obj.get? "source_url") s!"{where_}.source_url"
  let base : RateEvent := {
    model, currency, tier, status, rates, effectiveFrom, recordedAt, sourceUrl, correction, reason
  }
  let digest := base.computeRuleId
  match obj.get? "rule_id" with
  | some (.str rid) =>
      if rid != digest then
        throw s!"{where_}: rule_id does not match record content"
  | some _ => throw s!"{where_}: rule_id must be a string"
  | none => pure ()
  return { base with ruleId := digest }

private def normalizeAliasObject (obj : Std.TreeMap.Raw String Lean.Json compare) (where_ : String) : Except String AliasEvent := do
  checkAllowedKeys obj ["schema", "raw", "canonical", "verified_at", "reason", "source_url"] where_
  if obj.get? "schema" != some (Lean.Json.num 1) then
    throw s!"{where_}: schema must be 1"
  let raw ← validateText (obj.get? "raw") s!"{where_}.raw"
  let canonical ← validateText (obj.get? "canonical") s!"{where_}.canonical"
  if raw == canonical then
    throw s!"{where_}: alias cannot point to itself"
  let verRaw ← validateText (obj.get? "verified_at") s!"{where_}.verified_at" 10
  let verifiedAt ← normalizeDateStrict verRaw s!"{where_}.verified_at"
  let reason ← validateText (obj.get? "reason") s!"{where_}.reason" 500
  let sourceUrl ← match obj.get? "source_url" with
    | none | some .null => pure none
    | some v => some <$> validateSourceUrl (some v) s!"{where_}.source_url"
  return { raw, canonical, verifiedAt, reason, sourceUrl }

private def normalizeUnresolvedObject (obj : Std.TreeMap.Raw String Lean.Json compare) (where_ : String) : Except String UnresolvedEvent := do
  checkAllowedKeys obj ["schema", "model", "since", "reason", "checked_at", "source_url"] where_
  if obj.get? "schema" != some (Lean.Json.num 1) then
    throw s!"{where_}: schema must be 1"
  let model ← validateText (obj.get? "model") s!"{where_}.model"
  let sinceRaw ← validateText (obj.get? "since") s!"{where_}.since" 10
  let since ← normalizeDateStrict sinceRaw s!"{where_}.since"
  let checkedRaw ← validateText (obj.get? "checked_at") s!"{where_}.checked_at" 10
  let checkedAt ← normalizeDateStrict checkedRaw s!"{where_}.checked_at"
  if checkedAt < since then
    throw s!"{where_}: checked_at cannot precede since"
  let reason ← validateText (obj.get? "reason") s!"{where_}.reason" 500
  let sourceUrl ← validateSourceUrl (obj.get? "source_url") s!"{where_}.source_url"
  return { model, since, reason, checkedAt, sourceUrl }

private def parseJsonlObjects (content : String) (fileName : String) :
    Except String (List (Nat × Std.TreeMap.Raw String Lean.Json compare)) := do
  let lines := content.splitOn "\n"
  let mut acc : List (Nat × Std.TreeMap.Raw String Lean.Json compare) := []
  let mut lineNo := 1
  for rawLine in lines do
    let line := rawLine.trimAscii.toString
    if !line.isEmpty then
      let parsed ← match JsonStrict.parseNoDupKeys line with
        | .ok (.obj m) => pure m
        | .ok _ => throw s!"{fileName}:{lineNo}: expected a JSON object"
        | .error err => throw s!"{fileName}:{lineNo}: invalid JSON: {err}"
      acc := (lineNo, parsed) :: acc
    lineNo := lineNo + 1
  return acc.reverse

/-- Pure catalog validation and construction from raw JSONL contents. -/
def loadCatalogFromStrings (ratesText aliasesText unresolvedText : String) : Except String Catalog := do
  let rawRates ← parseJsonlObjects ratesText "rates.jsonl"
  let rawAliases ← parseJsonlObjects aliasesText "aliases.jsonl"
  let rawUnresolved ← parseJsonlObjects unresolvedText "unresolved.jsonl"

  let mut events : Array RateEvent := #[]
  let mut streams : Std.TreeMap.Raw String (Array RateEvent) compare := {}
  let mut directSet : Std.TreeMap.Raw String Unit compare := {}

  for (lineNo, obj) in rawRates do
    let where_ := s!"rates.jsonl:{lineNo}"
    let ev ← normalizeRateObject obj where_
    let skey := s!"{ev.model}\x00{ev.currency}\x00{ev.tier}\x00{ev.status}"
    let prev := streams.getD skey #[]
    if prev.size > 0 then
      let last := prev[prev.size - 1]!
      if ev.recordedAt <= last.recordedAt then
        throw s!"{where_}: recorded_at must increase within a stream"
      let latestEff := prev.foldl (fun best item => if item.effectiveFrom > best then item.effectiveFrom else best) ""
      if ev.correction then
        if ev.effectiveFrom > latestEff then
          throw s!"{where_}: correction cannot introduce a future-dated rate"
      else if ev.effectiveFrom <= latestEff then
        throw s!"{where_}: effective_from must be later than previous rates unless correction=true"
    else if ev.correction then
      throw s!"{where_}: correction requires a prior rate"
    streams := streams.insert skey (prev.push ev)
    directSet := directSet.insert ev.model ()
    events := events.push ev

  let mut aliases : Std.TreeMap.Raw String AliasEvent compare := {}
  let mut aliasEvents : Array AliasEvent := #[]
  for (lineNo, obj) in rawAliases do
    let where_ := s!"aliases.jsonl:{lineNo}"
    let alias ← normalizeAliasObject obj where_
    if directSet.contains alias.raw then
      throw s!"{where_}: alias raw name has a direct rate: {alias.raw}"
    if !directSet.contains alias.canonical then
      throw s!"{where_}: alias target has no direct rate: {alias.canonical}"
    if aliases.contains alias.canonical then
      throw s!"{where_}: alias chains are not allowed: {alias.canonical}"
    if aliases.contains alias.raw then
      throw s!"{where_}: alias already defined: {alias.raw}"
    aliases := aliases.insert alias.raw alias
    aliasEvents := aliasEvents.push alias

  let mut unresolved : Std.TreeMap.Raw String UnresolvedEvent compare := {}
  let mut unresolvedEvents : Array UnresolvedEvent := #[]
  for (lineNo, obj) in rawUnresolved do
    let where_ := s!"unresolved.jsonl:{lineNo}"
    let ev ← normalizeUnresolvedObject obj where_
    match unresolved.get? ev.model with
    | some prev =>
        if ev.checkedAt < prev.checkedAt then
          throw s!"{where_}: checked_at moved backwards"
        if ev.checkedAt == prev.checkedAt && ev.toCanonicalJson != prev.toCanonicalJson then
          throw s!"{where_}: conflicting recheck on the same date"
    | none => pure ()
    if !directSet.contains ev.model then
      unresolved := unresolved.insert ev.model ev
    unresolvedEvents := unresolvedEvents.push ev

  let evList := events.toList
  let alList := aliasEvents.toList
  let unList := unresolvedEvents.toList
  let digestLines :=
    (evList.map fun e => e.toCanonicalJson true)
    ++ (alList.map AliasEvent.toCanonicalJson)
    ++ (unList.map UnresolvedEvent.toCanonicalJson)
  let digest := Sha256.hashString (String.intercalate "\n" digestLines)
  return {
    events := evList
    aliasEvents := alList
    unresolvedEvents := unList
    aliases := aliases
    unresolved := unresolved
    digest := digest
  }

def readOptionalFile (path : System.FilePath) : IO String := do
  if ← path.pathExists then
    IO.FS.readFile path
  else
    return ""

def loadCatalogFromDir (pricingDir : System.FilePath) : IO (Except String Catalog) := do
  let r ← readOptionalFile (pricingDir / "rates.jsonl")
  let a ← readOptionalFile (pricingDir / "aliases.jsonl")
  let u ← readOptionalFile (pricingDir / "unresolved.jsonl")
  return loadCatalogFromStrings r a u

-- ───────────────────────────────────────────────────────────────────────────
-- Pure Append Planners (return exact validated JSONL line or "unchanged")
-- ───────────────────────────────────────────────────────────────────────────

inductive AppendOutcome (α : Type) where
  | unchanged (existing : α) (catalogVersion : String)
  | append (record : α) (line : String) (newCatalogVersion : String)

def planAppendRate (catalog : Catalog) (model : String) (rates : RateSpec)
    (effectiveFrom recordedAt sourceUrl : String)
    (status : String := defaultStatus)
    (tier : String := defaultTier)
    (currency : String := defaultCurrency)
    (correction : Bool := false)
    (reason : String := "") : Except String (AppendOutcome RateEvent) := do
  let name ← validateText (some (Lean.Json.str model)) "model"
  match catalog.aliases.get? name with
  | some a => throw s!"{name} is an alias; append to canonical model {a.canonical}"
  | none => pure ()
  let eff ← normalizeDateStrict effectiveFrom "effective_from"
  let when_ ← normalizeTimestampStrict recordedAt "recorded_at"
  let url ← validateSourceUrl (some (Lean.Json.str sourceUrl)) "source_url"
  if !validStatuses.contains status then throw s!"unsupported status '{status}'"
  if !validTiers.contains tier then throw s!"unsupported tier '{tier}'"
  let cleanReason := reason.trimAscii.toString
  let stream := catalog.streamEvents name status tier currency
  match stream.reverse with
  | latest :: _ =>
      if rates == latest.rates then
        return .unchanged latest catalog.version
      let latestEff := stream.foldl (fun best item => if item.effectiveFrom > best then item.effectiveFrom else best) ""
      if latest.recordedAt >= when_ then
        throw "recorded_at must be later than the previous record in this stream"
      if eff > latestEff then
        if correction then
          throw "correction cannot be used for a future-dated regular rate"
      else
        if !correction then
          throw "effective_from is not later than existing rates; historical change requires correction=true and a reason"
        if cleanReason.isEmpty then
          throw "historical correction requires a non-empty reason"
        match catalog.resolve name (some eff) status tier currency with
        | some active =>
            if rates == active.rates then
              return .unchanged active catalog.version
        | none => pure ()
  | [] =>
      if correction then
        throw "correction requires a prior rate"
  let base : RateEvent := {
    model := name, currency, tier, status, rates,
    effectiveFrom := eff, recordedAt := when_, sourceUrl := url,
    correction, reason := cleanReason
  }
  let record := { base with ruleId := base.computeRuleId }
  let line := record.toCanonicalJson true
  let updatedEvents := catalog.events ++ [record]
  let digestLines :=
    (updatedEvents.map fun e => e.toCanonicalJson true)
    ++ (catalog.aliasEvents.map AliasEvent.toCanonicalJson)
    ++ (catalog.unresolvedEvents.map UnresolvedEvent.toCanonicalJson)
  let newVer := "ledger-" ++ String.ofList ((Sha256.hashString (String.intercalate "\n" digestLines)).toList.take 12)
  return .append record line newVer

def planAppendAlias (catalog : Catalog) (raw canonical verifiedAt reason : String)
    (sourceUrl : Option String := none) : Except String (AppendOutcome AliasEvent) := do
  let rawName ← validateText (some (Lean.Json.str raw)) "raw"
  let canonName ← validateText (some (Lean.Json.str canonical)) "canonical"
  let ver ← normalizeDateStrict verifiedAt "verified_at"
  let rsn ← validateText (some (Lean.Json.str reason)) "reason" 500
  let url? ← match sourceUrl with
    | some u => some <$> validateSourceUrl (some (Lean.Json.str u)) "source_url"
    | none => pure none
  match catalog.aliases.get? rawName with
  | some existing =>
      if existing.canonical == canonName then
        return .unchanged existing catalog.version
      else
        throw s!"alias {rawName} already maps to {existing.canonical}"
  | none => pure ()
  if rawName == canonName then
    throw "alias cannot point to itself"
  if catalog.aliases.contains canonName then
    throw "alias chains are not allowed"
  if catalog.directModels.contains rawName then
    throw s!"{rawName} already has direct rates"
  if !catalog.directModels.contains canonName then
    throw s!"alias target has no direct rates: {canonName}"
  let record : AliasEvent := {
    raw := rawName, canonical := canonName, verifiedAt := ver, reason := rsn, sourceUrl := url?
  }
  let line := record.toCanonicalJson
  let updatedAliases := catalog.aliasEvents ++ [record]
  let digestLines :=
    (catalog.events.map fun e => e.toCanonicalJson true)
    ++ (updatedAliases.map AliasEvent.toCanonicalJson)
    ++ (catalog.unresolvedEvents.map UnresolvedEvent.toCanonicalJson)
  let newVer := "ledger-" ++ String.ofList ((Sha256.hashString (String.intercalate "\n" digestLines)).toList.take 12)
  return .append record line newVer

def planAppendUnresolved (catalog : Catalog) (model reason checkedAt sourceUrl : String) :
    Except String (AppendOutcome UnresolvedEvent) := do
  let name ← validateText (some (Lean.Json.str model)) "model"
  match catalog.aliases.get? name with
  | some a => throw s!"use canonical model {a.canonical}, not alias {name}"
  | none => pure ()
  if catalog.directModels.contains name then
    throw s!"{name} has direct rates and cannot be marked unresolved"
  let checked ← normalizeDateStrict checkedAt "checked_at"
  let rsn ← validateText (some (Lean.Json.str reason)) "reason" 500
  let url ← validateSourceUrl (some (Lean.Json.str sourceUrl)) "source_url"
  match catalog.unresolved.get? name with
  | some existing =>
      if checked < existing.checkedAt then
        throw "checked_at moved backwards"
      if checked == existing.checkedAt then
        if existing.reason == rsn && existing.sourceUrl == url then
          return .unchanged existing catalog.version
        else
          throw "conflicting unresolved recheck on the same date"
  | none => pure ()
  let earliest := match (catalog.unresolvedEvents.reverse.find? fun e => e.model == name) with
    | some ev => ev.since
    | none => checked
  let record : UnresolvedEvent := {
    model := name, since := earliest, reason := rsn, checkedAt := checked, sourceUrl := url
  }
  let line := record.toCanonicalJson
  let updatedUnres := catalog.unresolvedEvents ++ [record]
  let digestLines :=
    (catalog.events.map fun e => e.toCanonicalJson true)
    ++ (catalog.aliasEvents.map AliasEvent.toCanonicalJson)
    ++ (updatedUnres.map UnresolvedEvent.toCanonicalJson)
  let newVer := "ledger-" ++ String.ofList ((Sha256.hashString (String.intercalate "\n" digestLines)).toList.take 12)
  return .append record line newVer

-- ───────────────────────────────────────────────────────────────────────────
-- Audit Structures & Pure Finalizer (proved complete in Theorems.lean)
-- ───────────────────────────────────────────────────────────────────────────

def alertFingerprint (raw canonical reason : String) : String :=
  let payload := canonicalRawObject [
    ("canonicalModel", escapeJsonString canonical),
    ("model", escapeJsonString raw),
    ("reason", escapeJsonString reason)
  ]
  String.ofList ((Sha256.hashString payload).toList.take 16)

structure AuditGap where
  model : String
  canonicalModel : String
  reason : String
  allowlisted : Bool
  tokens : Nat
  unpricedTokens : Nat
  days : Nat
  dates : List String
  firstSeen : String
  lastSeen : String
  alertFingerprint : String
  deriving Repr, BEq, Inhabited

namespace AuditGap

def toJson (g : AuditGap) : Lean.Json :=
  Lean.Json.mkObj [
    ("model", Lean.Json.str g.model),
    ("canonicalModel", Lean.Json.str g.canonicalModel),
    ("reason", Lean.Json.str g.reason),
    ("allowlisted", Lean.Json.bool g.allowlisted),
    ("tokens", Lean.Json.num g.tokens),
    ("unpricedTokens", Lean.Json.num g.unpricedTokens),
    ("days", Lean.Json.num g.days),
    ("dates", Lean.Json.arr (g.dates.map Lean.Json.str).toArray),
    ("firstSeen", Lean.Json.str g.firstSeen),
    ("lastSeen", Lean.Json.str g.lastSeen),
    ("alertFingerprint", Lean.Json.str g.alertFingerprint)
  ]

end AuditGap

structure AuditSummary where
  records : Nat
  tokens : Nat
  pricedTokens : Nat
  unpricedTokens : Nat
  knownUnresolvedTokens : Nat
  attentionTokens : Nat
  unpricedModels : List String
  alertModels : List String
  attentionRequired : Bool
  deriving Repr, BEq, Inhabited

structure PricingAudit where
  catalogVersion : String
  ledgerDigest : String
  asOf : String
  summary : AuditSummary
  gaps : List AuditGap
  alerts : List AuditGap
  deriving Repr, BEq, Inhabited

private def dedupSorted (xs : List String) : List String :=
  let sorted := (xs.toArray.qsort (· < ·)).toList
  let rec go (prev? : Option String) : List String → List String
    | [] => []
    | x :: rest =>
        if prev? == some x then go prev? rest
        else x :: go (some x) rest
  go none sorted

/-- Pure audit finalizer ensuring `pricedTokens + unpricedTokens = totalTokens`
    (with defensive clamping if `rawUnpriced > totalTokens`) and exact alert filtering. -/
def finalizeAudit (catalog : Catalog) (asOf : String)
    (records totalTokens rawUnpriced : Nat) (rawGaps : List AuditGap) : PricingAudit :=
  let normalizedGaps := rawGaps.map fun g => { g with dates := dedupSorted g.dates }
  let sortedGaps := (normalizedGaps.toArray.qsort fun a b =>
    if a.unpricedTokens != b.unpricedTokens then a.unpricedTokens > b.unpricedTokens
    else if a.model != b.model then a.model < b.model
    else a.reason < b.reason).toList
  let alerts := sortedGaps.filter fun g => !g.allowlisted
  let allowlisted := sortedGaps.filter fun g => g.allowlisted
  let unpricedClamped := min rawUnpriced totalTokens
  let pricedTokens := totalTokens - unpricedClamped
  let summary : AuditSummary := {
    records := records
    tokens := totalTokens
    pricedTokens := pricedTokens
    unpricedTokens := unpricedClamped
    knownUnresolvedTokens := allowlisted.foldl (fun acc g => acc + g.unpricedTokens) 0
    attentionTokens := alerts.foldl (fun acc g => acc + g.unpricedTokens) 0
    unpricedModels := dedupSorted (sortedGaps.map AuditGap.model)
    alertModels := dedupSorted (alerts.map AuditGap.model)
    attentionRequired := !alerts.isEmpty
  }
  {
    catalogVersion := catalog.version
    ledgerDigest := catalog.digest
    asOf := asOf
    summary := summary
    gaps := sortedGaps
    alerts := alerts
  }

namespace PricingAudit

def toJson (a : PricingAudit) : Lean.Json :=
  Lean.Json.mkObj [
    ("schema", Lean.Json.str auditSchema),
    ("catalogVersion", Lean.Json.str a.catalogVersion),
    ("ledgerDigest", Lean.Json.str a.ledgerDigest),
    ("asOf", Lean.Json.str a.asOf),
    ("summary", Lean.Json.mkObj [
      ("records", Lean.Json.num a.summary.records),
      ("tokens", Lean.Json.num a.summary.tokens),
      ("pricedTokens", Lean.Json.num a.summary.pricedTokens),
      ("unpricedTokens", Lean.Json.num a.summary.unpricedTokens),
      ("knownUnresolvedTokens", Lean.Json.num a.summary.knownUnresolvedTokens),
      ("attentionTokens", Lean.Json.num a.summary.attentionTokens),
      ("unpricedModels", Lean.Json.arr (a.summary.unpricedModels.map Lean.Json.str).toArray),
      ("alertModels", Lean.Json.arr (a.summary.alertModels.map Lean.Json.str).toArray),
      ("attentionRequired", Lean.Json.bool a.summary.attentionRequired)
    ]),
    ("gaps", Lean.Json.arr (a.gaps.map AuditGap.toJson).toArray),
    ("alerts", Lean.Json.arr (a.alerts.map AuditGap.toJson).toArray)
  ]

end PricingAudit

/-- Standalone audit over an already-built `usage.json` payload. -/
def auditUsagePayload (catalog : Catalog) (payload : Lean.Json) (asOf? : Option String := none) :
    Except String PricingAudit := do
  let obj ← match payload with
    | .obj m => pure m
    | _ => throw "usage payload must be an object with days[]"
  let daysArr ← match obj.get? "days" with
    | some (.arr a) => pure a
    | _ => throw "usage payload must be an object with days[]"
  let asOfRaw ← match asOf? with
    | some d => pure d
    | none =>
        let gen := JsonStrict.strField obj "generatedAt"
        if gen.length >= 10 then pure (String.ofList (gen.toList.take 10))
        else throw "as_of is required when generatedAt is absent"
  let asOf ← normalizeDateStrict asOfRaw "as_of"

  let mut gapMap : Std.TreeMap.Raw String AuditGap compare := {}
  let mut records := 0
  let mut totalTokens := 0
  let mut totalUnpriced := 0

  let addGap (m : Std.TreeMap.Raw String AuditGap compare)
      (dateKey raw canon reason : String) (tok unp : Nat) (allowlisted : Bool) :
      Std.TreeMap.Raw String AuditGap compare :=
    let key := s!"{raw}\x00{canon}\x00{reason}\x00{allowlisted}"
    match m.get? key with
    | some g =>
        let updated : AuditGap := { g with
          tokens := g.tokens + tok
          unpricedTokens := g.unpricedTokens + unp
          days := g.days + 1
          dates := dateKey :: g.dates
          firstSeen := if dateKey < g.firstSeen then dateKey else g.firstSeen
          lastSeen := if dateKey > g.lastSeen then dateKey else g.lastSeen
        }
        m.insert key updated
    | none =>
        let fresh : AuditGap := {
          model := raw, canonicalModel := canon, reason := reason, allowlisted := allowlisted,
          tokens := tok, unpricedTokens := unp, days := 1, dates := [dateKey],
          firstSeen := dateKey, lastSeen := dateKey,
          alertFingerprint := alertFingerprint raw canon reason
        }
        m.insert key fresh

  let pinnedRateProblem (ev : RateEvent) (mObj : Std.TreeMap.Raw String Lean.Json compare) (tokens : Nat) : Option String :=
    let i? := mObj.get? "input"
    let o? := mObj.get? "output"
    let cr? := mObj.get? "cacheRead"
    let cw? := mObj.get? "cacheWrite"
    let anyNull := match i?, o?, cr?, cw? with
      | some (.num _), some (.num _), some (.num _), some (.num _) => false
      | _, _, _, _ => true
    if anyNull then some "token_components_incomplete"
    else
      let inp := JsonStrict.nonnegInt i?
      let outp := JsonStrict.nonnegInt o?
      let cr := JsonStrict.nonnegInt cr?
      let cw := JsonStrict.nonnegInt cw?
      if inp + outp + cr + cw != tokens then some "token_components_incomplete"
      else if cr > 0 && ev.rates.cacheRead.isNone then some "missing_rate_component"
      else if cw > 0 && ev.rates.cacheCreate.isNone then some "missing_rate_component"
      else none

  for dayVal in daysArr do
    let .obj dObj := dayVal | continue
    let dateRaw := JsonStrict.strField dObj "date"
    let dateKey ← normalizeDateStrict dateRaw "days[].date"
    for mVal in JsonStrict.arrField dObj "models" do
      let .obj mObj := mVal | continue
      let tokens := JsonStrict.nonnegInt (mObj.get? "tokens")
      if tokens == 0 then continue
      records := records + 1
      totalTokens := totalTokens + tokens
      let raw1 := JsonStrict.strField mObj "name"
      let raw2 := if raw1.trimAscii.toString.isEmpty then JsonStrict.strField mObj "model" else raw1
      let raw := let t := raw2.trimAscii.toString; if t.isEmpty then "unknown" else t
      let canon := catalog.canonical raw
      let family := JsonStrict.strField mObj "family"
      let unresolvedFresh := catalog.unresolved.contains canon && (catalog.resolve canon (some dateKey)).isNone
      let costDec := JsonStrict.safeDecimal (mObj.get? "cost")
      let hasPositiveCost := costDec.isPos
      let isUnpricedBool := mObj.get? "unpriced" == some (Lean.Json.bool true)
      let gwIsNull := match mObj.get? "gateway" with | none | some .null => true | _ => false
      let extIsNull := match mObj.get? "external" with | none | some .null => true | _ => false
      let hasRequests := match mObj.get? "requests" with | none | some .null => false | _ => true
      let mut parts : List (Nat × String × Bool) := []

      if family == "Codex" then
        let gatewayTotal := match mObj.get? "gatewayTokens" with
          | none | some .null => 0
          | other => JsonStrict.nonnegInt other
        let externalTokens := min (JsonStrict.nonnegInt (mObj.get? "externalTokens")) gatewayTotal
        let localTokens := if tokens >= gatewayTotal then tokens - gatewayTotal else 0
        let accountTokens := if gatewayTotal >= externalTokens then gatewayTotal - externalTokens else 0
        if tokens < gatewayTotal then
          parts := parts ++ [(tokens, "inconsistent_source_split", false)]
        if localTokens > 0 then
          match catalog.resolve raw (some dateKey) with
          | none =>
              parts := parts ++ [(localTokens, if unresolvedFresh then "known_unresolved" else "missing_rate", unresolvedFresh)]
          | some ev =>
              match pinnedRateProblem ev mObj tokens with
              | some prob => parts := parts ++ [(localTokens, prob, false)]
              | none => pure ()
        if accountTokens > 0 && gwIsNull then
          parts := parts ++ [(accountTokens, "missing_gateway_charge", false)]
        if externalTokens > 0 && extIsNull then
          parts := parts ++ [(externalTokens, "missing_external_rate", false)]
      else if family == "Claude" then
        match catalog.resolve raw (some dateKey) with
        | none =>
            if unresolvedFresh then
              parts := parts ++ [(tokens, "known_unresolved", true)]
            else if !hasPositiveCost || isUnpricedBool then
              parts := parts ++ [(tokens, "missing_rate", false)]
        | some ev =>
            match pinnedRateProblem ev mObj tokens with
            | some prob =>
                if !hasPositiveCost || isUnpricedBool then
                  parts := parts ++ [(tokens, prob, false)]
            | none => pure ()
      else if family == "Gemini" then
        let rate? := catalog.resolve raw (some dateKey)
        if !hasRequests then
          match rate? with
          | none =>
              parts := parts ++ [(tokens, if unresolvedFresh then "known_unresolved" else "missing_rate", unresolvedFresh)]
          | some ev =>
              match pinnedRateProblem ev mObj tokens with
              | some prob => parts := parts ++ [(tokens, prob, false)]
              | none => pure ()
        else
          let externalTokens := min (JsonStrict.nonnegInt (mObj.get? "externalTokens")) tokens
          let accountTokens := tokens - externalTokens
          match rate? with
          | some ev =>
              match pinnedRateProblem ev mObj tokens with
              | some prob =>
                  if !hasPositiveCost || isUnpricedBool then
                    parts := parts ++ [(tokens, prob, false)]
              | none => pure ()
          | none =>
              if isUnpricedBool || !hasPositiveCost then
                parts := parts ++ [(tokens, if unresolvedFresh then "known_unresolved" else "missing_rate", unresolvedFresh)]
          if externalTokens > 0 && extIsNull then
            parts := parts ++ [(externalTokens, "missing_external_rate", false)]
          if accountTokens > 0 && gwIsNull && !hasPositiveCost then
            parts := parts ++ [(accountTokens, "missing_gateway_charge", false)]
      else if hasRequests then
        let externalTokens := min (JsonStrict.nonnegInt (mObj.get? "externalTokens")) tokens
        let accountTokens := tokens - externalTokens
        if isUnpricedBool && extIsNull && externalTokens == 0 then
          parts := parts ++ [(tokens, "inconsistent_source_split", false)]
        if externalTokens > 0 && extIsNull then
          parts := parts ++ [(externalTokens, "missing_external_rate", false)]
        if accountTokens > 0 && gwIsNull && !hasPositiveCost then
          parts := parts ++ [(accountTokens, "missing_gateway_charge", false)]

      if !parts.isEmpty then
        let partSum := parts.foldl (fun acc p => acc + p.1) 0
        let (finalParts, unpTotal) :=
          if partSum > tokens then ([(tokens, "inconsistent_source_split", false)], tokens)
          else (parts, partSum)
        totalUnpriced := totalUnpriced + unpTotal
        for (cnt, reason, allow) in finalParts do
          gapMap := addGap gapMap dateKey raw canon reason tokens cnt allow

  let gapList := gapMap.toList.map Prod.snd
  return finalizeAudit catalog asOf records totalTokens totalUnpriced gapList

/-- Build baseline JSON from an audit result. -/
def buildBaselineJson (audit : PricingAudit) : Lean.Json :=
  let alertsJson := audit.alerts.map fun a =>
    Lean.Json.mkObj [
      ("alertFingerprint", Lean.Json.str a.alertFingerprint),
      ("model", Lean.Json.str a.model),
      ("canonicalModel", Lean.Json.str a.canonicalModel),
      ("reason", Lean.Json.str a.reason),
      ("tokens", Lean.Json.num a.tokens),
      ("unpricedTokens", Lean.Json.num a.unpricedTokens)
    ]
  Lean.Json.mkObj [
    ("schema", Lean.Json.str baselineSchema),
    ("asOf", Lean.Json.str audit.asOf),
    ("alerts", Lean.Json.arr alertsJson.toArray)
  ]

/-- Compare current audit alerts against a previously saved baseline JSON. -/
def compareWithBaselineJson (audit : PricingAudit) (baseline : Lean.Json) : Except String Lean.Json := do
  let obj ← match baseline with
    | .obj m => pure m
    | _ => throw "invalid pricing baseline"
  if JsonStrict.strField obj "schema" != baselineSchema then
    throw "invalid pricing baseline"
  let prevAlertsArr ← match obj.get? "alerts" with
    | some (.arr a) => pure a
    | _ => throw "invalid pricing baseline"
  let mut prevMap : Std.TreeMap.Raw String (Std.TreeMap.Raw String Lean.Json compare) compare := {}
  for item in prevAlertsArr do
    match item with
    | .obj m =>
        let fp := JsonStrict.strField m "alertFingerprint"
        if !fp.isEmpty then
          prevMap := prevMap.insert fp m
    | _ => pure ()
  let mut currMap : Std.TreeMap.Raw String AuditGap compare := {}
  for a in audit.alerts do
    currMap := currMap.insert a.alertFingerprint a

  let mut newList : Array Lean.Json := #[]
  let mut worsenedList : Array Lean.Json := #[]
  let mut unchangedList : Array Lean.Json := #[]
  let mut resolvedList : Array Lean.Json := #[]

  for (fp, now) in currMap.toList do
    match prevMap.get? fp with
    | none => newList := newList.push now.toJson
    | some old =>
        let oldTok := JsonStrict.nonnegInt (old.get? "unpricedTokens")
        let nowTok := now.unpricedTokens
        let oldTotal := max 1 (JsonStrict.nonnegInt (old.get? "tokens"))
        let nowTotal := max 1 now.tokens
        if nowTok > oldTok || (nowTok > 0 && nowTok * oldTotal > oldTok * nowTotal) then
          match now.toJson with
          | .obj m =>
              worsenedList := worsenedList.push (Lean.Json.obj (m.insert "previousUnpricedTokens" (Lean.Json.num oldTok)))
          | other => worsenedList := worsenedList.push other
        else
          unchangedList := unchangedList.push now.toJson

  for (fp, old) in prevMap.toList do
    if !currMap.contains fp then
      resolvedList := resolvedList.push (Lean.Json.obj old)

  let notify := !newList.isEmpty || !worsenedList.isEmpty
  return Lean.Json.mkObj [
    ("new", Lean.Json.arr newList),
    ("worsened", Lean.Json.arr worsenedList),
    ("unchanged", Lean.Json.arr unchangedList),
    ("resolved", Lean.Json.arr resolvedList),
    ("notify", Lean.Json.bool notify)
  ]

end LedgerCore
