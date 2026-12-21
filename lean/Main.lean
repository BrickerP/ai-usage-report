/-
Native CLI executable `ledger-core` backed by the Lean 4 verified core.

Subcommands:
  validate               Validate pricing ledger JSONL files and print digest/summary JSON
  resolve                Resolve effective rate for a model on a date
  history                Show immutable rate history for a model
  plan-append-rate       Validate & produce canonical JSONL line for appending a rate
  plan-append-alias      Validate & produce canonical JSONL line for appending an alias
  plan-append-unresolved Validate & produce canonical JSONL line for appending an unresolved record
  reduce                 Deterministically reduce data/** + pricing into usage.json + pricing_audit
  audit-usage            Audit an existing usage.json payload against the pricing catalog
  compare-baseline       Compare audit alerts against a baseline JSON
-/
import Lean.Data.Json
import LedgerCore

open LedgerCore

private def parseFlags (args : List String) : Except String (Std.TreeMap.Raw String String compare) := do
  let rec loop (rest : List String) (acc : Std.TreeMap.Raw String String compare) :
      Except String (Std.TreeMap.Raw String String compare) :=
    match rest with
    | [] => .ok acc
    | k :: v :: tail =>
        if k.startsWith "--" then
          loop tail (acc.insert k v)
        else
          .error s!"unexpected positional argument: {k}"
    | [k] =>
        if k.startsWith "--" then .ok (acc.insert k "true")
        else .error s!"unexpected argument: {k}"
  loop args {}

private def failJson (msg : String) (code : UInt32 := 1) : IO UInt32 := do
  IO.eprintln (Lean.Json.mkObj [("error", .str msg)]).compress
  return code

private def readStdinAll : IO String := do
  let stdin ← IO.getStdin
  let mut chunks : Array String := #[]
  while true do
    let line ← stdin.getLine
    if line.isEmpty then break
    chunks := chunks.push line
  return String.join chunks.toList

private def readReqJson (flags : Std.TreeMap.Raw String String compare) : IO (Except String (Std.TreeMap.Raw String Lean.Json compare)) := do
  let text ← match flags.get? "--request-json" with
    | none | some "-" => readStdinAll
    | some p => IO.FS.readFile p
  match JsonStrict.parseNoDupKeys text with
  | .ok (.obj m) => return .ok m
  | .ok _ => return .error "request JSON must be an object"
  | .error e => return .error s!"invalid request JSON: {e}"

private def cmdValidate (flags : Std.TreeMap.Raw String String compare) : IO UInt32 := do
  let pricingDir : System.FilePath := flags.getD "--pricing-dir" "scripts/pricing/data"
  match ← loadCatalogFromDir pricingDir with
  | .error e => failJson e
  | .ok cat =>
      let out := Lean.Json.mkObj [
        ("status", .str "ok"),
        ("catalogVersion", .str cat.version),
        ("ledgerDigest", .str cat.digest),
        ("rateEvents", .num cat.events.length),
        ("models", .num cat.directModels.length),
        ("directModels", .arr (cat.directModels.map Lean.Json.str).toArray),
        ("aliases", .num cat.aliasEvents.length),
        ("unresolved", .arr (cat.unresolvedModels.map Lean.Json.str).toArray)
      ]
      IO.println out.compress
      return 0

private def cmdCatalogDump (flags : Std.TreeMap.Raw String String compare) : IO UInt32 := do
  let pricingDir : System.FilePath := flags.getD "--pricing-dir" "scripts/pricing/data"
  match ← loadCatalogFromDir pricingDir with
  | .error e => failJson e
  | .ok cat =>
      let aliasesObj := Lean.Json.mkObj (cat.aliases.toList.map fun (k, a) => (k, a.toJson))
      let unresObj := Lean.Json.mkObj (cat.unresolved.toList.map fun (k, u) => (k, u.toJson))
      let out := Lean.Json.mkObj [
        ("catalogVersion", .str cat.version),
        ("ledgerDigest", .str cat.digest),
        ("directModels", .arr (cat.directModels.map Lean.Json.str).toArray),
        ("unresolvedModels", .arr (cat.unresolvedModels.map Lean.Json.str).toArray),
        ("events", .arr (cat.events.map RateEvent.toJson).toArray),
        ("aliasEvents", .arr (cat.aliasEvents.map AliasEvent.toJson).toArray),
        ("unresolvedEvents", .arr (cat.unresolvedEvents.map UnresolvedEvent.toJson).toArray),
        ("aliases", aliasesObj),
        ("unresolved", unresObj)
      ]
      IO.println out.compress
      return 0

private def cmdResolve (flags : Std.TreeMap.Raw String String compare) : IO UInt32 := do
  let pricingDir : System.FilePath := flags.getD "--pricing-dir" "scripts/pricing/data"
  let model := flags.getD "--model" ""
  let status := flags.getD "--status" defaultStatus
  let tier := flags.getD "--tier" defaultTier
  let currency := flags.getD "--currency" defaultCurrency
  let dateOpt? ← match flags.get? "--date" with
    | none => pure none
    | some raw =>
        match normalizeDateStrict raw "date" with
        | .ok d => pure (some d)
        | .error e => return ← failJson e
  match ← loadCatalogFromDir pricingDir with
  | .error e => failJson e
  | .ok cat =>
      match cat.resolve model dateOpt? status tier currency with
      | none =>
          let dLabel := dateOpt?.getD "latest"
          failJson s!"no {status}/{tier} rate for '{model}' on {dLabel}"
      | some ev =>
          let out := Lean.Json.mkObj [
            ("model", .str model),
            ("canonicalModel", .str (cat.canonical model)),
            ("date", match dateOpt? with | some d => .str d | none => .null),
            ("rate", ev.toJson),
            ("catalogVersion", .str cat.version)
          ]
          IO.println out.compress
          return 0

private def cmdHistory (flags : Std.TreeMap.Raw String String compare) : IO UInt32 := do
  let pricingDir : System.FilePath := flags.getD "--pricing-dir" "scripts/pricing/data"
  let model := flags.getD "--model" ""
  match ← loadCatalogFromDir pricingDir with
  | .error e => failJson e
  | .ok cat =>
      let canon := cat.canonical model
      let evs := cat.events.filter fun e => e.model == canon
      let aliasJ := match cat.aliases.get? model.trimAscii.toString with
        | some a => a.toJson
        | none => .null
      let out := Lean.Json.mkObj [
        ("model", .str model),
        ("canonicalModel", .str canon),
        ("alias", aliasJ),
        ("events", .arr (evs.map RateEvent.toJson).toArray),
        ("catalogVersion", .str cat.version)
      ]
      IO.println out.compress
      return 0

private def cmdPlanAppendRate (flags : Std.TreeMap.Raw String String compare) : IO UInt32 := do
  let pricingDir : System.FilePath := flags.getD "--pricing-dir" "scripts/pricing/data"
  let req ← match ← readReqJson flags with
    | .ok m => pure m
    | .error e => return ← failJson e
  let cat ← match ← loadCatalogFromDir pricingDir with
    | .ok c => pure c
    | .error e => return ← failJson e
  let rates ← match parseRateSpecJson (req.get? "rates") with
    | .ok r => pure r
    | .error e => return ← failJson e
  let model := JsonStrict.strField req "model"
  let eff := JsonStrict.strField req "effective_from"
  let recAt := JsonStrict.strField req "recorded_at"
  let srcUrl := JsonStrict.strField req "source_url"
  let status := let s := JsonStrict.strField req "status"; if s.isEmpty then defaultStatus else s
  let tier := let s := JsonStrict.strField req "tier"; if s.isEmpty then defaultTier else s
  let currency := let s := JsonStrict.strField req "currency"; if s.isEmpty then defaultCurrency else s
  let correction := JsonStrict.boolField req "correction" false
  let reason := JsonStrict.strField req "reason"
  match planAppendRate cat model rates eff recAt srcUrl status tier currency correction reason with
  | .error e => failJson e
  | .ok (.unchanged ev ver) =>
      IO.println (Lean.Json.mkObj [
        ("status", .str "unchanged"),
        ("event", ev.toJson),
        ("catalogVersion", .str ver)
      ]).compress
      return 0
  | .ok (.append ev line ver) =>
      IO.println (Lean.Json.mkObj [
        ("status", .str "appended"),
        ("event", ev.toJson),
        ("line", .str line),
        ("catalogVersion", .str ver)
      ]).compress
      return 0

private def cmdPlanAppendAlias (flags : Std.TreeMap.Raw String String compare) : IO UInt32 := do
  let pricingDir : System.FilePath := flags.getD "--pricing-dir" "scripts/pricing/data"
  let req ← match ← readReqJson flags with
    | .ok m => pure m
    | .error e => return ← failJson e
  let cat ← match ← loadCatalogFromDir pricingDir with
    | .ok c => pure c
    | .error e => return ← failJson e
  let srcUrl? := match req.get? "source_url" with
    | some (.str s) => some s
    | _ => none
  match planAppendAlias cat
      (JsonStrict.strField req "raw")
      (JsonStrict.strField req "canonical")
      (JsonStrict.strField req "verified_at")
      (JsonStrict.strField req "reason")
      srcUrl? with
  | .error e => failJson e
  | .ok (.unchanged ev ver) =>
      IO.println (Lean.Json.mkObj [
        ("status", .str "unchanged"),
        ("event", ev.toJson),
        ("catalogVersion", .str ver)
      ]).compress
      return 0
  | .ok (.append ev line ver) =>
      IO.println (Lean.Json.mkObj [
        ("status", .str "appended"),
        ("event", ev.toJson),
        ("line", .str line),
        ("catalogVersion", .str ver)
      ]).compress
      return 0

private def cmdPlanAppendUnresolved (flags : Std.TreeMap.Raw String String compare) : IO UInt32 := do
  let pricingDir : System.FilePath := flags.getD "--pricing-dir" "scripts/pricing/data"
  let req ← match ← readReqJson flags with
    | .ok m => pure m
    | .error e => return ← failJson e
  let cat ← match ← loadCatalogFromDir pricingDir with
    | .ok c => pure c
    | .error e => return ← failJson e
  match planAppendUnresolved cat
      (JsonStrict.strField req "model")
      (JsonStrict.strField req "reason")
      (JsonStrict.strField req "checked_at")
      (JsonStrict.strField req "source_url") with
  | .error e => failJson e
  | .ok (.unchanged ev ver) =>
      IO.println (Lean.Json.mkObj [
        ("status", .str "unchanged"),
        ("event", ev.toJson),
        ("catalogVersion", .str ver)
      ]).compress
      return 0
  | .ok (.append ev line ver) =>
      IO.println (Lean.Json.mkObj [
        ("status", .str "appended"),
        ("event", ev.toJson),
        ("line", .str line),
        ("catalogVersion", .str ver)
      ]).compress
      return 0

private def cmdReduce (flags : Std.TreeMap.Raw String String compare) : IO UInt32 := do
  let dataDir : System.FilePath := flags.getD "--data-dir" "data"
  let pricingDir : System.FilePath := flags.getD "--pricing-dir" "scripts/pricing/data"
  let timezone := flags.getD "--timezone" "Asia/Shanghai"
  let genAt? := flags.get? "--generated-at"
  match ← reduceLedgerDir dataDir pricingDir timezone genAt? with
  | .error e => failJson e
  | .ok (ledgerJson, audit) =>
      match flags.get? "--ledger-out" with
      | some outPath => IO.FS.writeFile outPath (ledgerJson.compress ++ "\n")
      | none => pure ()
      match flags.get? "--audit-out" with
      | some outPath => IO.FS.writeFile outPath (audit.toJson.compress ++ "\n")
      | none => pure ()
      if (flags.get? "--ledger-out").isNone && (flags.get? "--audit-out").isNone then
        let out := Lean.Json.mkObj [
          ("ledger", ledgerJson),
          ("audit", audit.toJson)
        ]
        IO.println out.compress
      return 0

private def cmdUsageTargets (flags : Std.TreeMap.Raw String String compare) : IO UInt32 := do
  let pricingDir : System.FilePath := flags.getD "--pricing-dir" "scripts/pricing/data"
  let usagePath := flags.getD "--usage-json" ""
  if usagePath.isEmpty then
    return ← failJson "--usage-json is required"
  let cat ← match ← loadCatalogFromDir pricingDir with
    | .ok c => pure c
    | .error e => return ← failJson e
  let text ← try
    IO.FS.readFile usagePath
  catch err =>
    return ← failJson s!"cannot read usage payload: {err}"
  let payload ← match Lean.Json.parse text with
    | .ok (.obj m) => pure m
    | .ok _ => return ← failJson "usage payload must be an object"
    | .error e => return ← failJson s!"cannot read usage payload: {e}"
  let mut earliest : Std.TreeMap.Raw String String compare := {}
  let mut unpriced : Std.TreeMap.Raw String Unit compare := {}
  for dayVal in JsonStrict.arrField payload "days" do
    let .obj dObj := dayVal | continue
    let dateKey := JsonStrict.strField dObj "date"
    for mVal in JsonStrict.arrField dObj "models" do
      let .obj mObj := mVal | continue
      let tok := JsonStrict.nonnegInt (mObj.get? "tokens")
      if tok == 0 then continue
      let raw1 := JsonStrict.strField mObj "name"
      let raw2 := if raw1.trimAscii.toString.isEmpty then JsonStrict.strField mObj "model" else raw1
      let raw := raw2.trimAscii.toString
      if raw.isEmpty then continue
      let canon := cat.canonical raw
      match earliest.get? canon with
      | none => earliest := earliest.insert canon dateKey
      | some prev => if dateKey < prev then earliest := earliest.insert canon dateKey
      if (cat.resolve raw (some dateKey)).isNone then
        unpriced := unpriced.insert canon ()
  let earliestObj := Lean.Json.mkObj (earliest.toList.map fun (k, v) => (k, .str v))
  let unpricedArr := Lean.Json.arr ((unpriced.toList.map Prod.fst).map Lean.Json.str).toArray
  IO.println (Lean.Json.mkObj [("unpriced", unpricedArr), ("earliest", earliestObj)]).compress
  return 0

private def cmdAuditUsage (flags : Std.TreeMap.Raw String String compare) : IO UInt32 := do
  let pricingDir : System.FilePath := flags.getD "--pricing-dir" "scripts/pricing/data"
  let usagePath := flags.getD "--usage-json" ""
  if usagePath.isEmpty then
    return ← failJson "--usage-json is required"
  let asOf? := flags.get? "--as-of"
  let cat ← match ← loadCatalogFromDir pricingDir with
    | .ok c => pure c
    | .error e => return ← failJson e
  let text ← try
    IO.FS.readFile usagePath
  catch err =>
    return ← failJson s!"cannot read usage payload: {err}"
  let payload ← match Lean.Json.parse text with
    | .ok j => pure j
    | .error e => return ← failJson s!"cannot read usage payload: {e}"
  match auditUsagePayload cat payload asOf? with
  | .error e => failJson e
  | .ok audit =>
      IO.println audit.toJson.compress
      return 0

private def cmdCompareBaseline (flags : Std.TreeMap.Raw String String compare) : IO UInt32 := do
  let auditPath := flags.getD "--audit-json" ""
  let baselinePath := flags.getD "--baseline-json" ""
  if auditPath.isEmpty || baselinePath.isEmpty then
    return ← failJson "--audit-json and --baseline-json are required"
  let auditText ← IO.FS.readFile auditPath
  let baseText ← IO.FS.readFile baselinePath
  let auditJ ← match Lean.Json.parse auditText with
    | .ok j => pure j
    | .error e => return ← failJson s!"invalid audit JSON: {e}"
  let baseJ ← match Lean.Json.parse baseText with
    | .ok j => pure j
    | .error e => return ← failJson s!"invalid pricing baseline: {e}"
  -- Reconstruct minimal PricingAudit alerts from auditJ
  let auditObj ← match auditJ with | .obj m => pure m | _ => return ← failJson "invalid audit JSON"
  let mut alerts : List AuditGap := []
  for aVal in JsonStrict.arrField auditObj "alerts" do
    let .obj m := aVal | continue
    alerts := {
      model := JsonStrict.strField m "model"
      canonicalModel := JsonStrict.strField m "canonicalModel"
      reason := JsonStrict.strField m "reason"
      allowlisted := JsonStrict.boolField m "allowlisted" false
      tokens := JsonStrict.nonnegInt (m.get? "tokens")
      unpricedTokens := JsonStrict.nonnegInt (m.get? "unpricedTokens")
      days := JsonStrict.nonnegInt (m.get? "days")
      dates := (JsonStrict.arrField m "dates").toList.filterMap fun v => match v with | .str s => some s | _ => none
      firstSeen := JsonStrict.strField m "firstSeen"
      lastSeen := JsonStrict.strField m "lastSeen"
      alertFingerprint := JsonStrict.strField m "alertFingerprint"
    } :: alerts
  let dummyAudit : PricingAudit := {
    catalogVersion := JsonStrict.strField auditObj "catalogVersion"
    ledgerDigest := JsonStrict.strField auditObj "ledgerDigest"
    asOf := JsonStrict.strField auditObj "asOf"
    summary := default
    gaps := alerts.reverse
    alerts := alerts.reverse
  }
  match compareWithBaselineJson dummyAudit baseJ with
  | .error e => failJson e
  | .ok cmp =>
      IO.println cmp.compress
      return 0

def main (args : List String) : IO UInt32 := do
  match args with
  | [] => failJson "subcommand required: validate|catalog-dump|resolve|history|plan-append-rate|plan-append-alias|plan-append-unresolved|reduce|audit-usage|compare-baseline"
  | sub :: rest =>
      let flags ← match parseFlags rest with
        | .ok f => pure f
        | .error e => return ← failJson e
      match sub with
      | "validate" => cmdValidate flags
      | "catalog-dump" => cmdCatalogDump flags
      | "resolve" => cmdResolve flags
      | "history" => cmdHistory flags
      | "plan-append-rate" => cmdPlanAppendRate flags
      | "plan-append-alias" => cmdPlanAppendAlias flags
      | "plan-append-unresolved" => cmdPlanAppendUnresolved flags
      | "reduce" => cmdReduce flags
      | "audit-usage" => cmdAuditUsage flags
      | "usage-targets" => cmdUsageTargets flags
      | "compare-baseline" => cmdCompareBaseline flags
      | other => failJson s!"unknown subcommand: {other}"
