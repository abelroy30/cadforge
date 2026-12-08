# cadforge — end-to-end test plan

**The question this document answers:** what automated tests must exist and pass
before we can say one full loop — *dataset in, trained checkpoint out, deployed,
anserving predictions* — has actually run on this software?

It is written against the code as it stands (commit after `8391ac9`): 40 API
routes, the `CADFORGE_STEP`/`CADFORGE_DONE` trainer protocol, the tree-diff
output detection in `src/pipeline.rs`, the deploy rules in `src/api.rs`, and the
merged trainer `ml/train_grpo.py` (`CADFORGE_MODE=grpo|sft`).

---

## 1. What "one end-to-end run" means

The golden path, in the order the studio performs it:

```
upload parts ──► dataset ──► training run ──► checkpoint ──► deploy ──► predict ──► rebuild
   /api/assets    /api/datasets  /api/runs      runs/<id>/    /api/runs   /api/predict  /api/rebuild
                                 (external        adapter/     /<id>/deploy
                                  trainer or      + report
                                  simulation)
```

Every arrow is a contract. A test suite that only checks one end of a contract
(the manifest is written, the route exists) can be green while the loop is
broken. The plan below is organised so that each contract has at least one
test that would fail if that arrow broke.

The artifacts that must exist at the end of a real run:

| Artifact | Produced by | Consumed by |
|---|---|---|
| `runs/<id>/dataset.json` | studio (`external_run`) | trainer (`CADFORGE_DATASET`) |
| `runs/<id>/adapter/` (LoRA weights + processor + `sw_commands_db.json`) | trainer (`CADFORGE_OUT`) | deploy → `predict.py` via `CADFORGE_ADAPTER` |
| `runs/<id>/training-report.json` (sft) or `report.json` (grpo) | trainer | `/api/runs/<id>/history`, the run's verdict |
| `runs/<id>/history.jsonl` | trainer (sft mode callback) | `/api/runs/<id>/history` |
| `runs/<id>/trainer/checkpoint-*/` | HF Trainer (sft mode) | auto-resume, `/api/runs/<id>/history` |
| a `Deployment` row in `db.json` | `POST /api/runs/<id>/deploy` | `predict` fallback, UI |

---

## 2. What is already automated (and what it does not cover)

Current suite: **116 tests, all passing** — `cargo test`.

| Suite | Count | Covers |
|---|---|---|
| Unit tests across 19 `src/*.rs` modules | 104 | STEP parsing, OLE/SolidWorks readers, ops validation, reward maths, scoring, dataset pairing/splitting, pipeline mechanics |
| `src/pipeline.rs` async tests | (in the 104) | external trainer: output tree-diff reported as `outputs`; `CADFORGE_STEP`/`CADFORGE_DONE` lines become curve + verdict; simulated run completes and describes its dataset |
| `tests/ui_contract.rs` | 12 | every `#id` used by `static/app.js` exists in `index.html`; every API path the script calls is a registered route; the page loads no external resources |
| `src/model.rs` tests | 3 | registry dedupe keeps the deployed row |
| `scripts/test_predict_unseen.py` | manual | hits a *live* server; not part of `cargo test` |

**Gaps this plan closes** (each gap becomes test IDs below):

1. Nothing drives the studio over HTTP end to end. The pipeline tests call
   `external_run()` directly with a one-line `type nul` trainer.
2. Nothing checks that the *real* trainer (`ml/train_grpo.py`) speaks the
   protocol correctly — the protocol tests use synthetic lines.
3. Nothing checks the checkpoint→deploy→predict chain: that a run whose output
   is named like an adapter deploys, that the deployment passes the base model
   *name* (not the UUID) to the vision command, that `predict.py` honours
   `CADFORGE_ADAPTER`/`CADFORGE_MODEL`.
4. Nothing runs the SFT path at all automatically (it needs weights; see §6).
5. Nothing verifies the rebuilt geometry of a predicted program beyond the
   unit-level scoring tests.

---

## 3. Test layers

```
L4  real-GPU acceptance (gated, optional)   §6
L3  E2E over HTTP with a stub trainer       §5  ← the new suite that matters
L2  in-process integration (already exist)  pipeline.rs tests
L1  API/UI contract (already exist)         tests/ui_contract.rs
L0  unit (already exist)                    src/*.rs #[cfg(test)]
```

L3 is the new work. It needs no GPU and no model weights: a **fake trainer**
stands in for `ml/train_grpo.py`, speaking the same protocol, so the whole
studio-side loop is testable in seconds. L4 then proves the real trainer keeps
its side of the contract on a machine with a GPU.

