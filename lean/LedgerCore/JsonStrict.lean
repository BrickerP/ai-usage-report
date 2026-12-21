/-
Strict JSON parser with duplicate-object-key detection (fail-closed)
matching Python's `json.loads(..., object_pairs_hook=_no_duplicate_keys)`.
-/
import Lean.Data.Json
import LedgerCore.Exact

namespace LedgerCore

namespace JsonStrict

private structure ParseState where
  chars : Array Char
  pos : Nat

private def peek? (st : ParseState) : Option Char :=
  st.chars[st.pos]?

private def skipWs (st : ParseState) : ParseState :=
  let rec loop (pos : Nat) : Nat :=
    if h : pos < st.chars.size then
      let c := st.chars[pos]
      if c == ' ' || c == '\t' || c == '\n' || c == '\r' then
        loop (pos + 1)
      else
        pos
    else
      pos
  { st with pos := loop st.pos }

private def hexVal? (c : Char) : Option Nat :=
  let n := c.toNat
  if '0'.toNat <= n && n <= '9'.toNat then some (n - '0'.toNat)
  else if 'a'.toNat <= n && n <= 'f'.toNat then some (10 + n - 'a'.toNat)
  else if 'A'.toNat <= n && n <= 'F'.toNat then some (10 + n - 'A'.toNat)
  else none

private def parseHex4 (st : ParseState) : Except String (Nat × ParseState) := do
  if st.pos + 4 > st.chars.size then
    throw "unterminated \\u escape"
  let mut acc : Nat := 0
  for i in [:4] do
    match hexVal? st.chars[st.pos + i]! with
    | some d => acc := acc * 16 + d
    | none => throw "invalid hex digit in \\u escape"
  return (acc, { st with pos := st.pos + 4 })

private def parseString (st : ParseState) : Except String (String × ParseState) := do
  if peek? st != some '"' then
    throw "expected '\"'"
  let mut st := { st with pos := st.pos + 1 }
  let mut out : String := ""
  while true do
    match peek? st with
    | none => throw "unterminated JSON string"
    | some '"' =>
        return (out, { st with pos := st.pos + 1 })
    | some '\\' =>
        st := { st with pos := st.pos + 1 }
        match peek? st with
        | none => throw "unterminated escape sequence"
        | some '"' => out := out.push '"'; st := { st with pos := st.pos + 1 }
        | some '\\' => out := out.push '\\'; st := { st with pos := st.pos + 1 }
        | some '/' => out := out.push '/'; st := { st with pos := st.pos + 1 }
        | some 'b' => out := out.push '\x08'; st := { st with pos := st.pos + 1 }
        | some 'f' => out := out.push '\x0c'; st := { st with pos := st.pos + 1 }
        | some 'n' => out := out.push '\n'; st := { st with pos := st.pos + 1 }
        | some 'r' => out := out.push '\r'; st := { st with pos := st.pos + 1 }
        | some 't' => out := out.push '\t'; st := { st with pos := st.pos + 1 }
        | some 'u' =>
            let (cp, st1) ← parseHex4 { st with pos := st.pos + 1 }
            -- Handle UTF-16 surrogate pairs
            if 0xD800 <= cp && cp <= 0xDBFF then
              if st1.pos + 2 <= st1.chars.size && st1.chars[st1.pos]! == '\\' && st1.chars[st1.pos + 1]! == 'u' then
                let (low, st2) ← parseHex4 { st1 with pos := st1.pos + 2 }
                if 0xDC00 <= low && low <= 0xDFFF then
                  let full := 0x10000 + ((cp - 0xD800) <<< 10) + (low - 0xDC00)
                  out := out.push (Char.ofNat full)
                  st := st2
                else
                  throw "invalid low surrogate"
              else
                throw "unpaired high surrogate"
            else
              out := out.push (Char.ofNat cp)
              st := st1
        | some c => throw s!"invalid escape \\{c}"
    | some c =>
        if c.toNat < 0x20 then
          throw "unescaped control character in JSON string"
        out := out.push c
        st := { st with pos := st.pos + 1 }
  throw "unreachable"

private def isNumChar (c : Char) : Bool :=
  c.isDigit || c == '-' || c == '+' || c == '.' || c == 'e' || c == 'E'

private def parseNumber (st : ParseState) : Except String (Lean.JsonNumber × ParseState) := do
  let start := st.pos
  let mut p := start
  while p < st.chars.size && isNumChar st.chars[p]! do
    p := p + 1
  let raw := String.ofList (st.chars.extract start p).toList
  match Lean.Json.parse raw with
  | .ok (.num n) => return (n, { st with pos := p })
  | _ => throw s!"invalid JSON number: {raw}"

