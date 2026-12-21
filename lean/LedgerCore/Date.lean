/-
Pure Gregorian calendar dates (`YYYY-MM-DD`) and ISO-8601 timestamp handling
with IANA timezone resolution via Lean 4's built-in `Std.Time.Database`.
-/
import Std.Time

namespace LedgerCore

/-- A validated Gregorian calendar date. -/
structure IsoDate where
  year : Nat
  month : Nat
  day : Nat
  deriving Repr, BEq, DecidableEq, Inhabited

namespace IsoDate

def isLeapYear (y : Nat) : Bool :=
  (y % 4 == 0 && y % 100 != 0) || (y % 400 == 0)

def daysInMonth (y m : Nat) : Nat :=
  match m with
  | 1 | 3 | 5 | 7 | 8 | 10 | 12 => 31
  | 4 | 6 | 9 | 11 => 30
  | 2 => if isLeapYear y then 29 else 28
  | _ => 0

def isValid (y m d : Nat) : Bool :=
  y >= 1 && y <= 9999 && m >= 1 && m <= 12 && d >= 1 && d <= daysInMonth y m

private def padZero (width n : Nat) : String :=
  let s := toString n
  if s.length >= width then s
  else String.ofList (List.replicate (width - s.length) '0') ++ s

def toString (d : IsoDate) : String :=
  s!"{padZero 4 d.year}-{padZero 2 d.month}-{padZero 2 d.day}"

instance : ToString IsoDate := ⟨IsoDate.toString⟩

/-- Howard Hinnant's civil-to-days algorithm (days since 1970-01-01). -/
def toDayNumber (d : IsoDate) : Int :=
  let y : Int := Int.ofNat d.year - (if d.month <= 2 then 1 else 0)
  let era : Int := (if y >= 0 then y else y - 399) / 400
  let yoe : Int := y - era * 400
  let m : Int := Int.ofNat d.month
  let doy : Int := (153 * (m + (if m > 2 then -3 else 9)) + 2) / 5 + Int.ofNat d.day - 1
  let doe : Int := yoe * 365 + yoe / 4 - yoe / 100 + doy
  era * 146097 + doe - 719468

