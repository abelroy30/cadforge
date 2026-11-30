#!/usr/bin/env python3
"""Answer the studio's picture-to-steps question with a trained model.

The studio runs this when CADFORGE_VISION names it, and falls back to its own
geometric baseline if it fails, so failing loudly is the right behaviour.

It is handed the picture on disk, as raw pixels:

    CADFORGE_IMAGE    path to width x height raw RGBA bytes
    CADFORGE_WIDTH    pixels across
    CADFORGE_HEIGHT   pixels down
    CADFORGE_ADAPTER  the LoRA adapter to load (optional)
    CADFORGE_MODEL    base model id (optional)

and must print, as its last line, a JSON object shaped like the studio's own
inference:

    {"source": str, "width": int, "height": int,
     "steps": [{"op": str, "detail": str}],
     "program": {"version": 1, "units": "mm", "ops": [...]},
     "confidence": float, "notes": [str]}

Anything else on stdout is shown in the studio's log, so progress prints are
fine - the studio takes the last JSON object it finds.
"""

import json
import os
import sys

INSTRUCTION_BASE = (
    "You are shown one or more views of a mechanical part. "
    "Write the CAD operations that build it, as a single JSON object with keys "
    "version, units and ops. Reply with the JSON only."
)


def get_instruction(model_dir=None):
    try:
        from sw_command_lookup import build_primer
        primer = build_primer(model_dir)
        if primer:
            return INSTRUCTION_BASE + "\n\n" + primer
    except Exception:
        pass
    return INSTRUCTION_BASE


INSTRUCTION = get_instruction()


def log(message):
    print(message, flush=True)


def fail(message):
    """A non-zero exit is what tells the studio to use its own baseline."""
    log("error: " + message)
    sys.exit(1)


def describe(program):
    """The same prose shape the studio's build-history view uses."""
    steps = []
    for op in program.get("ops", []):
        if isinstance(op, str):
            steps.append({"op": op, "detail": ""})
            continue
        if not isinstance(op, dict):
            continue
        kind = op.get("op", "op")
        if kind == "extrude":
            shape = op.get("profile", {}).get("shape", "profile")
            steps.append(
                {
                    "op": "Extrude",
                    "detail": f"{shape} profile, distance {op.get('distance')} mm",
                }
            )
        elif kind == "hole":
            steps.append(
                {
                    "op": "Hole",
                    "detail": f"d {op.get('diameter')} mm, through all",
                }
            )
        elif kind == "hole_pattern":
            steps.append(
                {
                    "op": "HolePattern",
                    "detail": (
                        f"d {op.get('diameter')} mm, through all, "
                        f"{len(op.get('positions', []))} positions"
                    ),
                }
            )
        elif kind == "fillet":
            steps.append(
                {"op": "Fillet", "detail": f"radius {op.get('radius')} mm"}
            )
        else:
            steps.append({"op": kind, "detail": ""})
    return steps


def parse_program(text):
    """Pull the JSON object out of whatever the model wrapped it in."""
    # Strip markdown code blocks if present
    cleaned = text.strip()
    if cleaned.startswith("```"):
        first_newline = cleaned.find("\n")
        if first_newline > 0:
            cleaned = cleaned[first_newline + 1 :]
        if cleaned.endswith("```"):
            cleaned = cleaned[:-3].strip()

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0:
        fail("the model did not return a JSON object: " + text.strip()[:400])
    
    # If cut off before closing brace, attempt to close open braces
    candidate_json = cleaned[start : end + 1] if end > start else cleaned[start:]
    if candidate_json.count("{") > candidate_json.count("}"):
        candidate_json += "}" * (candidate_json.count("{") - candidate_json.count("}"))
    if candidate_json.count("[") > candidate_json.count("]"):
        candidate_json += "]" * (candidate_json.count("[") - candidate_json.count("]"))

    try:
        program = json.loads(candidate_json)
    except json.JSONDecodeError as exc:
        fail(f"the model's JSON did not parse ({exc})")
    if not program.get("ops"):
        fail("the model returned a program with no operations")
    program.setdefault("version", 1)
    program.setdefault("units", "mm")
    return program


