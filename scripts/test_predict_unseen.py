import urllib.request
import urllib.parse
import json
import numpy as np
from PIL import Image

PREDICT_URL = "http://localhost:8787/api/predict"
REBUILD_URL = "http://localhost:8787/api/rebuild"

def test_unseen(image_path):
    print(f"\n=======================================================")
    print(f"[TEST EVALUATION] Testing unseen CAD part: {image_path}")
    print(f"=======================================================")

    img = Image.open(image_path).convert("RGBA")
    w, h = img.size
    rgba_bytes = img.tobytes()

    url = f"{PREDICT_URL}?w={w}&h={h}"
    req = urllib.request.Request(
        url,
        data=rgba_bytes,
        headers={"Content-Type": "application/octet-stream"}
    )

    try:
        with urllib.request.urlopen(req) as resp:
            result = json.loads(resp.read().decode())
    except Exception as e:
        print(f"Prediction API error: {e}")
        return

    print("\n--- MODEL INFERENCE PREDICTION ---")
    source = result.get("source")
    confidence = result.get("confidence", 0.0)
    steps = result.get("steps", [])
    program = result.get("program")
    notes = result.get("notes", [])

    print(f"Inference Engine: {source}")
    print(f"Confidence: {confidence:.2f}")
    print(f"Notes: {notes}")

    print(f"\n[MILESTONE] Guessed CAD Operations ({len(steps)} steps):")
    for idx, step in enumerate(steps, 1):
        print(f"  Step {idx}: {step.get('op')} -> {step.get('detail')}")

    if program:
        print(f"\nGenerated Parametric CAD Program:")
        print(json.dumps(program, indent=2))

        # Test Rebuilding the model with FreeCAD engine
        print("\n--- REBUILDING 3D MODEL FROM PREDICTED OPERATIONS ---")
        rebuild_req = urllib.request.Request(
            REBUILD_URL,
            data=json.dumps({"engine": "freecad", "program": program}).encode("utf-8"),
            headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(rebuild_req) as rb_resp:
                rb_res = json.loads(rb_resp.read().decode())
                print("Rebuild Result:")
                print(f"  Engine: {rb_res.get('engine')}")
                print(f"  Output directory: {rb_res.get('out_dir')}")
                print(f"  Exported files: {rb_res.get('files')}")
        except Exception as e:
            print(f"Rebuild failed: {e}")

if __name__ == "__main__":
    test_unseen("samples/box-iso.png")
