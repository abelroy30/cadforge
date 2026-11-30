#!/usr/bin/env python3
"""
extract_solidworks_dataset.py
=============================
Automated SolidWorks COM extractor for building labelled CAD training datasets.

For each SolidWorks Part (.sldprt):
  - Opens the part in SolidWorks (from the active desktop session)
  - Walks the FeatureManager Design Tree and extracts every feature + all
    individual parameter/dimension values (mm / deg) into <name>.history.json
  - Exports <name>.step for neutral B-Rep geometry
  - Captures 7 canonical PNG views (-front, -back, -left, -right, -top,
    -bottom, -iso) plus a combined 8-pane -sheet.png

For each SolidWorks Assembly (.sldasm):
  - Opens the assembly in SolidWorks
  - Extracts all components and all Mates (type, alignment, entities, and
    distance/angle parameter values) into <name>.assembly.json + <name>.history.json
  - Captures 7 canonical PNG views + -sheet.png

Automatically labels and sorts extracted models into category folders under
the output directory (`parts/<category>/` and `assemblies/`).
"""

import argparse
import json
import math
import os
import sys
import time
from pathlib import Path

from PIL import Image, ImageDraw

SW_DOC_PART = 1
SW_DOC_ASSEMBLY = 2

# SolidWorks standard view names & CadForge suffixes
SW_VIEWS = [
    ("front", "*Front"),
    ("back", "*Back"),
    ("left", "*Left"),
    ("right", "*Right"),
    ("top", "*Top"),
    ("bottom", "*Bottom"),
    ("iso", "*Isometric"),
]

MATE_TYPES = {
    0: "Coincident",
    1: "Concentric",
    2: "Perpendicular",
    3: "Parallel",
    4: "Tangent",
    5: "Distance",
    6: "Angle",
    7: "Unknown",
    8: "Symmetric",
    9: "CamFollower",
    10: "Gear",
    11: "Width",
    12: "LockToSketch",
    13: "RackPinion",
    14: "MaxMateType",
    15: "Path",
    16: "Lock",
    17: "Screw",
    18: "LinearCoupler",
    19: "UniversalJoint",
    20: "Slot",
    21: "Hinge",
    22: "ProfileCenter",
}

CATEGORY_KEYWORDS = {
    "motors_actuators": ["motor", "rotor", "stator", "actuator", "bldc", "nema", "encoder", "heatpipe"],
    "gears_pulleys": ["gear", "pulley", "gt2", "sprocket", "pinion", "reducer", "gearbox"],
    "bearings_bushings": ["bearing", "skf", "bushing", "607", "618", "617"],
    "brackets_plates": ["bracket", "plate", "channel", "beam", "extrusion", "bosch", "mount", "base"],
    "enclosures_housings": ["housing", "bezel", "cover", "conduit", "tray", "duct", "filter", "regulator", "body"],
    "tooling_machining": ["mold", "cavity", "punch", "holder", "carrier", "flange", "mill", "cnc"],
    "robotics": ["urdf", "robo", "leg", "thigh", "shank", "hip", "foot", "arm"],
}


def classify_model(file_path: Path, is_assembly: bool) -> str:
    if is_assembly:
        return "assemblies"
    lower = str(file_path).lower()
    for cat, kws in CATEGORY_KEYWORDS.items():
        if any(k in lower for k in kws):
            return f"parts/{cat}"
    return "parts/general"


def connect_solidworks():
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        sw_app = win32com.client.GetActiveObject("SldWorks.Application")
    except Exception:
        sw_app = win32com.client.Dispatch("SldWorks.Application")
    sw_app.Visible = True
    return sw_app


def extract_feature_dimensions(feat) -> list[dict]:
    dims = []
    try:
        disp_dim = feat.GetFirstDisplayDimension()
        while disp_dim is not None:
            try:
                dim = disp_dim.GetDimension2(0)
                if dim is not None:
                    val = float(dim.SystemValue)
                    # SolidWorks stores lengths in meters and angles in radians
                    d_name = str(dim.FullName)
                    is_angle = "angle" in d_name.lower() or "deg" in d_name.lower()
                    dims.append({
                        "name": str(dim.Name),
                        "full_name": d_name,
                        "value": round(math.degrees(val), 4) if is_angle else round(val * 1000.0, 4),
                        "unit": "deg" if is_angle else "mm",
                    })
            except Exception:
                pass
            try:
                disp_dim = feat.GetNextDisplayDimension(disp_dim)
            except Exception:
                break
    except Exception:
        pass
    return dims


