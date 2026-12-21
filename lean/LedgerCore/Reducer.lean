/-
Pure deterministic reducer: `data/**` + `scripts/pricing/data/**` → `(publicLedger, pricingAudit)`.

Zero network calls, zero mutation of inputs, exact decimal arithmetic, and
structurally clean helpers proved invariant in `LedgerCore/Theorems.lean`.
-/
import Lean.Data.Json
import LedgerCore.Exact
import LedgerCore.Date
import LedgerCore.Sha256
import LedgerCore.JsonStrict
import LedgerCore.Models
import LedgerCore.Pricing

namespace LedgerCore

def machineSchemaVersion : Nat := 5
def accountSchemaVersion : Nat := 1
def legacyResidualModel : String := "Legacy collector residual"
def rateWindowDays : Nat := 31

-- ───────────────────────────────────────────────────────────────────────────
-- Anchored 31-day External Quota Estimator (proved future-immutable)
-- ───────────────────────────────────────────────────────────────────────────

/-- One primary One API row observed on `date` for a single canonical model. -/
structure PrimaryRateSample where
  date : String
  isOpencode : Bool
  quota : Nat
  tokens : Nat
  deriving Repr, BEq, Inhabited

/-- Pure trailing-window primary quota/token ratio `(quota, tokens)` over `[winStart, dateKey]`.
    Prefers OpenCode (`isOpencode = true`) calls when present; otherwise uses all primary rows. -/
def windowRateFraction (entries : List PrimaryRateSample) (winStart dateKey : String) : Option (Nat × Nat) :=
  let (ocQ, ocT, allQ, allT) :=
    entries.foldl (fun (ocQ, ocT, allQ, allT) s =>
      if winStart <= s.date && s.date <= dateKey then
        let allQ' := allQ + s.quota
        let allT' := allT + s.tokens
        if s.isOpencode then (ocQ + s.quota, ocT + s.tokens, allQ', allT')
        else (ocQ, ocT, allQ', allT')
      else
        (ocQ, ocT, allQ, allT)
    ) (0, 0, 0, 0)
  if ocT > 0 then some (ocQ, ocT)
  else if allT > 0 then some (allQ, allT)
  else none

/-- Fallback full-history primary quota/token ratio when the trailing 31-day window has no primary rows. -/
def historyRateFraction (entries : List PrimaryRateSample) : Option (Nat × Nat) :=
  let (ocQ, ocT, allQ, allT) :=
    entries.foldl (fun (ocQ, ocT, allQ, allT) s =>
      let allQ' := allQ + s.quota
      let allT' := allT + s.tokens
      if s.isOpencode then (ocQ + s.quota, ocT + s.tokens, allQ', allT')
      else (ocQ, ocT, allQ', allT')
    ) (0, 0, 0, 0)
  if ocT > 0 then some (ocQ, ocT)
  else if allT > 0 then some (allQ, allT)
  else none

/-- Anchored quota/token fraction for `(entries, dateKey)`. -/
def estimateQuotaFraction (entries : List PrimaryRateSample) (dateKey : String) : Option (Nat × Nat) :=
  let winStart := shiftDayStr dateKey (-(Int.ofNat (rateWindowDays - 1)))
  match windowRateFraction entries winStart dateKey with
  | some frac => some frac
  | none => historyRateFraction entries

-- ───────────────────────────────────────────────────────────────────────────
-- Pure Model Output Row Construction (proved token-conserving)
-- ───────────────────────────────────────────────────────────────────────────

/-- Verified emitted model record with explicit disjoint components or nullable legacy components. -/
structure ModelOutput where
  family : String
  name : String
  tokens : Nat
  cost : Decimal
  components : Option TokenVec
  unpriced : Bool
  gateway : Option Decimal
  external : Option Decimal
  reasoning : Option Nat
  reasoningPartial : Bool := false
  requests : Option Nat := none
  deriving Repr, BEq, Inhabited

namespace ModelOutput

/-- Construct a measured-component `ModelOutput` whose `tokens` is structurally `t.total`. -/
def ofMeasured (family name : String) (t : TokenVec) (cost : Decimal)
    (unpriced : Bool) (gateway external : Option Decimal)
    (reasoning : Option Nat) (reasoningPartial : Bool) (requests : Option Nat) : ModelOutput :=
  { family, name
    tokens := t.total
    cost
    components := some t
    unpriced, gateway, external, reasoning, reasoningPartial, requests }

def cache? (m : ModelOutput) : Option Nat :=
  m.components.map TokenVec.cache

def toJson (m : ModelOutput) : Lean.Json :=
  let optNat : Option Nat → Lean.Json
    | some n => Lean.Json.num n
    | none => Lean.Json.null
  let optDec : Option Decimal → Lean.Json
    | some d => Lean.Json.num d.toJsonNumber
    | none => Lean.Json.null
  let (cacheJ, inpJ, outJ, crJ, cwJ) := match m.components with
    | some t =>
        (Lean.Json.num t.cache, Lean.Json.num t.input, Lean.Json.num t.output,
         Lean.Json.num t.cacheRead, Lean.Json.num t.cacheWrite)
    | none => (.null, .null, .null, .null, .null)
  let base : List (String × Lean.Json) := [
    ("family", Lean.Json.str m.family),
    ("name", Lean.Json.str m.name),
    ("tokens", Lean.Json.num m.tokens),
    ("cost", Lean.Json.num m.cost.toJsonNumber),
    ("cache", cacheJ),
    ("input", inpJ),
    ("output", outJ),
    ("cacheRead", crJ),
    ("cacheWrite", cwJ),
    ("unpriced", Lean.Json.bool m.unpriced),
    ("gateway", optDec m.gateway),
    ("external", optDec m.external),
    ("reasoning", optNat m.reasoning)
  ]
  let withReqs := match m.requests with
    | some r => base ++ [("requests", Lean.Json.num r)]
    | none => base
  let withPartial := if m.reasoningPartial then withReqs ++ [("reasoningPartial", Lean.Json.bool true)] else withReqs
  Lean.Json.mkObj withPartial

end ModelOutput

-- ───────────────────────────────────────────────────────────────────────────
-- Internal Accumulators
-- ───────────────────────────────────────────────────────────────────────────

private structure LocalAcc where
  tokens : TokenVec := TokenVec.zero
  reasoning : Nat := 0
  hasReasoning : Bool := false
  reasoningPartial : Bool := false
  deriving Inhabited

private structure GwAcc where
  tokens : TokenVec := TokenVec.zero
  requests : Nat := 0
  primaryRequests : Nat := 0
  primaryTokens : Nat := 0
  primaryQuota : Nat := 0
  externalTokens : Nat := 0
  externalQuota : Nat := 0
  externalUnpriced : Bool := false
  deriving Inhabited

