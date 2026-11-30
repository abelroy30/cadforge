import os
import shutil
import json
from pathlib import Path
from collections import defaultdict

TARGET_DIR = Path("data/dataset_1000parts")
TARGET_DIR.mkdir(parents=True, exist_ok=True)

with open("data/all_discovered_cad_files.txt", "r", encoding="utf-8") as f:
    files = [line.strip() for line in f if line.strip()]

# Exclude drawings
parts = [p for p in files if not p.lower().endswith((".slddrw", ".drw", ".dwg", ".dxf"))]

categories = {
    "robotics_and_mechanisms": ["urdf", "robo dog", "leg", "thigh", "shank", "hip", "foot", "base_link", "arm"],
    "motors_and_actuators": ["motor", "rotor", "stator", "actuator", "bldc", "nema", "encoder", "heatpipe"],
    "gears_pulleys_transmissions": ["gear", "pulley", "gt2", "sprocket", "pinion", "reducer"],
    "bearings_and_bushings": ["bearing", "skf", "bushing", "607", "618", "617"],
    "structural_and_profiles": ["extrusion", "channel", "beam", "bracket", "plate", "box", "profile", "bosch"],
    "tooling_and_machining": ["mill", "cnc", "punch", "holder", "mold", "cavity", "carrier", "flange"],
    "conduit_and_enclosures": ["conduit", "tray", "duct", "bezel", "cover", "housing", "body", "filter", "regulator"],
}

# Group unique files by stem to avoid multiple duplicates of the exact same component
seen_stems = set()
curated_by_category = defaultdict(list)
catalog = []

for p_str in parts:
    p = Path(p_str)
    stem_norm = p.stem.strip().lower()
    if stem_norm in seen_stems:
        continue
    seen_stems.add(stem_norm)

    # Classify
    cat = "general_hardware"
    for c_name, kws in categories.items():
        if any(kw in p_str.lower() for kw in kws):
            cat = c_name
            break

    curated_by_category[cat].append(p)

print(f"Unique component designs found: {len(seen_stems)}")

# Select up to 1000 distinct components
selected = []
for cat, plist in curated_by_category.items():
    cat_dir = TARGET_DIR / cat
    cat_dir.mkdir(parents=True, exist_ok=True)
    for p in plist:
        if len(selected) >= 1000:
            break
        dest = cat_dir / p.name
        try:
            # Copy file
            if not dest.exists():
                shutil.copy2(p, dest)
            item_info = {
                "name": p.name,
                "stem": p.stem,
                "category": cat,
                "extension": p.suffix.lower(),
                "original_path": str(p),
                "dataset_path": str(dest.relative_to(Path("."))),
                "size_bytes": p.stat().st_size
            }
            catalog.append(item_info)
            selected.append(dest)
        except Exception as e:
            pass

print(f"\nCurated {len(selected)} unique CAD models into '{TARGET_DIR}' across categories:")
counts_by_cat = defaultdict(int)
for item in catalog:
    counts_by_cat[item["category"]] += 1

for cat, count in sorted(counts_by_cat.items()):
    print(f"  {cat:<30}: {count} parts")

# Write catalog.json
with open(TARGET_DIR / "catalog.json", "w", encoding="utf-8") as f:
    json.dump({
        "total_parts": len(catalog),
        "categories": dict(counts_by_cat),
        "parts": catalog
    }, f, indent=2)

print(f"\nSaved dataset manifest to {TARGET_DIR / 'catalog.json'}")