def extract_part_tree(sw_model) -> list[dict]:
    features = []
    skip_types = {"OriginProfileFeature", "RefPlane", "MaterialFolder", "SensorFolder", "HistoryFolder", "SelectionSetFolder", "CommentsFolder", "FavoriteFolder"}
    try:
        feat = sw_model.FirstFeature()
        while feat is not None:
            ftype = str(feat.GetTypeName2())
            fname = str(feat.Name)
            if ftype not in skip_types:
                suppressed = False
                try:
                    sup_arr = feat.IsSuppressed2(1, None)
                    if isinstance(sup_arr, (list, tuple)) and sup_arr:
                        suppressed = bool(sup_arr[0])
                    else:
                        suppressed = bool(sup_arr)
                except Exception:
                    pass
                dims = extract_feature_dimensions(feat)
                features.append({
                    "name": fname,
                    "type": ftype,
                    "suppressed": suppressed,
                    "parameters": dims,
                })
            feat = feat.GetNextFeature()
    except Exception as e:
        print(f"  [warn] feature tree walk partial: {e}", flush=True)
    return features


def extract_assembly_mates(sw_model) -> dict:
    components = []
    mates = []
    try:
        comps = sw_model.GetComponents(False)
        if comps:
            for c in comps:
                try:
                    components.append({
                        "name": str(c.Name2),
                        "path": str(c.GetPathName()),
                        "suppressed": bool(c.IsSuppressed()),
                    })
                except Exception:
                    pass
    except Exception:
        pass

    try:
        feat = sw_model.FirstFeature()
        while feat is not None:
            if str(feat.GetTypeName2()) == "MateGroup":
                sub = feat.GetFirstSubFeature()
                while sub is not None:
                    try:
                        mate = sub.GetSpecificFeature2()
                        if mate is not None:
                            mtype = int(mate.Type)
                            dim_val = None
                            try:
                                dd = mate.DisplayDimension2(0)
                                if dd is not None:
                                    d = dd.GetDimension2(0)
                                    if d is not None:
                                        v = float(d.SystemValue)
                                        dim_val = round(math.degrees(v), 4) if mtype == 6 else round(v * 1000.0, 4)
                            except Exception:
                                pass
                            entities = []
                            try:
                                cnt = int(mate.GetMateEntityCount())
                                for idx in range(cnt):
                                    ent = mate.MateEntity(idx)
                                    comp_name = ""
                                    try:
                                        comp = ent.ReferenceComponent
                                        if comp is not None:
                                            comp_name = str(comp.Name2)
                                    except Exception:
                                        pass
                                    entities.append({
                                        "component": comp_name,
                                        "entity_type": int(ent.ReferenceType),
                                    })
                            except Exception:
                                pass
                            mates.append({
                                "name": str(sub.Name),
                                "mate_type": MATE_TYPES.get(mtype, f"Type_{mtype}"),
                                "alignment": int(mate.Alignment),
                                "flipped": bool(mate.Flipped),
                                "value": dim_val,
                                "unit": "deg" if mtype == 6 else ("mm" if dim_val is not None else None),
                                "entities": entities,
                            })
                    except Exception:
                        pass
                    sub = sub.GetNextSubFeature()
            feat = feat.GetNextFeature()
    except Exception as e:
        print(f"  [warn] assembly mate walk partial: {e}", flush=True)

    return {"components": components, "mates": mates}


