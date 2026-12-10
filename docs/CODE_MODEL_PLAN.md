# Code-first CAD model — feasibility study and plan

Written 2026-12-10, at the request to "build our own model from scratch because the
architecture has to be wired into that". This is the honest evaluation of what the
current Qwen3-VL vision model can and cannot do, and what a code-first replacement
looks like. The scaffold that implements the first tier lives in `ml/code_model.py`.

---

## 1. What exists today (the honest split)

**The studio's two brains:**

1. **Vision path** (`ml/predict.py` + Qwen3-VL-4B, `CADFORGE_VISION`): picture in →
   op-program JSON out. Trained on one-picture-per-pair datasets. It works, but it
   is *image-first*: it needs a rendered picture of the part to say anything useful.
2. **Code path** (the Rust engine, no model at all): `src/planner.rs` +
   `src/cad_math.rs` + `src/engram.rs` + `src/step_writer.rs`. Prompt →
   engram lookup → standards math → op program → STEP + mesh. Deterministic,
   instant, and already wired into the GUI (`/api/planner/generate`, the
   viewport prompt bar).

**The database** (`E:\CAD_DATABASE`, built by `scripts/cad_scanner.py`):

- `index.json` — every accepted part/assembly with B-Rep/SolidWorks features.
- `parts/*.json`, `assemblies/*.json` — full records incl. n-grams.
- `ngram/code_corpus.jsonl` — the image-independent code corpus (one JSON per line:
  features, n-grams, entity counts, product names).
- `ngram/engram_db.json` — deduplicated canonical templates (the Lookup table).
- `ngram/engram_seed.json` — the raw n-gram index the engram boosts against.

**The data reality check (why "from scratch" is not a drop-in):**

There is exactly **one** real `program.json` on this machine
(`data/exports/…/program.json`). The 1000-parts dataset is STEP/STL/SLDPRT *files*
with no build history. STEP files carry no history at all — the studio reconstructs
one from B-rep, which is approximate. So a model that learns "STEP → program" has
no real supervision today. That is the single fact that shapes this whole plan.

The three sources that *can* feed a code-first model, richest first:

1. **SolidWorks feature trees** — `.sldprt`/`.sldasm` OLE containers hold the real
   history (`Boss-Extrude1`, `Fillet2`, mates…). The scanner already lifts these
   into `details.raw_features`. The 1000-parts dataset is full of them (gears,
   pulleys, bearings). This is genuine code.
2. **Planner-templated synthetic programs** — the Rust planner already emits valid
   op programs from parameterised templates (gear / plate / chassis). Parameter
   sweeps give unlimited `(spec → program)` pairs with exact labels.
3. **The one real program + any future exports** — gold standard, rare.

## 2. Verdict on the existing model

Qwen3-VL-4B is a *vision* model bolted onto a code task. It cannot read a STEP
file as code — it sees pixels. It will keep working for "picture → steps" and that
stays as an optional input (the GUI keeps the picture drop zone), but it will never
be the backbone of "read the CAD file directly, like code". The architecture the
user asked for — *the AI model sees everything as a piece of code* — needs a model
whose vocabulary **is** the op program, not English prose about a picture.

## 3. The from-scratch architecture (tier 1, scaffolded now)

`ml/code_model.py` — a small encoder–decoder transformer whose tokens are op
programs:

```
input :  <kind> <feature tokens> <numeric spec tokens>
output:  extrude polygon | hole circle | holepattern circle | fillet | ...
```

- **Vocabulary** (~40 tokens): the op names from `src/ops.rs`
  (extrude, hole, hole_pattern, fillet, revolve, chamfer, mirror, flange,
  equation), profile kinds (polygon, circle), and value buckets.
- **Size**: d_model 128, 3 layers, 4 heads — ~1.4 M params. Trains on CPU in
  minutes; on the RTX 3070 with TF32 + SDPA and batched collation, **30 epochs
  over 3.4 k samples in ~19 s** (measured 2026-12-10). The deterministic planner
  is the fallback, the model only has to learn a mapping the planner already
  demonstrates, so a small model is the right size, not a compromise.
