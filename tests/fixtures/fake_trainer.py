#!/usr/bin/env python3
"""The fake trainer: stands in for ml/train_grpo.py in the L3 end-to-end suite.

It behaves like the real trainer *only in the part the studio actually talks
to*, without importing torch or touching a GPU. It reads the same
CADFORGE_RUN / CADFORGE_DATASET / CADFORGE_OUT / CADFORGE_DATA env vars,
validates the manifest the studio wrote, prints CADFORGE_STEP lines with a
monotonically increasing mean, writes a fake checkpoint and a training report,
prints CADFORGE_DONE and exits.

The failure modes are env flags on this same file, which is the point - one
fixture covers the whole error surface:

  FAKE_EXIT=1               the trainer crashes; the run must end `failed`
  FAKE_NO_ADAPTER=1         the run succeeds but writes no adapter dir;
                            deploy must refuse "produced no adapter"
  FAKE_DONE_CONVERGED=false a non-converged run must never be labelled converged
  FAKE_HANG=1               sits forever, so cancel has something to cancel

Two things it is *not*. It does not fake learning - it never checks that a
model got better; that belongs to the gated real-GPU tier, and the fake
adapter is deliberately a stub so nobody mistakes it for weights. And it is
not a mock in the unit-test sense: it runs as a real child process over real
env vars and real stdout, so the studio code path under test is the production
one, not a stubbed-out one. It is also the template a real-trainer integration
test reuses: the studio-side assertions are identical; only the thing being
run changes.

Spec: docs/E2E_TEST_PLAN.md section 4.
"""

import json
import os
import sys
import time
from pathlib import Path

# The number of CADFORGE_STEP lines the happy path emits. The harness pins the
# curve length against this; change it here and there only.
STEPS = 5


def fail(msg, code=2):
    print(f"fake_trainer: {msg}", file=sys.stderr, flush=True)
    sys.exit(code)


def main():
    run_payload = os.environ.get("CADFORGE_RUN")
    dataset_file = os.environ.get("CADFORGE_DATASET")
    out_dir = os.environ.get("CADFORGE_OUT")
    data_dir = os.environ.get("CADFORGE_DATA")
    missing = [
        name
        for name, value in (
            ("CADFORGE_RUN", run_payload),
            ("CADFORGE_DATASET", dataset_file),
            ("CADFORGE_OUT", out_dir),
            ("CADFORGE_DATA", data_dir),
        )
        if not value
    ]
    if missing:
        fail(f"missing env {', '.join(missing)} - the studio must hand these over")

    # ---------------------------------------------------------------- manifest
    # The same validation a real trainer would owe itself: if the manifest is
    # wrong, say so loudly and die, rather than train on nothing.
    try:
        manifest = json.loads(Path(dataset_file).read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001 - any read/parse failure is the same story
        fail(f"cannot read the dataset manifest {dataset_file}: {e}")
    pairs = manifest.get("pairs")
    counts = manifest.get("counts")
    if not isinstance(pairs, list) or not isinstance(counts, dict):
        fail("the manifest has no pairs/counts")
    root = Path(data_dir)
    for i, pair in enumerate(pairs):
        # `image` is the studio's own layout, relative to its data root;
        # `image_path` is the absolute one to open. Both must exist.
        image = pair.get("image")
        if image and not (root / image).is_file():
            fail(f"pair {i}: image missing under the data root: {image}")
        image_path = pair.get("image_path")
        if image_path and not Path(image_path).is_file():
            fail(f"pair {i}: image_path missing: {image_path}")
        program = pair.get("program")
        if program is not None:
            ops = program.get("ops")
            if not isinstance(ops, list) or not ops:
                fail(f"pair {i}: program carries no ops")
        if pair.get("split") not in ("train", "val"):
            fail(f"pair {i}: split is {pair.get('split')!r}, expected train or val")
    if counts.get("with_program", 0) <= 0:
        fail("the manifest has no pair carrying a program - nothing to train")

    run = {}
    try:
        run = json.loads(run_payload)
    except Exception:  # noqa: BLE001 - the payload is informational for us
        pass

    hang = os.environ.get("FAKE_HANG") == "1"
    no_adapter = os.environ.get("FAKE_NO_ADAPTER") == "1"
    crash = os.environ.get("FAKE_EXIT") == "1"
    converged = os.environ.get("FAKE_DONE_CONVERGED", "true").lower() != "false"

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    if hang:
        # Let the harness know which process to look for when it checks that
        # cancelling a run really kills the trainer and does not just relabel it.
        (out / "trainer.pid").write_text(str(os.getpid()), encoding="utf-8")
        print("fake_trainer: hanging as asked (FAKE_HANG=1)", flush=True)
        while True:
            time.sleep(3600)

    # ------------------------------------------------------------------ steps
    # A monotonic mean is what the run curve and the UI chart are built from;
    # reward and best follow it, so the curve a real trainer would draw is the
    # same shape as the one a fake one draws.
    start = time.time()
    for i in range(1, STEPS + 1):
        mean = round(0.30 + 0.12 * i, 4)
        print(
            "CADFORGE_STEP "
            + json.dumps(
                {"step": i, "reward": mean, "mean": mean, "best": mean, "stage": min(i - 1, 3)}
            ),
            flush=True,
        )
        time.sleep(0.05)
        if crash and i == 2:
            print(
                "fake_trainer: simulated crash (FAKE_EXIT=1)", file=sys.stderr, flush=True
            )
            sys.exit(1)

    # ------------------------------------------------------------- checkpoint
    adapter_dir = out / "adapter"
    if not no_adapter:
        adapter_dir.mkdir(parents=True, exist_ok=True)
        (adapter_dir / "adapter_config.json").write_text(
            json.dumps(
                {
                    "fake": True,
                    "r": 2,
                    "lora_alpha": 4,
                    "target_modules": ["q_proj", "v_proj"],
                    "note": "a stub: deploy only checks that a path named adapter exists",
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        # A few bytes is fine - deploy only checks the name, and the studio
        # never opens these. A real safetensors would need torch; this is not it.
        (adapter_dir / "adapter_model.safetensors").write_bytes(b"cadforge-fake-weights\x00")

    # The real SFT report's field set, so anything reading the report sees the
    # shape a real run leaves behind - plus echoes of what the studio handed
    # over, so the harness can prove the manifest and the output directory
    # arrived where the contract says (C5).
    report = {
        "mode": "fake",
        "base_model": run.get("base_model_id", ""),
        "adapter": str(adapter_dir),
        "pairs": len(pairs),
        "train": counts.get("train", 0),
        "held_out": counts.get("val", 0),
        "held_out_loss": None,
        "json_valid_pct": 100.0,
        "op_guess_acc": 0.0,
        "epochs": 1,
        "learning_rate": 0.0,
        "lora_r": 2,
        "max_len": 0,
        "elapsed_s": round(time.time() - start, 1),
        "out_dir": str(out),
        "dataset": str(Path(dataset_file)),
        "run_id": run.get("id", ""),
        "data_dir": str(root),
    }
    (out / "training-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    # history.jsonl: what the SFT trainer's callback writes, same shape, so the
    # run history endpoint has rows to serve.
    with (out / "history.jsonl").open("w", encoding="utf-8") as h:
        for i in range(1, STEPS + 1):
            h.write(json.dumps({"step": i, "loss": round(1.0 / i, 4)}) + "\n")

    print(
        "CADFORGE_DONE "
        + json.dumps(
            {
                "converged": converged,
                "reason": "fake plateau" if converged else "fake ceiling",
            }
        ),
        flush=True,
    )
    sys.exit(0)


if __name__ == "__main__":
    main()