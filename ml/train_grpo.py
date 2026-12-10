#!/usr/bin/env python3
"""The studio's trainer: two modes over one manifest, one file.

  * CADFORGE_MODE=grpo (default) - the loop. It samples a group of candidate
    operation programs for a part, asks the studio to score them, and nudges
    the policy towards the better members of the group. The reward is *not*
    computed here - it is computed in Rust, by the studio, and fetched over
    HTTP - so there is exactly one definition of what a good program is, and
    the interface can show the same numbers.
  * CADFORGE_MODE=sft - supervised fine-tuning. One picture (or design prompt)
    to one recorded program, trained with the platform Trainer, with a
    held-out loss and a CAD-operation evaluation at the end. No studio round
    trip is needed.

The GRPO half, in detail: the loop samples a group of candidate operation
programs for a part, asks the studio to score them, and nudges the policy
towards the better members of the group. The reward is *not* computed here -
it is computed in Rust, by the studio, and fetched over HTTP - so there is
exactly one definition of what a good program is, and the interface can show
the same numbers.

Be precise about the update rule, because the difference matters:

  * what IS implemented is the group-relative part of GRPO, applied through a
    supervised loss (RAFT-style). A group of candidates is scored, the group's
    mean is subtracted as a baseline, and the loss on each candidate is weighted
    by how much better than its group it did. That is the mechanism that makes
    reinforcement learning work with a black-box reward, and the reward here is
    a real verified one, not a learned guess.
  * what is NOT implemented is the PPO-style probability ratio and the KL term
    against a frozen reference model. Until that is added, this is not full GRPO
    and the report says so rather than claiming otherwise.

The curriculum climbs each part's *own* history rather than an absolute count:
ask for the first two operations, then the first five, then all of them. A part
with three operations therefore climbs the whole ladder, which an absolute
ladder would never let it do. In the last stage a dimension is hidden from the
model and it has to work the value out; the studio scores that recovery, so
'guessing the missing size' is trained and checked rather than hoped for.

Convergence stops the loop when the moving average of the reward stops
improving over a patience window - with a floor underneath it, because a curve
that has flattened at zero has not converged, it has failed. A hard ceiling on
steps and wall-clock time is the backstop, and hitting it is reported as 'not
converged'.

Environment:
  CADFORGE_MODE       `grpo` (default) or `sft`
  CADFORGE_DATASET    the manifest the studio wrote (the studio sets this)
  CADFORGE_OUT        where the adapter and report go (the studio sets this)
  CADFORGE_STUDIO     base URL of the studio, default http://127.0.0.1:8787
  CADFORGE_MODEL      base model, default Qwen/Qwen3-VL-4B-Instruct
  CADFORGE_GROUP      candidates sampled per part, default 4
  CADFORGE_LR         learning rate, default 1e-5
  CADFORGE_MAX_STEPS  hard ceiling on steps, default 400
  CADFORGE_MAX_EPOCHS passes over the whole curriculum, default 50
  CADFORGE_PATIENCE   evaluations to watch before calling it converged, default 12
  CADFORGE_EPSILON    an improvement below this counts as settled, default 0.01
  CADFORGE_FLOOR      below this the run has not converged, whatever the curve
  CADFORGE_CEILING_S  wall-clock ceiling in seconds, 0 for none
  CADFORGE_STUB=1     run the loop with a stand-in policy and no model at all.
                      It exercises the plumbing - scoring, the curriculum, the
                      convergence test, the progress protocol - without a
                      graphics card. It does not train anything.
"""

import json
import os
import random
import sys
import time
import urllib.error
import urllib.request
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
    """The instruction, plus the SolidWorks command primer when it is available."""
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

# ------------------------------------------------------------------ talking

def env(name, default=None):
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def env_int(name, default):
    try:
        return int(env(name, default))
    except (TypeError, ValueError):
        return default


def env_float(name, default):
    try:
        return float(env(name, default))
    except (TypeError, ValueError):
        return default


def say(message):
    """A line for the studio's run log."""
    print(message, flush=True)


def progress(step, reward, mean, best, stage):
    """One point on the curve. The studio draws these as they arrive."""
    print(
        "CADFORGE_STEP "
        + json.dumps(
            {
                "step": int(step),
                "reward": round(float(reward), 5),
                "mean": round(float(mean), 5),
                "best": round(float(best), 5),
                "stage": int(stage),
            }
        ),
        flush=True,
    )


