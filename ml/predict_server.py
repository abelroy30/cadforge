#!/usr/bin/env python3
"""Persistent VRAM-resident inference server for CadForge Studio.

Keeps Qwen3-VL-4B (4-bit) + the deployed LoRA adapter pinned in GPU VRAM
across consecutive /predict requests so subsequent iterations do not reload
weights or evict the model between tasks.

Endpoints:
  GET  /health   -> {"status": "ok", "loaded": bool, "model_id": str, "adapter": str|None}
  POST /predict  -> {"image_path": ..., "images_manifest": ..., "width": ..., "height": ..., "prompt": ..., "adapter": ..., "model": ...}
  POST /unload   -> Frees GPU VRAM (called before training runs)
"""

import gc
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

ML_DIR = os.path.dirname(os.path.abspath(__file__))
if ML_DIR not in sys.path:
    sys.path.insert(0, ML_DIR)

import predict as predict_mod

_LOCK = threading.Lock()
_STATE = {
    "model": None,
    "processor": None,
    "model_id": None,
    "adapter": None,
    "source": None,
}


def _raise_val(msg):
    raise ValueError(msg)


def _resolve_model_and_adapter(req_model, req_adapter):
    local_4bit = os.path.join("models", "qwen3-vl-4b-bnb4bit")
    adapter = req_adapter or os.environ.get("CADFORGE_ADAPTER") or None
    model_id = req_model or os.environ.get("CADFORGE_MODEL")
    if not model_id:
        model_id = local_4bit if os.path.isdir(local_4bit) else "Qwen/Qwen3-VL-4B-Instruct"
    elif not os.path.isdir(model_id) and os.path.isdir(local_4bit):
        model_id = local_4bit
    return model_id, adapter


def _unload_locked():
    if _STATE["model"] is not None:
        del _STATE["model"]
        _STATE["model"] = None
    if _STATE["processor"] is not None:
        del _STATE["processor"]
        _STATE["processor"] = None
    _STATE["model_id"] = None
    _STATE["adapter"] = None
    _STATE["source"] = None
    gc.collect()
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass


def _memory_stats():
    """Return host RAM working set (MB) and GPU VRAM allocated (MB) without extra deps."""
    rss_mb = None
    try:
        import ctypes
        from ctypes import wintypes

        class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        pmc = PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(pmc)
        hproc = ctypes.windll.kernel32.GetCurrentProcess()
        if ctypes.windll.psapi.GetProcessMemoryInfo(hproc, ctypes.byref(pmc), pmc.cb):
            rss_mb = round(pmc.WorkingSetSize / (1024 * 1024), 1)
    except Exception:
        pass

    vram_mb = None
    try:
        import torch
        if torch.cuda.is_available():
            vram_mb = round(torch.cuda.memory_allocated() / (1024 * 1024), 1)
    except Exception:
        pass
    return {"cpu_ram_mb": rss_mb, "gpu_vram_mb": vram_mb}


def _trim_host_ram():
    """Release temporary CPU staging pages and GC objects while keeping GPU VRAM pinned."""
    gc.collect()
    try:
        import torch
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass
    try:
        import ctypes
        hproc = ctypes.windll.kernel32.GetCurrentProcess()
        ctypes.windll.psapi.EmptyWorkingSet(hproc)
    except Exception:
        pass


def _ensure_loaded_locked(model_id, adapter):
    if (
        _STATE["model"] is not None
        and _STATE["model_id"] == model_id
        and _STATE["adapter"] == adapter
    ):
        return _STATE["model"], _STATE["processor"], _STATE["source"], False

    if _STATE["model"] is not None:
        print(f"[predict_server] model/adapter changed, reloading ({model_id}, {adapter})", flush=True)
        _unload_locked()

    import torch
    from transformers import AutoModelForImageTextToText, AutoProcessor, BitsAndBytesConfig

    target_device = "auto"
    if torch.cuda.is_available():
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
        max_idx = 0
        if "CUDA_VISIBLE_DEVICES" not in os.environ and torch.cuda.device_count() > 1:
            max_idx = max(
                range(torch.cuda.device_count()),
                key=lambda i: torch.cuda.get_device_properties(i).total_memory,
            )
            torch.cuda.set_device(max_idx)
        # Direct GPU placement avoids holding duplicate/offload weight buffers in host RAM.
        target_device = {"": f"cuda:{max_idx}"}

    prequantized = False
    cfg_path = os.path.join(model_id, "config.json")
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, "r", encoding="utf-8") as cf:
                prequantized = "quantization_config" in json.load(cf)
        except Exception:
            pass

    quant = None
    if not prequantized and torch.cuda.is_available():
        quant = BitsAndBytesConfig(
            load_in_4bit=True,
            bnb_4bit_quant_type="nf4",
            bnb_4bit_use_double_quant=True,
            bnb_4bit_compute_dtype=torch.bfloat16,
        )

    t0 = time.time()
    kwargs = {
        "device_map": target_device,
        "attn_implementation": "sdpa",
        "low_cpu_mem_usage": True,
    }
    if quant is not None:
        kwargs["quantization_config"] = quant
    else:
        kwargs["torch_dtype"] = torch.bfloat16

    if adapter and os.path.isdir(adapter):
        from peft import PeftModel

        print(f"[predict_server] loading {model_id} + adapter {adapter} directly to {target_device}...", flush=True)
        processor = AutoProcessor.from_pretrained(adapter)
        base = AutoModelForImageTextToText.from_pretrained(model_id, **kwargs)
        model = PeftModel.from_pretrained(base, adapter)
        source = adapter
    else:
        print(f"[predict_server] loading {model_id} (no adapter) directly to {target_device}...", flush=True)
        processor = AutoProcessor.from_pretrained(model_id)
        model = AutoModelForImageTextToText.from_pretrained(model_id, **kwargs)
        source = model_id

    model.eval()
    _STATE["model"] = model
    _STATE["processor"] = processor
    _STATE["model_id"] = model_id
    _STATE["adapter"] = adapter
    _STATE["source"] = source
    _trim_host_ram()
    mem = _memory_stats()
    print(
        f"[predict_server] model pinned in VRAM ({time.time() - t0:.2f}s) | "
        f"CPU RAM: {mem['cpu_ram_mb']} MB | GPU VRAM: {mem['gpu_vram_mb']} MB",
        flush=True,
    )
    return model, processor, source, True


