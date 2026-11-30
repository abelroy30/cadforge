import urllib.request
import json
import os

try:
    with urllib.request.urlopen("http://localhost:8787/api/state") as resp:
        state = json.loads(resp.read().decode())
except Exception as e:
    print(f"Error connecting to server: {e}")
    exit(1)

print("=== BASE MODELS CONFIGURED ===")
for m in state.get("models", []):
    print(f"- Name: {m.get('name')}")
    print(f"  ID: {m.get('id')}")
    print(f"  Params: {m.get('param_count')}")
    print(f"  Context Len: {m.get('context_len')}")
    print(f"  Provider: {m.get('provider')}")

print("\n=== DATA SOURCES INDEXED ===")
for s in state.get("sources", []):
    print(f"- Source: {s.get('label')}")
    print(f"  Path: {s.get('path')}")
    print(f"  Files Indexed: {s.get('indexed')}")
    print(f"  State: {s.get('state')}")

print("\n=== DATASETS AVAILABLE ===")
for d in state.get("datasets", []):
    ds_id = d.get("id")
    # Query export manifest for this dataset
    try:
        req = urllib.request.Request(f"http://localhost:8787/api/datasets/{ds_id}/export")
        with urllib.request.urlopen(req) as mresp:
            manifest = json.loads(mresp.read().decode())
            counts = manifest.get("counts", {})
    except Exception as e:
        counts = {"error": str(e)}

    print(f"- Dataset: '{d.get('name')}'")
    print(f"  ID: {ds_id}")
    print(f"  Total Asset IDs: {len(d.get('asset_ids', []))}")
    print(f"  Counts: {counts}")

print("\n=== TOTAL ASSETS IN CADFORGE DATABASE ===")
kinds = {}
for a in state.get("assets", []):
    k = a.get("kind", "unknown")
    kinds[k] = kinds.get(k, 0) + 1

for k, count in sorted(kinds.items()):
    print(f"  {k:<12}: {count} files")

print("\n=== DISCOVERED CAD PARTS ON PC ===")
# Check curated SolidWorks library
sw_lib = "data/solidworks_library"
if os.path.exists(sw_lib):
    sw_parts = os.listdir(sw_lib)
    print(f"  Curated SolidWorks Parts in '{sw_lib}': {len(sw_parts)} files")

# Check samples
samples_dir = "samples"
if os.path.exists(samples_dir):
    s_files = os.listdir(samples_dir)
    print(f"  Samples directory '{samples_dir}': {len(s_files)} files")

# Check Robo Dog
robodog = r"C:\Users\terminator\Desktop\Projects\Robo Dog"
if os.path.exists(robodog):
    rd_files = [f for f in os.listdir(robodog) if f.lower().endswith(('.sldprt', '.step', '.stp', '.stl'))]
    print(f"  Robo Dog directory CAD parts: {len(rd_files)} files")
