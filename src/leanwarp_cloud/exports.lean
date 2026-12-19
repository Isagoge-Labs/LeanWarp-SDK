import Lean
open Lean Meta

namespace LeanWarpExports

/-- What a module offers: each declaration it adds that a reader could use. -/
def analyze (module : Name) : MetaM (Array Json) := do
  let env ← getEnv
  let some index := env.getModuleIdx? module | throwError "{module} is not imported"
  let mut records := #[]
  for name in env.header.moduleData[index.toNat]!.constNames do
    if name.isInternalDetail || isPrivateName name || isAuxRecursor env name
        || isNoConfusion env name || (← isMatcher name) then continue
    -- What the compiler generates beside a declaration has no place in the source.
    let some place ← findDeclarationRangesCore? name | continue
    let some info := env.find? name | continue
    let kind := match info with
      | .thmInfo _ => "theorem"
      | .axiomInfo _ => "axiom"
      | .opaqueInfo _ => "opaque"
      | .quotInfo _ => "quotient"
      | .ctorInfo _ => "constructor"
      | .recInfo _ => "recursor"
      | .inductInfo _ =>
        if isClass env name then "class" else if isStructure env name then "structure"
        else "inductive"
      | .defnInfo _ =>
        if isInstanceCore env name then "instance"
        else if env.isProjectionFn name then "field" else "definition"
    if kind == "recursor" then continue
    let signature ← PrettyPrinter.ppSignature name
    let mut fields : List (String × Json) := [
      ("name", toString name), ("kind", kind),
      ("signature", signature.fmt.pretty (width := 100)),
      ("line", toJson place.range.pos.line), ("end_line", toJson place.range.endPos.line)]
    if let some doc ← findDocString? env name then
      -- Older Lean keeps the whitespace before `-/`, and no one trim exists in every version.
      let doc := String.ofList (doc.toList.reverse.dropWhile Char.isWhitespace).reverse
      fields := fields ++ [("doc", Json.str doc)]
    records := records.push (Json.mkObj fields)
  return records

end LeanWarpExports
