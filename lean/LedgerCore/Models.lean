/-
Single source of truth for model names, gateway ownership classification,
UI family mapping, and word-key normalization.
-/
import Lean.Data.Json

namespace LedgerCore

inductive Owner where
  | claude
  | codex
  | gemini
  | oneapi
  | unclassified
  deriving Repr, BEq, DecidableEq, Inhabited

namespace Owner

def toString : Owner → String
  | .claude => "claude"
  | .codex => "codex"
  | .gemini => "gemini"
  | .oneapi => "oneapi"
  | .unclassified => "unclassified"

end Owner

private def isDelim (c : Char) : Bool :=
  c == '/' || c == ',' || c == '.' || c == ':' || c == '\\'

private def isTokenBoundary (c : Char) : Bool :=
  c == '-' || c == '_' || c == '.'

private def collapseSpaces (s : String) : String :=
  let rec splitWs (cs : List Char) (cur : List Char) (acc : List String) : List String :=
    match cs with
    | [] =>
        let acc' := if cur.isEmpty then acc else String.ofList cur.reverse :: acc
        acc'.reverse
    | c :: rest =>
        if c.isWhitespace then
          let acc' := if cur.isEmpty then acc else String.ofList cur.reverse :: acc
          splitWs rest [] acc'
        else
          splitWs rest (c :: cur) acc
  String.intercalate " " (splitWs s.toList [] [])

private def asciiLower (s : String) : String :=
  s.toLower

/-- Check whether `cs` begins with prefix `pref` followed by end-of-list or `[-_.]`. -/
private def startsWithToken (cs : List Char) (pref : List Char) : Bool :=
  match pref, cs with
  | [], [] => true
  | [], c :: _ => isTokenBoundary c
  | p :: ps, c :: rest => p == c && startsWithToken rest ps
  | _ :: _, [] => false

/-- Check whether `cs` begins with `o` followed by one or more ASCII digits and boundary/end. -/
private def startsWithODigits (cs : List Char) : Bool :=
  match cs with
  | 'o' :: d :: rest =>
      if d.isDigit then
        let after := rest.dropWhile Char.isDigit
        match after with
        | [] => true
        | c :: _ => isTokenBoundary c
      else false
  | _ => false

private def hasBoundaryMatch (s : String) (pred : List Char → Bool) : Bool :=
  let cs := (asciiLower s).toList
  let rec scan (atStart : Bool) : List Char → Bool
    | [] => false
    | c :: rest =>
        if atStart && pred (c :: rest) then true
        else scan (isDelim c) rest
  scan true cs

/-- Check whether suffix `cs` starts with an owned model token and contains no later delimiter
    (matching Python's `(?:^|[/,.:\\])(?P<model>(?:claude|gpt|chatgpt|codex|o\d+|gemini)(?:[-_.].*)?)$`). -/
private def matchOwnedSuffix (cs : List Char) : Bool :=
  let okPrefix :=
    startsWithToken cs "claude".toList ||
    startsWithToken cs "gpt".toList ||
    startsWithToken cs "chatgpt".toList ||
    startsWithToken cs "codex".toList ||
    startsWithToken cs "gemini".toList ||
    startsWithODigits cs
  okPrefix

/-- Normalize a gateway model name while stripping provider prefixes on owned families. -/
def canonicalGatewayName (raw : String) : String :=
  let trimmed := raw.trimAscii.toString
  if trimmed.isEmpty then ""
  else
    let slashNorm := String.ofList (trimmed.toList.map fun c => if c == '\\' then '/' else c)
    let normalized := asciiLower (collapseSpaces slashNorm)
    -- Search left-to-right at start or right after a delimiter `[/,.:\\]`
    let cs := normalized.toList
    let rec findOwned (atStart : Bool) : List Char → Option String
      | [] => none
      | c :: rest =>
          if atStart && matchOwnedSuffix (c :: rest) then
            some (String.ofList (c :: rest))
          else
            findOwned (isDelim c) rest
    match findOwned true cs with
    | some owned => owned
    | none => normalized

/-- Classify a model name into `claude | codex | gemini | oneapi | unclassified`. -/
def classifyGatewayOwner (raw : String) : Owner :=
  let hyphenated := String.intercalate "-" ((collapseSpaces raw).splitOn " " |>.filter (fun s => !s.isEmpty))
  if hyphenated.isEmpty then .unclassified
  else if hasBoundaryMatch hyphenated (fun cs => startsWithToken cs "claude".toList) then .claude
  else if hasBoundaryMatch hyphenated (fun cs =>
    startsWithToken cs "gpt".toList ||
    startsWithToken cs "chatgpt".toList ||
    startsWithToken cs "codex".toList ||
    startsWithODigits cs) then .codex
  else if hasBoundaryMatch hyphenated (fun cs => startsWithToken cs "gemini".toList) then .gemini
  else .oneapi

/-- Split a model name into lowercase word tokens (`-`, `_`, whitespace treated as separators). -/
def modelWords (name : String) : List String :=
  let lowered := asciiLower name
  let rec split (cs : List Char) (cur : List Char) (acc : List String) : List String :=
    match cs with
    | [] =>
        let acc' := if cur.isEmpty then acc else String.ofList cur.reverse :: acc
        acc'.reverse
    | c :: rest =>
        if c == '-' || c == '_' || c.isWhitespace then
          let acc' := if cur.isEmpty then acc else String.ofList cur.reverse :: acc
          split rest [] acc'
        else
          split rest (c :: cur) acc
  split lowered.toList [] []

private def titleCase (s : String) : String :=
  match s.toList with
  | [] => ""
  | c :: rest => String.ofList (c.toUpper :: rest.map Char.toLower)

private def otherFamilyPrefixes : List String :=
  ["legacy", "unclassified", "unknown", "auto", "unattributed", "comate"]

/-- Map an owner + model name to UI family name. -/
def ledgerFamily (owner : Owner) (name : String) : String :=
  match owner with
  | .codex => "Codex"
  | .claude => "Claude"
  | .gemini => "Gemini"
  | .unclassified => "Other"
  | .oneapi =>
      let tail :=
        match (name.splitOn "/").reverse with
        | last :: _ => last
        | [] => name
      match modelWords tail with
      | [] => "Other"
      | first :: _ =>
          if otherFamilyPrefixes.contains first then "Other"
          else match first with
          | "deepseek" => "DeepSeek"
          | "minimax" => "MiniMax"
          | "glm" => "GLM"
          | "ernie" => "ERNIE"
          | other => titleCase other

def applyGatewayAlias (modelId : String) (aliases : Std.TreeMap.Raw String String compare) : String :=
  let name := modelId.trimAscii.toString
  match aliases.get? name with
  | some mapped => mapped
  | none => if name.isEmpty then "unknown" else name

end LedgerCore