private def parseTokenVec (obj : Std.TreeMap.Raw String Lean.Json compare) : TokenVec :=
  { input := JsonStrict.nonnegInt (obj.get? "input")
    output := JsonStrict.nonnegInt (obj.get? "output")
    cacheRead := JsonStrict.nonnegInt (obj.get? "cache_read")
    cacheWrite := JsonStrict.nonnegInt (obj.get? "cache_write") }

private def validIsoDateStr (s : String) : String :=
  let t := s.trimAscii.toString
  match IsoDate.parse? t with
  | some d => if d.toString == t then t else ""
  | none => ""

-- ───────────────────────────────────────────────────────────────────────────
-- File Loading & Schema Validation
-- ───────────────────────────────────────────────────────────────────────────

private def readStrictJsonObj (path : System.FilePath) : IO (Except String (Std.TreeMap.Raw String Lean.Json compare)) := do
  let content ← try
    IO.FS.readFile path
  catch err =>
    return .error s!"invalid JSON in {path}: {err}"
  match Lean.Json.parse content with
  | .ok (.obj m) => return .ok m
  | .ok _ => return .error s!"expected JSON object in {path}"
  | .error err => return .error s!"invalid JSON in {path}: {err}"

def loadGatewayAliases (pricingDir : System.FilePath) : IO (Except String (Std.TreeMap.Raw String String compare)) := do
  let path := pricingDir / "gateway_aliases.json"
  if !(← path.pathExists) then
    return .ok {}
  match ← readStrictJsonObj path with
  | .error e => return .error e
  | .ok obj =>
      match obj.get? "aliases" with
      | some (.obj m) =>
          let mut out : Std.TreeMap.Raw String String compare := {}
          for (k, v) in m.toList do
            match v with
            | .str s => out := out.insert k s
            | _ => pure ()
          return .ok out
      | _ => return .error s!"gateway alias file has no aliases object: {path}"

def loadMachineLedgers (dataDir : System.FilePath) : IO (Except String (List (Std.TreeMap.Raw String Lean.Json compare))) := do
  let machinesDir := dataDir / "machines"
  if !(← machinesDir.isDir) then
    return .ok []
  let entries ← machinesDir.readDir
  let jsonFiles := (entries.toList.filter fun e => e.fileName.endsWith ".json")
    |>.toArray.qsort (fun a b => a.fileName < b.fileName)
  let mut ledgers : Array (Std.TreeMap.Raw String Lean.Json compare) := #[]
  let mut seenIds : Std.TreeMap.Raw String Unit compare := {}
  let mut activeHosts : Std.TreeMap.Raw String String compare := {}
  for entry in jsonFiles do
    let path := entry.path
    let stem := String.ofList (entry.fileName.toList.take (entry.fileName.length - 5))
    let payload ← match ← readStrictJsonObj path with
      | .ok m => pure m
      | .error e => return .error e
    if payload.get? "schema_version" != some (Lean.Json.num machineSchemaVersion) then
      return .error s!"{path}: unsupported machine schema_version"
    let machineId := (JsonStrict.strField payload "machine_id").trimAscii.toString
    if machineId.isEmpty || machineId != stem then
      return .error s!"{path}: machine_id '{machineId}' must match filename '{stem}'"
    if seenIds.contains machineId then
      return .error s!"duplicate machine_id: {machineId}"
    seenIds := seenIds.insert machineId ()
    let tz := (JsonStrict.strField payload "timezone").trimAscii.toString
    try
      let _ ← resolveZoneRules tz
    catch err =>
      return .error s!"{path}: {err}"
    let retired := JsonStrict.boolField payload "retired" false
    let hostname := (JsonStrict.strField payload "hostname").trimAscii.toString
    if !retired && !hostname.isEmpty then
      match activeHosts.get? hostname with
      | some prior =>
          if prior != machineId then
            return .error s!"duplicate active hostname '{hostname}' across '{prior}' and '{machineId}'"
      | none =>
          activeHosts := activeHosts.insert hostname machineId
    ledgers := ledgers.push payload
  return .ok ledgers.toList

def loadAccountLedger (dataDir : System.FilePath) (name : String) :
    IO (Except String (Option (Std.TreeMap.Raw String Lean.Json compare))) := do
  let path := dataDir / "accounts" / s!"{name}.json"
  if !(← path.pathExists) then
    return .ok none
  match ← readStrictJsonObj path with
  | .error e => return .error e
  | .ok payload =>
      if payload.get? "schema_version" != some (Lean.Json.num accountSchemaVersion) then
        return .error s!"{path}: unsupported account schema_version"
      return .ok (some payload)

-- ───────────────────────────────────────────────────────────────────────────
-- Source Freshness Calculation
-- ───────────────────────────────────────────────────────────────────────────

private def lagDays? (referenceDay windowEnd : String) : Option Nat :=
  match IsoDate.parse? referenceDay, IsoDate.parse? windowEnd with
  | some r, some w =>
      let diff := IsoDate.diffDays r w
      some (if diff > 0 then diff.toNat else 0)
  | _, _ => none

private def optNatJson : Option Nat → Lean.Json
  | some n => Lean.Json.num n
  | none => Lean.Json.null

