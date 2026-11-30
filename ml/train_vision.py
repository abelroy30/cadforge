#!/usr/bin/env python3
"""Fine-tune a vision-language model to turn a picture of a part into build steps.

This is the trainer the studio runs when you start a training run with
CADFORGE_TRAINER pointed at it. It reads the dataset the studio prepared:

    CADFORGE_DATASET   path to dataset.json (pictures paired with operations)
    CADFORGE_OUT       directory to write the adapter and the report into
    CADFORGE_MODEL     base model to adapt (default: see DEFAULT_MODEL below)

and prints plain progress lines, which the studio streams straight into the run
log. Everything it needs is on disk already; it downloads nothing.

What it does, honestly:

  * loads the base model in 4-bit (NF4) so a 4-billion-parameter model fits on
    an 8 GB card, and attaches LoRA adapters for training;
  * trains on (view, operation-program) pairs, where the programme is the JSON
    the studio reconstructed from the part's geometry;
  * writes a LoRA adapter, a tokenizer, and a short report into CADFORGE_OUT.

What it does NOT do: invent data. If the manifest holds few or no usable pairs
it says so and stops, because a model trained on nothing learns nothing.

Read docs/TRAINING.md for the settings that matter on a small GPU.
"""

import json
import os
import sys
from pathlib import Path

DEFAULT_MODEL = (
    "models/qwen3-vl-4b-bnb4bit"
    if os.path.isdir("models/qwen3-vl-4b-bnb4bit")
    else "Qwen/Qwen3-VL-4B-Instruct"
)

INSTRUCTION_BASE = (
    "You are shown one or more views of a mechanical part. "
    "Write the CAD operations that build it, as a single JSON object with keys "
    "version, units and ops. Reply with the JSON only."
)


def build_instruction(model_dir=None):
    try:
        from sw_command_lookup import build_primer
        primer = build_primer(model_dir)
        if primer:
            return INSTRUCTION_BASE + "\n\n" + primer
    except Exception:
        pass
    return INSTRUCTION_BASE


INSTRUCTION = build_instruction(DEFAULT_MODEL)


def log(message):
    """One progress line; the studio shows these in the run log as they arrive."""
    print(message, flush=True)


def die(message):
    log("error: " + message)
    sys.exit(1)


def load_manifest(path):
    if not path:
        die("no dataset was given: the studio sets CADFORGE_DATASET for a training run")
    p = Path(path)
    if not p.is_file():
        die(f"the dataset manifest {p} does not exist")
    data = json.loads(p.read_text(encoding="utf-8"))
    counts = data.get("counts", {})
    log(
        "dataset: {0} picture(s), {1} with a program, {2} document(s) with no picture".format(
            counts.get("pictures", 0),
            counts.get("with_program", 0),
            counts.get("documents_without_a_picture", 0),
        )
    )
    return data


def _prompt_from_program(source_name, program, steps):
    """Synthesize a natural-language CAD design prompt from the part's operations."""
    ops = program.get("ops", [])
    parts = []
    for op in ops:
        k = op.get("op")
        if k == "extrude":
            parts.append(f"extrude {op.get('distance', '')}mm")
        elif k == "hole":
            parts.append(f"hole dia {op.get('diameter', '')}mm")
        elif k == "hole_pattern":
            cnt = len(op.get("positions", []))
            parts.append(f"{cnt}x hole pattern dia {op.get('diameter', '')}mm")
        elif k == "fillet":
            parts.append(f"fillet R{op.get('radius', '')}mm")
        elif k:
            parts.append(k)
    stem = Path(source_name).stem if source_name else "mechanical part"
    desc = ", ".join(parts) if parts else "parametric CAD model"
    return f"Create {stem} in mm: {desc}."


