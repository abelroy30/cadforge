import sys
import os
from huggingface_hub import snapshot_download

model_id = sys.argv[1] if len(sys.argv) > 1 else "Qwen/Qwen3-VL-4B-Instruct"
target_dir = sys.argv[2] if len(sys.argv) > 2 else os.path.join("models", "qwen3-vl-4b")

print(f"[Download] Fetching {model_id} into {target_dir}...", flush=True)
os.makedirs(target_dir, exist_ok=True)

path = snapshot_download(
    repo_id=model_id,
    local_dir=target_dir,
    resume_download=True,
    max_workers=4,
)

print(f"[Download] Finished successfully at: {path}", flush=True)
