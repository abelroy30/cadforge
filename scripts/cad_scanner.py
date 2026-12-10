#!/usr/bin/env python3
"""Selective CAD File Scanner & Feature-Extractable Database Builder (Phase 2).

Scans selected folders/drives, filters OUT mesh-only formats (.stl, .obj, etc.)
that lack extractable B-Rep/parametric features, separates Parts from Assemblies,
extracts feature/B-Rep/mate signatures, and writes a structured database +
initial Engram N-gram seed index to the user-specified storage directory.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import time
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter, defaultdict

MESH_REJECT_EXTS = {".stl", ".obj", ".ply", ".3mf", ".off", ".dae", ".fbx", ".glb", ".gltf"}
EXTRACTABLE_EXTS = {".step", ".stp", ".sldprt", ".sldasm", ".sc", ".solidcraft", ".fcstd"}

OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

SW_FEATURE_PATTERNS = [
    r"Boss-Extrude\d*",
    r"Cut-Extrude\d*",
    r"Extrude\d*",
    r"Revolve\d*",
    r"Sweep\d*",
    r"Loft\d*",
    r"Fillet\d*",
    r"Chamfer\d*",
    r"Shell\d*",
    r"Hole\d*",
    r"CBORE\d*",
    r"CirPattern\d*",
    r"LPattern\d*",
    r"Mirror\d*",
    r"Sketch\d*",
    r"3DSketch\d*",
    r"Coincident\d*",
    r"Concentric\d*",
    r"Distance\d*",
    r"Angle\d*",
    r"Parallel\d*",
    r"Perpendicular\d*",
]
SW_FEATURE_RE = re.compile(r"\b(" + "|".join(SW_FEATURE_PATTERNS) + r")\b")

STEP_ENTITY_KEYS = [
    "MANIFOLD_SOLID_BREP",
    "ADVANCED_FACE",
    "CYLINDRICAL_SURFACE",
    "PLANE",
    "CONICAL_SURFACE",
    "SPHERICAL_SURFACE",
    "TOROIDAL_SURFACE",
    "EXTRUDED_AREA_SOLID",
    "REVOLVED_AREA_SOLID",
    "CIRCLE",
    "LINE",
    "EDGE_CURVE",
    "NEXT_ASSEMBLY_USAGE_OCCURRENCE",
]

# Geometry-as-code: the B-rep's own coordinate entities and surface radii.
# These are what the template-adaptation loop reads to know "what size is this
# part really" — a 25 mm cube in the DB must adapt to a 10 mm request.
CARTESIAN_POINT_RE = re.compile(
    r"CARTESIAN_POINT\(\s*'[^']*'\s*,\s*\(\s*(-?[\d.eE+-]+)\s*,\s*(-?[\d.eE+-]+)\s*,\s*(-?[\d.eE+-]+)\s*\)"
)
CYLINDER_RADIUS_RE = re.compile(r"CYLINDRICAL_SURFACE\(\s*''\s*,\s*#\d+\s*,\s*([\d.eE+-]+)")


def param_hints_from_step(text: str) -> dict:
    """Bounding box + hole diameters straight off the STEP text, as code."""
    pts = [
        (float(a), float(b), float(c))
        for a, b, c in CARTESIAN_POINT_RE.findall(text[:4 * 1024 * 1024])
    ]
    hints: dict = {}
    if pts:
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        zs = [p[2] for p in pts]
        spans = sorted(
            (max(xs) - min(xs), max(ys) - min(ys), max(zs) - min(zs)), reverse=True
        )
        length, width, thick = spans
        hints["length_mm"] = round(length, 3)
        hints["width_mm"] = round(width, 3)
        hints["thickness_mm"] = round(thick, 3)
        hints["bbox_mm"] = [round(length, 3), round(width, 3), round(thick, 3)]
    radii = sorted({round(float(r) * 2.0, 3) for r in CYLINDER_RADIUS_RE.findall(text)})
    if radii:
        hints["holes_mm"] = radii[:8]
    return hints


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def analyze_step(path: str) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read(8 * 1024 * 1024)
    except OSError:
        return None

    if "ISO-10303-21" not in text and "STEP" not in text[:512].upper():
        return None

    counts = {}
    for key in STEP_ENTITY_KEYS:
        n = len(re.findall(r"\b" + key + r"\s*\(", text))
        if n:
            counts[key] = n

    brep_score = (
        counts.get("MANIFOLD_SOLID_BREP", 0)
        + counts.get("ADVANCED_FACE", 0)
        + counts.get("EXTRUDED_AREA_SOLID", 0)
        + counts.get("REVOLVED_AREA_SOLID", 0)
    )
    if brep_score == 0:
        return None

    products = re.findall(r"PRODUCT\s*\(\s*'([^']*)'", text)
    nauo = counts.get("NEXT_ASSEMBLY_USAGE_OCCURRENCE", 0)
    solids = counts.get("MANIFOLD_SOLID_BREP", 0)
    kind = "assembly" if (nauo > 0 or solids > 1) else "part"

    features = []
    if counts.get("EXTRUDED_AREA_SOLID"):
        features.append("extrude")
    if counts.get("REVOLVED_AREA_SOLID"):
        features.append("revolve")
    if counts.get("PLANE"):
        features.append("planar_faces")
    if counts.get("CYLINDRICAL_SURFACE"):
        features.append("cylindrical_faces_or_holes")
    if counts.get("CONICAL_SURFACE"):
        features.append("chamfer_or_cone")
    if counts.get("TOROIDAL_SURFACE"):
        features.append("fillet_or_torus")
    if nauo > 0:
        features.append("assembly_mates")

    hints = param_hints_from_step(text)

    return {
        "format": "step",
        "kind": kind,
        "products": products[:32],
        "entity_counts": counts,
        "features": features,
        "child_count": nauo if nauo > 0 else solids,
        "param_hints": hints,
    }


def analyze_solidworks(path: str, ext: str) -> dict | None:
    try:
        with open(path, "rb") as f:
            raw = f.read(6 * 1024 * 1024)
    except OSError:
        return None

    if not raw.startswith(OLE_MAGIC):
        return None

    ascii_text = raw.decode("latin-1", errors="ignore")
    utf16_text = raw.decode("utf-16-le", errors="ignore")
    found = []
    seen = set()
    for text in (utf16_text, ascii_text):
        for m in SW_FEATURE_RE.findall(text):
            if m not in seen:
                seen.add(m)
                found.append(m)

    if not found:
        # Valid SolidWorks OLE container even if feature names are compressed
        found = ["SolidWorks_OLE_Container"]

    normalized = []
    for feat in found:
        base = re.sub(r"\d+$", "", feat).lower()
        if base not in normalized:
            normalized.append(base)

    kind = "assembly" if ext == ".sldasm" else "part"
    return {
        "format": "solidworks",
        "kind": kind,
        "raw_features": found[:64],
        "features": normalized[:32],
    }


def analyze_solidcraft(path: str) -> dict | None:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None

    if not isinstance(data, dict):
        return None
    timeline = data.get("timeline") or data.get("features") or data.get("commands") or []
    joints = data.get("joints") or data.get("components") or []
    features = []
    for item in timeline:
        if isinstance(item, dict):
            op = item.get("command") or item.get("kind") or item.get("type") or item.get("name")
            if op:
                features.append(str(op))
    if not features and not joints:
        return None
    kind = "assembly" if joints else "part"
    return {
        "format": "solidcraft",
        "kind": kind,
        "features": features[:64],
        "parameters": data.get("parameters", {}),
        "child_count": len(joints),
    }


def analyze_freecad(path: str) -> dict | None:
    try:
        with zipfile.ZipFile(path, "r") as zf:
            if "Document.xml" not in zf.namelist():
                return None
            xml_bytes = zf.read("Document.xml")
        root = ET.fromstring(xml_bytes)
    except Exception:
        return None

    features = []
    is_asm = False
    for obj in root.findall(".//Object"):
        otype = obj.attrib.get("type", "")
        if otype:
            features.append(otype)
            if "Assembly" in otype or "Link" in otype:
                is_asm = True
    if not features:
        return None
    return {
        "format": "freecad",
        "kind": "assembly" if is_asm else "part",
        "features": features[:64],
    }


def build_ngrams(features: list[str], max_n: int = 3) -> list[str]:
    grams = []
    for n in range(1, min(max_n, len(features)) + 1):
        for i in range(len(features) - n + 1):
            grams.append(" -> ".join(features[i : i + n]))
    return grams


def scan_folders(roots: list[str], db_root: str, copy_files: bool = False, max_files: int = 0) -> dict:
    parts_dir = os.path.join(db_root, "parts")
    asm_dir = os.path.join(db_root, "assemblies")
    files_dir = os.path.join(db_root, "files")
    ngram_dir = os.path.join(db_root, "ngram")
    os.makedirs(parts_dir, exist_ok=True)
    os.makedirs(asm_dir, exist_ok=True)
    os.makedirs(ngram_dir, exist_ok=True)
    if copy_files:
        os.makedirs(files_dir, exist_ok=True)

    progress_path = os.path.join(db_root, "scan_progress.json")
    def _write_progress(running: bool, cur_file: str = ""):
        try:
            with open(progress_path, "w", encoding="utf-8") as pf:
                json.dump({
                    "running": running,
                    "scanned": stats["scanned"],
                    "accepted_parts": stats["accepted_parts"],
                    "accepted_assemblies": stats["accepted_assemblies"],
                    "rejected": stats["rejected_mesh"] + stats["rejected_unextractable"],
                    "current_file": os.path.basename(cur_file),
                }, pf)
        except Exception:
            pass

    _write_progress(True)
    code_corpus_rows = []

    stats = Counter()
    rejected_samples = []
    parts_index = []
    assemblies_index = []
    engram_table = defaultdict(list)
    seen_hashes = set()

    t0 = time.time()
    for root_dir in roots:
        if not os.path.exists(root_dir):
            continue
        for cur_root, dirs, files in os.walk(root_dir):
            # Skip already-built cad_db to avoid self-scanning
            if os.path.abspath(cur_root).startswith(os.path.abspath(db_root)):
                dirs[:] = []
                continue
            for fname in files:
                if max_files and stats["scanned"] >= max_files:
                    break
                ext = os.path.splitext(fname)[1].lower()
                if ext not in MESH_REJECT_EXTS and ext not in EXTRACTABLE_EXTS:
                    continue
                stats["scanned"] += 1
                fpath = os.path.abspath(os.path.join(cur_root, fname))
                if stats["scanned"] % 15 == 0:
                    _write_progress(True, fpath)

                if ext in MESH_REJECT_EXTS:
                    stats["rejected_mesh"] += 1
                    if len(rejected_samples) < 50:
                        rejected_samples.append({
                            "path": fpath,
                            "ext": ext,
                            "reason": "mesh-only format (no extractable B-Rep/parametric features)",
                        })
                    continue

                info = None
                if ext in (".step", ".stp"):
                    info = analyze_step(fpath)
                elif ext in (".sldprt", ".sldasm"):
                    info = analyze_solidworks(fpath, ext)
                elif ext in (".sc", ".solidcraft"):
                    info = analyze_solidcraft(fpath)
                elif ext == ".fcstd":
                    info = analyze_freecad(fpath)

                if not info:
                    stats["rejected_unextractable"] += 1
                    if len(rejected_samples) < 50:
                        rejected_samples.append({
                            "path": fpath,
                            "ext": ext,
                            "reason": "no extractable feature/B-Rep data found",
                        })
                    continue

                fhash = sha256_file(fpath)
                if fhash in seen_hashes:
                    stats["dedup_skipped"] += 1
                    continue
                seen_hashes.add(fhash)

                rec_id = fhash[:16]
                ngrams = build_ngrams(info.get("features", []), max_n=3)
                stored_file = None
                if copy_files:
                    sub = "assemblies" if info["kind"] == "assembly" else "parts"
                    dest_dir = os.path.join(files_dir, sub)
                    os.makedirs(dest_dir, exist_ok=True)
                    stored_file = os.path.join(dest_dir, f"{rec_id}_{fname}")
                    shutil.copy2(fpath, stored_file)

                # Geometric names so the engram can retrieve by family word
                # ("plate …", "cube …") instead of an opaque UUID stem.
                _hints = info.get("param_hints") or {}
                if _hints.get("length_mm") and _hints.get("thickness_mm"):
                    _l, _w, _t = (
                        _hints["length_mm"],
                        _hints["width_mm"],
                        _hints["thickness_mm"],
                    )
                    _fam = "cube" if _l == _w == _t else "plate"
                    geo_name = f"{_fam}_{_l:g}x{_w:g}x{_t:g}"
                else:
                    geo_name = os.path.splitext(fname)[0]
                record = {
                    "id": rec_id,
                    "sha256": fhash,
                    "name": geo_name,
                    "filename": fname,
                    "source_path": fpath,
                    "stored_file": stored_file,
                    "kind": info["kind"],
                    "format": info["format"],
                    "features": info.get("features", []),
                    "ngrams": ngrams,
                    "details": info,
                }

                out_dir = asm_dir if info["kind"] == "assembly" else parts_dir
                with open(os.path.join(out_dir, f"{rec_id}.json"), "w", encoding="utf-8") as rf:
                    json.dump(record, rf, indent=2)

                summary_entry = {
                    "id": rec_id,
                    "name": record["name"],
                    "kind": record["kind"],
                    "format": record["format"],
                    "features": record["features"],
                    "source_path": fpath,
                    "param_hints": record.get("details", {}).get("param_hints", {}),
                }
                if info["kind"] == "assembly":
                    stats["accepted_assemblies"] += 1
                    assemblies_index.append(summary_entry)
                else:
                    stats["accepted_parts"] += 1
                    parts_index.append(summary_entry)

                for gram in ngrams:
                    key = f"{info['kind']}|{gram}"
                    if len(engram_table[key]) < 50:
                        engram_table[key].append(rec_id)

                # Pure code-first training entry (image-independent)
                code_corpus_rows.append(json.dumps({
                    "id": rec_id,
                    "name": record["name"],
                    "kind": info["kind"],
                    "format": info["format"],
                    "features": info.get("features", []),
                    "ngrams": ngrams,
                    "code_summary": info,
                }))

    elapsed = round(time.time() - t0, 2)
    index_obj = {
        "schema_version": 1,
        "db_root": os.path.abspath(db_root),
        "elapsed_s": elapsed,
        "stats": dict(stats),
        "parts_count": len(parts_index),
        "assemblies_count": len(assemblies_index),
        "parts": parts_index,
        "assemblies": assemblies_index,
        "rejected_samples": rejected_samples,
    }
    with open(os.path.join(db_root, "index.json"), "w", encoding="utf-8") as f:
        json.dump(index_obj, f, indent=2)

    engram_obj = {
        "schema_version": 1,
        "total_keys": len(engram_table),
        "ngrams": dict(engram_table),
    }
    with open(os.path.join(db_root, "engram_seed.json"), "w", encoding="utf-8") as f:
        json.dump(engram_obj, f, indent=2)
    with open(os.path.join(ngram_dir, "engram_seed.json"), "w", encoding="utf-8") as f:
        json.dump(engram_obj, f, indent=2)
    with open(os.path.join(ngram_dir, "code_corpus.jsonl"), "w", encoding="utf-8") as f:
        if code_corpus_rows:
            f.write("\n".join(code_corpus_rows) + "\n")

    _write_progress(False)
    return index_obj


DEFAULT_CONFIG_PATH = os.path.join("data", "scanner_config.json")


def load_config(path: str = DEFAULT_CONFIG_PATH) -> dict:
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
                if isinstance(cfg, dict):
                    return {
                        "default_db": cfg.get("default_db") or r"E:\CAD_DATABASE",
                        "folders": list(cfg.get("folders") or []),
                        "urls": list(cfg.get("urls") or []),
                    }
        except Exception:
            pass
    return {
        "default_db": r"E:\CAD_DATABASE",
        "folders": ["data/assets", "data/dataset_1000parts"],
        "urls": [],
    }


def save_config(cfg: dict, path: str = DEFAULT_CONFIG_PATH) -> dict:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    clean = {
        "default_db": str(cfg.get("default_db") or r"E:\CAD_DATABASE").strip(),
        "folders": [str(x).strip() for x in (cfg.get("folders") or []) if str(x).strip()],
        "urls": [str(x).strip() for x in (cfg.get("urls") or []) if str(x).strip()],
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(clean, f, indent=2)
    return clean


def fetch_web_source(url: str, staging_dir: str) -> tuple[str | None, str | None]:
    """Resolve a GitHub repo, archive, or direct CAD file URL into staging_dir."""
    import subprocess
    import urllib.parse
    import urllib.request

    url = url.strip()
    if not url.startswith(("http://", "https://")):
        return None, f"unsupported URL scheme: {url}"

    os.makedirs(staging_dir, exist_ok=True)
    slug = hashlib.sha1(url.encode("utf-8")).hexdigest()[:12]
    dest = os.path.join(staging_dir, slug)

    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc.lower()
    path_lower = parsed.path.lower()

    # GitHub repository URL: https://github.com/owner/repo(.git)
    if "github.com" in host and not path_lower.endswith((".zip", ".step", ".stp", ".sldprt", ".sldasm", ".sc", ".fcstd")):
        parts = [p for p in parsed.path.strip("/").split("/") if p]
        if len(parts) >= 2:
            repo_url = f"https://github.com/{parts[0]}/{parts[1].removesuffix('.git')}.git"
            if os.path.isdir(os.path.join(dest, ".git")):
                subprocess.run(["git", "-C", dest, "pull", "--ff-only"], capture_output=True, timeout=60)
                return dest, None
            if os.path.isdir(dest):
                shutil.rmtree(dest, ignore_errors=True)
            proc = subprocess.run(
                ["git", "clone", "--depth", "1", repo_url, dest],
                capture_output=True,
                text=True,
                timeout=120,
            )
            if proc.returncode == 0:
                return dest, None
            # Fallback to archive zip download
            for branch in ("main", "master"):
                zip_url = f"https://github.com/{parts[0]}/{parts[1].removesuffix('.git')}/archive/refs/heads/{branch}.zip"
                try:
                    zip_path = os.path.join(staging_dir, f"{slug}_{branch}.zip")
                    urllib.request.urlretrieve(zip_url, zip_path)
                    with zipfile.ZipFile(zip_path, "r") as zf:
                        zf.extractall(dest)
                    return dest, None
                except Exception:
                    continue
            return None, f"failed to clone or download GitHub repo: {proc.stderr.strip()}"

    # Direct archive or CAD file download
    os.makedirs(dest, exist_ok=True)
    fname = os.path.basename(parsed.path) or f"download_{slug}"
    out_file = os.path.join(dest, fname)
    try:
        urllib.request.urlretrieve(url, out_file)
    except Exception as exc:
        return None, f"download failed ({url}): {exc}"

    if out_file.lower().endswith(".zip"):
        try:
            with zipfile.ZipFile(out_file, "r") as zf:
                zf.extractall(dest)
        except Exception as exc:
            return None, f"zip extract failed ({url}): {exc}"

    return dest, None


def main():
    parser = argparse.ArgumentParser(description="Selective CAD Scanner & Engram DB Builder")
    parser.add_argument("--roots", nargs="*", default=None, help="Folders or drives to scan")
    parser.add_argument("--urls", nargs="*", default=None, help="GitHub or CAD file/zip URLs to fetch and scan")
    parser.add_argument("--db", default=None, help="Target database directory")
    parser.add_argument("--use-config", action="store_true", help="Load folders, urls, and default_db from data/scanner_config.json")
    parser.add_argument("--copy-files", action="store_true", help="Copy accepted CAD files into DB")
    parser.add_argument("--max-files", type=int, default=0, help="Optional cap for quick test scans")
    args = parser.parse_args()

    cfg = load_config()
    db_root = args.db or cfg["default_db"]
    roots = list(args.roots) if args.roots is not None else (list(cfg["folders"]) if args.use_config else ["data"])
    urls = list(args.urls) if args.urls is not None else (list(cfg["urls"]) if args.use_config else [])

    web_errors = []
    if urls:
        staging = os.path.join(db_root, "_web_staging")
        for u in urls:
            staged_dir, err = fetch_web_source(u, staging)
            if staged_dir:
                roots.append(staged_dir)
            elif err:
                web_errors.append({"url": u, "error": err})

    res = scan_folders(roots, db_root, copy_files=args.copy_files, max_files=args.max_files)
    res["web_errors"] = web_errors
    print(json.dumps({
        "db_root": res["db_root"],
        "elapsed_s": res["elapsed_s"],
        "stats": res["stats"],
        "parts_count": res["parts_count"],
        "assemblies_count": res["assemblies_count"],
        "web_errors": web_errors,
    }, indent=2))


if __name__ == "__main__":
    main()