private def computeSourcesJson
    (machines : List (Std.TreeMap.Raw String Lean.Json compare))
    (oneapi? cursor? : Option (Std.TreeMap.Raw String Lean.Json compare))
    (referenceDay : String)
    (tzRules : Std.Time.TimeZone.ZoneRules) : Lean.Json := Id.run do
  let activeMachines := machines.filter fun m => !JsonStrict.boolField m "retired" false

  let localSourceStatus (field incompleteErr : String) : Lean.Json := Id.run do
    if activeMachines.isEmpty then
      return Lean.Json.mkObj [
        ("status", .str "fresh"),
        ("attempted_at", .str ""),
        ("last_success_at", .str ""),
        ("window_end", .str referenceDay),
        ("lag_days", .num 0),
        ("error", .str "")
      ]
    let mut oldest? : Option (Instant × String) := none
    let mut anyIncomplete := false
    for m in activeMachines do
      let rawTs := JsonStrict.strField m "collected_at"
      match Instant.parse? rawTs (some tzRules) with
      | some inst =>
          let formatted := inst.formatInZone tzRules
          match oldest? with
          | none => oldest? := some (inst, formatted)
          | some (bestInst, _) =>
              if compare inst bestInst == .lt then
                oldest? := some (inst, formatted)
      | none => pure ()
      match JsonStrict.objField? m field with
      | some metaObj =>
          if metaObj.get? "scan_complete" == some (.bool false) then
            anyIncomplete := true
      | none => pure ()
    let (oldestIso, windowEnd) := match oldest? with
      | some (inst, iso) => (iso, (inst.localDateInZone tzRules).toString)
      | none => ("", "")
    let lag := lagDays? referenceDay windowEnd
    let isStale := anyIncomplete || windowEnd.isEmpty || (match lag with | some l => l > 0 | none => false)
    return Lean.Json.mkObj [
      ("status", .str (if isStale then "stale" else "fresh")),
      ("attempted_at", .str oldestIso),
      ("last_success_at", .str oldestIso),
      ("window_end", .str windowEnd),
      ("lag_days", optNatJson lag),
      ("error", .str (if anyIncomplete then incompleteErr else ""))
    ]

  let normalizeAccountStatus (acc? : Option (Std.TreeMap.Raw String Lean.Json compare)) (includeLastEvent : Bool) : Lean.Json :=
    let st := match acc? with
      | some a => (JsonStrict.objField? a "status").getD {}
      | none => {}
    let winEnd := validIsoDateStr (JsonStrict.strField st "window_end")
    let lag := lagDays? referenceDay winEnd
    let rawSt0 := JsonStrict.strField st "status"
    let rawSt1 := if rawSt0.isEmpty then (if winEnd.isEmpty then "failed" else "fresh") else rawSt0
    let finalSt :=
      if rawSt1 == "fresh" && (winEnd.isEmpty || (match lag with | some l => l > 0 | none => false)) then "stale"
      else rawSt1
    let base : List (String × Lean.Json) := [
      ("status", .str finalSt),
      ("attempted_at", .str (JsonStrict.strField st "attempted_at")),
      ("last_success_at", .str (JsonStrict.strField st "last_success_at")),
      ("window_end", .str winEnd),
      ("lag_days", optNatJson lag),
      ("error", .str (JsonStrict.strField st "error"))
    ]
    let lastEv := validIsoDateStr (JsonStrict.strField st "last_event_day")
    let full := if includeLastEvent && !lastEv.isEmpty then base ++ [("last_event_day", .str lastEv)] else base
    Lean.Json.mkObj full

  let codexSrc := localSourceStatus "codex" "codex_scan_incomplete"
  let agSrc := localSourceStatus "antigravity" "antigravity_scan_incomplete"
  let oneapiSrc := normalizeAccountStatus oneapi? false
  let cursorSrc := normalizeAccountStatus cursor? true
  Lean.Json.mkObj [
    ("codex", codexSrc),
    ("antigravity", agSrc),
    ("claude", oneapiSrc),
    ("cursor", cursorSrc),
    ("oneapi", oneapiSrc)
  ]

-- ───────────────────────────────────────────────────────────────────────────
-- Main Pure Deterministic Reducer
-- ───────────────────────────────────────────────────────────────────────────

private def addLocalEntry
    (bucket : Std.TreeMap.Raw String (Std.TreeMap.Raw String LocalAcc compare) compare)
    (day name : String)
    (item : Std.TreeMap.Raw String Lean.Json compare)
    (trackReasoning : Bool) :
    Std.TreeMap.Raw String (Std.TreeMap.Raw String LocalAcc compare) compare :=
  let dayMap := bucket.getD day {}
  let prev := dayMap.getD name {}
  let tv := parseTokenVec item
  let (reas, hasReas, reasPartial) :=
    if !trackReasoning then (prev.reasoning, prev.hasReasoning, prev.reasoningPartial)
    else
      let explicitPartial := JsonStrict.boolField item "reasoning_partial" false
      match item.get? "reasoning" with
      | some (.num _) =>
          (prev.reasoning + JsonStrict.nonnegInt (item.get? "reasoning"), true, prev.reasoningPartial || explicitPartial)
      | _ =>
          let missOnOut := tv.output > 0
          (prev.reasoning, prev.hasReasoning, prev.reasoningPartial || missOnOut || explicitPartial)
  let next : LocalAcc := {
    tokens := prev.tokens + tv
    reasoning := reas
    hasReasoning := hasReas
    reasoningPartial := reasPartial
  }
  bucket.insert day (dayMap.insert name next)

private def collectExternalRows
    (machines : List (Std.TreeMap.Raw String Lean.Json compare)) :
    Array (String × Std.TreeMap.Raw String Lean.Json compare) := Id.run do
  let mut rows : Array (String × Std.TreeMap.Raw String Lean.Json compare) := #[]
  for m in machines do
    let some ext := JsonStrict.objField? m "external" | continue
    for srcName in ["opencode", "dsh"] do
      let some blk := JsonStrict.objField? ext srcName | continue
      for dVal in JsonStrict.arrField blk "daily" do
        let .obj dObj := dVal | continue
        let day := validIsoDateStr (JsonStrict.strField dObj "date")
        if day.isEmpty then continue
        for mVal in JsonStrict.arrField dObj "models" do
          let .obj mObj := mVal | continue
          rows := rows.push (day, mObj)
    for dVal in JsonStrict.arrField ext "backfill" do
      let .obj dObj := dVal | continue
      let day := validIsoDateStr (JsonStrict.strField dObj "date")
      if day.isEmpty then continue
      for mVal in JsonStrict.arrField dObj "models" do
        let .obj mObj := mVal | continue
        rows := rows.push (day, mObj)
  rows

private def sortModels (xs : List ModelOutput) : List ModelOutput :=
  (xs.toArray.qsort fun a b =>
    if a.tokens != b.tokens then a.tokens > b.tokens
    else a.name < b.name).toList