---

## 4. The fake trainer (the hinge of L3)

A new fixture, `tests/fixtures/fake_trainer.py` (or `.cmd`), that behaves like
the real trainer's contract without touching torch:

1. Reads `CADFORGE_RUN`, `CADFORGE_DATASET`, `CADFORGE_OUT`, `CADFORGE_DATA`.
2. Validates the manifest: `pairs[].image` exists on disk, every pair has a
   `program.ops`, `counts.with_program > 0`, splits present.
3. Prints N `CADFORGE_STEP {"step":…,"reward":…,"mean":…,"best":…,"stage":…}`
   lines with monotonically increasing `mean`.
4. Writes `adapter/adapter_config.json`, `adapter/adapter_model.safetensors`
   (a few bytes is fine — deploy only checks the *name*), and a
   `training-report.json` with the sft report's field set.
5. Prints `CADFORGE_DONE {"converged":true,"reason":"fake plateau"}`.
6. Exit code 0.

Variant flags (env vars on the fixture) let the same file test the failure
paths: `FAKE_EXIT=1` (trainer crashes), `FAKE_NO_ADAPTER=1` (writes no adapter
dir), `FAKE_DONE_CONVERGED=false`, `FAKE_HANG=1` (for cancel tests).

This fixture is also the template a *real* trainer integration test can reuse:
the assertions about what the studio does with the protocol are identical;
only the thing being run changes.

---

## 5. L3 — the E2E suite over HTTP

Harness: one Python script, `scripts/test_e2e.py` (stdlib only, like
`test_predict_unseen.py`), that starts the studio itself on a scratch data dir
(`--data-dir` pointing at a temp folder seeded from `tests/fixtures/`), drives
every step over `http://127.0.0.1:<port>`, and exits non-zero on the first
failed assertion. Wired into CI later (§7).

### Phase A — environment

| ID | Test | Assertions |
|---|---|---|
| A1 | `GET /api/system` | responds; `cuda` is a bool; when true, `device` names an NVIDIA card |
| A2 | `GET /api/trainer` with `CADFORGE_TRAINER` unset | `name == "cadforge-sim"`, 8 stages, the "Save checkpoint" rung present |
| A3 | `GET /api/trainer` with `CADFORGE_TRAINER=python tests/fixtures/fake_trainer.py` | `name` starts `external:`, exactly **one** stage labelled `External trainer` (the honest-ladder rule) |
| A4 | model registry auto-discovery | with a temp `models/fake-vl/config.json` (+ `model.safetensors`), startup registers it; second startup registers nothing; a duplicate-name row is collapsed keeping the deployed one |

### Phase B — data in

| ID | Test | Assertions |
|---|---|---|
| B1 | upload `tests/fixtures/box.step` and a rendered view of it (`POST /api/assets?name=…`) | asset listed in `/api/state`; preview served at `/api/assets/<id>/preview` |
| B2 | `POST /api/datasets` with the two asset ids | dataset exists; `GET /api/datasets/<id>/export` manifest has `pairs` where the picture is paired with the STEP document, `counts.with_program >= 1`, `split` fields present, held-out share respects `CADFORGE_VAL_PCT` |
| B3 | dataset with a picture but **no** document | manifest reports the unpaired picture, `counts.with_program == 0` |
| B4 | `POST /api/runs` on the program-less dataset | **400**: "nothing in this dataset carries an operation program" — the run never starts |

### Phase C — the training run (fake trainer)

| ID | Test | Assertions |
|---|---|---|
| C1 | happy path: `POST /api/runs` → poll until terminal | status becomes `succeeded` (serde lowercase — **not** `finished`); `stage` ends as the trainer's verdict (`Converged`), `progress == 1.0`, `finished_at` set |
| C2 | protocol: curve | run `curve` has one point per `CADFORGE_STEP`, `step`/`reward`/`mean`/`best`/`stage` carried through, `mean` non-decreasing as emitted |
| C3 | protocol: verdict | run `note` starts `converged:`; with `FAKE_DONE_CONVERGED=false` the note is `stopped without converging:` and stage is `Stopped - not converged` — a non-converged run must never be labelled converged |
| C4 | outputs: tree-diff | `run.outputs` contains `adapter/…` and `training-report.json`; log contains `trainer wrote …` lines |
| C5 | manifest handoff | `runs/<id>/dataset.json` exists on disk and parses; trainer saw `CADFORGE_OUT == runs/<id>` (fixture echoes it into the report) |
| C6 | trainer crash | `FAKE_EXIT=1` → status `failed`, `stage == "Failed"`, stderr captured into the run log |
| C7 | cancel | `FAKE_HANG=1`, `POST /api/runs/<id>/cancel` → status `cancelled`, process gone, log says `run cancelled` |
| C8 | delete guards | delete a `running` run → 400 ("cancel it before deleting it"); delete the deployed run → 400 ("undeploy it first"); delete unknown → 404; delete a finished run → 200 and `runs/<id>/` directory is gone from disk |
| C9 | SSE | `/api/events` emits a `run` event per state change while C1 runs (at least queued→running→succeeded observed) |