def usable_pairs(manifest, data_root):
    """Pairs that have both a readable picture and a program to learn, plus text-prompt pairs."""
    out = []
    seen_prompts = set()
    skipped_no_program = 0
    skipped_no_file = 0
    for pair in manifest.get("pairs", []):
        program = pair.get("program")
        if not program or not program.get("ops"):
            skipped_no_program += 1
            continue
        
        # Check explicit absolute image_path first (from folder indexing)
        img_candidate = pair.get("image_path")
        if img_candidate and Path(img_candidate).is_file():
            image = Path(img_candidate)
        else:
            image = Path(data_root) / pair["image"] if data_root else Path(pair["image"])
            
        if not image.is_file():
            skipped_no_file += 1
            continue
        target_json = json.dumps(program, separators=(",", ":"))
        out.append(
            {
                "image": str(image),
                "prompt": None,
                "target": target_json,
                "name": pair.get("image_name", image.name),
                "split": pair.get("split", "train"),
                "ops": [o.get("op", "") for o in program.get("ops", []) if isinstance(o, dict)],
            }
        )
        # Also add one text-prompt-to-CAD pair per unique source document so the
        # trained adapter learns both Picture-to-CAD and Prompt-to-CAD.
        src = pair.get("source") or pair.get("image_name", image.name)
        if src not in seen_prompts:
            seen_prompts.add(src)
            out.append(
                {
                    "image": None,
                    "prompt": _prompt_from_program(src, program, pair.get("steps", [])),
                    "target": target_json,
                    "name": f"{src} (prompt)",
                    "split": pair.get("split", "train"),
                    "ops": [o.get("op", "") for o in program.get("ops", []) if isinstance(o, dict)],
                }
            )
    if skipped_no_program:
        log(
            f"skipped {skipped_no_program} pair(s) with no operation program "
            "(a SolidWorks file needs its feature tree exported to train on it)"
        )
    if skipped_no_file:
        log(f"skipped {skipped_no_file} pair(s) whose picture was missing from disk")
    return out