/-- Inverse of `toDayNumber` (days since 1970-01-01 → Gregorian `IsoDate`). -/
def ofDayNumber (z : Int) : IsoDate :=
  let z' := z + 719468
  let era : Int := (if z' >= 0 then z' else z' - 146096) / 146097
  let doe : Int := z' - era * 146097
  let yoe : Int := (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365
  let y : Int := yoe + era * 400
  let doy : Int := doe - (365 * yoe + yoe / 4 - yoe / 100)
  let mp : Int := (5 * doy + 2) / 153
  let d : Int := doy - (153 * mp + 2) / 5 + 1
  let m : Int := mp + (if mp < 10 then 3 else -9)
  let yFinal : Int := y + (if m <= 2 then 1 else 0)
  ⟨yFinal.toNat, m.toNat, d.toNat⟩

def shiftDays (d : IsoDate) (delta : Int) : IsoDate :=
  ofDayNumber (d.toDayNumber + delta)

def diffDays (later earlier : IsoDate) : Int :=
  later.toDayNumber - earlier.toDayNumber

def compareDates (a b : IsoDate) : Ordering :=
  compare a.toDayNumber b.toDayNumber

instance : Ord IsoDate := ⟨compareDates⟩

private def parseNatExact (s : String) (expectedLen : Nat) : Option Nat :=
  if s.length != expectedLen then none
  else if s.toList.all Char.isDigit then s.toNat?
  else none

/-- Strict `YYYY-MM-DD` parser matching Python `date.fromisoformat` + round-trip equality. -/
def parse? (raw : String) : Option IsoDate :=
  let s := raw.trimAscii.toString
  if s.length != 10 then none
  else
    let cs := s.toList
    match cs with
    | [y1, y2, y3, y4, '-', m1, m2, '-', d1, d2] =>
        match parseNatExact (String.ofList [y1, y2, y3, y4]) 4,
              parseNatExact (String.ofList [m1, m2]) 2,
              parseNatExact (String.ofList [d1, d2]) 2 with
        | some y, some m, some d =>
            if isValid y m d then some ⟨y, m, d⟩ else none
        | _, _, _ => none
    | _ => none

end IsoDate

/-- Shift a validated ISO date string by `delta` days (returns input unchanged if invalid). -/
def shiftDayStr (s : String) (delta : Int) : String :=
  match IsoDate.parse? s with
  | some d => (d.shiftDays delta).toString
  | none => s

/-- Look up UTC offset in seconds for an epoch instant using IANA `ZoneRules`. -/
def utcOffsetSecondsAt (rules : Std.Time.TimeZone.ZoneRules) (utcSecs : Int) : Int :=
  let transitions := rules.transitions
  if transitions.isEmpty then
    rules.initialLocalTimeType.gmtOffset.second.val
  else
    let rec findLast (idx : Nat) (best : Std.Time.TimeZone.LocalTimeType) : Int :=
      if h : idx < transitions.size then
        let tr := transitions[idx]
        if tr.time.val <= utcSecs then
          findLast (idx + 1) tr.localTimeType
        else
          best.gmtOffset.second.val
      else
        best.gmtOffset.second.val
    findLast 0 rules.initialLocalTimeType

/-- Parsed UTC instant (seconds since 1970-01-01T00:00:00Z + optional sub-second nanoseconds). -/
structure Instant where
  utcSecs : Int
  nanos : Nat := 0
  deriving Repr, BEq, DecidableEq, Inhabited

namespace Instant

def compareInstants (a b : Instant) : Ordering :=
  match compare a.utcSecs b.utcSecs with
  | .eq => compare a.nanos b.nanos
  | other => other

instance : Ord Instant := ⟨compareInstants⟩

private def parseDigits (cs : List Char) : Option Nat :=
  if cs.isEmpty || !cs.all Char.isDigit then none
  else (String.ofList cs).toNat?

/-- Parse an ISO-8601 timestamp (`YYYY-MM-DD[T ]HH:MM:SS[.frac](Z|+HH:MM|-HH:MM)`).
    If `defaultRules` is provided and no timezone suffix is present, interprets wall time in that zone. -/
def parse? (raw : String) (defaultRules : Option Std.Time.TimeZone.ZoneRules := none) : Option Instant :=
  let s := raw.trimAscii.toString
  if s.length < 19 then none
  else
    let cs := s.toList
    let dateStr := String.ofList (cs.take 10)
    match IsoDate.parse? dateStr with
    | none => none
    | some d =>
        let rest := cs.drop 10
        match rest with
        | sep :: h1 :: h2 :: ':' :: m1 :: m2 :: ':' :: s1 :: s2 :: tail =>
            if sep != 'T' && sep != 't' && sep != ' ' then none
            else
              match parseDigits [h1, h2], parseDigits [m1, m2], parseDigits [s1, s2] with
              | some hh, some mm, some ss =>
                  if hh > 23 || mm > 59 || ss > 59 then none
                  else
                    -- Optional fractional seconds (.123456)
                    let (nanosOpt, tzTail) : Option Nat × List Char :=
                      match tail with
                      | '.' :: afterDot =>
                          let fracDigits := afterDot.takeWhile Char.isDigit
                          let rem := afterDot.drop fracDigits.length
                          if fracDigits.isEmpty then (none, rem)
                          else
                            let padded := (fracDigits.take 9) ++ List.replicate (9 - min 9 fracDigits.length) '0'
                            (parseDigits padded, rem)
                      | _ => (some 0, tail)
                    match nanosOpt with
                    | none => none
                    | some nanos =>
                        let wallSecs : Int :=
                          d.toDayNumber * 86400 + Int.ofNat (hh * 3600 + mm * 60 + ss)
                        match tzTail with
                        | ['Z'] | ['z'] => some ⟨wallSecs, nanos⟩
                        | sign :: oh1 :: oh2 :: ':' :: om1 :: om2 :: [] =>
                            if sign != '+' && sign != '-' then none
                            else
                              match parseDigits [oh1, oh2], parseDigits [om1, om2] with
                              | some oh, some om =>
                                  if oh > 23 || om > 59 then none
                                  else
                                    let off : Int := Int.ofNat (oh * 3600 + om * 60)
                                    let signedOff := if sign == '-' then -off else off
                                    some ⟨wallSecs - signedOff, nanos⟩
                              | _, _ => none
                        | sign :: oh1 :: oh2 :: om1 :: om2 :: [] =>
                            if sign != '+' && sign != '-' then none
                            else
                              match parseDigits [oh1, oh2], parseDigits [om1, om2] with
                              | some oh, some om =>
                                  if oh > 23 || om > 59 then none
                                  else
                                    let off : Int := Int.ofNat (oh * 3600 + om * 60)
                                    let signedOff := if sign == '-' then -off else off
                                    some ⟨wallSecs - signedOff, nanos⟩
                              | _, _ => none
                        | [] =>
                            match defaultRules with
                            | none => none
                            | some rules =>
                                -- Approximate UTC offset at wall time (exact for non-DST zones like Asia/Shanghai).
                                let off := utcOffsetSecondsAt rules wallSecs
                                some ⟨wallSecs - off, nanos⟩
                        | _ => none
              | _, _, _ => none
        | _ => none

private def pad2 (n : Nat) : String :=
  if n < 10 then s!"0{n}" else toString n

/-- Format an instant in UTC as `YYYY-MM-DDTHH:MM:SSZ` (zero microseconds). -/
def formatUtc (inst : Instant) : String :=
  let dayNum := Int.fdiv inst.utcSecs 86400
  let secOfDay := (Int.fmod inst.utcSecs 86400).toNat
  let d := IsoDate.ofDayNumber dayNum
  let hh := secOfDay / 3600
  let mm := (secOfDay % 3600) / 60
  let ss := secOfDay % 60
  s!"{d.toString}T{pad2 hh}:{pad2 mm}:{pad2 ss}Z"

/-- Format an instant in the given IANA zone rules as `YYYY-MM-DDTHH:MM:SS±HH:MM`. -/
def formatInZone (inst : Instant) (rules : Std.Time.TimeZone.ZoneRules) : String :=
  let off := utcOffsetSecondsAt rules inst.utcSecs
  let localSecs := inst.utcSecs + off
  let dayNum := Int.fdiv localSecs 86400
  let secOfDay := (Int.fmod localSecs 86400).toNat
  let d := IsoDate.ofDayNumber dayNum
  let hh := secOfDay / 3600
  let mm := (secOfDay % 3600) / 60
  let ss := secOfDay % 60
  let sign := if off < 0 then "-" else "+"
  let absOff := off.natAbs
  let oh := absOff / 3600
  let om := (absOff % 3600) / 60
  s!"{d.toString}T{pad2 hh}:{pad2 mm}:{pad2 ss}{sign}{pad2 oh}:{pad2 om}"

/-- Extract the local calendar `IsoDate` of an instant in the given zone. -/
def localDateInZone (inst : Instant) (rules : Std.Time.TimeZone.ZoneRules) : IsoDate :=
  let off := utcOffsetSecondsAt rules inst.utcSecs
  let localSecs := inst.utcSecs + off
  IsoDate.ofDayNumber (Int.fdiv localSecs 86400)

end Instant

/-- Resolve IANA timezone rules (explicitly supporting `UTC` even in minimal containers). -/
def resolveZoneRules (tzName : String) : IO Std.Time.TimeZone.ZoneRules := do
  let name := tzName.trimAscii.toString
  if name.isEmpty then
    throw (IO.userError "invalid timezone: empty")
  if name == "UTC" || name == "Etc/UTC" then
    return Std.Time.TimeZone.ZoneRules.UTC
  try
    Std.Time.Database.defaultGetZoneRules name
  catch _ =>
    throw (IO.userError s!"invalid timezone: {name}")

end LedgerCore