def _run_predict(payload):
    import torch
    from PIL import Image

    image_path = payload.get("image_path") or None
    manifest_path = payload.get("images_manifest") or None
    width = int(payload.get("width") or 0)
    height = int(payload.get("height") or 0)
    user_prompt = str(payload.get("prompt") or "").strip()

    if not user_prompt and not manifest_path and (not image_path or not width or not height):
        raise ValueError("Provide image_path (+ width/height), images_manifest, or prompt")

    image = None
    images = []
    if manifest_path:
        with open(manifest_path, "r", encoding="utf-8") as mf:
            spec = json.load(mf)
        for p in spec.get("images", []):
            if not os.path.isfile(p):
                raise ValueError(f"staged image missing: {p}")
            images.append(Image.open(p).convert("RGB"))
        if not images:
            raise ValueError("image manifest lists no images")
        if not user_prompt and spec.get("prompt"):
            user_prompt = str(spec["prompt"]).strip()
    elif image_path:
        if not os.path.isfile(image_path):
            raise ValueError(f"staged image missing: {image_path}")
        raw = open(image_path, "rb").read()
        try:
            image = Image.open(image_path).convert("RGBA")
            width, height = image.size
        except Exception:
            if len(raw) >= width * height * 4:
                image = Image.frombytes("RGBA", (width, height), raw[: width * height * 4])
            else:
                raise ValueError("staged image is shorter than its stated size")

    model_id, adapter = _resolve_model_and_adapter(payload.get("model"), payload.get("adapter"))

    with _LOCK:
        model, processor, source, cold_loaded = _ensure_loaded_locked(model_id, adapter)
        instruction = predict_mod.get_instruction(model_id)
        prompt_text = instruction
        if user_prompt:
            prompt_text += "\n\nUser design prompt: " + user_prompt

        if images:
            content = [{"type": "image"} for _ in images]
            content.append({"type": "text", "text": prompt_text})
            messages = [{"role": "user", "content": content}]
            text = processor.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
            inputs = processor(text=[text], images=images, return_tensors="pt")
        elif image is not None:
            content = [{"type": "image"}, {"type": "text", "text": prompt_text}]
            messages = [{"role": "user", "content": content}]
            text = processor.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
            inputs = processor(text=[text], images=[image], return_tensors="pt")
        else:
            content = [{"type": "text", "text": prompt_text}]
            messages = [{"role": "user", "content": content}]
            text = processor.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
            inputs = processor(text=[text], return_tensors="pt")

        inputs = {k: v.to(model.device) if hasattr(v, "to") else v for k, v in inputs.items()}
        t0 = time.time()
        with torch.inference_mode():
            generated = model.generate(
                **inputs,
                max_new_tokens=512,
                do_sample=False,
                repetition_penalty=1.15,
            )
        gen_s = time.time() - t0
        prompt_len = inputs["input_ids"].shape[1]
        reply = processor.batch_decode(generated[:, prompt_len:], skip_special_tokens=True)[0]
        del inputs, generated
        _trim_host_ram()
        program = predict_mod.parse_program(reply, on_fail=_raise_val)
        steps = predict_mod.describe(program)

        if images:
            notes = [f"vram-resident inference ({gen_s:.2f}s, {len(images)} view(s))"]
        elif image is not None:
            notes = [f"vram-resident inference ({gen_s:.2f}s)"]
        else:
            notes = [f"vram-resident prompt inference ({gen_s:.2f}s)"]
        if cold_loaded:
            notes.append("initial load into VRAM")
        else:
            notes.append("reused pinned VRAM model")

        return {
            "source": source,
            "width": width,
            "height": height,
            "steps": steps,
            "program": program,
            "confidence": 0.85,
            "notes": notes,
        }


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _send_json(self, code, obj):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            mem = _memory_stats()
            self._send_json(
                200,
                {
                    "status": "ok",
                    "loaded": _STATE["model"] is not None,
                    "model_id": _STATE["model_id"],
                    "adapter": _STATE["adapter"],
                    "cpu_ram_mb": mem["cpu_ram_mb"],
                    "gpu_vram_mb": mem["gpu_vram_mb"],
                },
            )
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        if self.path == "/unload":
            with _LOCK:
                _unload_locked()
            self._send_json(200, {"status": "unloaded"})
            return
        if self.path == "/predict":
            try:
                payload = json.loads(raw.decode("utf-8") or "{}")
                result = _run_predict(payload)
                self._send_json(200, result)
            except Exception as exc:
                self._send_json(500, {"error": str(exc)})
            return
        self._send_json(404, {"error": "not found"})


def main():
    host = os.environ.get("CADFORGE_VISION_HOST", "127.0.0.1")
    port = int(os.environ.get("CADFORGE_VISION_PORT", "8788"))
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"[predict_server] listening on http://{host}:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
