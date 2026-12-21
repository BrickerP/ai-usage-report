/-
Compile-time zero-`sorry` and standard-axioms-only gate.

Running `lake build` compiles this module; if ANY theorem uses `sorryAx`,
`Lean.ofReduceBool`, or any custom axiom outside `{propext, Classical.choice, Quot.sound}`,
compilation fails immediately with a build error.
-/
import Lean
import LedgerCore.Theorems

open Lean Elab Command

namespace LedgerCore.AxiomCheck

private def allowedAxioms : List Name :=
  [``propext, ``Classical.choice, ``Quot.sound]

elab "#verify_axioms " ids:ident+ : command => do
  for id in ids do
    let name ← liftCoreM <| realizeGlobalConstNoOverloadWithInfo id
    let axioms ← collectAxioms name
    let forbidden := axioms.toList.filter fun ax => !allowedAxioms.contains ax
    if !forbidden.isEmpty then
      throwError "Theorem {name} depends on forbidden axiom(s): {forbidden}"

#verify_axioms
  LedgerCore.Theorems.tokenVec_total_decomp
  LedgerCore.Theorems.tokenVec_add_total
  LedgerCore.Theorems.tokenVec_add_cache
  LedgerCore.Theorems.modelOutput_ofMeasured_conserves_tokens
  LedgerCore.Theorems.priceTokensWithRate_requires_cacheRead
  LedgerCore.Theorems.priceTokensWithRate_requires_cacheCreate
  LedgerCore.Theorems.priceTokensWithRate_exact
  LedgerCore.Theorems.priceTokensWithRate_cacheWrite_only_uses_cacheCreate
  LedgerCore.Theorems.priceTokensWithRate_cacheWrite_independent_of_cacheRead
  LedgerCore.Theorems.resolveInEvents_append_future
  LedgerCore.Theorems.windowRateFraction_append_future
  LedgerCore.Theorems.estimateQuotaFraction_append_future_anchored
  LedgerCore.Theorems.canonicalFromList_idempotent
  LedgerCore.Theorems.mergeLocalModel_monotone
  LedgerCore.Theorems.mergeLocalModel_ge_fresh
  LedgerCore.Theorems.mergeLocalModel_preserves_name
  LedgerCore.Theorems.nextMutableDayNumber_clean
  LedgerCore.Theorems.nextMutableDayNumber_incomplete_bounded
  LedgerCore.Theorems.scanSinceDayNumber_incomplete_bounded
  LedgerCore.Theorems.finalizeAudit_token_partition
  LedgerCore.Theorems.finalizeAudit_no_attention_implies_all_allowlisted

end LedgerCore.AxiomCheck
