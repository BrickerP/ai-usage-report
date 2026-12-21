/-
Machine-checked mathematical invariants proved directly on the executable
functions shipped in `ledger-core` (zero separate toy model, zero `sorry`).
-/
import LedgerCore.Exact
import LedgerCore.Pricing
import LedgerCore.Merge
import LedgerCore.Reducer

namespace LedgerCore.Theorems

-- ============================================================================
-- 1. Token Component Conservation
-- ============================================================================

theorem tokenVec_total_decomp (t : TokenVec) :
    t.total = t.input + t.output + t.cache := by
  unfold TokenVec.total TokenVec.cache
  omega

theorem tokenVec_add_total (a b : TokenVec) :
    (a + b).total = a.total + b.total := by
  change (TokenVec.add a b).total = a.total + b.total
  unfold TokenVec.add TokenVec.total
  dsimp
  omega

theorem tokenVec_add_cache (a b : TokenVec) :
    (a + b).cache = a.cache + b.cache := by
  change (TokenVec.add a b).cache = a.cache + b.cache
  unfold TokenVec.add TokenVec.cache
  dsimp
  omega

theorem modelOutput_ofMeasured_conserves_tokens
    (family name : String) (t : TokenVec) (cost : Decimal)
    (unpriced : Bool) (gateway external : Option Decimal)
    (reasoning : Option Nat) (reasoningPartial : Bool) (requests : Option Nat) :
    let m := ModelOutput.ofMeasured family name t cost unpriced gateway external reasoning reasoningPartial requests
    m.tokens = t.input + t.output + t.cacheRead + t.cacheWrite ∧
    m.cache? = some (t.cacheRead + t.cacheWrite) := by
  simp [ModelOutput.ofMeasured, ModelOutput.cache?, TokenVec.total, TokenVec.cache]

-- ============================================================================
-- 2. Zero Cache-Write Mixing & Exact Component Pricing
-- ============================================================================

theorem priceTokensWithRate_requires_cacheRead
    (spec : RateSpec) (t : TokenVec)
    (hPos : t.cacheRead > 0) (hNone : spec.cacheRead = none) :
    priceTokensWithRate spec t = .error "missing_rate_component" := by
  unfold priceTokensWithRate
  simp [hPos, hNone]