- **Checkpoint discipline**: the loss is noisy at this size, so training keeps
  the best-val weights (`best_state`), never the last-epoch ones.
- **Training data**: synthetic parameter sweeps of the three planner families
  (gear / plate / chassis) + any real `program.json` found under the DB and
  `data/`. Checkedpoint + vocab saved to `models/code_model/`.
- **Wiring**: `CADFORGE_CODE_MODEL` env var; the studio's predict path can call
  it like it calls `predict.py` today. Until then the Rust planner remains the
  production path and the model is the experiment.

## 4. What tier 2 looks like (when the corpus is real)

1. **Feature-tree corpus builder**: extend `scripts/cad_scanner.py` (or a new
   `scripts/build_code_corpus.py`) to emit `(SolidWorks feature list → canonical
   op program)` pairs via a mapping table (Boss-Extrude→Extrude, Cut-Extrude→
   Hole/Cut, Fillet→Fillet, …). Run it over the 1000-parts dataset: hundreds of
   real programs, no GPU needed.
2. **STEP → program distillation**: where FreeCAD/SolidWorks give a history, or
   where the B-rep reconstruction is good enough, label the reconstruction and
   train on it — the model then reads STEP *as code* directly.
3. **RL on the reward**: the studio's reward stack (`src/reward.rs`, the Rewards
   settings) scores a generated program; GRPO over the small transformer is
   cheap at this size and closes the loop the big model cannot.

## 5. What is wired today (verified, not aspiration)

- `E:\CAD_DATABASE` is the default DB (`data/scanner_config.json`); Scan & Extract
  copies accepted files in (`--copy-files`), writes the progress bar file the GUI
  polls, and builds `ngram/` (seed + code corpus) inside the same DB.
- Engram Lookup/Optimize answer from that DB (`/api/engram/search`,
  `/api/engram/optimize`), with a fallback listing when nothing matches.
- The viewport prompt bar + Generate button call `/api/planner/generate` —
  engram lookup + standards math + native STEP writer, **no image required**.
- `ml/code_model.py` trains and predicts on CPU (smoke-verified); checkpoint at
  `models/code_model/`.

## 6. Honest caveats

- The synthetic tier teaches the model the *planner's* families, nothing else.
  Real diversity arrives with tier 2 (SolidWorks trees, STEP distillation).
- Exact-match accuracy on the op sequence is the metric that matters; token-level
  loss is a proxy. The smoke run reports both.
- Until `CADFORGE_CODE_MODEL` is wired into `ml/predict_server.py`/the studio's
  predict path, the model runs standalone (`python ml/code_model.py --predict`).
  That wiring is the next concrete step, and it is small.
## 7. Diffusion over the engram (shipped, §0b of TODO.md)

The n-gram never has to hold the asked part. `src/adapt.rs` + `/api/planner/adapt`:

1. **Retrieval** — engram lookup finds the nearest template; the scanner records
   each template's real dimensions (`param_hints`: bbox + hole diameters, read off
   the STEP B-rep as code) and names them geometrically (`plate_60x40x8`).
2. **Diff** — the request's dimensions are parsed off the prompt (`10x20x5` triples,
   `10mm cube`, `length=…`) and diffed against the template's.
3. **Diffusion loop** — proposals are generated in order (template as recorded →
   requested dims → hole shrunk to fit → hole dropped), each rebuilt with the shared
   `plate_program` builder and scored (bbox == request, volume > 0, hole fits,
   thickness > 0). The loop stops at the first proposal that passes every check.
4. **Learn** — the winning proposal is written back into the engram through
   `record_scored_engram`, so the DB learns from what you asked.

Verified live: "plate 10mm thick" against `plate_10x10x9` → step 0 fails (bbox
10×10×9 ≠ request), step 1 passes, score 1.0, learned record in
`E:\CAD_DATABASE`. "10mm cube" with no cube in the DB → `adapted: false` and the
viewport falls back to planner synthesis, which is the correct behavior: adapt when
something similar exists, synthesize when nothing does.