### Phase D — checkpoint

| ID | Test | Assertions |
|---|---|---|
| D1 | checkpoint shape | on disk: `adapter/` dir with `adapter_config.json` + `adapter_model.safetensors`; `training-report.json` parses and has `mode, base_model, adapter, pairs, train, held_out, epochs` |
| D2 | history endpoint | `GET /api/runs/<id>/history` returns `run`, `history` (rows from `history.jsonl`), `report`, `checkpoints` (names starting `checkpoint-`), `has_tensorboard` |
| D3 | no-adapter run | `FAKE_NO_ADAPTER=1` → run succeeds but `POST /api/runs/<id>/deploy` → 400 "produced no adapter to deploy"; nothing is deployed |
| D4 | deploy of a non-succeeded run | failed run → deploy 400 "only a run that finished successfully can be deployed" |

### Phase E — deploy

| ID | Test | Assertions |
|---|---|---|
| E1 | `POST /api/runs/<id>/deploy` | 200; `db.json` deployment has `run_id`, `adapter` = absolute `runs/<id>/adapter` path that **exists**, `base_model` = the registry model's **name** (not its UUID — this was a real bug), `base_model_id`, `deployed_at` |
| E2 | redeploy / undeploy | second deploy replaces the row; `DELETE /api/deployment` → 204; second undeploy → 400 "nothing is deployed" |
| E3 | delete a deployed run | refused while it is the deployment (see C8) |

### Phase F — inference (predict)

| ID | Test | Assertions |
|---|---|---|
| F1 | `POST /api/predict` with `CADFORGE_VISION=python ml/predict.py` **and** a stub vision script that echoes a valid `Inference` JSON | response `source` starts `model:`; `program` validates (`/api/rebuild` accepts it); `steps`, `confidence`, `notes` present |
| F2 | adapter passthrough | with a deployment active, the vision command receives `CADFORGE_ADAPTER` = the deployed adapter path and `CADFORGE_MODEL` = the base model **name** (fixture vision script asserts and echoes) |
| F3 | `CADFORGE_ADAPTER` env override beats deployment | named adapter wins when set |
| F4 | vision fails → baseline | vision script exits 1 → predict still answers from the geometric baseline and `notes` says the model did not answer; status is not an error |
| F5 | prompt-only path | `?prompt=…` with no image and no `CADFORGE_VISION` → 400 saying vision is required; with vision set → program returned |
| F6 | `predict.py` contract (direct) | run `ml/predict.py` with `CADFORGE_IMAGE` + `CADFORGE_ADAPTER` pointing at the fake adapter: last stdout line is one JSON object with the `Inference` fields; no hardcoded-path fallback messages when env is set |
| F7 | JSON salvage | vision script prints log lines then one JSON object → studio parses the **last** object (already implemented; pin it) |
| F8 | multi-image manifest | `POST /api/predict?image_ids=<id1>,<id2>&prompt=…` with two uploaded images and a stub vision script → the script receives `CADFORGE_IMAGES` pointing at a manifest JSON whose `images` list has **both** files on disk and whose `prompt` matches; no `CADFORGE_IMAGE` is set |
| F9 | single-image road unchanged | the canvas path (raw RGBA body + `w`/`h`) still stages `CADFORGE_IMAGE` and sets width/height; `image_ids` empty does not disturb it |
| F10 | `predict.py` multi-image contract (direct) | run with `CADFORGE_IMAGES` manifest of N pictures: the chat content has N image blocks + one text block; with one picture it keeps the single-image shape (pin the branch in `ml/predict.py`) |

### Phase G — rebuild and verification