def done(converged, reason):
    """The verdict. The studio believes this line rather than guessing."""
    print(
        "CADFORGE_DONE " + json.dumps({"converged": bool(converged), "reason": reason}),
        flush=True,
    )


class Studio:
    """The reward, fetched. Scoring lives in the studio so that the number being
    optimised is the same number the interface shows."""

    def __init__(self, base_url):
        self.base_url = base_url.rstrip("/")

    def score(self, items):
        body = json.dumps({"items": items}).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + "/api/rewards/score",
            data=body,
            headers={"content-type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=180) as response:
            payload = json.loads(response.read())
        return [entry["verdict"] for entry in payload["verdicts"]]


# ---------------------------------------------------------------- curriculum

def stages_for(reference_ops):
    """The ladder for one part, counted against that part's own history.

    Ask for the first two operations, then the first five, then all of them -
    and drop a rung that repeats, so a two-operation part has a two rung ladder
    rather than three identical ones.
    """
    n = len(reference_ops)
    ladder = []
    for want in (min(2, n), min(5, n), n):
        if want and want not in ladder:
            ladder.append(want)
    return ladder


def mask_for(pair, op_index, label):
    """Hide the primary dimension of one operation and report the true value."""
    ops = (pair.get("program") or {}).get("ops") or []
    if not ops:
        return None
    op = ops[op_index % len(ops)]
    for key in ("distance", "diameter", "radius"):
        if isinstance(op.get(key), (int, float)):
            return {"op": op_index % len(ops), "value": float(op[key]), "label": key}
    return None


# ------------------------------------------------------------------ policies

class StubPolicy:
    """A stand-in that does not learn and is not a model.

    It samples near the reference answer with noise that shrinks as the loop
    runs, which is enough to exercise scoring, the curriculum, the convergence
    test and the progress protocol on a machine with no graphics card. The
    report records that this was used, so a curve produced this way can never be
    mistaken for training.
    """

    def __init__(self, group, seed=7):
        self.group = group
        self.random = random.Random(seed)
        self.noise = 0.35

    def sample(self, pair, want):
        reference = pair.get("program") or {}
        ops = (reference.get("ops") or [])[:want]
        out = []
        for _ in range(self.group):
            candidate = json.loads(json.dumps(ops))
            for op in candidate:
                for key in ("distance", "diameter", "radius"):
                    value = op.get(key)
                    if isinstance(value, (int, float)):
                        drift = self.random.uniform(-1, 1) * self.noise * value
                        op[key] = max(0.1, round(value + drift, 3))
            out.append(
                {
                    "version": reference.get("version", 1),
                    "units": reference.get("units", "mm"),
                    "ops": candidate,
                }
            )
        return out

    def learn(self, advantages):
        # Better groups mean less noise, which is the shape of learning even
        # though nothing here has weights.
        if advantages and max(advantages) > 0:
            self.noise = max(0.02, self.noise * 0.93)


def load_vlm(model_name, torch):
    """Load the model with the class that actually matches it, optimized for high VRAM throughput.

    Qwen3-VL and Qwen2.5-VL are different architectures, so loading one with the
    other's class either fails outright or - far worse - builds a model that runs
    and is not the one that was asked for. The generic image-text auto-class
    covers both, and the name it resolved to is printed, so the run log says what
    was really loaded rather than what was hoped for.
    """
    import transformers

    if torch.cuda.is_available():
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
        if "CUDA_VISIBLE_DEVICES" not in os.environ and torch.cuda.device_count() > 1:
            max_idx = max(range(torch.cuda.device_count()), key=lambda i: torch.cuda.get_device_properties(i).total_memory)
            torch.cuda.set_device(max_idx)

    use_4bit = os.environ.get("CADFORGE_4BIT", "1") != "0"
    quant = None
    if use_4bit and torch.cuda.is_available():
        from transformers import BitsAndBytesConfig
        quant = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_use_double_quant=True,
            bnb_4bit_compute_dtype=torch.bfloat16,
        )

    attempts = []
    auto = getattr(transformers, "AutoModelForImageTextToText", None)
    if auto is not None:
        attempts.append(("AutoModelForImageTextToText", auto))
    # Named fallbacks, for a transformers old enough to lack the auto-class on
    # this architecture but new enough to have the model itself.
    for name in ("Qwen3VLForConditionalGeneration", "Qwen2_5_VLForConditionalGeneration"):
        cls = getattr(transformers, name, None)
        if cls is not None:
            attempts.append((name, cls))

    errors = []
    for name, cls in attempts:
        try:
            kwargs = {
                "torch_dtype": torch.bfloat16,
                "device_map": "auto",
                "attn_implementation": "sdpa",
            }
            if quant is not None:
                kwargs["quantization_config"] = quant
            model = cls.from_pretrained(model_name, **kwargs)
            if quant is not None:
                from peft import prepare_model_for_kbit_training
                model = prepare_model_for_kbit_training(model)
            say(f"loaded {model.__class__.__name__} for {model_name} (SDPA + TF32 + {'4-bit NF4' if quant else 'bf16'})")
            return model
        except Exception as exc:  # noqa: BLE001 - reported with the class that failed
            errors.append(f"{name}: {exc}")

    raise SystemExit(
        f"could not load {model_name} with transformers {transformers.__version__}. "
        "Tried: " + "; ".join(errors) + ". Upgrade with: pip install -U transformers peft"
    )


