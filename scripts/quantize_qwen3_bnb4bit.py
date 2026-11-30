#!/usr/bin/env python3
"""Convert Qwen/Qwen3-VL-4B-Instruct into a local pre-quantized 4-bit (NF4) model.

Saving the 4-bit quantized weights once to `models/qwen3-vl-4b-bnb4bit` cuts
disk usage from ~8.9 GB down to ~3 GB and eliminates on-the-fly quantization
overhead every time you start training or testing.
"""

import os
import shutil
from pathlib import Path
import torch
from transformers import AutoProcessor, AutoModelForImageTextToText, BitsAndBytesConfig

SRC_MODEL = os.environ.get("CADFORGE_SRC_MODEL", "Qwen/Qwen3-VL-4B-Instruct")
OUT_DIR = Path(os.environ.get("CADFORGE_4BIT_DIR", "models/qwen3-vl-4b-bnb4bit"))


def dir_size_gb(path: Path) -> float:
    total = sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
    return total / (1024 ** 3)


def main():
    if OUT_DIR.exists() and any(OUT_DIR.glob("*.safetensors")):
        print(f"Pre-quantized 4-bit model already exists at {OUT_DIR} ({dir_size_gb(OUT_DIR):.2f} GB)")
        return

    print(f"Loading {SRC_MODEL} from local cache in 4-bit (NF4)...")
    if torch.cuda.is_available():
        if "CUDA_VISIBLE_DEVICES" not in os.environ and torch.cuda.device_count() > 1:
            max_idx = max(
                range(torch.cuda.device_count()),
                key=lambda i: torch.cuda.get_device_properties(i).total_memory,
            )
            torch.cuda.set_device(max_idx)
        print(f"Using GPU: {torch.cuda.get_device_name(torch.cuda.current_device())}")

    quant = BitsAndBytesConfig(
        load_in_4bit=True,
        bnb_4bit_quant_type="nf4",
        bnb_4bit_compute_dtype=torch.bfloat16,
        bnb_4bit_use_double_quant=True,
    )

    processor = AutoProcessor.from_pretrained(SRC_MODEL, local_files_only=True)
    model = AutoModelForImageTextToText.from_pretrained(
        SRC_MODEL,
        quantization_config=quant,
        device_map="auto",
        local_files_only=True,
    )

    if OUT_DIR.exists():
        shutil.rmtree(OUT_DIR)
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    print(f"Saving pre-quantized 4-bit model to {OUT_DIR}...")
    model.save_pretrained(str(OUT_DIR), safe_serialization=True)
    processor.save_pretrained(str(OUT_DIR))

    size_gb = dir_size_gb(OUT_DIR)
    print(f"Done! Saved pre-quantized 4-bit model ({size_gb:.2f} GB) at {OUT_DIR}")


if __name__ == "__main__":
    main()
