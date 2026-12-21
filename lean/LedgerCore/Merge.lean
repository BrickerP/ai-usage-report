/-
Executable high-water local merge and bounded `mutable_from` advancement logic.

Proved monotone (deleted local JSONL never shrinks stored token totals) and
bounded (incomplete scans never look back further than 14 days) in `Theorems.lean`.
-/
import LedgerCore.Exact
import LedgerCore.Date

namespace LedgerCore

def maxIncompleteLookbackDays : Nat := 14

/-- Stored per-model local token entry (Codex or Antigravity). -/
structure LocalModelRow where
  model : String
  tokens : TokenVec
  reasoning : Option Nat := none
  reasoningPartial : Bool := false
  legacyCost : Option Decimal := none
  deriving Repr, BEq, Inhabited

/-- High-water merge for a single model on a single calendar day.
    If `fresh` has strictly more tokens, accept `fresh` (preserving `legacyCost`).
    If equal, accept `fresh` (preserving `reasoning` and `legacyCost`).
    If `fresh` has fewer tokens (deleted/archived local logs), retain `prev`. -/
def mergeLocalModel (prev fresh : LocalModelRow) : LocalModelRow :=
  let prevTok := prev.tokens.total
  let freshTok := fresh.tokens.total
  if freshTok > prevTok then
    { fresh with legacyCost := fresh.legacyCost.orElse (fun _ => prev.legacyCost) }
  else if freshTok == prevTok then
    { fresh with
      reasoning := fresh.reasoning.orElse (fun _ => prev.reasoning)
      legacyCost := fresh.legacyCost.orElse (fun _ => prev.legacyCost) }
  else
    prev

/-- High-water merge for one day's list of models (keyed by `model` name). -/
def mergeLocalDay (existing fresh : List LocalModelRow) : List LocalModelRow :=
  let updated := fresh.foldl (fun acc item =>
    if acc.any (fun r => r.model == item.model) then
      acc.map fun r => if r.model == item.model then mergeLocalModel r item else r
    else
      acc ++ [item]
  ) existing
  updated

/-- Compute next `mutable_from` day number after a local scan.
    - Clean scan: always advances to `today - 1`.
    - Incomplete scan: bounded below by `today - 14` so corrupt historical files never stall scans. -/
def nextMutableDayNumber (today : Int) (scanSince? : Option Int) (scanComplete : Bool) : Int :=
  if scanComplete then
    today - 1
  else
    let floor := today - Int.ofNat maxIncompleteLookbackDays
    match scanSince? with
    | some s => max s floor
    | none => floor

/-- Compute `scan_since` day number before scanning, bounded on prior incomplete scans. -/
def scanSinceDayNumber (today : Int) (prevMutable? : Option Int) (prevScanComplete : Bool) (hasPriorDaily : Bool) : Option Int :=
  match prevMutable? with
  | some pm =>
      if pm <= today then
        if !prevScanComplete then
          some (max pm (today - Int.ofNat maxIncompleteLookbackDays))
        else
          some pm
      else if hasPriorDaily then
        some (today - 1)
      else
        none
  | none =>
      if hasPriorDaily then some (today - 1) else none

end LedgerCore