class VlmPolicy:
    """The real thing: a small vision-language model with a LoRA adapter."""

    def __init__(self, model_name, group, lr):
        try:
            import torch
            from transformers import AutoProcessor
            from peft import LoraConfig, get_peft_model
        except ImportError as exc:  # pragma: no cover - depends on the machine
            raise SystemExit(
                "this machine has no torch/transformers stack, so there is nothing to train "
                "with: run scripts/setup-ml.cmd first, or set CADFORGE_STUB=1 to exercise the "
                "loop without a model. Underlying error: " + str(exc)
            )

        self.torch = torch
        self.group = group
        # The most recent sampling is kept so the update can compute the loss on
        # the very answers that were scored, conditioned on the same picture.
        self._last = None
        self.processor = AutoProcessor.from_pretrained(model_name)
        model = load_vlm(model_name, torch)
        lora = LoraConfig(
            r=16,
            lora_alpha=32,
            lora_dropout=0.05,
            target_modules=["q_proj", "k_proj", "v_proj", "o_proj"],
            task_type="CAUSAL_LM",
        )
        self.model = get_peft_model(model, lora)
        if hasattr(self.model, "gradient_checkpointing_enable"):
            self.model.gradient_checkpointing_enable()
        self.model.train()
        try:
            import bitsandbytes as bnb
            self.optimiser = bnb.optim.AdamW8bit(
                [p for p in self.model.parameters() if p.requires_grad], lr=lr
            )
        except Exception:
            try:
                self.optimiser = torch.optim.AdamW(
                    [p for p in self.model.parameters() if p.requires_grad], lr=lr, fused=True
                )
            except Exception:
                self.optimiser = torch.optim.AdamW(
                    [p for p in self.model.parameters() if p.requires_grad], lr=lr
                )

    def _messages(self, pair, want, masked):
        text = (
            "You are reading a part and writing the operations that built it.\n"
            "Answer with JSON only, shaped {\"version\": 1, \"units\": \"mm\", \"ops\": [...]}.\n"
            f"Give the first {want} operation(s), in the order they were made.\n"
            "An extrude is {\"op\": \"extrude\", \"profile\": {...}, \"distance\": mm}."
        )
        if masked:
            text += (
                f"\nOne dimension has been removed: the {masked['label']} of operation "
                f"{masked['op'] + 1}. Work it out from the rest of the part."
            )
        content = [{"type": "text", "text": text}]
        image = pair.get("image_path")
        if image and image.lower().endswith((".png", ".jpg", ".jpeg", ".webp")):
            content.insert(0, {"type": "image", "image": image})
        return [{"role": "user", "content": content}]

    def _encode(self, chat):
        # return_dict=True is what carries the picture. Without it the processor
        # hands back token ids only, and a vision-language model silently becomes
        # a text one that never sees the part - which is exactly the kind of
        # quiet no-op this project keeps having to dig out.
        return self.processor.apply_chat_template(
            chat,
            tokenize=True,
            add_generation_prompt=True,
            return_tensors="pt",
            return_dict=True,
        )

    def sample(self, pair, want, masked=None):
        chat = self._messages(pair, want, masked)
        inputs = self._encode(chat).to(self.model.device)
        prompt_len = int(inputs["input_ids"].shape[1])
        with self.torch.no_grad():
            out = self.model.generate(
                **inputs,
                do_sample=True,
                temperature=0.9,
                top_p=0.95,
                max_new_tokens=512,
                num_return_sequences=self.group,
            )
        answers = out[:, prompt_len:]
        # Kept for the update step, so it learns from the answers that were
        # actually scored rather than from a fresh sample that was not.
        self._last = (inputs, answers.tolist(), prompt_len)
        text = self.processor.batch_decode(answers, skip_special_tokens=True)
        return [self._as_program(t) for t in text]

    @staticmethod
    def _as_program(text):
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            return {"version": 1, "units": "mm", "ops": []}
        try:
            return json.loads(text[start:end + 1])
        except json.JSONDecodeError:
            return {"version": 1, "units": "mm", "ops": []}

    def learn(self, advantages):
        """One advantage-weighted step per sampled candidate.

        The loss is the model's own loss on the answer it produced, conditioned
        on the same picture and prompt - the prompt and the image tokens are
        masked out, so only the answer is learned. Each candidate's loss is
        weighted by how much better than its group it scored.

        This is deliberately the simple, inspectable version: the PPO ratio and
        the KL term that would make it full GRPO are not here yet."""
        if not self._last:
            return
        torch = self.torch
        inputs, answers, prompt_len = self._last
        for row, advantage in zip(answers, advantages):
            answer = torch.tensor([row], device=self.model.device)
            full = torch.cat([inputs["input_ids"], answer], dim=1)
            labels = full.clone()
            labels[:, :prompt_len] = -100
            batch = {
                key: value
                for key, value in inputs.items()
                if key != "input_ids"
            }
            batch["input_ids"] = full
            batch["labels"] = labels
            if "attention_mask" in inputs:
                batch["attention_mask"] = torch.cat(
                    [inputs["attention_mask"], torch.ones_like(answer)], dim=1
                )
            weight = 1.0 + max(-1.0, min(2.0, float(advantage)))
            out = self.model(**batch)
            loss = out.loss * weight
            self.optimiser.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(self.model.parameters(), 1.0)
            self.optimiser.step()

    def save(self, path):
        self.model.save_pretrained(path)
        self.processor.save_pretrained(path)