theorem priceTokensWithRate_requires_cacheCreate
    (spec : RateSpec) (t : TokenVec)
    (hReadOk : !(t.cacheRead > 0 && spec.cacheRead.isNone))
    (hPos : t.cacheWrite > 0) (hNone : spec.cacheCreate = none) :
    priceTokensWithRate spec t = .error "missing_rate_component" := by
  unfold priceTokensWithRate
  simp only [Bool.not_eq_true'] at hReadOk
  simp [hReadOk, hPos, hNone]

theorem priceTokensWithRate_exact
    (spec : RateSpec) (t : TokenVec) (cr cw : Decimal)
    (hCr : spec.cacheRead = some cr) (hCw : spec.cacheCreate = some cw) :
    priceTokensWithRate spec t =
      .ok (Decimal.divPow10
        (Decimal.ofNat t.input * spec.input +
         Decimal.ofNat t.output * spec.output +
         Decimal.ofNat t.cacheRead * cr +
         Decimal.ofNat t.cacheWrite * cw) 6).normalize := by
  unfold priceTokensWithRate
  simp [hCr, hCw]

/-- Pure `cacheWrite` tokens are priced solely by `cacheCreate`, completely independent of
    `input`, `output`, and `cacheRead` (even when `cacheRead` is absent or changed). -/
theorem priceTokensWithRate_cacheWrite_only_uses_cacheCreate
    (inp outp cw : Decimal) (cr? : Option Decimal) (cwTokens : Nat) :
    let t : TokenVec := { input := 0, output := 0, cacheRead := 0, cacheWrite := cwTokens }
    priceTokensWithRate { input := inp, output := outp, cacheRead := cr?, cacheCreate := some cw } t =
      .ok (Decimal.divPow10 (Decimal.ofNat cwTokens * cw) 6).normalize := by
  intro t
  unfold priceTokensWithRate
  simp only [t, Nat.not_lt_zero, decide_false, Bool.false_and, Bool.false_eq_true, ↓reduceIte,
    Option.isNone_some, Bool.and_false, Option.getD_some]
  have hZeroMul : ∀ d : Decimal, Decimal.ofNat 0 * d = Decimal.zero := fun d => by
    change Decimal.mul (Decimal.ofNat 0) d = Decimal.zero
    simp [Decimal.mul, Decimal.ofNat]
  have hZeroAdd : ∀ d : Decimal, Decimal.zero + d = d := fun d => by
    change Decimal.add Decimal.zero d = d
    simp [Decimal.add, Decimal.zero]
  rw [hZeroMul inp, hZeroMul outp, hZeroMul (cr?.getD Decimal.zero)]
  rw [hZeroAdd Decimal.zero, hZeroAdd Decimal.zero, hZeroAdd (Decimal.ofNat cwTokens * cw)]

/-- Changing `cacheRead` rate never affects the price of a `cacheWrite` token vector
    when `cacheRead = 0` — mathematically ruling out cacheWrite-to-cacheRead folding. -/
theorem priceTokensWithRate_cacheWrite_independent_of_cacheRead
    (inp outp cw : Decimal) (cr1? cr2? : Option Decimal) (cwTokens : Nat) :
    let t : TokenVec := { input := 0, output := 0, cacheRead := 0, cacheWrite := cwTokens }
    priceTokensWithRate { input := inp, output := outp, cacheRead := cr1?, cacheCreate := some cw } t =
    priceTokensWithRate { input := inp, output := outp, cacheRead := cr2?, cacheCreate := some cw } t := by
  intro t
  rw [priceTokensWithRate_cacheWrite_only_uses_cacheCreate inp outp cw cr1? cwTokens]
  rw [priceTokensWithRate_cacheWrite_only_uses_cacheCreate inp outp cw cr2? cwTokens]

-- ============================================================================
-- 3. Historical Immutability / Zero Drift
-- ============================================================================

theorem resolveInEvents_append_future
    (events : List RateEvent) (ev : RateEvent) (d : String)
    (hFuture : !(ev.effectiveFrom <= d)) :
    resolveInEvents (events ++ [ev]) (some d) = resolveInEvents events (some d) := by
  have hNot : ¬(ev.effectiveFrom ≤ d) := by simpa using hFuture
  unfold resolveInEvents
  rw [List.foldl_append]
  simp [hNot]

theorem windowRateFraction_append_future
    (entries : List PrimaryRateSample) (sample : PrimaryRateSample)
    (winStart dateKey : String)
    (hFuture : !(sample.date <= dateKey)) :
    windowRateFraction (entries ++ [sample]) winStart dateKey =
    windowRateFraction entries winStart dateKey := by
  have hNot : ¬(sample.date ≤ dateKey) := by simpa using hFuture
  unfold windowRateFraction
  rw [List.foldl_append]
  simp [hNot]

theorem estimateQuotaFraction_append_future_anchored
    (entries : List PrimaryRateSample) (sample : PrimaryRateSample)
    (dateKey : String) (frac : Nat × Nat)
    (hWin : windowRateFraction entries (shiftDayStr dateKey (-(Int.ofNat (rateWindowDays - 1)))) dateKey = some frac)
    (hFuture : !(sample.date <= dateKey)) :
    estimateQuotaFraction (entries ++ [sample]) dateKey = some frac := by
  unfold estimateQuotaFraction
  dsimp only
  rw [windowRateFraction_append_future entries sample _ dateKey hFuture]
  rw [hWin]

-- ============================================================================
-- 4. Alias Acyclicity & Idempotence
-- ============================================================================

def AcyclicAliases (aliases : List (String × String)) : Prop :=
  ∀ p ∈ aliases, ∀ q ∈ aliases, p.2 ≠ q.1

theorem canonicalFromList_idempotent
    (aliases : List (String × String))
    (hNoChain : AcyclicAliases aliases)
    (name : String) :
    canonicalLookup aliases (canonicalLookup aliases name) = canonicalLookup aliases name := by
  unfold canonicalLookup
  cases hFind : aliases.find? (fun pair => pair.1 == name) with
  | none =>
      simp [hFind]
  | some p =>
      have hpMem : p ∈ aliases := List.mem_of_find?_eq_some hFind
      cases hFind2 : aliases.find? (fun pair => pair.1 == p.2) with
      | none => rfl
      | some q =>
          have hqMem : q ∈ aliases := List.mem_of_find?_eq_some hFind2
          have hqEq : (q.1 == p.2) = true := by simpa using List.find?_some hFind2
          have hEq : p.2 = q.1 := (beq_iff_eq.mp hqEq).symm
          exact absurd hEq (hNoChain p hpMem q hqMem)

-- ============================================================================
-- 5. High-Water Merge Monotonicity & Bounded Lookback
-- ============================================================================

theorem mergeLocalModel_monotone (prev fresh : LocalModelRow) :
    (mergeLocalModel prev fresh).tokens.total ≥ prev.tokens.total := by
  unfold mergeLocalModel
  by_cases hGt : fresh.tokens.total > prev.tokens.total
  · simp [hGt]
    omega
  · by_cases hEq : fresh.tokens.total == prev.tokens.total
    · simp [hGt, hEq]
      have : fresh.tokens.total = prev.tokens.total := beq_iff_eq.mp hEq
      omega
    · simp [hGt, hEq]

theorem mergeLocalModel_ge_fresh (prev fresh : LocalModelRow) :
    (mergeLocalModel prev fresh).tokens.total ≥ fresh.tokens.total := by
  unfold mergeLocalModel
  by_cases hGt : fresh.tokens.total > prev.tokens.total
  · simp [hGt]
  · by_cases hEq : fresh.tokens.total == prev.tokens.total
    · simp [hGt, hEq]
    · simp [hGt, hEq]
      omega

theorem mergeLocalModel_preserves_name (prev fresh : LocalModelRow) (h : prev.model = fresh.model) :
    (mergeLocalModel prev fresh).model = prev.model := by
  unfold mergeLocalModel
  by_cases hGt : fresh.tokens.total > prev.tokens.total
  · simp [hGt, h]
  · by_cases hEq : fresh.tokens.total == prev.tokens.total
    · simp [hGt, hEq, h]
    · simp [hGt, hEq]

theorem nextMutableDayNumber_clean (today : Int) (scanSince? : Option Int) :
    nextMutableDayNumber today scanSince? true = today - 1 := by
  simp [nextMutableDayNumber]

theorem nextMutableDayNumber_incomplete_bounded (today : Int) (scanSince? : Option Int) :
    nextMutableDayNumber today scanSince? false ≥ today - Int.ofNat maxIncompleteLookbackDays := by
  unfold nextMutableDayNumber
  cases scanSince? with
  | none => simp
  | some s =>
      simp only [Bool.false_eq_true, ↓reduceIte, ge_iff_le]
      exact Int.le_max_right s (today - Int.ofNat maxIncompleteLookbackDays)

theorem scanSinceDayNumber_incomplete_bounded
    (today pm : Int) (hasPrior : Bool) (hLe : pm ≤ today) :
    ∃ s, scanSinceDayNumber today (some pm) false hasPrior = some s ∧
      s ≥ today - Int.ofNat maxIncompleteLookbackDays := by
  unfold scanSinceDayNumber
  have hDec : decide (pm ≤ today) = true := decide_eq_true hLe
  refine ⟨max pm (today - Int.ofNat maxIncompleteLookbackDays), ?_, ?_⟩
  · simp [hLe]
  · exact Int.le_max_right pm (today - Int.ofNat maxIncompleteLookbackDays)

-- ============================================================================
-- 6. Audit Partition & Alert Completeness
-- ============================================================================

theorem finalizeAudit_token_partition
    (catalog : Catalog) (asOf : String)
    (records totalTokens rawUnpriced : Nat) (rawGaps : List AuditGap) :
    let a := finalizeAudit catalog asOf records totalTokens rawUnpriced rawGaps
    a.summary.pricedTokens + a.summary.unpricedTokens = a.summary.tokens := by
  simp only [finalizeAudit]
  omega

theorem finalizeAudit_no_attention_implies_all_allowlisted
    (catalog : Catalog) (asOf : String)
    (records totalTokens rawUnpriced : Nat) (rawGaps : List AuditGap) :
    let a := finalizeAudit catalog asOf records totalTokens rawUnpriced rawGaps
    a.summary.attentionRequired = false → ∀ g ∈ a.gaps, g.allowlisted = true := by
  intro a hNoAlert
  simpa [a, finalizeAudit] using hNoAlert

end LedgerCore.Theorems
