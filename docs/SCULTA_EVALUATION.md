# Sculta evaluation — can it be the CAD backbone?

**Verdict: no, not as the backbone. Keep it as an optional sidecar. FreeCAD stays the CAD engine.**

Date: 2026-12-08. Sculta 0.4.6 (`https://github.com/wrong-nebula/sculta`), cloned and built
locally at `C:\Users\terminator\Desktop\Projects\sculta-eval` for this evaluation.

## What Sculta is

A pure-Rust, headless solid-modelling kernel: ~1.7 MB native binary (or ~0.8 MB as WASM),
no GUI, no scene graph, no dependencies beyond the standard library. Geometry is polyhedral
B-Rep; the modelling surface is a declarative pipe language (`Sculta-Pipe`) or its Rust API.
It also ships a CLI (`sculta eval`, `sculta view`, `sculta mcp`) and an MCP server, and it is
marketed as a headless-Blender replacement for batch jobs: fast cold start, tiny footprint.
Licensed **GPL-3.0**.

What it can do, from the docs and from hands-on testing:

- Real CSG: `box | cut(cyl(...)) | union | intersect | bevel | shell | extrude | mirror |
  pattern_linear/radial`, transforms, materials, colours.
- Export: `.glb`, `.stl`, `.obj`, `.3mf`, `.svg`, `.png`, `.blend`, and — in the opt-in
  `sculta-cad` crate — **STEP AP214** (`AUTOMOTIVE_DESIGN` schema, mm units, analytic B-Rep
  surfaces on tagged primitives).
- Drawing: SVG blueprints of a part (`--draw`), per-primitive outline projections. **No DXF,
  no dimensioning, no sheets, no title blocks, no views layout.**

## What we tested (evidence)

1. **Pipeline runs.** `bracket = box(40,20,6) | cut(cyl(4,6), at=[(8,10,0),(32,10,0)]) |
   bevel(vertical, 1.5)` evaluated cleanly; note there is no `fillet` op — the nearest thing
   is `bevel`, and the bevel width was silently clamped to fit the edge geometry (a warning,
   not an error).
2. **STEP export is real.** `sculta eval --strict --unit mm --out bracket.step --draw
   bracket.svg script.pipe` produced a 19 KB AP214 STEP.
3. **FreeCAD round-trip.** `freecadcmd` read Sculta's STEP back: 1 solid, `isValid() = True`,
   volume 4621.58 mm³, 16 faces. So the STEP is genuine, watertight B-Rep — not a mesh dump.
4. **Drawings are blueprint-only.** The SVG output is an outline drawing of the primitive
   stack; there are no dimensions, no projected views with hidden-line removal, no sheet
   layout, and no DXF writer anywhere in the toolchain.

## Why it does not replace FreeCAD here

The studio's drawing requirement is a dimensioned multi-view sheet (DXF/SVG) plus a STEP part
with fit-tolerance-aware dimensions. FreeCAD's TechDraw does all of that headlessly — views,
dimension objects matched to the program's own numbers, `writeDXFPage`, per-view SVG — and is
already installed (1.1.4) and already the rebuild backend (`src/freecad.rs`). Sculta would add
a second kernel that cannot draw a dimensioned sheet at all, under a GPL-3.0 licence that is
awkward next to the studio's MIT-style packaging, for no capability the pipeline does not
already have.

Where Sculta *could* earn a place later: a fast, dependency-light **validator/preview**
sidecar — evaluate a candidate program in milliseconds, check watertightness, emit a quick
SVG for the UI thumbnail — without spinning up FreeCAD. That is a nice-to-have, not a
backbone, and it is not wired in now.

## Bottom line

- Backbone: **FreeCAD** (part rebuild → STEP/STL; TechDraw → DXF/SVG sheets). Already so.
- Sculta: **evaluated, rejected as backbone, parked as a candidate sidecar.** No code in this
  repo depends on it; the evaluation clone lives outside the project tree.