/-- Pure reducer from loaded inputs + resolved timezone rules → `(publicLedgerJson, PricingAudit)`. -/
def reducePure
    (catalog : Catalog)
    (gatewayAliases : Std.TreeMap.Raw String String compare)
    (machines : List (Std.TreeMap.Raw String Lean.Json compare))
    (oneapi? cursor? claudeLegacy? : Option (Std.TreeMap.Raw String Lean.Json compare))
    (timezone : String)
    (tzRules : Std.Time.TimeZone.ZoneRules)
    (nowFallback : Instant)
    (generatedAtOverride? : Option String := none) :
    Except String (Lean.Json × PricingAudit) := do

  -- 1. Aggregate local Codex + Antigravity across all machines (active + retired).
  let mut localCodex : Std.TreeMap.Raw String (Std.TreeMap.Raw String LocalAcc compare) compare := {}
  let mut localClaude : Std.TreeMap.Raw String (Std.TreeMap.Raw String LocalAcc compare) compare := {}
  let mut localGemini : Std.TreeMap.Raw String (Std.TreeMap.Raw String LocalAcc compare) compare := {}
  let mut localOther : Std.TreeMap.Raw String (Std.TreeMap.Raw String LocalAcc compare) compare := {}
  let mut legacyResiduals : Std.TreeMap.Raw String Decimal compare := {}

  for m in machines do
    match JsonStrict.objField? m "codex" with
    | some codexBlk =>
        for dVal in JsonStrict.arrField codexBlk "daily" do
          let .obj dObj := dVal | continue
          let day := validIsoDateStr (JsonStrict.strField dObj "date")
          if day.isEmpty then continue
          for mVal in JsonStrict.arrField dObj "models" do
            let .obj item := mVal | continue
            let name := (JsonStrict.strField item "model").trimAscii.toString
            if name.isEmpty then continue
            let tv := parseTokenVec item
            if name == legacyResidualModel && tv.total == 0 then
              let prev := legacyResiduals.getD day Decimal.zero
              legacyResiduals := legacyResiduals.insert day (prev + JsonStrict.safeDecimal (item.get? "legacy_cost"))
              continue
            if tv.total == 0 then continue
            localCodex := addLocalEntry localCodex day name item true
    | none => pure ()

    match JsonStrict.objField? m "antigravity" with
    | some agBlk =>
        for dVal in JsonStrict.arrField agBlk "daily" do
          let .obj dObj := dVal | continue
          let day := validIsoDateStr (JsonStrict.strField dObj "date")
          if day.isEmpty then continue
          for mVal in JsonStrict.arrField dObj "models" do
            let .obj item := mVal | continue
            let name := canonicalGatewayName (JsonStrict.strField item "model")
            let tv := parseTokenVec item
            if name.isEmpty || tv.total == 0 then continue
            match classifyGatewayOwner name with
            | .codex => localCodex := addLocalEntry localCodex day name item true
            | .claude => localClaude := addLocalEntry localClaude day name item false
            | .gemini => localGemini := addLocalEntry localGemini day name item false
            | _ => localOther := addLocalEntry localOther day name item false
    | none => pure ()

  -- 2. Primary gateway rows from data/accounts/oneapi.json + estimator index.
  let mut primaryByDay : Std.TreeMap.Raw String (Array (Std.TreeMap.Raw String Lean.Json compare)) compare := {}
  match oneapi? with
  | some oa =>
      for dVal in JsonStrict.arrField oa "daily" do
        let .obj dObj := dVal | continue
        let day := validIsoDateStr (JsonStrict.strField dObj "date")
        if day.isEmpty then continue
        let mut rows : Array (Std.TreeMap.Raw String Lean.Json compare) := #[]
        for rVal in JsonStrict.arrField dObj "rows" do
          let .obj rObj := rVal | continue
          rows := rows.push rObj
        if !rows.isEmpty then
          primaryByDay := primaryByDay.insert day rows
  | none => pure ()

  let mut samplesByModel : Std.TreeMap.Raw String (Array PrimaryRateSample) compare := {}
  let mut knownNames : Std.TreeMap.Raw String Unit compare := {}
  let mut byWords : Std.TreeMap.Raw String (Std.TreeMap.Raw String Unit compare) compare := {}
  for (day, rows) in primaryByDay.toList do
    for row in rows do
      let name := canonicalGatewayName (JsonStrict.strField row "model")
      if name.isEmpty then continue
      knownNames := knownNames.insert name ()
      let wKey := String.intercalate "\x00" (modelWords name)
      let prevSet := byWords.getD wKey {}
      byWords := byWords.insert wKey (prevSet.insert name ())
      let tv := parseTokenVec row
      if tv.total == 0 then continue
      let isOc := (JsonStrict.strField row "source").trimAscii.toString.isEmpty
      let sample : PrimaryRateSample := {
        date := day, isOpencode := isOc,
        quota := JsonStrict.nonnegInt (row.get? "quota"),
        tokens := tv.total
      }
      samplesByModel := samplesByModel.insert name ((samplesByModel.getD name #[]).push sample)

  let resolveExtName (rawModel : String) : String :=
    let aliased := applyGatewayAlias rawModel gatewayAliases
    let name := canonicalGatewayName aliased
    if name.isEmpty then "unknown"
    else if knownNames.contains name then name
    else
      let wKey := String.intercalate "\x00" (modelWords name)
      match byWords.get? wKey with
      | some s =>
          match s.toList with
          | [(only, _)] => only
          | _ => name
      | none => name

  -- Combine primary + external gateway rows per `(day, ownerKey, model)`.
  -- Key format: `ownerStr ++ "\x00" ++ model`
  let mut gatewayByDay : Std.TreeMap.Raw String (Std.TreeMap.Raw String GwAcc compare) compare := {}
  let mut rateCache : Std.TreeMap.Raw String (Option (Nat × Nat)) compare := {}

  let updateGw (gbd : Std.TreeMap.Raw String (Std.TreeMap.Raw String GwAcc compare) compare)
      (day ownerStr name : String) (f : GwAcc → GwAcc) :
      Std.TreeMap.Raw String (Std.TreeMap.Raw String GwAcc compare) compare :=
    let dMap := gbd.getD day {}
    let k := ownerStr ++ "\x00" ++ name
    let cur := dMap.getD k {}
    gbd.insert day (dMap.insert k (f cur))

  for (day, rows) in primaryByDay.toList do
    for row in rows do
      let name := canonicalGatewayName (JsonStrict.strField row "model")
      if name.isEmpty then continue
      let owner : Owner := match classifyGatewayOwner name with | .unclassified => .oneapi | o => o
      let tv := parseTokenVec row
      let reqs := JsonStrict.nonnegInt (row.get? "requests")
      let quota := JsonStrict.nonnegInt (row.get? "quota")
      if tv.total == 0 && reqs == 0 && quota == 0 then continue
      gatewayByDay := updateGw gatewayByDay day owner.toString name fun acc => { acc with
        tokens := acc.tokens + tv
        requests := acc.requests + reqs
        primaryRequests := acc.primaryRequests + reqs
        primaryTokens := acc.primaryTokens + tv.total
        primaryQuota := acc.primaryQuota + quota
      }

  for (day, item) in collectExternalRows machines do
    let tv := parseTokenVec item
    if tv.total == 0 then continue
    let name := resolveExtName (JsonStrict.strField item "model")
    let owner : Owner := match classifyGatewayOwner name with | .unclassified => .oneapi | o => o
    let cacheKey := day ++ "\x00" ++ name
    let frac? : Option (Nat × Nat) ← match rateCache.get? cacheKey with
      | some cached => pure cached
      | none =>
          let samples := (samplesByModel.getD name #[]).toList
          let computed := estimateQuotaFraction samples day
          rateCache := rateCache.insert cacheKey computed
          pure computed
    let reqs := JsonStrict.nonnegInt (item.get? "requests")
    gatewayByDay := updateGw gatewayByDay day owner.toString name fun acc =>
      match frac? with
      | none => { acc with
          tokens := acc.tokens + tv
          requests := acc.requests + reqs
          externalTokens := acc.externalTokens + tv.total
          externalUnpriced := true
        }
      | some (q, t) => { acc with
          tokens := acc.tokens + tv
          requests := acc.requests + reqs
          externalTokens := acc.externalTokens + tv.total
          externalQuota := acc.externalQuota + roundMulDivEven tv.total q t
        }

  -- 3. Pre-gateway Claude legacy + Cursor daily maps.
  let mut claudeLegacyByDay : Std.TreeMap.Raw String (Std.TreeMap.Raw String Lean.Json compare) compare := {}
  match claudeLegacy? with
  | some cl =>
      for dVal in JsonStrict.arrField cl "daily" do
        let .obj dObj := dVal | continue
        let day := validIsoDateStr (JsonStrict.strField dObj "date")
        if !day.isEmpty then claudeLegacyByDay := claudeLegacyByDay.insert day dObj
  | none => pure ()

  let mut cursorByDay : Std.TreeMap.Raw String (Std.TreeMap.Raw String Lean.Json compare) compare := {}
  match cursor? with
  | some cu =>
      for dVal in JsonStrict.arrField cu "daily" do
        let .obj dObj := dVal | continue
        let day := validIsoDateStr (JsonStrict.strField dObj "date")
        if !day.isEmpty then cursorByDay := cursorByDay.insert day dObj
  | none => pure ()

  -- Collect sorted union of all dates.
  let mut dateSet : Std.TreeMap.Raw String Unit compare := {}
  for (d, _) in localCodex.toList do dateSet := dateSet.insert d ()
  for (d, _) in localClaude.toList do dateSet := dateSet.insert d ()
  for (d, _) in localGemini.toList do dateSet := dateSet.insert d ()
  for (d, _) in localOther.toList do dateSet := dateSet.insert d ()
  for (d, _) in gatewayByDay.toList do dateSet := dateSet.insert d ()
  for (d, _) in claudeLegacyByDay.toList do dateSet := dateSet.insert d ()
  for (d, _) in cursorByDay.toList do dateSet := dateSet.insert d ()
  let allDates := dateSet.toList.map Prod.fst

  let gatewayStart? : Option String :=
    match gatewayByDay.toList with
    | (firstDay, _) :: _ => some firstDay
    | [] => none

  -- Audit accumulators (exact unmixed per-source accounting).
  let mut auditGaps : Std.TreeMap.Raw String AuditGap compare := {}
  let mut auditRecords := 0
  let mut auditTokens := 0
  let mut auditUnpriced := 0

  let addGap (m : Std.TreeMap.Raw String AuditGap compare)
      (dateKey raw canon reason : String) (tok unp : Nat) (allowlisted : Bool) :
      Std.TreeMap.Raw String AuditGap compare :=
    let key := s!"{raw}\x00{canon}\x00{reason}\x00{allowlisted}"
    match m.get? key with
    | some g =>
        m.insert key { g with
          tokens := g.tokens + tok
          unpricedTokens := g.unpricedTokens + unp
          days := g.days + 1
          dates := dateKey :: g.dates
          firstSeen := if dateKey < g.firstSeen then dateKey else g.firstSeen
          lastSeen := if dateKey > g.lastSeen then dateKey else g.lastSeen
        }
    | none =>
        m.insert key {
          model := raw, canonicalModel := canon, reason := reason, allowlisted := allowlisted,
          tokens := tok, unpricedTokens := unp, days := 1, dates := [dateKey],
          firstSeen := dateKey, lastSeen := dateKey,
          alertFingerprint := alertFingerprint raw canon reason
        }

  let mut daysOut : Array Lean.Json := #[]
  let mut lastDayStr : String := ""

  for day in allDates do
    let mut modelsOut : Array ModelOutput := #[]
    let mut byFamCache : Std.TreeMap.Raw String Nat compare :=
      ({} : Std.TreeMap.Raw String Nat compare).insert "Codex" 0 |>.insert "Claude" 0 |>.insert "Cursor" 0
    let mut byFamCacheWrite : Std.TreeMap.Raw String Nat compare :=
      ({} : Std.TreeMap.Raw String Nat compare).insert "Codex" 0 |>.insert "Claude" 0 |>.insert "Cursor" 0
    let mut dayInput := 0
    let mut dayOutput := 0
    let gwDay := gatewayByDay.getD day {}

    -- Unified owned-family reducer for Codex, Claude, Gemini.
    let reduceOwnedFamily
        (family ownerStr : String)
        (localDay : Std.TreeMap.Raw String LocalAcc compare)
        (allowGwUsdFallback includeReasoning : Bool)
        (curAuditGaps : Std.TreeMap.Raw String AuditGap compare)
        (curRecords curTokens curUnpriced curInp curOut : Nat)
        (curFamCache curFamCw : Std.TreeMap.Raw String Nat compare) :
        Except String (List ModelOutput × Nat × Std.TreeMap.Raw String AuditGap compare × Nat × Nat × Nat × Nat × Nat × Std.TreeMap.Raw String Nat compare × Std.TreeMap.Raw String Nat compare) := do
      let prefix_ := ownerStr ++ "\x00"
      let mut nameSet : Std.TreeMap.Raw String Unit compare := {}
      for (n, _) in localDay.toList do nameSet := nameSet.insert n ()
      for (k, _) in gwDay.toList do
        if k.startsWith prefix_ then
          let n := String.ofList (k.toList.drop prefix_.length)
          nameSet := nameSet.insert n ()
      let mut emitted : List ModelOutput := []
      let mut unpricedCount := 0
      let mut aGaps := curAuditGaps
      let mut aRec := curRecords
      let mut aTok := curTokens
      let mut aUnp := curUnpriced
      let mut dInp := curInp
      let mut dOut := curOut
      let mut fCache := curFamCache
      let mut fCw := curFamCw

      for name in nameSet.toList.map Prod.fst do
        let loc? := localDay.get? name
        let gw? := gwDay.get? (prefix_ ++ name)
        let locVec := match loc? with | some l => l.tokens | none => TokenVec.zero
        let gwVec := match gw? with | some g => g.tokens | none => TokenVec.zero
        let tv := locVec + gwVec
        if tv.total == 0 then continue
        let localTokens := locVec.total
        let (costUsd?, _ev?, rateProblem?) := catalog.priceTokens name (some day) tv
        let canon := catalog.canonical name
        let unresolvedFresh := catalog.unresolved.contains canon && (catalog.resolve canon (some day)).isNone

        let mut gwCny? : Option Decimal := none
        let mut extCny? : Option Decimal := none
        let mut unpriced := false
        let mut unpricedParts : List (Nat × String × Bool) := []

        match gw? with
        | some gw =>
            if gw.primaryRequests > 0 || gw.primaryTokens > 0 then
              gwCny? := some (Decimal.quotaToCny gw.primaryQuota)
            if gw.externalUnpriced then
              extCny? := none
              unpriced := true
              unpricedParts := unpricedParts ++ [(gw.externalTokens, "missing_external_rate", false)]
            else
              extCny? := some (Decimal.quotaToCny gw.externalQuota)
        | none => pure ()

        let finalCost ← match costUsd? with
          | some c => pure c
          | none =>
              let fallbackCost :=
                match gw? with
                | some gw =>
                    if allowGwUsdFallback && !gw.externalUnpriced then
                      Decimal.quotaToUsd (gw.primaryQuota + gw.externalQuota)
                    else Decimal.zero
                | none => Decimal.zero
              let rp := rateProblem?.getD "missing_rate"
              let reason := if rp == "missing_rate" && unresolvedFresh then "known_unresolved" else rp
              if !allowGwUsdFallback then
                unpriced := true
                unpricedParts := unpricedParts ++ [(tv.total, reason, reason == "known_unresolved")]
              else if localTokens > 0 || gw?.isNone then
                unpriced := true
                let cnt := if localTokens > 0 then localTokens else tv.total
                unpricedParts := unpricedParts ++ [(cnt, reason, reason == "known_unresolved")]
              pure fallbackCost

        if unpriced then unpricedCount := unpricedCount + 1
        aRec := aRec + 1
        aTok := aTok + tv.total
        if !unpricedParts.isEmpty then
          let partTotal := min tv.total (unpricedParts.foldl (fun acc p => acc + p.1) 0)
          aUnp := aUnp + partTotal
          for (cnt, reason, allow) in unpricedParts do
            aGaps := addGap aGaps day name canon reason tv.total cnt allow

        let (reas?, reasPartial) ←
          if includeReasoning then
            match loc? with
            | some loc =>
                if loc.hasReasoning then
                  if loc.reasoning > tv.output then
                    throw s!"reasoning exceeds output on {day} for {name}"
                  let gwHasOut := match gw? with | some g => g.tokens.output > 0 | none => false
                  pure (some loc.reasoning, loc.reasoningPartial || gwHasOut)
                else pure (none, false)
            | none => pure (none, false)
          else pure (none, false)

        let reqs? := gw?.map GwAcc.requests
        let entry := ModelOutput.ofMeasured family name tv finalCost unpriced gwCny? extCny? reas? reasPartial reqs?
        fCache := fCache.insert family (fCache.getD family 0 + tv.cache)
        fCw := fCw.insert family (fCw.getD family 0 + tv.cacheWrite)
        dInp := dInp + tv.input
        dOut := dOut + tv.output
        emitted := entry :: emitted

      return (sortModels emitted, unpricedCount, aGaps, aRec, aTok, aUnp, dInp, dOut, fCache, fCw)

    -- --- Codex ---
    let (codexModels0, codexUnpricedCount, g1, r1, t1, u1, i1, o1, fc1, fcw1) ←
      reduceOwnedFamily "Codex" "codex" (localCodex.getD day {}) true true
        auditGaps auditRecords auditTokens auditUnpriced dayInput dayOutput byFamCache byFamCacheWrite
    auditGaps := g1; auditRecords := r1; auditTokens := t1; auditUnpriced := u1
    dayInput := i1; dayOutput := o1; byFamCache := fc1; byFamCacheWrite := fcw1
    let residual := legacyResiduals.getD day Decimal.zero
    let codexModels :=
      if codexUnpricedCount > 0 && residual.isPos then
        codexModels0 ++ [ModelOutput.ofMeasured "Codex" legacyResidualModel TokenVec.zero residual false none none none false none]
      else codexModels0
    for m in codexModels do modelsOut := modelsOut.push m

    -- --- Claude ---
    let claudeLegacyDay? := claudeLegacyByDay.get? day
    let claudeLocalDay := localClaude.getD day {}
    let hasGwClaude := gwDay.toList.any fun (k, _) => k.startsWith "claude\x00"
    let hasLiveClaude := !claudeLocalDay.isEmpty || hasGwClaude
    let mut hasLegacyClaude := false
    match claudeLegacyDay? with
    | some clDay =>
        if !hasLiveClaude then
          hasLegacyClaude := true
          let cInp := JsonStrict.nonnegInt (clDay.get? "input")
          let cOut := JsonStrict.nonnegInt (clDay.get? "output")
          let cCr := JsonStrict.nonnegInt (clDay.get? "cache_read")
          let cCw := JsonStrict.nonnegInt (clDay.get? "cache_write")
          byFamCache := byFamCache.insert "Claude" (byFamCache.getD "Claude" 0 + cCr + cCw)
          byFamCacheWrite := byFamCacheWrite.insert "Claude" (byFamCacheWrite.getD "Claude" 0 + cCw)
          dayInput := dayInput + cInp
          dayOutput := dayOutput + cOut
          let mut clModels : List ModelOutput := []
          for mVal in JsonStrict.arrField clDay "models" do
            let .obj mObj := mVal | continue
            let mTok := JsonStrict.nonnegInt (mObj.get? "tokens")
            let mCost := JsonStrict.safeDecimal (mObj.get? "cost")
            if mTok == 0 && !mCost.isPos then continue
            if mTok > 0 then
              auditRecords := auditRecords + 1
              auditTokens := auditTokens + mTok
            let mName := let raw := JsonStrict.strField mObj "model"; if raw.isEmpty then "Legacy unknown" else raw
            clModels := {
              family := "Claude", name := mName, tokens := mTok, cost := mCost.normalize,
              components := none, unpriced := false, gateway := none, external := none, reasoning := none
            } :: clModels
          for m in sortModels clModels do modelsOut := modelsOut.push m
        else
          let (claudeModels, _, g2, r2, t2, u2, i2, o2, fc2, fcw2) ←
            reduceOwnedFamily "Claude" "claude" claudeLocalDay false false
              auditGaps auditRecords auditTokens auditUnpriced dayInput dayOutput byFamCache byFamCacheWrite
          auditGaps := g2; auditRecords := r2; auditTokens := t2; auditUnpriced := u2
          dayInput := i2; dayOutput := o2; byFamCache := fc2; byFamCacheWrite := fcw2
          for m in claudeModels do modelsOut := modelsOut.push m
    | none =>
        let (claudeModels, _, g2, r2, t2, u2, i2, o2, fc2, fcw2) ←
          reduceOwnedFamily "Claude" "claude" claudeLocalDay false false
            auditGaps auditRecords auditTokens auditUnpriced dayInput dayOutput byFamCache byFamCacheWrite
        auditGaps := g2; auditRecords := r2; auditTokens := t2; auditUnpriced := u2
        dayInput := i2; dayOutput := o2; byFamCache := fc2; byFamCacheWrite := fcw2
        for m in claudeModels do modelsOut := modelsOut.push m

    -- --- Gemini ---
    let (geminiModels, _, g3, r3, t3, u3, i3, o3, fc3, fcw3) ←
      reduceOwnedFamily "Gemini" "gemini" (localGemini.getD day {}) true false
        auditGaps auditRecords auditTokens auditUnpriced dayInput dayOutput byFamCache byFamCacheWrite
    auditGaps := g3; auditRecords := r3; auditTokens := t3; auditUnpriced := u3
    dayInput := i3; dayOutput := o3; byFamCache := fc3; byFamCacheWrite := fcw3
    for m in geminiModels do modelsOut := modelsOut.push m

    -- --- Cursor ---
    let cursorDay? := cursorByDay.get? day
    match cursorDay? with
    | some curDay =>
        let curInp := JsonStrict.nonnegInt (curDay.get? "input")
        let curOut := JsonStrict.nonnegInt (curDay.get? "output")
        let curCr := JsonStrict.nonnegInt (curDay.get? "cache_read")
        let curCw := JsonStrict.nonnegInt (curDay.get? "cache_write")
        byFamCache := byFamCache.insert "Cursor" (byFamCache.getD "Cursor" 0 + curCr + curCw)
        byFamCacheWrite := byFamCacheWrite.insert "Cursor" (byFamCacheWrite.getD "Cursor" 0 + curCw)
        dayInput := dayInput + curInp
        dayOutput := dayOutput + curOut
        let mut curModels : List ModelOutput := []
        for mVal in JsonStrict.arrField curDay "models" do
          let .obj mObj := mVal | continue
          let mTok := JsonStrict.nonnegInt (mObj.get? "tokens")
          let mCost := JsonStrict.safeDecimal (mObj.get? "cost")
          if mTok == 0 && !mCost.isPos then continue
          if mTok > 0 then
            auditRecords := auditRecords + 1
            auditTokens := auditTokens + mTok
          let hasAll := match mObj.get? "input", mObj.get? "output", mObj.get? "cache_read", mObj.get? "cache_write" with
            | some (.num _), some (.num _), some (.num _), some (.num _) => true
            | _, _, _, _ => false
          let tv := parseTokenVec mObj
          let comps? : Option TokenVec := if hasAll && tv.total == mTok then some tv else none
          let mName := let raw := JsonStrict.strField mObj "model"; if raw.isEmpty then "Legacy unknown" else raw
          curModels := {
            family := "Cursor", name := mName, tokens := mTok, cost := mCost.normalize,
            components := comps?, unpriced := false, gateway := none, external := none, reasoning := none
          } :: curModels
        for m in sortModels curModels do modelsOut := modelsOut.push m
    | none => pure ()

    -- --- Other models (One API residual families + non-owned local Antigravity) ---
    let otherLocalDay := localOther.getD day {}
    let mut oneapiNameSet : Std.TreeMap.Raw String Unit compare := {}
    for (n, _) in otherLocalDay.toList do oneapiNameSet := oneapiNameSet.insert n ()
    for (k, _) in gwDay.toList do
      if k.startsWith "oneapi\x00" then
        let n := String.ofList (k.toList.drop 7)
        oneapiNameSet := oneapiNameSet.insert n ()
    let mut oneapiModels : List ModelOutput := []
    for name in oneapiNameSet.toList.map Prod.fst do
      let loc? := otherLocalDay.get? name
      let gw? := gwDay.get? ("oneapi\x00" ++ name)
      let locVec := match loc? with | some l => l.tokens | none => TokenVec.zero
      let gwVec := match gw? with | some g => g.tokens | none => TokenVec.zero
      let tv := locVec + gwVec
      if tv.total == 0 then continue
      let family := ledgerFamily .oneapi name
      let localTokens := locVec.total
      let gwCny? : Option Decimal := match gw? with
        | some gw => if gw.primaryRequests > 0 || gw.primaryTokens > 0 then some (Decimal.quotaToCny gw.primaryQuota) else none
        | none => none
      let extCny? : Option Decimal := match gw? with
        | some gw => if gw.externalUnpriced then none else some (Decimal.quotaToCny gw.externalQuota)
        | none => none
      let mut unpriced := match gw? with | some gw => gw.externalUnpriced | none => false
      let mut unpricedParts : List (Nat × String × Bool) := []
      let canon := catalog.canonical name
      match gw? with
      | some gw =>
          if gw.externalUnpriced then
            unpricedParts := unpricedParts ++ [(gw.externalTokens, "missing_external_rate", false)]
      | none => pure ()
      let finalCost ←
        if localTokens > 0 then
          let (costUsd?, _, rp?) := catalog.priceTokens name (some day) tv
          let unresolvedFresh := catalog.unresolved.contains canon && (catalog.resolve canon (some day)).isNone
          match costUsd? with
          | some c => pure c
          | none =>
              let fb := match gw? with
                | some gw => if !gw.externalUnpriced then Decimal.quotaToUsd (gw.primaryQuota + gw.externalQuota) else Decimal.zero
                | none => Decimal.zero
              unpriced := true
              let rp := rp?.getD "missing_rate"
              let reason := if rp == "missing_rate" && unresolvedFresh then "known_unresolved" else rp
              unpricedParts := unpricedParts ++ [(localTokens, reason, reason == "known_unresolved")]
              pure fb
        else
          match gw? with
          | some gw => pure (Decimal.quotaToUsd (gw.primaryQuota + gw.externalQuota))
          | none => pure Decimal.zero

      auditRecords := auditRecords + 1
      auditTokens := auditTokens + tv.total
      if !unpricedParts.isEmpty then
        let partTotal := min tv.total (unpricedParts.foldl (fun acc p => acc + p.1) 0)
        auditUnpriced := auditUnpriced + partTotal
        for (cnt, reason, allow) in unpricedParts do
          auditGaps := addGap auditGaps day name canon reason tv.total cnt allow

      byFamCache := byFamCache.insert family (byFamCache.getD family 0 + tv.cache)
      byFamCacheWrite := byFamCacheWrite.insert family (byFamCacheWrite.getD family 0 + tv.cacheWrite)
      dayInput := dayInput + tv.input
      dayOutput := dayOutput + tv.output
      let reqs? := gw?.map GwAcc.requests
      oneapiModels := ModelOutput.ofMeasured family name tv finalCost unpriced gwCny? extCny? none false reqs? :: oneapiModels
    for m in sortModels oneapiModels do modelsOut := modelsOut.push m

    if modelsOut.isEmpty then continue
    lastDayStr := day

    -- Aggregate day-level summaries.
    let cacheTotal := byFamCache.toList.foldl (fun acc (_, v) => acc + v) 0
    let cacheWriteTotal := byFamCacheWrite.toList.foldl (fun acc (_, v) => acc + v) 0
    let totalDayTokens := modelsOut.foldl (fun acc m => acc + m.tokens) 0
    let dayComplete := (dayInput + dayOutput + cacheTotal) == totalDayTokens

    let sumOptDec (extract : ModelOutput → Option Decimal) : Option Decimal :=
      let vals := modelsOut.toList.filterMap extract
      if vals.isEmpty then none
      else
        let total := vals.foldl (fun acc d => acc + d) Decimal.zero
        some (Decimal.roundToScale total 6)

    let sumOptNat (extract : ModelOutput → Option Nat) : Option Nat :=
      let vals := modelsOut.toList.filterMap extract
      if vals.isEmpty then none
      else some (vals.foldl (· + ·) 0)

    let dayReas? := sumOptNat ModelOutput.reasoning
    let dayReasPartial := match dayReas? with
      | none => false
      | some _ =>
          modelsOut.any fun m =>
            m.reasoningPartial ||
            (m.reasoning.isNone &&
              match m.components with
              | some t => t.output > 0
              | none => m.tokens > 0)

    let optDecJ : Option Decimal → Lean.Json
      | some d => Lean.Json.num d.toJsonNumber
      | none => Lean.Json.null

    let famMapJson (fm : Std.TreeMap.Raw String Nat compare) : Lean.Json :=
      Lean.Json.mkObj (fm.toList.map fun (k, v) => (k, Lean.Json.num v))

    let mut dayFields : List (String × Lean.Json) := [
      ("date", .str day),
      ("models", .arr (modelsOut.map ModelOutput.toJson)),
      ("cache", .num cacheTotal),
      ("input", if dayComplete then .num dayInput else .null),
      ("output", if dayComplete then .num dayOutput else .null),
      ("cacheRead", .num (cacheTotal - cacheWriteTotal)),
      ("cacheWrite", .num cacheWriteTotal),
      ("byFamilyCache", famMapJson byFamCache),
      ("byFamilyCacheWrite", famMapJson byFamCacheWrite),
      ("reasoning", optNatJson dayReas?),
      ("gateway", optDecJ (sumOptDec ModelOutput.gateway)),
      ("external", optDecJ (sumOptDec ModelOutput.external))
    ]
    if dayReasPartial then
      dayFields := dayFields ++ [("reasoningPartial", .bool true)]
    if hasLegacyClaude then
      match claudeLegacyDay? with
      | some clDay =>
          dayFields := dayFields ++ [("claude", Lean.Json.mkObj [
            ("input", .num (JsonStrict.nonnegInt (clDay.get? "input"))),
            ("output", .num (JsonStrict.nonnegInt (clDay.get? "output")))
          ])]
      | none => pure ()
    match cursorDay? with
    | some curDay =>
        dayFields := dayFields ++ [("cursor", Lean.Json.mkObj [
          ("input", .num (JsonStrict.nonnegInt (curDay.get? "input"))),
          ("output", .num (JsonStrict.nonnegInt (curDay.get? "output")))
        ])]
    | none => pure ()

    daysOut := daysOut.push (Lean.Json.mkObj dayFields)

  -- 4. Deterministic generatedAt & source freshness.
  let resolvedGeneratedAt : String :=
    match generatedAtOverride? with
    | some g => g
    | none => Id.run do
        let mut best? : Option Instant := none
        let consider (raw : String) (cur : Option Instant) : Option Instant :=
          match Instant.parse? raw (some tzRules) with
          | none => cur
          | some inst =>
              match cur with
              | none => some inst
              | some prev => if compare inst prev == .gt then some inst else some prev
        for m in machines do
          if !JsonStrict.boolField m "retired" false then
            best? := consider (JsonStrict.strField m "collected_at") best?
        for acc? in [oneapi?, cursor?] do
          match acc? with
          | some acc =>
              match JsonStrict.objField? acc "status" with
              | some st =>
                  best? := consider (JsonStrict.strField st "attempted_at") best?
                  best? := consider (JsonStrict.strField st "last_success_at") best?
              | none => pure ()
          | none => pure ()
        let chosen := best?.getD nowFallback
        chosen.formatInZone tzRules

  let genDate := String.ofList (resolvedGeneratedAt.toList.take 10)
  let lastDay := if lastDayStr.isEmpty then genDate else lastDayStr
  let referenceDay := if genDate >= lastDay then genDate else lastDay
  let sourcesJson := computeSourcesJson machines oneapi? cursor? referenceDay tzRules

  let publicLedger := Lean.Json.mkObj [
    ("generatedAt", .str resolvedGeneratedAt),
    ("timezone", .str timezone),
    ("pricingVersion", .str catalog.version),
    ("gatewayStart", match gatewayStart? with | some d => .str d | none => .null),
    ("sources", sourcesJson),
    ("days", .arr daysOut)
  ]
  let audit := finalizeAudit catalog genDate auditRecords auditTokens auditUnpriced (auditGaps.toList.map Prod.snd)
  return (publicLedger, audit)

/-- End-to-end IO entry point loading `data/**` and `scripts/pricing/data/**` and running `reducePure`. -/
def reduceLedgerDir (dataDir pricingDir : System.FilePath) (timezone : String)
    (generatedAtOverride? : Option String := none) : IO (Except String (Lean.Json × PricingAudit)) := do
  let tzRules ← try
    resolveZoneRules timezone
  catch err =>
    return .error s!"{err}"
  let catalog ← match ← loadCatalogFromDir pricingDir with
    | .ok c => pure c
    | .error e => return .error e
  let gwAliases ← match ← loadGatewayAliases pricingDir with
    | .ok a => pure a
    | .error e => return .error e
  let machines ← match ← loadMachineLedgers dataDir with
    | .ok m => pure m
    | .error e => return .error e
  let oneapi? ← match ← loadAccountLedger dataDir "oneapi" with
    | .ok v => pure v
    | .error e => return .error e
  let cursor? ← match ← loadAccountLedger dataDir "cursor" with
    | .ok v => pure v
    | .error e => return .error e
  let claudeLegacy? ← match ← loadAccountLedger dataDir "claude-legacy" with
    | .ok v => pure v
    | .error e => return .error e
  let nowTs ← Std.Time.Timestamp.now
  let nowInst : Instant := ⟨nowTs.toSecondsSinceUnixEpoch.val, 0⟩
  return reducePure catalog gwAliases machines oneapi? cursor? claudeLegacy? timezone tzRules nowInst generatedAtOverride?

end LedgerCore
