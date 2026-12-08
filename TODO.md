# TODO — what is left, and what the next training run needs

Written 2026-12-08, after N1 (the fake trainer + the L3 harness). `docs/HANDOFF.md`
§0 and §3 carry the verified-vs-not split; this file is the working list.

---

## 0. Before you train — the immediate run checklist

The GPU is the blocker today:

- [ ] **Free the card.** `nvidia-smi` shows **7800 / 8192 MiB used** by
      `strata-poly.exe` (pid 42652, ~20 GB of system RAM as well). A 4-bit
      Qwen3-VL-4B run on 8 GB will not fit next to it. Stop that process before
      launching anything.
- [ ] **Launch with the trainer wired in.** Double-click `run-with-ml.cmd`
      (or `Launch_CadForge_Studio.bat`, which now delegates to it). Do *not*
      use plain `run.cmd`: it wires no trainer and runs the built-in
      simulation. `run.cmd` now says so on screen — but the simulation still
      "succeeds" and auto-deploys, which is exactly the trap to avoid.
- [ ] **One click: "Quick train"** in the Train tab. As of today it walks the
      dataset list until one is trainable (preferred first, then biggest-first).
      On this machine the only dataset that carries programs to learn from is
      **"6-Angle Multi-View Dataset"** (box/plate PNG views ↔ box/plate.step).
      "Qwen3 Training Pairs" (2 STEP, no pictures), "Shop Sample Parts" and
      "cad-history-v1" are refused with a reason — they hold nothing to learn
      from. (The last real training run, `2abac7df`, used the 6-angle dataset
      and converged: eval_loss 0.685, op-guess accuracy 50%.)
- [ ] **Weights resolve locally.** The trainer's default is
      `models/qwen3-vl-4b-bnb4bit` (the pre-quantized NF4 folder, present on
      disk); the hub id `Qwen/Qwen3-VL-4B-Instruct` is *not* in the HF cache,
      so do not set `CADFORGE_MODEL` to it unless the machine may fetch it.
      `ml/predict.py` falls back to the same folder, so training and inference
      meet on the same weights.
- [ ] **Mode.** `run-with-ml.cmd` wires `CADFORGE_MODE=sft`. For the
      reward-scored loop, drop that line — the trainer's default is `grpo`.
- [ ] **Auto-deploy is armed.** Quick train deploys the run on success; test it
      in *Picture to steps* (the same launcher wires `CADFORGE_VISION`).
- [ ] **If it OOMs or crawls:** 8 GB is the ceiling — keep `CADFORGE_BATCH=1`,
      drop `CADFORGE_MAXLEN` to 768 or lower, raise `CADFORGE_GRAD_ACCUM` if
      needed.
- [ ] **If a run fails**, the run log names the arrow. Do not paper over it
      (docs/E2E_TEST_PLAN.md §7).

---

## 1. Remaining work, in the handoff's order (docs/HANDOFF.md §4)

- [ ] **N2 — vision fixture + phases F8–F10 and I.** `tests/fixtures/fake_vision.py`
      (echoes an `Inference` JSON, echoes the env it was handed:
      `CADFORGE_IMAGE` vs `CADFORGE_IMAGES`, `CADFORGE_ADAPTER`, `CADFORGE_MODEL`);
      automate F8–F10 (multi-image manifest, single-road regression,
      `predict.py` contract) and phase I (I0–I7: no-FreeCAD message, zip
      contents, DXF dimensions, STEP round-trip, asset_id road, invalid
      program, UI contract). Phase I needs FreeCAD on the box: those cases
      should skip-with-a-reason where `freecadcmd` is absent, never fail
      silently.
- [ ] **N3 — view-capture consolidation.** Two capture paths remain (the
      SolidWorks COM extractor and `batch_capture_6_views.py`); fold to one
      convention. Settle the fate of `#btn-drawing` (a *screenshot* sheet with
      a title block — it contradicts the no-title-block policy the export
      bundle follows): align it or retire it in favour of `/api/export`.
- [ ] **N4 — dataset copies → registered sources.** The ~3.3 GB of dataset
      copies under `data/` become registered folder sources; one ingest path,
      −3 GB.
- [ ] **N5 — launchers and docs reconciliation.** Five launchers now exist
      (`run.cmd`, `run-with-ml.cmd`, `Launch_CadForge_Studio.bat`,
      `start_server.ps1`, `watch.cmd`): fold to one convention. One-off scripts
      out of `scripts/`, `preview/` deleted, and the `CODEBASE_ANALYSIS.md` §4
      corrections folded into `README.md` / `ARCHITECTURE.md` / `docs/SUMMARY.md`.
- [ ] **N6 — the real-GPU tier, R1–R5** (docs/E2E_TEST_PLAN.md §6): SFT smoke,
      GRPO stub, GRPO real, checkpoint resume, VRAM budget < 7.5 GB. Do not
      launch before the card frees up.
- [ ] **N7 — open design items:** fit tolerances in the op schema (the sheet
      omits them today, per policy); three separate sheets vs the current one
      A3; DWG only if a recipient ever demands it; the Sculta sidecar stays
      parked; multi-image *training* pairs (inference handles N pictures,
      dataset/training pairs remain one-picture-per-pair).

---

## 2. Test-tier state

- [x] **L3 phases A–C**: `scripts/test_e2e.py` — 20 cases, green in ~25 s, no
      GPU (needs a built binary; one server per data dir at a time, or the
      `db.json` saves clobber each other).
- [ ] **L3 phases D–G**: not automated yet — the harness leaves room for them
      as more phase functions. D3 (the no-adapter deploy refusal) has a fixture
      flag (`FAKE_NO_ADAPTER=1`) but no case yet.
- [ ] The **quick-train dataset fallback** is verified by `node --check` only —
      no browser has ever clicked it (nothing ever has; see `docs/SUMMARY.md`
      "What is NOT verified" item 1).
- [ ] `tests/ui_contract.rs` does not cover quick-train *behaviour* (it checks
      ids and routes, not behaviour). A browser-driven test is the honest place
      for it, when a browser exists in the loop.

---

## 3. Known traps that stay pinned (docs/E2E_TEST_PLAN.md §8)

Status casing; name-vs-UUID on deploy; the word "adapter"; non-converged ≠
finished; the honest trainer ladder; dedupe-keeps-deployed; mutex discipline;
`freecadcmd` exit-0; nested-JSON parse; `Inference` serde defaults; blanket
fillets. Plus, from the N1 session: a cancelled run is never resurrected as
`Succeeded`, and cancelling kills the trainer's process tree (case C7 pins
both).

---

## 4. Housekeeping

- [ ] `.vscode/` is the only untracked path — leave it alone.
- [ ] The release workflow (`.github/workflows/release.yml`) is committed but
      unpushed: the local token lacks the `workflow` scope.
- [ ] `data/runs/` still holds the November runs, including the deployed
      `350cdecf` adapter. The delete-guard behaviour is tested; whether those
      old folders stay or go is the user's call.