def capture_views(sw_model, out_dir: Path, stem: str) -> list[str]:
    captured = []
    for suffix, sw_view_name in SW_VIEWS:
        out_png = out_dir / f"{stem}-{suffix}.png"
        try:
            sw_model.ShowNamedView2(sw_view_name, -1)
            sw_model.ViewZoomtofit2()
            time.sleep(0.15)
            ok = sw_model.Extension.SaveAs3(str(out_png.resolve()), 0, 1, None, 0, 0)
            if ok or out_png.is_file():
                captured.append(str(out_png))
        except Exception as e:
            print(f"  [warn] view {suffix} failed: {e}", flush=True)

    # Compose 8-pane engineering sheet from captured views
    if captured:
        try:
            sheet_path = out_dir / f"{stem}-sheet.png"
            cols, rows = 4, 2
            cell = 320
            sheet = Image.new("RGB", (cols * cell, rows * cell), (245, 247, 250))
            draw = ImageDraw.Draw(sheet)
            for idx, (suffix, _) in enumerate(SW_VIEWS):
                p = out_dir / f"{stem}-{suffix}.png"
                if p.is_file():
                    im = Image.open(p).convert("RGB")
                    im.thumbnail((cell - 20, cell - 36))
                    cx = (idx % cols) * cell + (cell - im.width) // 2
                    cy = (idx // cols) * cell + 24 + (cell - 36 - im.height) // 2
                    sheet.paste(im, (cx, cy))
                    draw.text(((idx % cols) * cell + 12, (idx // cols) * cell + 6), suffix.upper(), fill=(30, 41, 59))
            sheet.save(str(sheet_path))
            captured.append(str(sheet_path))
        except Exception:
            pass
    return captured


def process_file(sw_app, file_path: Path, out_root: Path) -> dict | None:
    ext = file_path.suffix.lower()
    is_asm = ext == ".sldasm"
    doc_type = SW_DOC_ASSEMBLY if is_asm else SW_DOC_PART
    category = classify_model(file_path, is_asm)
    dest_dir = out_root / category / file_path.stem
    dest_dir.mkdir(parents=True, exist_ok=True)

    print(f"[SolidWorks] Opening {file_path.name} -> {category}/", flush=True)
    sw_model = sw_app.OpenDoc6(str(file_path.resolve()), doc_type, 1, "", 0, 0)
    if sw_model is None:
        print(f"  [error] SolidWorks could not open {file_path.name}", flush=True)
        return None

    try:
        features = extract_part_tree(sw_model)
        history_data = {
            "source": str(file_path.resolve()),
            "kind": "assembly" if is_asm else "part",
            "category": category,
            "units": "mm",
            "features": features,
        }

        asm_data = None
        if is_asm:
            asm_data = extract_assembly_mates(sw_model)
            history_data["assembly"] = asm_data
            (dest_dir / f"{file_path.stem}.assembly.json").write_text(
                json.dumps(asm_data, indent=2), encoding="utf-8"
            )

        (dest_dir / f"{file_path.stem}.history.json").write_text(
            json.dumps(history_data, indent=2), encoding="utf-8"
        )

        # Export neutral STEP for 3D meshing & B-Rep verification
        step_path = dest_dir / f"{file_path.stem}.step"
        try:
            sw_model.Extension.SaveAs3(str(step_path.resolve()), 0, 1, None, 0, 0)
        except Exception:
            pass

        views = capture_views(sw_model, dest_dir, file_path.stem)
        print(
            f"  + Extracted {len(features)} features"
            + (f", {len(asm_data['mates'])} mates" if asm_data else "")
            + f", {len(views)} views",
            flush=True,
        )
        return {
            "name": file_path.name,
            "stem": file_path.stem,
            "kind": "assembly" if is_asm else "part",
            "category": category,
            "dir": str(dest_dir),
            "feature_count": len(features),
            "mate_count": len(asm_data["mates"]) if asm_data else 0,
            "views": [Path(v).name for v in views],
        }
    finally:
        try:
            sw_app.CloseDoc(sw_model.GetTitle())
        except Exception:
            pass


def main():
    parser = argparse.ArgumentParser(description="Automated SolidWorks Part & Assembly extractor.")
    parser.add_argument("-i", "--input", required=True, help="Input folder containing .sldprt / .sldasm files")
    parser.add_argument("-o", "--output", default="data/sw_extracted", help="Output dataset folder")
    parser.add_argument("--limit", type=int, default=0, help="Optional max number of files to extract (0 = all)")
    args = parser.parse_args()

    in_dir = Path(args.input)
    out_dir = Path(args.output)
    out_dir.mkdir(parents=True, exist_ok=True)

    files = sorted([
        p for p in in_dir.rglob("*")
        if p.is_file() and p.suffix.lower() in {".sldprt", ".sldasm"} and not p.name.startswith("~$")
    ])
    if args.limit > 0:
        files = files[: args.limit]

    if not files:
        print(f"No .sldprt or .sldasm files found in {in_dir}")
        return

    print(f"Found {len(files)} SolidWorks file(s). Connecting to SolidWorks...", flush=True)
    sw_app = connect_solidworks()

    records = []
    for idx, f in enumerate(files, 1):
        print(f"--- [{idx}/{len(files)}] ---", flush=True)
        rec = process_file(sw_app, f, out_dir)
        if rec:
            records.append(rec)

    manifest_path = out_dir / "dataset_manifest.json"
    manifest_path.write_text(
        json.dumps({"total": len(records), "items": records}, indent=2),
        encoding="utf-8",
    )
    print(f"\n[Done] Extracted {len(records)}/{len(files)} SolidWorks models to {out_dir}", flush=True)


if __name__ == "__main__":
    main()