private def consumeLiteral (st : ParseState) (lit : String) : Except String ParseState := do
  let cs := lit.toList
  if st.pos + cs.length > st.chars.size then
    throw s!"expected {lit}"
  for i in [:cs.length] do
    if st.chars[st.pos + i]! != cs[i]! then
      throw s!"expected {lit}"
  return { st with pos := st.pos + cs.length }

private partial def parseValue (st : ParseState) : Except String (Lean.Json × ParseState) := do
  let st := skipWs st
  match peek? st with
  | none => throw "unexpected end of JSON"
  | some 'n' =>
      let st' ← consumeLiteral st "null"
      return (.null, st')
  | some 't' =>
      let st' ← consumeLiteral st "true"
      return (.bool true, st')
  | some 'f' =>
      let st' ← consumeLiteral st "false"
      return (.bool false, st')
  | some '"' =>
      let (s, st') ← parseString st
      return (.str s, st')
  | some '[' =>
      let mut st := skipWs { st with pos := st.pos + 1 }
      let mut items : Array Lean.Json := #[]
      if peek? st == some ']' then
        return (.arr items, { st with pos := st.pos + 1 })
      while true do
        let (v, st1) ← parseValue st
        items := items.push v
        let st2 := skipWs st1
        match peek? st2 with
        | some ',' => st := { st2 with pos := st2.pos + 1 }
        | some ']' => return (.arr items, { st2 with pos := st2.pos + 1 })
        | _ => throw "expected ',' or ']' in array"
      throw "unreachable"
  | some '{' =>
      let mut st := skipWs { st with pos := st.pos + 1 }
      let mut map : Std.TreeMap.Raw String Lean.Json compare := {}
      if peek? st == some '}' then
        return (.obj map, { st with pos := st.pos + 1 })
      while true do
        let stKey := skipWs st
        let (key, stAfterKey) ← parseString stKey
        if map.contains key then
          throw s!"duplicate JSON key: {key}"
        let stColon := skipWs stAfterKey
        if peek? stColon != some ':' then
          throw s!"expected ':' after key {key}"
        let (val, stAfterVal) ← parseValue { stColon with pos := stColon.pos + 1 }
        map := map.insert key val
        let stNext := skipWs stAfterVal
        match peek? stNext with
        | some ',' => st := { stNext with pos := stNext.pos + 1 }
        | some '}' => return (.obj map, { stNext with pos := stNext.pos + 1 })
        | _ => throw "expected ',' or '}' in object"
      throw "unreachable"
  | some c =>
      if c == '-' || c.isDigit then
        let (n, st') ← parseNumber st
        return (.num n, st')
      else
        throw s!"unexpected character '{c}'"

/-- Parse JSON rejecting duplicate keys and trailing garbage. -/
def parseNoDupKeys (raw : String) : Except String Lean.Json := do
  let st0 : ParseState := { chars := raw.toList.toArray, pos := 0 }
  let (val, st1) ← parseValue st0
  let stEnd := skipWs st1
  if stEnd.pos != stEnd.chars.size then
    throw "trailing characters after JSON value"
  return val

/-- Extract a non-negative integer from JSON (bool/null/invalid → 0). -/
def nonnegInt (j? : Option Lean.Json) : Nat :=
  match j? with
  | some (.num n) =>
      if n.mantissa <= 0 then 0
      else if n.exponent == 0 then n.mantissa.toNat
      else
        let d := 10 ^ n.exponent
        n.mantissa.toNat / d
  | some (.str s) =>
      match s.trimAscii.toString.toInt? with
      | some i => if i > 0 then i.toNat else 0
      | none => 0
  | _ => 0

/-- Extract an exact `Decimal` from JSON (bool/null/invalid → 0). -/
def safeDecimal (j? : Option Lean.Json) : Decimal :=
  match j? with
  | some (.num n) => Decimal.ofJsonNumber n
  | _ => Decimal.zero

def strField (obj : Std.TreeMap.Raw String Lean.Json compare) (k : String) : String :=
  match obj.get? k with
  | some (.str s) => s
  | _ => ""

def boolField (obj : Std.TreeMap.Raw String Lean.Json compare) (k : String) (default : Bool := false) : Bool :=
  match obj.get? k with
  | some (.bool b) => b
  | _ => default

def objField? (obj : Std.TreeMap.Raw String Lean.Json compare) (k : String) : Option (Std.TreeMap.Raw String Lean.Json compare) :=
  match obj.get? k with
  | some (.obj m) => some m
  | _ => none

def arrField (obj : Std.TreeMap.Raw String Lean.Json compare) (k : String) : Array Lean.Json :=
  match obj.get? k with
  | some (.arr a) => a
  | _ => #[]

end JsonStrict

end LedgerCore
