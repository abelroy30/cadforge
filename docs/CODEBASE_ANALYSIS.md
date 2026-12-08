# cadforge — codebase analysis (state of the project)

Reviewed: December 2026, after a full rebuild, test run, live launch and
browser screenshots. This file is the *current, verified* state — it supersedes
the stale parts of `README.md` and `ARCHITECTURE.md` where they disagree.
Companion doc: `SIMPLIFICATION_PLAN.md` (what to cut and consolidate).

Screenshots taken during this review live in `screenshots/`
(`main_view.png`, `part_loaded.png`, `tab_*.png`).

---

## 1. Verified on this machine (2026-12-08)

| Check | Result |
|---|---|
| `cargo build --release` | ✅ clean, ~60 s from cold (Rust 1.100) |
| `cargo test` | ✅ **113/113 pass** (101 unit + 12 UI contract) |
| Server launch (`cadforge.exe --port 8787`) | ✅ serves API + static GUI |
| `GET /api/system` | ✅ GPU detected (RTX 3070 8 GB, driver 621.40), Python 3.14.4 found |
| GUI rendered in headless Chrome | ✅ all tabs: Files / Datasets / Activity / Runs, Inspect / Rewards / Train |
| 3D viewport | ✅ STEP part loads, faces read ("plate.step · 10 faces · 1 solid") |
| Artifact upload over HTTP (`POST /api/assets`) | ✅ STEP / STL / PNG accepted and processed |
| Data folders | ✅ two sources registered ("Robo Dog" 24 files, "Samples 6-View" 26 files) |
| Datasets | ✅ 4 saved datasets incl. "Shop Sample Parts", "6-Angle Multi-Vi…", "cad-history-v1" |
| Runs history | ✅ 13 runs recorded: mixed SUCCEEDED (with Deploy buttons) and FAILED |
| Model registry | ⚠️ Qwen3-VL-4B registered **twice** (duplicate rows) |

### Environment facts this machine carries

* **RTX 3070, 8 GB VRAM** — exactly the card `docs/TRAINING.md` budgets for.
* **PyTorch is a CPU-only build** (`2.14.1+cpu`, CUDA false). The studio says so
  itself in `/api/system` advice. **Nothing can be trained on this GPU until
  torch is reinstalled with the CUDA index.** This is the single biggest
  blocker to a real run.
* Real **SolidWorks install** present
  (`C:\Program Files\Dassault Systemes\SOLIDWORKS 3DEXPERIENCE R2026x`) —
  the 1000-part dataset was harvested from it, and the COM extractor can run here.
* Local weights: `models/qwen3-vl-4b-bnb4bit/` (~2.7 GB, single-safetensors
  pre-quantized NF4 + `sw_commands_db.json`).
* `data/` is ~3.3 GB (mostly `dataset_1000parts/` copies), `models/` ~2.7 GB.

---

## 2. What the project is

A **CAD-shaped web studio for training small models that generate parametric
CAD**. The loop:

```
 parts (STEP/SW/STL/img) → read → operation Programs → dataset manifest
        → trainer (Python, LoRA) → candidate programs → scored by Rust rewards
        → rebuild → geometry → deploy adapter → picture-to-steps
```

Three honesty principles run through the whole codebase, and they are worth
keeping because they are what makes the training signal trustworthy:

1. **The reward is computed in Rust** (`src/reward.rs`), fetched over HTTP by
   the trainer — one definition of "good", visible in the Rewards panel.
2. **Validity is a gate, not a weight** — a program that does not build scores
   zero, full stop.
3. **Never invent what cannot be read** — the SolidWorks feature tree is listed
   but not decoded from the file; it comes from the COM export instead.

---

## 3. Module map (what each file actually does)

### Rust backend (`src/`, ~9,600 lines)