def main():
    image_path = os.environ.get("CADFORGE_IMAGE")
    width = int(os.environ.get("CADFORGE_WIDTH", "0"))
    height = int(os.environ.get("CADFORGE_HEIGHT", "0"))
    user_prompt = os.environ.get("CADFORGE_PROMPT", "").strip()
    if not user_prompt and (not image_path or not width or not height):
        fail("Provide either CADFORGE_IMAGE (+ WIDTH/HEIGHT) or CADFORGE_PROMPT")

    adapter = os.environ.get("CADFORGE_ADAPTER") or str(
        __import__("pathlib").Path("data") / "runs" / "adapter"
    )
    default_4bit = os.path.join("models", "qwen3-vl-4b-bnb4bit")
    model_id = os.environ.get("CADFORGE_MODEL", default_4bit if os.path.isdir(default_4bit) else "Qwen/Qwen3-VL-4B-Instruct")
    if not os.path.isdir(model_id):
        # If CadForge passed an internal UUID, map to local pre-quantized 4-bit model if present
        if len(model_id.split("-")) == 5 or "/" not in model_id:
            model_id = default_4bit if os.path.isdir(default_4bit) else "Qwen/Qwen3-VL-4B-Instruct"
        for candidate in [
            default_4bit,
            os.path.join("..", "models", "qwen3-vl-4b-bnb4bit"),
            os.path.join("models", "qwen3-vl-4b"),
            os.path.join("..", "models", "qwen3-vl-4b"),
            r"D:\AI models\qwen3-vl-4b",
        ]:
            if os.path.isdir(candidate) and (
                os.path.isfile(os.path.join(candidate, "model.safetensors")) or
                os.path.isfile(os.path.join(candidate, "model-00001-of-00002.safetensors"))
            ):
                model_id = candidate
                break

    try:
        import torch
        from PIL import Image
        from transformers import AutoProcessor, AutoModelForImageTextToText
    except ImportError as exc:
        fail(f"the model stack is not installed ({exc})")

    image = None
    if image_path:
        if not os.path.isfile(image_path):
            fail("the picture the studio staged is missing")
        # Decode image: support raw RGBA bytes as well as encoded files (PNG/JPEG/WebP)
        raw = open(image_path, "rb").read()
        try:
            image = Image.open(image_path).convert("RGBA")
            width, height = image.size
        except Exception:
            if len(raw) >= width * height * 4:
                image = Image.frombytes("RGBA", (width, height), raw[: width * height * 4])
            else:
                fail("the staged picture is shorter than its stated size")

    prequantized = False
    cfg_path = os.path.join(model_id, "config.json")
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as cf:
                prequantized = "quantization_config" in json.load(cf)
        except Exception:
            pass

    from transformers import BitsAndBytesConfig
    quant = None
    if not prequantized and torch.cuda.is_available():
        quant = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_use_double_quant=True,
            bnb_4bit_compute_dtype=torch.bfloat16,
        )

    if os.path.isdir(adapter):
        log(f"loading adapter {adapter}")
        from peft import PeftModel

        processor = AutoProcessor.from_pretrained(adapter)
        kwargs = {"device_map": "auto", "attn_implementation": "sdpa"}
        if quant is not None:
            kwargs["quantization_config"] = quant
        else:
            kwargs["torch_dtype"] = torch.bfloat16
        base = AutoModelForImageTextToText.from_pretrained(model_id, **kwargs)
        model = PeftModel.from_pretrained(base, adapter)
        source = f"{adapter}"
    else:
        log(f"no adapter at {adapter}; using the base model")
        processor = AutoProcessor.from_pretrained(model_id)
        kwargs = {"device_map": "auto", "attn_implementation": "sdpa"}
        if quant is not None:
            kwargs["quantization_config"] = quant
        else:
            kwargs["torch_dtype"] = torch.bfloat16
        model = AutoModelForImageTextToText.from_pretrained(model_id, **kwargs)
        source = model_id
    model.eval()

    if torch.cuda.is_available():
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
        if "CUDA_VISIBLE_DEVICES" not in os.environ and torch.cuda.device_count() > 1:
            max_idx = max(range(torch.cuda.device_count()), key=lambda i: torch.cuda.get_device_properties(i).total_memory)
            torch.cuda.set_device(max_idx)

    prompt_text = INSTRUCTION
    if user_prompt:
        prompt_text += "\n\nUser design prompt: " + user_prompt

    content = [{"type": "image"}, {"type": "text", "text": prompt_text}] if image is not None else [{"type": "text", "text": prompt_text}]
    messages = [{"role": "user", "content": content}]
    text = processor.apply_chat_template(
        messages, tokenize=False, add_generation_prompt=True
    )
    if image is not None:
        inputs = processor(text=[text], images=[image], return_tensors="pt")
    else:
        inputs = processor(text=[text], return_tensors="pt")
    inputs = {k: v.to(model.device) for k, v in inputs.items()}

    log("generating...")
    with torch.no_grad():
        out = model.generate(**inputs, max_new_tokens=768, do_sample=False)
    answer = processor.batch_decode(
        out[:, inputs["input_ids"].shape[1] :], skip_special_tokens=True
    )[0]

    program = parse_program(answer)
    ops = program.get("ops") if isinstance(program, dict) else []
    # Not a calibrated probability, and it does not pretend to be one. What it
    # reflects is how well the answer held together: a program that parsed into
    # real operations is worth more than one that had to be salvaged into an
    # empty one. The studio shows it beside the baseline's own number.
    confidence = 0.6 if ops else 0.1
    result = {
        "source": "model: " + source,
        "width": width,
        "height": height,
        "steps": describe(program),
        "program": program,
        "confidence": confidence,
        "notes": [
            "Produced by the trained model, from the picture alone. "
            "Compare it with the studio's geometric baseline to see what "
            "training actually bought.",
        ],
    }
    # The studio reads the last JSON object, so this must be the final line.
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