| ID | Test | Assertions |
|---|---|---|
| G1 | `POST /api/rebuild` with the predicted program, engine `native` | 200; `ops_applied` equals program op count; triangles non-empty; `score` present when a target asset is given |
| G2 | program validation | empty ops / bad version / unknown op → 400 from `Program::validate` |
| G3 | engine fallback | `engine: "freecad"` without FreeCAD installed → 200 with `ran: false` and the macro `script` returned (graceful, not an error) |
| G4 | round trip | program from a fixture STEP (`to_program`) → rebuild native → triangles ≈ fixture triangle count (± tolerance already used by `src/score.rs` tests) |

### Phase I — part + drawings export (the download contract)

The end-goal arrow: program in, bundle out. `POST /api/export` runs the FreeCAD
rebuild macro (STEP + STL), then the TechDraw macro (A3 ISO 5457 sheet without a
title block, four views, dimensions matched to the program's own numbers), and
zips everything. All cases need FreeCAD installed; with none, I0 applies.

| ID | Test | Assertions |
|---|---|---|
| I0 | no FreeCAD | `freecadcmd` absent → 400 naming FreeCAD, not a crash; the UI shows the message, not a spinner forever |
| I1 | happy path | `POST /api/export {program: <box + 2 holes + fillet>, name: "smoke"}` → 200, `content-type: application/zip`, `content-disposition: attachment; filename="cadforge-smoke.zip"` |
| I2 | bundle contents | the zip holds `rebuilt.step`, `rebuilt.stl`, `drawing.dxf`, `view_front.svg`, `view_top.svg`, `view_right.svg`, `view_iso.svg`, `program.json`, `rebuild.py`, `draw.py` — the procedural scripts ride along, as the download contract requires |
| I3 | the sheet is drawn | `drawing.dxf` parses and contains `DIMENSION` entities: one diameter per distinct hole size, a spacing dimension for a ≥2-position pattern, and overall extent dimensions; the template used is `A3_Landscape_ISO5457_notitleblock.svg` (no title block, per the drawing policy) |
| I4 | the part survives | `rebuilt.step` re-imports in FreeCAD as **one valid solid** (`isValid()`, `len(Solids) == 1`) with a volume matching the program's own arithmetic (plate minus holes) |
| I5 | asset_id road | `POST /api/export {asset_id: <a STEP asset>}` → same bundle, program read back out of the stored part (`to_program`) |
| I6 | invalid program | empty ops / bad version → 400 from `Program::validate` before any macro runs |
| I7 | UI contract | `app.js` calls `/api/export` (the contract test scans it); the button lives in the prediction result row, next to the two rebuild buttons |

### Phase H — UI contract (extend existing)

| ID | Test | Assertions |
|---|---|---|
| H1 | `tests/ui_contract.rs` (exists) | keep passing as routes are added |
| H2 | new routes are covered | `DELETE /api/runs/{id}` called by `app.js` matches the registered route (the contract test already scans `app.js`; it passed after `8391ac9` — keep it honest) |

**Total: ~40 automated cases, all runnable without a GPU (Phase I needs FreeCAD,
not a GPU), in under a minute apart from the cancel/hang cases (bounded by
timeouts).**

---

## 6. L4 — real-GPU acceptance (gated)

Runs only where a GPU exists; skipped (not failed) elsewhere. Harness:
`scripts/test_e2e_real.py --real`, or a `#[ignore]`'d Rust test
(`cargo test -- --ignored`) so CI never blocks on it.

| ID | Test | Setup | Assertions |
|---|---|---|---|
| R1 | SFT smoke, 1 epoch | real `models/qwen3-vl-4b-bnb4bit` (or hub `Qwen/Qwen3-VL-4B-Instruct`), a small dataset (≤ 20 pairs), `CADFORGE_MODE=sft`, `CADFORGE_EPOCHS=1`, `CADFORGE_MAXLEN=768`, `CADFORGE_BATCH=1` | run succeeds; `training-report.json` has `held_out_loss` not null and `< 2.5`; `json_valid_pct > 0`; adapter dir loads: `predict.py` with `CADFORGE_ADAPTER` set produces valid JSON |
| R2 | GRPO smoke, stub policy | `CADFORGE_STUB=1` through the studio (no weights needed) | run succeeds; `report.json` has `"stub": true`; curve populated; `best_reward` in (0, 1] |
| R3 | GRPO smoke, real weights | as R1 but `CADFORGE_MODE=grpo`, few steps | `CADFORGE_DONE` verdict honoured; adapter saved; deploy + predict chain works (reuse E1/F1/F2 assertions) |
| R4 | checkpoint resume | interrupt R1 mid-epoch (kill trainer), re-run | trainer logs `resuming training from checkpoint:`; final adapter exists |
| R5 | VRAM budget | monitor during R1 | peak VRAM < 7.5 GB on an 8 GB card (the documented budget); if exceeded, the test fails with the measured number |

These are the tests that answer "can this machine actually train and serve?" —
the ones that were deferred while the GPU was busy.

---

## 7. Wiring and cadence

* **Local:** `cargo test` (L0–L2, must stay green) then
  `python scripts/test_e2e.py` (L3) — target: both green in under 2 minutes.
* **CI:** `docs/release-workflow.yml` already runs `cargo test --release`
  before building. Add the L3 script as a step after it (it needs no GPU);
  L4 stays out of CI (no GPU on the runner) and lives in a
  "run before a real training milestone" checklist instead.
* **Before every real training milestone** (the deferred trial run, any
  dataset-scale change): R1–R3 at minimum.
* **Failure triage rule:** an L3 failure names the broken arrow (§1); do not
  "fix" it by weakening an assertion — the contracts in §1 are the product.

---

## 8. Known traps the tests must keep pinning

These are real behaviours found in the code; a regression in any of them is
what most of the tests above would catch:

1. **Status casing.** Terminal success is `succeeded` (serde lowercase). The
   UI once watched for `"finished"`, which never occurs — auto-deploy would
   silently never fire. C1/H2 pin it.
2. **Base model name vs UUID.** `deploy_run` stores the registry *name*;
   `predict` passes it as `CADFORGE_MODEL`. Passing the UUID made
   `from_pretrained` fail and `predict.py` once needed UUID-detection hacks.
   E1/F2 pin it.
3. **Deploy matches on the word "adapter".** Any output whose path contains
   `adapter` is the deployable one. A trainer that names its checkpoint
   something else produces an undeployable run — D3 makes that loud.
4. **Non-converged ≠ finished.** `CADFORGE_DONE {"converged":false}` must keep
   its own stage/note; `finish()` only overwrites the stage on failure. C3.
5. **The honest ladder.** With `CADFORGE_TRAINER` set, `/api/trainer` must not
   advertise the simulation's eight stages. A3.
6. **Dedupe keeps the deployed row.** Registry dedupe must never delete the
   model the deployment points at (its `base_model_id`). A4 + `model.rs` tests.
7. **Mutex discipline.** `pipeline.rs` reads the run under the lock, releases,
   then builds the manifest — a double lock deadlocks the server. The L3 suite
   runs the real code path, so a reintroduced deadlock shows up as a hung C1
   (test harness timeouts must be finite).
8. **freecadcmd exits 0 on a broken macro.** A macro that raises prints
   `Exception while processing file: …` and still exits 0. Both runners
   (`freecad::run`, `drawing::run_macro`) scan for that line; without it a
   failed rebuild looks like a success and the bundle check is the only backstop.
   I1–I2 pin the pair.
9. **Nested JSON in vision answers.** The studio used to take `rfind('{')` of
   the command's stdout — with a nested `program` object that grabs the *inner*
   brace and every answer fails to parse. It now scans lines backwards for the
   last line that is a whole JSON object. F7/F10 pin it.
10. **`Inference` is strict about its informational fields.** The contract is
    "at minimum `steps` and `program`"; `confidence`, `rectangularity`, `holes`,
    `notes`, `source`, `width`, `height` are `#[serde(default)]` so a model that
    omits them is still answered. A future field added without a default would
    silently reject every model answer — F1 pins the shape.
11. **Blanket fillets fail on holed solids.** `makeFillet(r, shape.Edges)` on a
    plate with holes raises `StdFail_NotDone`. The macro now tries everything,
    then straight edges only, then warns and carries on. A fillet op must never
    kill a run. G1/I1 exercise it; the unit test in `freecad.rs` pins the
    fallback chain.

---

## 9. Suggested file layout

```
tests/
  fixtures/
    box.step            (exists)
    plate.step          (exists)
    box-iso.png         (new: rendered view of box.step, for B1/C1)
    fake_trainer.py     (new: §4)
    fake_vision.py      (new: echoes a valid Inference JSON; asserts env)
scripts/
  test_e2e.py           (new: L3 harness, §5)
  test_e2e_real.py      (new: L4 harness, §6; skipped without GPU)
  test_predict_unseen.py (exists; fold its unseen-part checks into R1)
```

Order of work: fake trainer + phases A–C first (they need nothing new), then
D–G, then H, then L4 when the GPU is free. Phases C and E are the ones that
turn "the training run finished" into "the checkpoint is deployable and the
deployment answers" — the two sentences this whole plan exists to make true.