| Layer | Files | Notes |
|---|---|---|
| Server & options | `main.rs` | axum, opens browser, `--emit-samples`, **auto-resume of interrupted runs on boot** |
| HTTP API | `api.rs` (1,801) | **41 routes** — the doc tables in `ARCHITECTURE.md` list ~20; missing from docs: `codegen`, `tensorboard`, `datasets/album`, `extract/solidworks(+status)`, `runs/{id}/deploy`, `runs/{id}/history`, `deployment`, `rewards(+/preview,/score)`, `sources(+/scan)`, `storage`, `work/events`, and the new `export` (part + drawings bundle) |
| Persistence | `model.rs` | `data/db.json`, atomic writes; `BaseModel` now carries architecture metadata (uncommitted: `architecture, quantization, dtype, context_tokens, layers, hidden_size, heads, kv_heads, vocab_size`) |
| CAD readers | `step.rs` (1,324), `ole.rs`, `propset.rs`, `sldworks.rs`, `swhist.rs`, `stl.rs` | from-scratch ISO 10303-21 reader with B-rep → build-history inference; OLE2 compound reader; SolidWorks streams/params/references/preview |
| Operation program | `ops.rs` | versioned `Program`; **grown to 10 op kinds**: extrude, hole, hole_pattern, fillet, **revolve, chamfer, mirror, sheet-metal-flange, equation, saveas** (docs still say 4) |
| Rebuild | `solid.rs` (native), `freecad.rs`, **`swmacro.rs`** | `swmacro.rs` emits a runnable SolidWorks **VBA macro** from a Program — a third rebuild backend, undocumented |
| Scoring & rewards | `score.rs`, `reward.rs` | symmetric Chamfer + area-weighted max gap; 5 reward kinds: geometry, recorded_history, simplicity, scale, **dimension_recovery** |
| Learning glue | `dataset.rs`, `pipeline.rs`, `vision.rs`, `system.rs`, `ingest.rs` | manifest with train/val split + provenance; 8-stage sim pipeline + external-trainer protocol (`CADFORGE_STEP` / `CADFORGE_DONE` lines); geometric baseline picture→steps; machine probe; folder ingest with live work events |

### Python (`ml/` + `scripts/`)

| File | Role |
|---|---|
| `ml/train_grpo.py` (644) | **The loop.** Group-relative advantages via supervised (RAFT-style) loss; per-part curriculum ladder (first-2 ops → first-5 → all + hidden dimension); convergence test with a floor; held-out scoring; `CADFORGE_STUB=1` mode. **Not full GRPO**: no PPO ratio, no KL term — and the report says so |
| `ml/train_vision.py` (613) | Supervised SFT trainer (QLoRA 4-bit), same manifest contract. **Overlaps ~70% with train_grpo** |
| `ml/predict.py` (291) | Inference for `CADFORGE_VISION`. Carries a lot of environment archaeology: hardcoded `D:\AI models\...` fallback path, UUID→local-model mapping hack, markdown-fence stripping, brace-balancing salvage |
| `ml/sw_command_lookup.py` | Injects a SolidWorks-command primer (from `sw_commands_db.json`) into train/inference prompts |
| `scripts/extract_solidworks_dataset.py` | **COM extractor**: opens real .sldprt/.sldasm in SolidWorks, walks FeatureManager + Mates, exports STEP + 7 views + sheet. Wired into the GUI (`/api/extract/solidworks`) |
| `scripts/batch_capture_6_views.py` | A **second** view-capture path: trimesh + matplotlib + freecadcmd for STEP/STL/OBJ. Overlaps the COM extractor and the in-studio "Capture views" button — three implementations of the same job |
| `scripts/build_1000parts_dataset.py`, `count_all_cad_parts.py`, `categorize_1000_parts.py`, `verify_multiview_dataset.py` | one-off dataset harvest/audit scripts; already run (produced `data/dataset_1000parts/catalog.json`) |
| `scripts/quantize_qwen3_bnb4bit.py`, `export_gguf_vnni.py`, `download_model.py`, `download_qwen3_weights.cmd` | weight-prep one-offs |
| `scripts/inspect_*.py`, `test_predict_unseen.py` | ad-hoc inspection |
| `scripts/auto-sync-and-rebuild.ps1`, `train-local.cmd`, `setup-ml.cmd`, `watch.cmd` | Windows helpers |

### Frontend (`static/`, no build step)

`index.html` (350) + `app.js` (2,508) + vendored three.js. Tabs: **Files /
Datasets / Activity / Runs** and **Inspect / Rewards / Train**. Features beyond
the docs: *1-Click Train & Deploy* button, Compare Input/Output window,
TensorBoard launcher, Export drawing, Visual CAD Album browser modal, SolidWorks
auto-extractor panel on the Datasets tab, per-model spec chips (uncommitted).

---

## 4. Current state vs. the documents

The six docs in `docs/` are good but **predate the last ~15 commits**. Things
they do not know about (or say differently):

