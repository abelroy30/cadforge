# cadforge — pipeline simplification plan

Goal: fewer moving parts, one path per job, less surface to break — without
losing anything the loop needs. Every item below names the concrete duplication
it removes and the risk it retires.

Ordering principle: **fix the environment and the seams first (P0), then merge
duplications (P1), then delete leftovers (P2).** None of the P1/P2 items change
the training contract (manifest in, `CADFORGE_STEP`/`CADFORGE_DONE` out), so
they can be done incrementally and independently.

---

## Progress

* **0.1 CUDA torch** — done (torch 2.14.1+cu126, peft/accelerate/bitsandbytes
  installed; `/api/system` reports `cuda: true`).
* **0.2 commit pending diff** — done (`62cb95e`).
* **0.3 honest stage checklist** — done: `/api/trainer` now reports the ladder
  the run will actually walk (the single "External trainer" rung when
  `CADFORGE_TRAINER` is set, instead of the simulation's eight).
* **1.1 one trainer, two modes** — done: `ml/train_grpo.py` gained
  `CADFORGE_MODE=sft` (the full `train_vision.py` behaviour, plus checkpoint
  auto-resume, TensorBoard and live heartbeats); `ml/train_vision.py` is
  deleted and every script/doc points at the merged file.
* **1.3 predict.py trusts what it is told** — done: hardcoded directories and
  UUID guessing removed; `CADFORGE_ADAPTER`/`CADFORGE_MODEL` decide, and the
  studio now passes the base model's name (not its registry UUID).
* **1.4 model registry reads the disk** — done: startup auto-discovers
  `models/*/` with a `config.json` and registers what is not registered yet.
* **1.6 run lifecycle: delete** — done: `DELETE /api/runs/{id}` (refused while
  running or while deployed) plus a Delete button on finished runs. Pruning is
  left as the only open end of this item.
* **Part + drawings export, multi-image input, Sculta evaluation** — done
  (`a080ffb`, after the plan was written): `POST /api/export` bundles STEP +
  STL + a dimensioned TechDraw DXF/SVG sheet + the procedural scripts; the
  vision panel takes several pictures; Sculta was evaluated and parked (see
  `docs/SCULTA_EVALUATION.md`). Not in the original plan; the export contract
  and its tests live in `docs/E2E_TEST_PLAN.md` phase I and F8–F10.

Remaining: 1.2 (view-capture consolidation), 1.5 (dataset copies → sources),
the rest of P2, and the E2E harness (`tests/fixtures/fake_trainer.py` +
`scripts/test_e2e.py`) — see `docs/HANDOFF.md` for the ordered next steps.

---

## P0 — unblock real training (do these first)

### 0.1 Install CUDA PyTorch
The machine has an RTX 3070 but `torch 2.14.1+cpu`. Nothing else matters until
this is fixed.

```powershell
pip install torch --index-url https://download.pytorch.org/whl/cu126
```

Acceptance: `GET /api/system` reports `"cuda": true`; one GRPO step with real
weights completes on GPU. Update `scripts/setup-ml.cmd` to install the CUDA
index by default and to verify afterwards.

### 0.2 Commit the uncommitted model-metadata work
`model.rs`/`api.rs`/`ingest.rs`/`pipeline.rs`/`app.js` carry uncommitted
architecture-metadata fields (compiles, 113/113 tests pass). Commit before the
next change so history stays bisectable.

### 0.3 Make the stage checklist honest
When `CADFORGE_TRAINER` is set, the UI shows the *simulation's* 8 unchecked
stages. Instead, let the external trainer declare its stages the way the sim
does (`GET /api/trainer` already has a shape for this), or at minimum grey the
checklist and label it "simulation stages — external trainer runs its own".
Small change in `api.rs` + `app.js`; removes a standing misconception.

---

## P1 — one path per job (the actual simplifications)

### 1.1 One trainer, two modes
**Duplication:** `ml/train_vision.py` (613 lines, SFT) and `ml/train_grpo.py`
(644 lines, RL loop) share ~70%: model loading (`load_vlm`), manifest reading,
LoRA config, 4-bit handling, report writing, progress protocol.

**Plan:** fold SFT into `train_grpo.py` as `CADFORGE_MODE=sft|grpo` — in SFT
mode it samples zero candidates and trains every pair once with a plain loss
(the advantage weight becomes 1.0). Delete `train_vision.py`. Update
`docs/MODELS.md`, `scripts/train-local.cmd` and the UI trainer label.

**Risk retired:** two model-loading paths that can drift (the Qwen3-VL class
bug was fixed in one file and had to be *not* re-introduced in the other).

### 1.2 One view-capture path per input type
**Duplication:** three implementations of "render N views of a part":

| Path | Input | Tool | Status |
|---|---|---|---|
| In-studio *Capture views* | loaded mesh/STEP | three.js in browser | works, 4 views |
| `scripts/batch_capture_6_views.py` | STEP/STL/OBJ | trimesh+matplotlib+freecadcmd | works, needs deps |
| `scripts/extract_solidworks_dataset.py` + `tools/solidworks/CaptureViews.bas` | .sldprt/.sldasm | SolidWorks COM | the ground-truth path |

**Plan:** keep two, clearly separated by input:
* **SolidWorks inputs** → COM extractor only (it also produces the feature
  tree, which nothing else can).
* **Everything else (STEP/STL/OBJ)** → keep `batch_capture_6_views.py`, but
  make the in-studio capture button *call it* (or emit the same 6+1 filenames)
  so one convention (`<stem>-front.png … -iso.png, -sheet.png`) covers all
  pairing.
Delete `tools/solidworks/CaptureViews.bas` once the COM extractor is confirmed
(it predates it and has never been run).

**Risk retired:** pairing rules that silently differ by which tool made the
PNGs; `counts.pictures_without_a_document` mismatches.

### 1.3 `predict.py` trusts what it is told
**Duplication/heuristics:** model resolution tries five hardcoded directories
including `D:\AI models\...`, detects "UUID-looking" ids, and defaults the
adapter to `data/runs/adapter`.

**Plan:** the studio already knows the adapter and base at deploy time — pass
both explicitly (`CADFORGE_ADAPTER`, `CADFORGE_MODEL` as absolute paths, as
deploy does) and reduce `predict.py` resolution to: env vars → fail loudly.
Delete every hardcoded path and the UUID hack. Keep the JSON salvage (markdown
fences, brace balancing) — that guards a real failure mode.

**Risk retired:** an adapter silently loaded onto different weights — the
exact bug class `docs/SUMMARY.md` documents.

### 1.4 Model registry reads the disk
**Duplication:** manual registration (twice for Qwen3-VL today) vs. the
uncommitted spec fields.

**Plan:** on startup, scan `models/*/config.json` + `*.safetensors` and offer
each found model as a one-click registration with its real architecture fields
filled in (quantization from `quantization_config`, ctx from config). Manual
entry stays for remote ids. This makes the uncommitted metadata fields
self-populating instead of hand-typed.

**Risk retired:** duplicate/mistyped registry entries that training runs
reference.

### 1.5 Dataset folders are sources, not copies
**Duplication:** `data/dataset_1000parts/` (3.3 GB of copies from the
SolidWorks install) vs. the ingest layer's "point at a folder, copy nothing"
design.

**Plan:** keep `catalog.json` (provenance: which part came from where) and
replace the copied tree with registered *sources* pointing at the original
locations; re-scan on demand. If the originals ever move, the catalog records
it. Frees ~3 GB and removes a stale-copy failure mode.

### 1.6 Run lifecycle: delete + prune
**Known issue, still true:** no delete endpoint; 13 recorded runs, 6 FAILED.

**Plan:** `DELETE /api/runs/{id}` (refused while running, like models and
datasets) + a "clear finished runs" action. Keeps the runs panel a record
rather than a landfill, and makes the FAILED noise deletable.

---

## P2 — delete the leftovers

* **One-off scripts → `tools/` or delete.** `scripts/` mixes durable helpers
  (`setup-ml.cmd`, `train-local.cmd`) with one-offs whose job is done:
  `count_all_cad_parts.py`, `categorize_1000_parts.py`,
  `build_1000parts_dataset.py` (already produced its catalog),
  `download_model.py`, `download_qwen3_weights.cmd`, `quantize_qwen3_bnb4bit.py`
  (weights already quantized on disk), `inspect_*.py`. Move the reproducible
  ones to `tools/`, delete the rest, keep `git log` as the archive.
* **`scripts/auto-sync-and-rebuild.ps1` + `watch.cmd` + `run-with-ml.cmd`** —
  three overlapping launcher/dev-loop scripts. Keep one (`run.cmd`/`run.sh`
  for users; one dev script for the loop) and delete the rest.
* **`preview/`** — a frozen HTML snapshot; `tools/make_preview.py` can rebuild
  it on demand. Not source.
* **Docs reconciliation** — fold the corrections in `CODEBASE_ANALYSIS.md` §4
  into `README.md`, `ARCHITECTURE.md` and `docs/SUMMARY.md` so they stop
  contradicting the code (40 routes, 10 ops, 3 engines, GRPO as the trainer,
  the browser-verified status).

---

## What NOT to simplify away

* **The Rust-computed reward and the validity gate.** They are the reason the
  training signal is trustworthy; moving scoring into Python would reintroduce
  two definitions of "good".
* **The external-trainer seam** (env vars + manifest + two progress lines).
  It is the smallest possible interface and it works; do not "improve" it into
  an embedded runtime.
* **The geometric baseline** (`vision.rs`). It is the benchmark the model has
  to beat and the fallback when inference fails.
* **The from-scratch CAD readers.** They are tested, dependency-free, and the
  round-trip test guards them. `opencascade-rs` remains the right *addition*
  when fidelity demands it — not a simplification.

---

## Suggested order of work

| Step | Effort | Outcome |
|---|---|---|
| 0.1 CUDA torch | 15 min + downloads | real training becomes possible |
| 0.2 commit pending diff | 5 min | clean base |
| 1.1 merge trainers | ~1 h | one training codepath |
| 1.3 predict.py cleanup | ~1 h | inference stops guessing |
| 1.4 registry auto-discovery | ~2 h | registry matches disk |
| 1.2 unify capture | ~2 h | one PNG convention |
| 1.5 sources instead of copies | ~1 h | −3 GB, one ingest path |
| 1.6 run delete/prune | ~1 h | tidy history |
| 0.3 stage checklist | ~1 h | UI stops lying |
| P2 leftovers + docs | ~2 h | smaller repo, honest docs |

After that, the pipeline is: **ingest (folders/uploads) → dataset manifest →
one trainer (SFT or GRPO mode) → Rust reward over HTTP → deploy → predict**,
with three documented seams and no script that exists only as a fallback.