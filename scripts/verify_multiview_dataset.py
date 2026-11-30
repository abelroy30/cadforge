import urllib.request
import json
import sys
import time

STATE_URL = "http://localhost:8787/api/state"
DATASETS_URL = "http://localhost:8787/api/datasets"
RUNS_URL = "http://localhost:8787/api/runs"

def get_json(url):
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read().decode())

def post_json(url, data):
    body = json.dumps(data).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read().decode())

def main():
    print("=== Step 1: Querying Studio State ===")
    state = get_json(STATE_URL)
    assets = state.get("assets", [])
    print(f"Total indexed assets: {len(assets)}")

    # Collect assets related to samples (box & plate)
    sample_asset_ids = []
    print("\n=== Step 2: Discovering 6-Angle Multi-View Assets ===")
    for a in assets:
        name = a.get("name", "")
        if any(stem in name.lower() for stem in ["box", "plate"]):
            sample_asset_ids.append(a["id"])
            print(f"  + {a['name']:<20} | kind={a.get('kind'):<10} | lane={a.get('lane'):<8} | id={a['id']}")

    print(f"\nTotal selected assets for dataset: {len(sample_asset_ids)}")

    # Step 3: Create or find "6-Angle Multi-View Dataset"
    existing_ds = None
    for ds in state.get("datasets", []):
        if ds.get("name") == "6-Angle Multi-View Dataset":
            existing_ds = ds
            break

    if existing_ds:
        print(f"\nUsing existing dataset: {existing_ds['id']}")
        dataset_id = existing_ds["id"]
    else:
        print("\nCreating new dataset: '6-Angle Multi-View Dataset'...")
        new_ds = post_json(DATASETS_URL, {
            "name": "6-Angle Multi-View Dataset",
            "asset_ids": sample_asset_ids
        })
        dataset_id = new_ds["id"]
        print(f"Created dataset ID: {dataset_id}")

    # Step 4: Export manifest to verify pairings
    manifest_url = f"{DATASETS_URL}/{dataset_id}/export"
    print(f"\n=== Step 3: Verifying Vision-to-CAD Multi-View Manifest ===")
    manifest = get_json(manifest_url)
    counts = manifest.get("counts", {})
    pairs = manifest.get("pairs", [])
    print(f"Manifest counts: {json.dumps(counts, indent=2)}")

    print(f"\nPairing breakdown ({len(pairs)} pairs total):")
    for p in pairs:
        img_name = p.get("image_name", "")
        src_name = p.get("source", "")
        split = p.get("split", "")
        target = p.get("target", "")
        has_prog = p.get("program") is not None
        ref_ops = p.get("reference_ops", [])
        print(f"  * {img_name:<18} -> {str(src_name):<12} | split={split:<5} | target={target} | ops={len(ref_ops)}")

    # Step 5: Check model profile for training
    models = state.get("models", [])
    print(f"\n=== Step 4: Checking Base Model Profile ===")
    model_id = models[0]["id"] if models else None
    if models:
        print(f"Using model profile: {models[0]['name']} (ID: {models[0]['id']})")
    else:
        print("Error: No base models configured!")
        sys.exit(1)

    # Step 6: Launch test training run
    print(f"\n=== Step 5: Launching Multi-View Training Run ===")
    run_payload = {
        "name": "6-Angle Multi-View Run",
        "base_model_id": model_id,
        "dataset_id": dataset_id,
    }
    run = post_json(RUNS_URL, run_payload)
    run_id = run["id"]
    print(f"Run started! Run ID: {run_id}")

    # Poll run progress for up to 30 seconds
    print("\n=== Step 6: Monitoring Multi-View Training Progress ===")
    for _ in range(15):
        time.sleep(2)
        cur_state = get_json(STATE_URL)
        cur_run = next((r for r in cur_state.get("runs", []) if r["id"] == run_id), None)
        if cur_run:
            status = cur_run.get("status")
            progress = cur_run.get("progress", 0.0)
            verdict = cur_run.get("verdict", "")
            print(f"  Run status: {status} | progress: {progress:.1f}% | verdict: {verdict}")
            if status in ["completed", "failed", "cancelled"]:
                break

    print("\n[Done] Multi-view dataset and training verification complete!")

if __name__ == "__main__":
    main()