| Doc says | Reality now |
|---|---|
| 4 operation kinds | 10 kinds (`ops.rs`, `swmacro.rs`) |
| Two rebuild engines | Three: native, FreeCAD, **SolidWorks VBA codegen** (`/api/codegen`) |
| 8 documented routes | 41 routes |
| "The interface has never been run in a real browser" | It has — see `screenshots/`, all tabs render and work |
| No mention of rewards panel | 5 editable rewards, weights sum to 2.7, score-preview built in |
| No mention of GRPO loop as *the* trainer | `train_grpo.py` is the loop; SFT trainer kept alongside |
| No mention of data folders, deploy, album, tensorboard, 1-click train | all present in UI |
| "no GPU training has happened" | still true — **and blocked by CPU-only torch** |

`README.md` and `ARCHITECTURE.md` also carry a "Venv note (Dec 2025)" appended
at the bottom: `.venv/` and `target/` were deleted once; both are needed again.
(Rebuilt during this review; `.venv` is still absent — Python is system-wide.)

---

## 5. Findings that matter for the next upgrade

Ranked by impact:

1. **CPU-only PyTorch on an 8 GB RTX 3070 machine.** Every "training succeeded"
   run in the history either used the stub, the SFT-on-CPU path, or failed.
   Fix: `pip install torch --index-url https://download.pytorch.org/whl/cu124`
   (or via `setup-ml.cmd`). Until then, no real learning is possible.
2. **Three view-capture implementations** (in-studio Capture views,
   `batch_capture_6_views.py`, SolidWorks COM + `CaptureViews.bas`) with
   different output conventions (`-front/-iso` vs `-front/-iso` + `-sheet`).
   Pairing rules depend on which one produced the PNGs.
3. **Two trainers with overlapping responsibilities** (`train_vision.py` SFT vs
   `train_grpo.py` RL). The studio's trainer selection is a raw env var, so
   nothing distinguishes them in the UI; the 8-stage checklist shown is the
   *simulation's* stage list, not either trainer's.
4. **`predict.py` model resolution is a pile of heuristics** — hardcoded
   `D:\AI models\...`, UUID-detection, five candidate directories, plus a
   default adapter path of `data/runs/adapter` that deploy does not set.
   Deployment should pass adapter + base explicitly and predict.py should
   trust them.
5. **Model registry duplication and manual registration.** Qwen3-VL is
   registered twice; the studio could read `models/*/config.json` and register
   what exists, instead of asking the user to type specs (the uncommitted diff
   adds fields for exactly that manual spec entry).
6. **Run history accumulates with no delete endpoint** (known issue, still
   true); 6 of 13 recorded runs FAILED and are indistinguishable from noise.
7. **`data/dataset_1000parts` is a copy, not a source.** 3.3 GB duplicated from
   the SolidWorks install; the ingest layer already supports *pointing at*
   folders. The catalog could stay, the copies should not (or should be a
   registered source).
8. **Uncommitted work in the tree**: model-metadata fields threaded through
   `model.rs`/`api.rs`/`ingest.rs`/`pipeline.rs`/`app.js`. Compiles and tests
   pass; should be committed before the next change.
9. **Sim pipeline stage list is misleading next to real trainers.** When an
   external trainer runs, the UI still shows the 8 simulation stages as
   unchecked circles.

---

## 6. Upgrade-readiness checklist

What is in place and safe to build on:

* **Stable seams**: dataset manifest (trainer interface), `CADFORGE_STEP` /
  `CADFORGE_DONE` progress protocol, reward HTTP API, deploy/undeploy API,
  `CADFORGE_VISION` inference contract (last-JSON-line).
* **Tested core**: STEP round trip ≤ 0.01 mm, reward metric properties, manifest
  split stability, external-trainer output reporting, UI contract.
* **Real ground truth available**: SolidWorks COM extraction works on this
  machine; `history.json` exports are the best training labels available.

What to do first, in order (details in `SIMPLIFICATION_PLAN.md`):

1. Reinstall PyTorch with CUDA; verify with `curl localhost:8787/api/system`.
2. Commit the uncommitted model-metadata changes.
3. Run one real GRPO step with real weights (`CADFORGE_STUB` unset) on a small
   dataset to prove the GPU path end to end.
4. Then execute the simplification plan — less surface, one capture path, one
   trainer, fewer heuristics.