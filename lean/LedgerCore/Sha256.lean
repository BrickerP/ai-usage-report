/-
Pure FIPS 180-4 SHA-256 and canonical JSON formatting matching Python's
`json.dumps(..., ensure_ascii=False, sort_keys=True, separators=(",", ":"))`.
-/
import Lean.Data.Json
import LedgerCore.Exact

namespace LedgerCore

namespace Sha256

private def kTable : Array UInt32 := #[
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2
]

@[inline] private def rotr (x n : UInt32) : UInt32 :=
  (x >>> n) ||| (x <<< (32 - n))

private def readBE32 (data : ByteArray) (off : Nat) : UInt32 :=
  let b0 := (data.get! off).toUInt32
  let b1 := (data.get! (off + 1)).toUInt32
  let b2 := (data.get! (off + 2)).toUInt32
  let b3 := (data.get! (off + 3)).toUInt32
  (b0 <<< 24) ||| (b1 <<< 16) ||| (b2 <<< 8) ||| b3

private def hexDigit (n : UInt32) : Char :=
  match n.toNat with
  | 0 => '0' | 1 => '1' | 2 => '2' | 3 => '3' | 4 => '4'
  | 5 => '5' | 6 => '6' | 7 => '7' | 8 => '8' | 9 => '9'
  | 10 => 'a' | 11 => 'b' | 12 => 'c' | 13 => 'd' | 14 => 'e' | _ => 'f'

private def u32ToHex (x : UInt32) : String :=
  String.ofList [
    hexDigit ((x >>> 28) &&& 0xf),
    hexDigit ((x >>> 24) &&& 0xf),
    hexDigit ((x >>> 20) &&& 0xf),
    hexDigit ((x >>> 16) &&& 0xf),
    hexDigit ((x >>> 12) &&& 0xf),
    hexDigit ((x >>> 8) &&& 0xf),
    hexDigit ((x >>> 4) &&& 0xf),
    hexDigit (x &&& 0xf)
  ]

/-- Compute lowercase hexadecimal SHA-256 of arbitrary bytes. -/
def hashBytes (msg : ByteArray) : String := Id.run do
  let bitLen : UInt64 := (UInt64.ofNat msg.size) * 8
  let rem := (msg.size + 1) % 64
  let zeroPad := if rem <= 56 then 56 - rem else 120 - rem
  let mut padded := ByteArray.emptyWithCapacity (msg.size + 1 + zeroPad + 8)
  padded := padded ++ msg
  padded := padded.push 0x80
  for _ in [:zeroPad] do
    padded := padded.push 0x00
  for i in [:8] do
    let shift : UInt64 := UInt64.ofNat ((7 - i) * 8)
    padded := padded.push ((bitLen >>> shift).toUInt8)

  let mut h0 : UInt32 := 0x6a09e667
  let mut h1 : UInt32 := 0xbb67ae85
  let mut h2 : UInt32 := 0x3c6ef372
  let mut h3 : UInt32 := 0xa54ff53a
  let mut h4 : UInt32 := 0x510e527f
  let mut h5 : UInt32 := 0x9b05688c
  let mut h6 : UInt32 := 0x1f83d9ab
  let mut h7 : UInt32 := 0x5be0cd19

  let numBlocks := padded.size / 64
  for blk in [:numBlocks] do
    let base := blk * 64
    let mut w : Array UInt32 := Array.replicate 64 0
    for i in [:16] do
      w := w.set! i (readBE32 padded (base + i * 4))
    for i in [16:64] do
      let w15 := w[i - 15]!
      let w2 := w[i - 2]!
      let s0 := (rotr w15 7) ^^^ (rotr w15 18) ^^^ (w15 >>> 3)
      let s1 := (rotr w2 17) ^^^ (rotr w2 19) ^^^ (w2 >>> 10)
      w := w.set! i (w[i - 16]! + s0 + w[i - 7]! + s1)

    let mut a := h0
    let mut b := h1
    let mut c := h2
    let mut d := h3
    let mut e := h4
    let mut f := h5
    let mut g := h6
    let mut h := h7

    for i in [:64] do
      let s1 := (rotr e 6) ^^^ (rotr e 11) ^^^ (rotr e 25)
      let ch := (e &&& f) ^^^ ((~~~e) &&& g)
      let temp1 := h + s1 + ch + kTable[i]! + w[i]!
      let s0 := (rotr a 2) ^^^ (rotr a 13) ^^^ (rotr a 22)
      let maj := (a &&& b) ^^^ (a &&& c) ^^^ (b &&& c)
      let temp2 := s0 + maj
      h := g
      g := f
      f := e
      e := d + temp1
      d := c
      c := b
      b := a
      a := temp1 + temp2

    h0 := h0 + a
    h1 := h1 + b
    h2 := h2 + c
    h3 := h3 + d
    h4 := h4 + e
    h5 := h5 + f
    h6 := h6 + g
    h7 := h7 + h

  u32ToHex h0 ++ u32ToHex h1 ++ u32ToHex h2 ++ u32ToHex h3 ++
  u32ToHex h4 ++ u32ToHex h5 ++ u32ToHex h6 ++ u32ToHex h7

def hashString (s : String) : String :=
  hashBytes s.toUTF8

end Sha256

/-- Escape a JSON string matching Python `json.dumps(s, ensure_ascii=False)`. -/
def escapeJsonString (s : String) : String := Id.run do
  let mut out := "\""
  for c in s.toList do
    match c with
    | '"' => out := out ++ "\\\""
    | '\\' => out := out ++ "\\\\"
    | '\x08' => out := out ++ "\\b"
    | '\x0c' => out := out ++ "\\f"
    | '\n' => out := out ++ "\\n"
    | '\r' => out := out ++ "\\r"
    | '\t' => out := out ++ "\\t"
    | _ =>
        let cp := c.toNat
        if cp < 0x20 then
          let h1 := if cp / 16 < 10 then Char.ofNat ('0'.toNat + cp / 16) else Char.ofNat ('a'.toNat + cp / 16 - 10)
          let h2 := if cp % 16 < 10 then Char.ofNat ('0'.toNat + cp % 16) else Char.ofNat ('a'.toNat + cp % 16 - 10)
          out := out ++ s!"\\u00{h1}{h2}"
        else
          out := out.push c
  out.push '"'

/-- Deterministic compact JSON serialization with sorted keys and no whitespace. -/
partial def canonicalJson (j : Lean.Json) : String :=
  match j with
  | .null => "null"
  | .bool true => "true"
  | .bool false => "false"
  | .num n => n.toString
  | .str s => escapeJsonString s
  | .arr elems =>
      "[" ++ String.intercalate "," (elems.toList.map canonicalJson) ++ "]"
  | .obj kvs =>
      -- `Lean.Json.obj` stores keys sorted by `compare`.
      let pairs := kvs.toList.map fun (k, v) => escapeJsonString k ++ ":" ++ canonicalJson v
      "{" ++ String.intercalate "," pairs ++ "}"

/-- Render a sorted JSON object from pre-rendered `(key, rawJsonValue)` pairs. -/
def canonicalRawObject (fields : List (String × String)) : String :=
  let sorted := (fields.toArray.qsort (fun a b => a.1 < b.1)).toList
  "{" ++ String.intercalate "," (sorted.map fun (k, v) => escapeJsonString k ++ ":" ++ v) ++ "}"

end LedgerCore