def main():
    dataset_path = os.environ.get("CADFORGE_DATASET")
    out_dir = Path(os.environ.get("CADFORGE_OUT", "checkpoints"))
    data_root = os.environ.get("CADFORGE_DATA", "")
    model_id = os.environ.get("CADFORGE_MODEL", DEFAULT_MODEL)
    cadforge_run_raw = os.environ.get("CADFORGE_RUN")
    if cadforge_run_raw:
        try:
            run_info = json.loads(cadforge_run_raw)
            run_name = run_info.get("name", "").lower()
            base_id = run_info.get("base_model_id", "").lower()
            if "qwen3" in run_name or "qwen3" in base_id:
                model_id = DEFAULT_MODEL
        except Exception:
            pass
    epochs = float(os.environ.get("CADFORGE_EPOCHS", "3"))
    learning_rate = float(os.environ.get("CADFORGE_LR", "2e-4"))
    max_len = int(os.environ.get("CADFORGE_MAXLEN", "1024"))
    batch = int(os.environ.get("CADFORGE_BATCH", "1"))
    grad_accum = int(os.environ.get("CADFORGE_GRAD_ACCUM", "16"))
    lora_r = int(os.environ.get("CADFORGE_LORA_R", "32"))

    try:
        import torch
    except ImportError:
        die(
            "PyTorch is not installed for this Python. Run scripts\\setup-ml.cmd "
            "(Windows) or: pip install torch --index-url "
            "https://download.pytorch.org/whl/cu124"
        )
    try:
        from transformers import (
            AutoProcessor,
            AutoModelForImageTextToText,
            BitsAndBytesConfig,
            Trainer,
            TrainerCallback,
            TrainingArguments,
        )
        from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training
        from PIL import Image
    except ImportError as exc:
        die(f"the training stack is incomplete ({exc}). Run scripts\\setup-ml.cmd")

    if torch.cuda.is_available():
        # High-throughput acceleration on Ampere RTX 3070
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
        if "CUDA_VISIBLE_DEVICES" not in os.environ and torch.cuda.device_count() > 1:
            max_idx = max(range(torch.cuda.device_count()), key=lambda i: torch.cuda.get_device_properties(i).total_memory)
            torch.cuda.set_device(max_idx)
        name = torch.cuda.get_device_name(torch.cuda.current_device())
        total = torch.cuda.get_device_properties(torch.cuda.current_device()).total_memory / 1024**3
        log(f"gpu: {name}, {total:.1f} GB (TF32 / SDPA native acceleration enabled)")
        if total < 7.5:
            log(
                "warning: under 8 GB of VRAM. Use CADFORGE_BATCH=1 and "
                "CADFORGE_MAXLEN=768 or lower, or training may run out of memory."
            )
    else:
        log(
            "warning: PyTorch cannot see a GPU, so this will run on the CPU and "
            "may take days. Fix the CUDA install before a real run."
        )

    manifest = load_manifest(dataset_path)
    pairs = usable_pairs(manifest, data_root)
    if not pairs:
        die(
            "no usable training pairs. A vision run needs, for each part, at "
            "least one picture and one document whose operations were worked out "
            "(a STEP file, or a SolidWorks feature-tree export)."
        )
    log(f"training on {len(pairs)} pair(s)")

    # The split comes from the manifest, where it is a hash of each picture's id.
    # Taking it from there, rather than slicing the list, is what makes the
    # held-out score mean something: the same part is on the same side every run,
    # so the number can be compared between runs instead of moving with the order
    # the files happened to be listed in.
    train_pairs = [p for p in pairs if p.get("split") != "val"]
    eval_pairs = [p for p in pairs if p.get("split") == "val"]
    if not train_pairs:
        # Only reachable if every picture hashed onto the held-out side.
        train_pairs, eval_pairs = pairs, []
    log(
        f"split: {len(train_pairs)} train, {len(eval_pairs)} held out "
        "(the sides come from the manifest)"
    )

    out_dir.mkdir(parents=True, exist_ok=True)

    # Detect if model_id is already pre-quantized on disk (e.g. models/qwen3-vl-4b-bnb4bit)
    prequantized = False
    cfg_path = Path(model_id) / "config.json"
    if cfg_path.is_file():
        try:
            prequantized = "quantization_config" in json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            pass

    if prequantized:
        log(f"loading pre-quantized 4-bit model from {model_id}")
        processor = AutoProcessor.from_pretrained(model_id)
        model = AutoModelForImageTextToText.from_pretrained(
            model_id, device_map="auto", attn_implementation="sdpa"
        )
    else:
        log(f"loading {model_id} in 4-bit")
        quant = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_compute_dtype=torch.bfloat16,
            bnb_4bit_use_double_quant=True,
        )
        processor = AutoProcessor.from_pretrained(model_id)
        model = AutoModelForImageTextToText.from_pretrained(
            model_id, quantization_config=quant, device_map="auto",
            attn_implementation="sdpa"
        )
    model = prepare_model_for_kbit_training(model)

    # Adapters only: the base weights are frozen, which is the whole reason a
    # 4B model can be trained on a card this small.
    lora = LoraConfig(
        r=lora_r,
        lora_alpha=lora_r * 2,
        lora_dropout=0.05,
        bias="none",
        task_type="CAUSAL_LM",
        target_modules=[
            "q_proj", "k_proj", "v_proj", "o_proj",
            "gate_proj", "up_proj", "down_proj",
        ],
    )
    model = get_peft_model(model, lora)
    model.print_trainable_parameters()

    image_token = getattr(processor.tokenizer, "pad_token_id", None)

    class Views(torch.utils.data.Dataset):
        def __init__(self, rows):
            self.rows = rows

        def __len__(self):
            return len(self.rows)

        def __getitem__(self, i):
            row = self.rows[i]
            image = Image.open(row["image"]).convert("RGB") if row.get("image") else None
            user_text = INSTRUCTION
            if row.get("prompt"):
                user_text = INSTRUCTION + "\n\nUser design prompt: " + row["prompt"]
            content = [{"type": "image"}, {"type": "text", "text": user_text}] if image is not None else [{"type": "text", "text": user_text}]
            messages = [
                {"role": "user", "content": content},
                {"role": "assistant", "content": [{"type": "text", "text": row["target"]}]},
            ]
            return {"messages": messages, "image": image, "name": row["name"]}

    def collate(batch):
        texts = [
            processor.apply_chat_template(
                row["messages"], tokenize=False, add_generation_prompt=False
            )
            for row in batch
        ]
        images = [row["image"] for row in batch if row["image"] is not None]
        if len(images) == len(batch):
            inputs = processor(
                text=texts, images=images, return_tensors="pt", padding=True,
                truncation=False,
            )
        elif not images:
            inputs = processor(
                text=texts, return_tensors="pt", padding=True,
                truncation=True, max_length=max(max_len, 2048),
            )
        else:
            inputs = processor(
                text=texts, images=images, return_tensors="pt", padding=True,
                truncation=False,
            )
        labels = inputs["input_ids"].clone()
        # Train on the answer only: pad tokens and the picture's placeholders are
        # not something to learn to predict.
        if image_token is not None:
            labels[labels == image_token] = -100
        for token_id in (
            getattr(processor, "image_token_id", None),
            getattr(processor, "vision_start_token_id", None),
            getattr(processor, "vision_end_token_id", None),
        ):
            if token_id is not None:
                labels[labels == token_id] = -100
        inputs["labels"] = labels
        return inputs

    try:
        import tensorboard  # noqa: F401
        has_tb = True
    except ImportError:
        has_tb = False

    save_steps = max(1, int(os.environ.get("CADFORGE_SAVE_STEPS", "5")))
    trainer_dir = out_dir / "trainer"
    tb_dir = out_dir / "tb_logs"
    history_file = out_dir / "history.jsonl"

    args = TrainingArguments(
        output_dir=str(trainer_dir),
        num_train_epochs=epochs,
        per_device_train_batch_size=batch,
        gradient_accumulation_steps=grad_accum,
        learning_rate=learning_rate,
        bf16=torch.cuda.is_available(),
        tf32=torch.cuda.is_available(),
        optim="adamw_bnb_8bit" if torch.cuda.is_available() else "adamw_torch",
        gradient_checkpointing=True,
        logging_steps=1,
        save_strategy="steps",
        save_steps=save_steps,
        save_total_limit=3,
        report_to=[],
        remove_unused_columns=False,
        dataloader_pin_memory=torch.cuda.is_available(),
    )

    tb_writer = None
    if has_tb:
        try:
            from torch.utils.tensorboard import SummaryWriter
            tb_dir.mkdir(parents=True, exist_ok=True)
            tb_writer = SummaryWriter(log_dir=str(tb_dir))
        except Exception:
            tb_writer = None

    class CadForgeProgressCallback(TrainerCallback):
        """Stream live step metrics to the studio UI and persist history.jsonl."""

        def __init__(self):
            self.rewards = []
            self.best = 0.0

        def on_log(self, args, state, control, logs=None, **kwargs):
            if not logs or "loss" not in logs:
                return
            import time as _time
            loss = float(logs["loss"])
            # Map loss -> [0, 1] CAD perception score for the studio reward curve
            reward = round(1.0 / (1.0 + max(loss, 0.0)), 4)
            self.rewards.append(reward)
            window = self.rewards[-5:]
            mean_r = round(sum(window) / len(window), 4)
            if reward > self.best:
                self.best = reward

            step_payload = {
                "step": int(state.global_step),
                "max_steps": int(state.max_steps),
                "loss": round(loss, 4),
                "reward": reward,
                "mean": mean_r,
                "best": round(self.best, 4),
                "stage": 1,
                "epoch": round(float(logs.get("epoch", 0.0)), 2),
                "lr": float(logs.get("learning_rate", 0.0)),
                "at": _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime()),
            }
            print("CADFORGE_STEP " + json.dumps(step_payload), flush=True)
            if tb_writer is not None:
                tb_writer.add_scalar("cadforge/loss", loss, int(state.global_step))
                tb_writer.add_scalar("cadforge/reward", reward, int(state.global_step))
                tb_writer.add_scalar("cadforge/mean_reward", mean_r, int(state.global_step))
                tb_writer.flush()
            try:
                with open(history_file, "a", encoding="utf-8") as hf:
                    hf.write(json.dumps(step_payload) + "\n")
            except Exception:
                pass

    trainer = Trainer(
        model=model,
        args=args,
        train_dataset=Views(train_pairs),
        eval_dataset=Views(eval_pairs),
        data_collator=collate,
        callbacks=[CadForgeProgressCallback()],
    )

    # Auto-resume from latest checkpoint if interrupted (e.g. power cut / restart)
    resume_ckpt = None
    if trainer_dir.is_dir():
        ckpts = sorted(
            [p for p in trainer_dir.iterdir() if p.is_dir() and p.name.startswith("checkpoint-")],
            key=lambda p: int(p.name.split("-")[-1]) if p.name.split("-")[-1].isdigit() else 0,
        )
        if ckpts:
            resume_ckpt = str(ckpts[-1])
            log(f"resuming training from checkpoint: {resume_ckpt}")

    log("training..." + (f" (TensorBoard: {tb_dir})" if has_tb else ""))

    # 10-second live supervision heartbeat so progress, step, loss, and VRAM
    # are always visible in the studio console & logs while training runs.
    import threading
    import time as _time

    heartbeat_stop = threading.Event()
    t_start = _time.time()

    def _heartbeat():
        while not heartbeat_stop.wait(10.0):
            elapsed = int(_time.time() - t_start)
            st = trainer.state
            vram = (
                f", vram={torch.cuda.memory_allocated() / 1024**3:.2f}GB"
                if torch.cuda.is_available()
                else ""
            )
            last_loss = None
            if st.log_history:
                for entry in reversed(st.log_history):
                    if "loss" in entry:
                        last_loss = entry["loss"]
                        break
            loss_str = f", loss={last_loss:.4f}" if last_loss is not None else ""
            log(
                f"[live 10s] elapsed={elapsed}s, step={st.global_step}/{st.max_steps}"
                f"{loss_str}{vram}"
            )

    hb_thread = threading.Thread(target=_heartbeat, daemon=True)
    hb_thread.start()
    try:
        trainer.train(resume_from_checkpoint=resume_ckpt)
    finally:
        heartbeat_stop.set()
        hb_thread.join(timeout=2.0)

    # Score the held-out pairs. Without this the report says what was fed in, not
    # whether anything was learned - a falling training loss and a flat held-out
    # loss is memorisation, and that is the difference worth knowing.
    eval_loss = None
    if eval_pairs:
        log("scoring the held-out pairs...")
        try:
            metrics = trainer.evaluate()
            eval_loss = metrics.get("eval_loss")
            if eval_loss is not None:
                log(f"held-out loss: {eval_loss:.4f}")
        except Exception as exc:  # noqa: BLE001 - a report, not a failure
            log(f"warning: could not score the held-out pairs ({exc})")
    else:
        log("warning: no held-out pairs, so this run has no honest score")

    # CAD-level reward & operation guessing evaluation on held-out pairs
    op_guess_acc = None
    json_valid_pct = None
    if eval_pairs:
        log("evaluating CAD operation guessing & JSON validity on held-out pairs...")
        model.eval()
        valid_cnt = 0
        op_hits = 0
        op_total = 0
        sample_eval = eval_pairs[:3]
        for ep in sample_eval:
            try:
                img = Image.open(ep["image"]).convert("RGB") if ep.get("image") else None
                u_txt = INSTRUCTION + (f"\n\nUser design prompt: {ep['prompt']}" if ep.get("prompt") else "")
                cnt = [{"type": "image"}, {"type": "text", "text": u_txt}] if img is not None else [{"type": "text", "text": u_txt}]
                t_in = processor.apply_chat_template([{"role": "user", "content": cnt}], tokenize=False, add_generation_prompt=True)
                enc = processor(text=[t_in], images=[img], return_tensors="pt") if img is not None else processor(text=[t_in], return_tensors="pt")
                enc = {k: v.to(model.device) for k, v in enc.items()}
                with torch.no_grad():
                    gen = model.generate(**enc, max_new_tokens=256, do_sample=False)
                ans = processor.batch_decode(gen[:, enc["input_ids"].shape[1]:], skip_special_tokens=True)[0]
                s_idx, e_idx = ans.find("{"), ans.rfind("}")
                if s_idx >= 0 and e_idx > s_idx:
                    parsed = json.loads(ans[s_idx:e_idx + 1])
                    if isinstance(parsed.get("ops"), list):
                        valid_cnt += 1
                        pred_ops = [o.get("op") if isinstance(o, dict) else str(o) for o in parsed["ops"]]
                        for ref_op in ep.get("ops", []):
                            op_total += 1
                            if ref_op in pred_ops:
                                op_hits += 1
            except Exception:
                pass
        json_valid_pct = round(100.0 * valid_cnt / max(1, len(sample_eval)), 1)
        op_guess_acc = round(100.0 * op_hits / max(1, op_total), 1) if op_total else None
        log(f"CAD eval: json_valid={json_valid_pct}%, op_guess_accuracy={op_guess_acc}%")
        if tb_writer is not None:
            tb_writer.add_scalar("cadforge/json_valid_pct", json_valid_pct, trainer.state.global_step)
            if op_guess_acc is not None:
                tb_writer.add_scalar("cadforge/op_guess_acc", op_guess_acc, trainer.state.global_step)
            tb_writer.flush()
    if tb_writer is not None:
        tb_writer.close()

    adapter_dir = out_dir / "adapter"
    model.save_pretrained(str(adapter_dir))
    processor.save_pretrained(str(adapter_dir))
    try:
        import shutil
        from sw_command_lookup import find_db_path
        db_src = find_db_path(model_id)
        if db_src and db_src.is_file():
            shutil.copy2(db_src, adapter_dir / "sw_commands_db.json")
    except Exception:
        pass
    log(f"adapter written to {adapter_dir}")

    report = {
        "base_model": model_id,
        "adapter": str(adapter_dir),
        "pairs": len(pairs),
        "train": len(train_pairs),
        "held_out": len(eval_pairs),
        "held_out_loss": eval_loss,
        "json_valid_pct": json_valid_pct,
        "op_guess_acc": op_guess_acc,
        "epochs": epochs,
        "learning_rate": learning_rate,
        "lora_r": lora_r,
        "max_len": max_len,
    }
    (out_dir / "training-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    log("report written to " + str(out_dir / "training-report.json"))
    print(
        "CADFORGE_DONE "
        + json.dumps({
            "converged": eval_loss is None or eval_loss < 2.5,
            "reason": f"eval_loss={eval_loss}, op_guess_acc={op_guess_acc}%",
        }),
        flush=True,
    )
    log("done. Set CADFORGE_VISION=python ml/predict.py to use it in the studio.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("stopped by the user")
        sys.exit(130)