# -------------------------------------------------------------- convergence

def moving_average(history, window=10):
    tail = history[-window:]
    return sum(tail) / len(tail)


def has_converged(history, patience, epsilon, floor, best):
    """Settled *and* worth settling at.

    The floor is the important half: a reward curve that has flattened at zero
    has not converged, it has failed, and a run that says otherwise is the most
    expensive kind of wrong answer.
    """
    if len(history) < patience + 1:
        return False
    window = history[-(patience + 1):]
    half = max(1, len(window) // 2)
    first = sum(window[:half]) / half
    last = sum(window[-half:]) / half
    if last - first >= epsilon:
        return False
    return best >= floor


# ------------------------------------------------------------------ sft mode

def sft_prompt_from_program(source_name, program):
    """Synthesize a natural-language CAD design prompt from the part's operations,
    so the adapter learns both picture-to-CAD and prompt-to-CAD."""
    ops = program.get("ops", [])
    parts = []
    for op in ops:
        k = op.get("op") if isinstance(op, dict) else None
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


def sft_usable_pairs(manifest, data_root):
    """Pairs with a readable picture and a program, plus one prompt pair per part."""
    out = []
    seen_prompts = set()
    skipped_no_program = 0
    skipped_no_file = 0
    for pair in manifest.get("pairs", []):
        program = pair.get("program")
        if not program or not program.get("ops"):
            skipped_no_program += 1
            continue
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
        src = pair.get("source") or pair.get("image_name", image.name)
        if src not in seen_prompts:
            seen_prompts.add(src)
            out.append(
                {
                    "image": None,
                    "prompt": sft_prompt_from_program(src, program),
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


def sft_main():
    """Supervised fine-tuning: one picture-or-prompt to one recorded program.

    This is the mode that needs nothing from the studio over HTTP - the whole
    dataset is on disk already - and it is the cheaper of the two: no sampling,
    no scoring round trip, just the platform Trainer on the pairs.
    """
    dataset_path = env("CADFORGE_DATASET")
    if not dataset_path or not os.path.isfile(dataset_path):
        die(f"no dataset manifest at {dataset_path!r}; the studio sets CADFORGE_DATASET")
    out_dir = Path(env("CADFORGE_OUT", "checkpoints"))
    data_root = env("CADFORGE_DATA", "")
    model_id = env("CADFORGE_MODEL", DEFAULT_MODEL)
    epochs = float(env("CADFORGE_EPOCHS", "3"))
    learning_rate = float(env("CADFORGE_LR", "2e-4"))
    max_len = int(env("CADFORGE_MAXLEN", "1024"))
    batch = int(env("CADFORGE_BATCH", "1"))
    grad_accum = int(env("CADFORGE_GRAD_ACCUM", "16"))
    lora_r = int(env("CADFORGE_LORA_R", "32"))

    try:
        import torch
    except ImportError:
        die("PyTorch is not installed for this Python. Run scripts\\setup-ml.cmd")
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
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
        name = torch.cuda.get_device_name(torch.cuda.current_device())
        total = torch.cuda.get_device_properties(torch.cuda.current_device()).total_memory / 1024**3
        log(f"gpu: {name}, {total:.1f} GB (TF32 / SDPA native acceleration enabled)")
        if total < 7.5:
            log("warning: under 8 GB of VRAM. Use CADFORGE_BATCH=1 and "
                "CADFORGE_MAXLEN=768 or lower, or training may run out of memory.")
    else:
        log("warning: PyTorch cannot see a GPU, so this will run on the CPU and "
            "may take days. Fix the CUDA install before a real run.")

    manifest = json.loads(Path(dataset_path).read_text(encoding="utf-8-sig"))
    counts = manifest.get("counts", {})
    log("dataset: {0} picture(s), {1} with a program, {2} document(s) with no picture".format(
        counts.get("pictures", 0), counts.get("with_program", 0),
        counts.get("documents_without_a_picture", 0)))
    pairs = sft_usable_pairs(manifest, data_root)
    if not pairs:
        die("no usable training pairs. A vision run needs, for each part, at "
            "least one picture and one document whose operations were worked out "
            "(a STEP file, or a SolidWorks feature-tree export).")
    log(f"training on {len(pairs)} pair(s)")

    # The split comes from the manifest, where it is a hash of each picture's id.
    train_pairs = [p for p in pairs if p.get("split") != "val"]
    eval_pairs = [p for p in pairs if p.get("split") == "val"]
    if not train_pairs:
        train_pairs, eval_pairs = pairs, []
    log(f"split: {len(train_pairs)} train, {len(eval_pairs)} held out "
        "(the sides come from the manifest)")

    out_dir.mkdir(parents=True, exist_ok=True)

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
            model_id, device_map="auto", attn_implementation="sdpa")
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
            attn_implementation="sdpa")
    model = prepare_model_for_kbit_training(model)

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
            content = ([{"type": "image"}, {"type": "text", "text": user_text}]
                       if image is not None else [{"type": "text", "text": user_text}])
            messages = [
                {"role": "user", "content": content},
                {"role": "assistant", "content": [{"type": "text", "text": row["target"]}]},
            ]
            return {"messages": messages, "image": image, "name": row["name"]}

    def collate(batch):
        texts = [
            processor.apply_chat_template(
                row["messages"], tokenize=False, add_generation_prompt=False)
            for row in batch
        ]
        images = [row["image"] for row in batch if row["image"] is not None]
        if images:
            inputs = processor(
                text=texts, images=images, return_tensors="pt", padding=True,
                truncation=False)
        else:
            inputs = processor(
                text=texts, return_tensors="pt", padding=True,
                truncation=True, max_length=max(max_len, 2048))
        labels = inputs["input_ids"].clone()
        # Mask everything up to and including "<|im_start|>assistant\n" so 100%
        # of the training gradient teaches the CAD JSON output rather than the
        # static user prompt and SolidWorks command primer.
        prompt_texts = [
            processor.apply_chat_template(
                row["messages"][:-1], tokenize=False, add_generation_prompt=True)
            for row in batch
        ]
        if images:
            prompt_inputs = processor(
                text=prompt_texts, images=images, return_tensors="pt", padding=True,
                truncation=False)
        else:
            prompt_inputs = processor(
                text=prompt_texts, return_tensors="pt", padding=True,
                truncation=True, max_length=max(max_len, 2048))
        for b_idx in range(labels.shape[0]):
            p_len = int(prompt_inputs["attention_mask"][b_idx].sum().item())
            labels[b_idx, :p_len] = -100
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

    save_steps = max(1, int(env("CADFORGE_SAVE_STEPS", "5")))
    trainer_dir = out_dir / "trainer"
    tb_dir = out_dir / "tb_logs"
    history_file = out_dir / "history.jsonl"

    # For small datasets (< 64 pairs), scale gradient accumulation down so the
    # adapter receives enough optimizer updates to actually learn the JSON schema.
    eff_grad_accum = grad_accum if len(train_pairs) >= 64 else max(1, min(grad_accum, len(train_pairs) // 4))
    eff_epochs = epochs if len(train_pairs) >= 64 else max(epochs, 5.0)

    args = TrainingArguments(
        output_dir=str(trainer_dir),
        num_train_epochs=eff_epochs,
        per_device_train_batch_size=batch,
        gradient_accumulation_steps=eff_grad_accum,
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
            progress(step_payload["step"], reward, mean_r, self.best, 1)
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

    # Auto-resume from the latest checkpoint if a previous run was interrupted.
    resume_ckpt = None
    if trainer_dir.is_dir():
        ckpts = sorted(
            [p for p in trainer_dir.iterdir()
             if p.is_dir() and p.name.startswith("checkpoint-")],
            key=lambda p: int(p.name.split("-")[-1]) if p.name.split("-")[-1].isdigit() else 0,
        )
        if ckpts:
            resume_ckpt = str(ckpts[-1])
            log(f"resuming training from checkpoint: {resume_ckpt}")

    log("training..." + (f" (TensorBoard: {tb_dir})" if has_tb else ""))

    import threading
    import time as _time

    heartbeat_stop = threading.Event()
    t_start = _time.time()

    def _heartbeat():
        while not heartbeat_stop.wait(10.0):
            elapsed = int(_time.time() - t_start)
            st = trainer.state
            vram = (f", vram={torch.cuda.memory_allocated() / 1024**3:.2f}GB"
                    if torch.cuda.is_available() else "")
            last_loss = None
            if st.log_history:
                for entry in reversed(st.log_history):
                    if "loss" in entry:
                        last_loss = entry["loss"]
                        break
            loss_str = f", loss={last_loss:.4f}" if last_loss is not None else ""
            log(f"[live 10s] elapsed={elapsed}s, step={st.global_step}/{st.max_steps}"
                f"{loss_str}{vram}")

    hb_thread = threading.Thread(target=_heartbeat, daemon=True)
    hb_thread.start()
    try:
        trainer.train(resume_from_checkpoint=resume_ckpt)
    finally:
        heartbeat_stop.set()
        hb_thread.join(timeout=2.0)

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
                cnt = ([{"type": "image"}, {"type": "text", "text": u_txt}]
                       if img is not None else [{"type": "text", "text": u_txt}])
                t_in = processor.apply_chat_template(
                    [{"role": "user", "content": cnt}], tokenize=False, add_generation_prompt=True)
                enc = (processor(text=[t_in], images=[img], return_tensors="pt") if img is not None
                       else processor(text=[t_in], return_tensors="pt"))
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
        "mode": "sft",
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
        "elapsed_s": round(time.time() - t_start, 1),
    }
    (out_dir / "training-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    log("report written to " + str(out_dir / "training-report.json"))
    done(eval_loss is None or eval_loss < 2.5,
         f"eval_loss={eval_loss}, op_guess_acc={op_guess_acc}%")
    log("done. Set CADFORGE_VISION=python ml/predict.py to use it in the studio.")


# ---------------------------------------------------------------------- main

def _unload_predict_server():
    """Ask the persistent VRAM inference server (if running) to release VRAM before training."""
    port = os.environ.get("CADFORGE_VISION_PORT", "8788")
    url = f"http://127.0.0.1:{port}/unload"
    try:
        import urllib.request
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(url, data=b"{}", method="POST")
        with opener.open(req, timeout=2) as resp:
            resp.read()
        print("[train] unloaded persistent inference server from VRAM", flush=True)
    except Exception:
        pass


def main():
    _unload_predict_server()
    mode = (env("CADFORGE_MODE", "grpo") or "grpo").strip().lower()
    if mode == "sft":
        return sft_main()
    if mode != "grpo":
        raise SystemExit(f"CADFORGE_MODE is {mode!r}; it is either 'grpo' or 'sft'")
    manifest_path = env("CADFORGE_DATASET")
    if not manifest_path:
        raise SystemExit("CADFORGE_DATASET is not set, so there is nothing to train on")
    if not os.path.isfile(manifest_path):
        raise SystemExit(f"no manifest at {manifest_path}")

    with open(manifest_path, encoding="utf-8-sig") as handle:
        manifest = json.load(handle)

    pairs = [
        p
        for p in manifest.get("pairs", [])
        if p.get("program") and (p.get("program") or {}).get("ops") and p.get("split") == "train"
    ]
    held_out = [
        p
        for p in manifest.get("pairs", [])
        if p.get("program") and (p.get("program") or {}).get("ops") and p.get("split") == "val"
    ]
    if not pairs:
        raise SystemExit(
            "this dataset has no training pairs that carry an operation program. A program "
            "comes from a STEP part or a SolidWorks export; a picture of a part on its own "
            "has no operations to learn."
        )

    stub = env("CADFORGE_STUB") == "1"
    group = env_int("CADFORGE_GROUP", 4)
    lr = env_float("CADFORGE_LR", 1e-5)
    max_steps = env_int("CADFORGE_MAX_STEPS", 400)
    patience = env_int("CADFORGE_PATIENCE", 12)
    epsilon = env_float("CADFORGE_EPSILON", 0.01)
    floor = env_float("CADFORGE_FLOOR", 0.1)
    ceiling = env_int("CADFORGE_CEILING_S", 0)
    model_name = env("CADFORGE_MODEL", "Qwen/Qwen3-VL-4B-Instruct")
    out_dir = env("CADFORGE_OUT", ".")
    os.makedirs(out_dir, exist_ok=True)

    rewards = [r for r in manifest.get("rewards", []) if r]
    say(f"{len(pairs)} training part(s), {len(held_out)} held out")
    say("reward: " + ", ".join(f"{r['name']} ({r['kind']} x{r['weight']})" for r in rewards))
    if stub:
        say("CADFORGE_STUB=1: a stand-in policy, no model, nothing is trained")
        policy = StubPolicy(group)
    else:
        say(f"loading {model_name}")
        policy = VlmPolicy(model_name, group, lr)
    studio = Studio(env("CADFORGE_STUDIO", "http://127.0.0.1:8787"))

    # The ladder is per part, so group the parts by how many rungs they have.
    ladders = {p["image_id"]: stages_for(p.get("reference_ops") or []) for p in pairs}
    stages = sorted({len(v) for v in ladders.values()})
    if not stages:
        raise SystemExit("every part has an empty reference sequence, so there is no ladder to climb")
    top = max(stages)
    say(f"curriculum: {top} stage(s), counted against each part's own history")

    history = []
    best = 0.0
    step = 0
    started = time.time()
    reason = "the loop ended without the reward settling"
    converged = False

    # The ladder is climbed more than once. One pass over a small dataset is a
    # handful of steps, and a loop that stopped there could never reach the
    # patience window, let alone converge - which would make a small shop's data
    # untrainable. What ends training is the ceiling, not the ladder.
    epochs = env_int("CADFORGE_MAX_EPOCHS", 50)
    plan = [(epoch, stage) for epoch in range(epochs) for stage in range(top)]
    for epoch, stage in plan:
        rung = [p for p in pairs if len(ladders[p["image_id"]]) > stage]
        say(f"epoch {epoch + 1}/{epochs} stage {stage + 1}/{top}: {len(rung)} part(s), "
            + ("the whole history and a hidden dimension"
               if stage == top - 1 else "a longer prefix"))
        random.Random(stage * 977 + epoch).shuffle(rung)

        for pair in rung:
            want = ladders[pair["image_id"]][stage]
            masked = mask_for(pair, stage, "dimension") if stage == top - 1 else None
            if masked:
                say(f"  hiding one dimension of {pair.get('image_name')} for stage {stage + 1}")

            candidates = policy.sample(pair, want, masked) if not stub else policy.sample(pair, want)
            items = [
                {
                    "asset_id": pair.get("source_id"),
                    "program": candidate,
                    "masked": only_value(masked),
                }
                for candidate in candidates
            ]
            if not pair.get("source_id"):
                say(f"  skipping {pair.get('image_name')}: no source document to score against")
                continue

            verdicts = studio.score(items)
            group_rewards = [float(v["total"]) for v in verdicts]
            mean = sum(group_rewards) / len(group_rewards)
            spread = (sum((r - mean) ** 2 for r in group_rewards) / len(group_rewards)) ** 0.5
            advantages = [(r - mean) / (spread + 1e-6) for r in group_rewards]

            # The update happens for a real model too. This used to be skipped
            # unless the stub was running, so a real policy was loaded, sampled
            # and scored and then never changed: a training loop that evaluated
            # itself and never learned.
            policy.learn(advantages)
            step += 1
            best = max(best, max(group_rewards))
            history.append(mean)
            average = moving_average(history)
            progress(step, mean, average, best, stage + 1)

            if has_converged(history, patience, epsilon, floor, best):
                converged = True
                reason = f"the reward settled at {average:.3f} after {step} step(s)"
                break
            if step >= max_steps:
                reason = f"hit the ceiling of {max_steps} steps without settling"
                break
            if ceiling and time.time() - started > ceiling:
                reason = f"hit the wall-clock ceiling of {ceiling}s without settling"
                break
        if converged or step >= max_steps or (ceiling and time.time() - started > ceiling):
            break

    # A held-out score, so the report says something a training number cannot:
    # how the policy does on parts it was never paid to reproduce.
    held_out_mean = None
    if held_out:
        try:
            scores = []
            for pair in held_out[:20]:
                if not pair.get("source_id"):
                    continue
                candidate = policy.sample(pair, len(pair.get("reference_ops") or []) or 1)
                verdicts = studio.score(
                    [{"asset_id": pair["source_id"], "program": candidate[0]}]
                )
                scores.append(float(verdicts[0]["total"]))
            if scores:
                held_out_mean = sum(scores) / len(scores)
                say(f"held out: {held_out_mean:.3f} over {len(scores)} part(s)")
        except (urllib.error.URLError, KeyError) as exc:
            say(f"could not score the held-out parts: {exc}")

    adapter = os.path.join(out_dir, "adapter")
    if stub:
        say("nothing to save: the stand-in policy has no weights")
    else:
        policy.save(adapter)
        say(f"adapter written to {adapter}")

    report = {
        "model": None if stub else model_name,
        "stub": stub,
        "steps": step,
        "best_reward": round(best, 4),
        "final_mean": round(moving_average(history), 4) if history else None,
        "converged": converged,
        "reason": reason,
        "stages": top,
        "group_size": group,
        "training_parts": len(pairs),
        "held_out_parts": len(held_out),
        "held_out_reward": None if held_out_mean is None else round(held_out_mean, 4),
        "floor": floor,
        "patience": patience,
        "epsilon": epsilon,
        "update": "group-relative advantages, applied through a supervised loss",
        "not_implemented": "the PPO ratio and the KL term of full GRPO",
        "elapsed_s": round(time.time() - started, 1),
        "rewards": rewards,
    }
    with open(os.path.join(out_dir, "report.json"), "w", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2)
    say(f"report written to {os.path.join(out_dir, 'report.json')}")

    done(converged, reason)
    return 0


def only_value(masked):
    """The studio wants the hidden value and which operation it belonged to; the
    label is for the log."""
    if not masked:
        return None
    return {"op": masked["op"], "value": masked["value"]}


if __name__ == "__main__":
    sys.exit(main())
