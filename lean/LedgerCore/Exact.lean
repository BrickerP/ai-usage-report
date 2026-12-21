/-
Exact base-10 decimal and token-component arithmetic for LedgerCore.

Every monetary rate (USD per 1M tokens) and quota conversion (1/250,000 CNY,
14/25,000,000 USD) is an exact terminating decimal. Computing in exact integer
mantissas avoids IEEE-754 rounding drift and lets the Lean kernel prove exact
algebraic conservation and pricing theorems without opaque `Float` primitives.
-/
import Lean.Data.Json

namespace LedgerCore

/-- Exact base-10 decimal representing `mantissa / 10^scale`. -/
structure Decimal where
  mantissa : Int
  scale : Nat
  deriving Repr, Inhabited

namespace Decimal

def zero : Decimal := ⟨0, 0⟩

def ofInt (n : Int) : Decimal := ⟨n, 0⟩

def ofNat (n : Nat) : Decimal := ⟨Int.ofNat n, 0⟩

/-- Normalize trailing decimal zeros so equal finite decimals have identical representation. -/
def normalize (d : Decimal) : Decimal :=
  if d.mantissa == 0 then
    ⟨0, 0⟩
  else
    let rec loop : Nat → Int → Nat → Decimal
      | 0, m, s => ⟨m, s⟩
      | fuel + 1, m, s =>
          if s > 0 && m % 10 == 0 then
            loop fuel (m / 10) (s - 1)
          else
            ⟨m, s⟩
    loop d.scale d.mantissa d.scale

/-- Exact rational numerator/denominator comparison without precision loss. -/
def eqv (a b : Decimal) : Bool :=
  if a.scale <= b.scale then
    a.mantissa * Int.ofNat (10 ^ (b.scale - a.scale)) == b.mantissa
  else
    a.mantissa == b.mantissa * Int.ofNat (10 ^ (a.scale - b.scale))

instance : BEq Decimal where
  beq := eqv

/-- Align two decimals to `max a.scale b.scale` and add exact mantissas. -/
def add (a b : Decimal) : Decimal :=
  if a.mantissa == 0 then b
  else if b.mantissa == 0 then a
  else if a.scale <= b.scale then
    ⟨a.mantissa * Int.ofNat (10 ^ (b.scale - a.scale)) + b.mantissa, b.scale⟩
  else
    ⟨a.mantissa + b.mantissa * Int.ofNat (10 ^ (a.scale - b.scale)), a.scale⟩

/-- Exact decimal multiplication (short-circuiting zero to avoid spurious scale growth). -/
def mul (a b : Decimal) : Decimal :=
  if a.mantissa == 0 || b.mantissa == 0 then Decimal.zero
  else ⟨a.mantissa * b.mantissa, a.scale + b.scale⟩

/-- Divide by `10^k` exactly by increasing scale. -/
def divPow10 (a : Decimal) (k : Nat) : Decimal :=
  ⟨a.mantissa, a.scale + k⟩

def isNonNeg (d : Decimal) : Bool := d.mantissa >= 0

def isPos (d : Decimal) : Bool := d.mantissa > 0

instance : Add Decimal := ⟨Decimal.add⟩
instance : Mul Decimal := ⟨Decimal.mul⟩

/-- Convert a `Lean.JsonNumber` losslessly to `Decimal`. -/
def ofJsonNumber (n : Lean.JsonNumber) : Decimal :=
  ⟨n.mantissa, n.exponent⟩

/-- Convert a `Decimal` to a normalized `Lean.JsonNumber`. -/
def toJsonNumber (d : Decimal) : Lean.JsonNumber :=
  let n := d.normalize
  ⟨n.mantissa, n.scale⟩

/-- Convert a `Decimal` to `Float` (only for auxiliary display/comparison if needed). -/
def toFloat (d : Decimal) : Float :=
  let n := d.normalize
  Lean.JsonNumber.toFloat ⟨n.mantissa, n.scale⟩

/-- Round half-to-even to `targetScale` decimal places (matches Python `round(x, k)`). -/
def roundToScale (d : Decimal) (targetScale : Nat) : Decimal :=
  let n := d.normalize
  if n.scale <= targetScale then
    n
  else
    let shift := n.scale - targetScale
    let factor : Nat := 10 ^ shift
    let neg := n.mantissa < 0
    let absM : Nat := n.mantissa.natAbs
    let q := absM / factor
    let r := absM % factor
    let rounded :=
      if 2 * r < factor then q
      else if 2 * r > factor then q + 1
      else if q % 2 == 0 then q else q + 1
    let signed : Int := if neg then -(Int.ofNat rounded) else Int.ofNat rounded
    Decimal.normalize ⟨signed, targetScale⟩

/-- Render a decimal string matching Python's `float` JSON format (e.g. `10.0`, `0.2`, `0.075`). -/
def toPythonFloatString (d : Decimal) : String :=
  let n := d.normalize
  if n.scale == 0 then
    s!"{n.mantissa}.0"
  else
    let neg := n.mantissa < 0
    let digits := toString n.mantissa.natAbs
    let body :=
      if digits.length <= n.scale then
        let pad := String.ofList (List.replicate (n.scale - digits.length) '0')
        s!"0.{pad}{digits}"
      else
        let split := digits.length - n.scale
        let chars := digits.toList
        let intPart := String.ofList (chars.take split)
        let fracPart := String.ofList (chars.drop split)
        s!"{intPart}.{fracPart}"
    if neg then "-" ++ body else body

/-- Exact quota-to-CNY conversion: `quota / 250_000 = (quota * 4) / 10^6`. -/
def quotaToCny (quota : Nat) : Decimal :=
  Decimal.normalize ⟨Int.ofNat (quota * 4), 6⟩

/-- Exact quota-to-USD conversion: `quota * 0.14 / 250_000 = (quota * 56) / 10^8`. -/
def quotaToUsd (quota : Nat) : Decimal :=
  Decimal.normalize ⟨Int.ofNat (quota * 56), 8⟩

end Decimal

/-- Disjoint token components for a model or day. -/
structure TokenVec where
  input : Nat := 0
  output : Nat := 0
  cacheRead : Nat := 0
  cacheWrite : Nat := 0
  deriving Repr, BEq, DecidableEq, Inhabited

namespace TokenVec

def zero : TokenVec := {}

def total (t : TokenVec) : Nat :=
  t.input + t.output + t.cacheRead + t.cacheWrite

def cache (t : TokenVec) : Nat :=
  t.cacheRead + t.cacheWrite

def add (a b : TokenVec) : TokenVec :=
  { input := a.input + b.input
    output := a.output + b.output
    cacheRead := a.cacheRead + b.cacheRead
    cacheWrite := a.cacheWrite + b.cacheWrite }

instance : Add TokenVec := ⟨TokenVec.add⟩

end TokenVec

/-- Exact round-half-to-even for `round(tokens * num / den)` in pure `Nat` arithmetic. -/
def roundMulDivEven (tokens num den : Nat) : Nat :=
  if den == 0 then 0
  else
    let prod := tokens * num
    let q := prod / den
    let r := prod % den
    if 2 * r < den then q
    else if 2 * r > den then q + 1
    else if q % 2 == 0 then q else q + 1

end LedgerCore
