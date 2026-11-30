#!/usr/bin/env python3
"""Merge a trained CadForge LoRA adapter and export to a VNNI-compatible GGUF.

Usage:
    .venv\\Scripts\\python.exe scripts\\export_gguf_vnni.py ^
        --adapter data\\runs\\<run_id>\\adapter ^
        --out models\\cadforge-qwen3-vl-4b-vnni ^
        --quant Q4_K_M

Quantization presets for Intel/AMD AVX-512 VNNI & VPU/NPU deployment:
  - Q4_K_M : ~2.5 GB, fast VNNI integer dot-product inference, best size/quality ratio
  - Q8_0   : ~4.2 GB, near-lossless INT8 VNNI acceleration
"""

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

import torch
from peft import PeftModel
from transformers import AutoModelForImageTextToText, AutoProcessor


def find_llama_cpp():
    for candidate in [
        Path("llama.cpp"),
        Path.home() / "llama.cpp",
        Path(r"C:\llama.cpp"),
    ]:
        conv = candidate / "convert_hf_to_gguf.py"
        if conv.is_file():
            return candidate
    return None


def main():
    parser = argparse.ArgumentParser(description="Merge LoRA adapter and export VNNI-compatible GGUF.")
    parser.add_argument("--base", default="Qwen/Qwen3-VL-4B-Instruct", help="Base model ID or local FP16/BF16 path")
    parser.add_argument("--adapter", required=True, help="Path to trained LoRA adapter directory (e.g. data/runs/<id>/adapter)")
    parser.add_argument("--out", default="models/cadforge-qwen3-vl-4b-vnni", help="Output directory for merged HF and GGUF")
    parser.add_argument("--quant", default="Q4_K_M", choices=["Q4_K_M", "Q8_0", "Q5_K_M", "F16"], help="GGUF quantization type")
    args = parser.parse_args()

    adapter_dir = Path(args.adapter)
    if not adapter_dir.is_dir():
        print(f"Error: adapter directory not found: {adapter_dir}", file=sys.stderr)
        sys.exit(1)

    out_dir = Path(args.out)
    merged_dir = out_dir / "merged_hf"
    merged_dir.mkdir(parents=True, exist_ok=True)

    print(f"[1/3] Loading base model ({args.base}) in BF16 for clean LoRA merge...")
    processor = AutoProcessor.from_pretrained(args.base)
    base_model = AutoModelForImageTextToText.from_pretrained(
        args.base,
        torch_dtype=torch.bfloat16,
        device_map="cpu",
    )

    print(f"[2/3] Merging LoRA adapter from {adapter_dir}...")
    peft_model = PeftModel.from_pretrained(base_model, str(adapter_dir))
    merged_model = peft_model.merge_and_unload()
    merged_model.save_pretrained(str(merged_dir), safe_serialization=True)
    processor.save_pretrained(str(merged_dir))
    print(f"Merged HuggingFace checkpoint saved to: {merged_dir}")

    print(f"[3/3] Converting to VNNI-compatible GGUF ({args.quant})...")
    llama_dir = find_llama_cpp()
    f16_gguf = out_dir / "cadforge-qwen3-vl-4b-f16.gguf"
    quant_gguf = out_dir / f"cadforge-qwen3-vl-4b-{args.quant.lower()}.gguf"

    if llama_dir:
        conv_script = llama_dir / "convert_hf_to_gguf.py"
        subprocess.run(
            [sys.executable, str(conv_script), str(merged_dir), "--outfile", str(f16_gguf), "--outtype", "bf16"],
            check=True,
        )
        qbin = shutil.which("llama-quantize") or str(llama_dir / "build" / "bin" / "Release" / "llama-quantize.exe")
        if os.path.isfile(qbin) and args.quant != "F16":
            subprocess.run([qbin, str(f16_gguf), str(quant_gguf), args.quant], check=True)
            print(f"VNNI-compatible GGUF ready: {quant_gguf}")
        else:
            print(f"F16 GGUF written to {f16_gguf}. Run `llama-quantize {f16_gguf} {quant_gguf} {args.quant}` to quantize.")
    else:
        print(
            "Note: llama.cpp was not found locally. Your merged HF model is ready at:\n"
            f"  {merged_dir}\n"
            "To finish GGUF conversion for VNNI:\n"
            f"  python <llama.cpp>/convert_hf_to_gguf.py {merged_dir} --outfile {f16_gguf} --outtype bf16\n"
            f"  llama-quantize {f16_gguf} {quant_gguf} {args.quant}"
        )


if __name__ == "__main__":
    main()
