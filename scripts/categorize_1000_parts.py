import os
from pathlib import Path
from collections import defaultdict

with open("data/all_discovered_cad_files.txt", "r", encoding="utf-8") as f:
    lines = [line.strip() for line in f if line.strip()]

print(f"Total CAD files in catalog: {len(lines)}")

# Exclude drawings as requested by user ("exclude drawings for now. we will incorporate later")
filtered = [p for p in lines if not p.lower().endswith((".slddrw", ".drw", ".dwg", ".dxf"))]
print(f"CAD parts after excluding 2D drawings: {len(filtered)}")

# Check extensions
exts = defaultdict(int)
for p in filtered:
    ext = Path(p).suffix.lower()
    exts[ext] += 1

print("\nBreakdown by CAD extension:")
for k, v in sorted(exts.items()):
    print(f"  {k:<10}: {v} files")

# Group into clean semantic engineering categories
categories = {
    "robotics_and_mechanisms": ["urdf", "robo dog", "leg", "thigh", "shank", "hip", "foot", "base_link", "arm"],
    "motors_and_actuators": ["motor", "rotor", "stator", "actuator", "bldc", "nema", "encoder", "heatpipe"],
    "gears_pulleys_transmissions": ["gear", "pulley", "gt2", "sprocket", "pinion", "reducer"],
    "bearings_and_bushings": ["bearing", "skf", "bushing", "607", "618", "617"],
    "structural_and_profiles": ["extrusion", "channel", "beam", "bracket", "plate", "box", "profile", "bosch"],
    "tooling_and_machining": ["mill", "cnc", "punch", "holder", "mold", "cavity", "carrier", "flange"],
    "conduit_and_enclosures": ["conduit", "tray", "duct", "bezel", "cover", "housing", "body", "filter", "regulator"],
}

categorized = defaultdict(list)
uncategorized = []

for path_str in filtered:
    path_lower = path_str.lower()
    matched = False
    for cat, keywords in categories.items():
        if any(kw in path_lower for kw in keywords):
            categorized[cat].append(path_str)
            matched = True
            break
    if not matched:
        uncategorized.append(path_str)

print("\nSemantic Category Breakdown:")
for cat, parts in sorted(categorized.items()):
    print(f"  {cat:<30}: {len(parts)} parts")
print(f"  {'general_cad_components':<30}: {len(uncategorized)} parts")
