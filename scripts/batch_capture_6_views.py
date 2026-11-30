#!/usr/bin/env python3
"""
batch_capture_6_views.py
========================
Automated 6-angle canonical snapshot & multi-view generator for CAD models
(STEP, STP, STL, OBJ).

Generates training images matching CadForge's vision-to-CAD pairing rules:
  <part>-front.png
  <part>-back.png
  <part>-left.png
  <part>-right.png
  <part>-top.png
  <part>-bottom.png
  <part>-iso.png
  <part>-sheet.png (optional combined multi-view engineering layout)

Requirements:
  pip install trimesh matplotlib numpy
  FreeCAD (freecadcmd.exe) for STEP / STP files
"""

import os
import sys
import argparse
import tempfile
import subprocess
from pathlib import Path
import numpy as np

# Use non-interactive backend for matplotlib
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from mpl_toolkits.mplot3d.art3d import Poly3DCollection

try:
    import trimesh
except ImportError:
    print("Error: 'trimesh' is required. Run: pip install trimesh")
    sys.exit(1)


# Canonical 6 orthographic view angles (elev, azim) + isometric
# Matplotlib 3D coordinate convention:
#   X: horizontal right
#   Y: into the page / depth
#   Z: vertical up
VIEW_DEFINITIONS = {
    "front":  {"elev": 0.0,      "azim": -90.0, "label": "Front View"},
    "back":   {"elev": 0.0,      "azim": 90.0,  "label": "Back View"},
    "left":   {"elev": 0.0,      "azim": 180.0, "label": "Left View"},
    "right":  {"elev": 0.0,      "azim": 0.0,   "label": "Right View"},
    "top":    {"elev": 90.0,     "azim": -90.0, "label": "Top View"},
    "bottom": {"elev": -90.0,    "azim": -90.0, "label": "Bottom View"},
    "iso":    {"elev": 35.264,   "azim": 45.0,  "label": "Isometric View"},
}

FREECAD_DEFAULT_PATHS = [
    r"C:\Program Files\FreeCAD 1.1\bin\freecadcmd.exe",
    r"C:\Program Files\FreeCAD 1.0\bin\freecadcmd.exe",
    r"C:\Program Files\FreeCAD 0.21\bin\freecadcmd.exe",
    r"C:\Program Files\FreeCAD 0.20\bin\freecadcmd.exe",
]


def find_freecad(custom_path=None):
    if custom_path and os.path.isfile(custom_path):
        return custom_path
    for p in FREECAD_DEFAULT_PATHS:
        if os.path.isfile(p):
            return p
    # Check PATH
    import shutil
    for name in ["freecadcmd", "FreeCADCmd", "freecad"]:
        found = shutil.which(name)
        if found:
            return found
    return None


def convert_step_to_stl(step_file: Path, stl_file: Path, freecad_path: str):
    """Converts a STEP/STP file to an STL file using headless FreeCAD."""
    step_abs = str(step_file.resolve()).replace('\\', '/')
    stl_abs = str(stl_file.resolve()).replace('\\', '/')
    script_content = f"""import sys
import Part
import Mesh

try:
    shape = Part.read("{step_abs}")
    t = shape.tessellate(0.05)
    if len(t[1]) == 0:
        sys.stderr.write("Shape yielded 0 facets from tessellation\\n")
        sys.exit(1)
    m = Mesh.Mesh()
    m.addFacets(t)
    m.write("{stl_abs}")
    sys.exit(0)
except Exception as e:
    sys.stderr.write(f"FREECAD_EXPORT_ERROR: {{e}}\\n")
    sys.exit(1)
"""
    tf = tempfile.NamedTemporaryFile("w", suffix=".py", delete=False)
    tf.write(script_content)
    tf.close()
    temp_script = tf.name

    try:
        proc = subprocess.run(
            [freecad_path, temp_script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        if not stl_file.exists() or stl_file.stat().st_size == 0:
            raise RuntimeError(f"FreeCAD conversion failed (code {proc.returncode}): {proc.stderr}\n{proc.stdout}")
    finally:
        if os.path.exists(temp_script):
            os.remove(temp_script)


def load_mesh(file_path: Path, freecad_path: str = None) -> trimesh.Trimesh:
    """Loads a CAD file (.stl, .obj, .step, .stp) and returns a trimesh.Trimesh object."""
    suffix = file_path.suffix.lower()
    if suffix in [".stl", ".obj", ".ply"]:
        mesh = trimesh.load(str(file_path.resolve()))
    elif suffix in [".step", ".stp"]:
        # Check if a sibling STL exists first (e.g. plate.stl for plate.step)
        sibling_stl = file_path.with_suffix(".stl")
        if sibling_stl.exists() and sibling_stl.stat().st_size > 0:
            mesh = trimesh.load(str(sibling_stl.resolve()))
        else:
            if not freecad_path:
                raise FileNotFoundError("FreeCAD is required to convert STEP files. Please install FreeCAD.")
            tmp = tempfile.NamedTemporaryFile(suffix=".stl", delete=False)
            tmp_stl = Path(tmp.name)
            tmp.close()
            try:
                convert_step_to_stl(file_path, tmp_stl, freecad_path)
                mesh = trimesh.load(str(tmp_stl.resolve()))
            finally:
                if tmp_stl.exists():
                    tmp_stl.unlink()
    else:
        raise ValueError(f"Unsupported file format: {suffix}")

    if isinstance(mesh, trimesh.Scene):
        # Flatten scenes into a single Trimesh
        mesh = trimesh.util.concatenate([g for g in mesh.geometry.values() if isinstance(g, trimesh.Trimesh)])

    return mesh


def render_single_view(
    vertices: np.ndarray,
    faces: np.ndarray,
    face_colors: np.ndarray,
    elev: float,
    azim: float,
    output_path: Path,
    resolution: int = 512,
    transparent: bool = False,
):
    """Renders a single orthographic perspective of the mesh with CAD shading."""
    dpi = 100
    figsize = resolution / dpi
    fig = plt.figure(figsize=(figsize, figsize), dpi=dpi)
    ax = fig.add_subplot(111, projection="3d", proj_type="ortho")

    # Add mesh with shaded faces and subtle edge outlines
    poly = Poly3DCollection(
        vertices[faces],
        facecolors=face_colors,
        edgecolors="#222831",
        linewidths=0.35,
        alpha=1.0,
    )
    ax.add_collection3d(poly)

    # Frame bounds with 10% margin
    ax.set_xlim(-0.55, 0.55)
    ax.set_ylim(-0.55, 0.55)
    ax.set_zlim(-0.55, 0.55)
    ax.axis("off")
    ax.view_init(elev=elev, azim=azim)

    plt.subplots_adjust(left=0, right=1, bottom=0, top=1)
    
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(
        str(output_path),
        dpi=dpi,
        bbox_inches="tight",
        pad_inches=0.01,
        transparent=transparent,
        facecolor="none" if transparent else "white",
    )
    plt.close(fig)


def render_engineering_sheet(
    vertices: np.ndarray,
    faces: np.ndarray,
    face_colors: np.ndarray,
    part_name: str,
    output_path: Path,
    resolution: int = 1200,
):
    """Generates a combined 6-view + isometric engineering sheet layout."""
    dpi = 100
    w_inch = resolution / dpi
    h_inch = (resolution * 0.75) / dpi
    fig = plt.figure(figsize=(w_inch, h_inch), dpi=dpi, facecolor="#f8f9fa")

    fig.suptitle(f"CAD Component Multi-View Sheet: {part_name}", fontsize=16, fontweight="bold", y=0.96)

    # Grid: 2 rows x 4 columns
    # Row 1: Top, Front, Bottom, Iso
    # Row 2: Left, Back, Right, Blank/Info
    layout = [
        (1, 4, 1, "top"),
        (1, 4, 2, "front"),
        (1, 4, 3, "bottom"),
        (1, 4, 4, "iso"),
        (2, 4, 5, "left"),
        (2, 4, 6, "back"),
        (2, 4, 7, "right"),
    ]

    for row, col, idx, view_key in layout:
        vdef = VIEW_DEFINITIONS[view_key]
        ax = fig.add_subplot(2, 4, idx, projection="3d", proj_type="ortho")
        poly = Poly3DCollection(
            vertices[faces],
            facecolors=face_colors,
            edgecolors="#222831",
            linewidths=0.3,
            alpha=1.0,
        )
        ax.add_collection3d(poly)
        ax.set_xlim(-0.55, 0.55)
        ax.set_ylim(-0.55, 0.55)
        ax.set_zlim(-0.55, 0.55)
        ax.axis("off")
        ax.view_init(elev=vdef["elev"], azim=vdef["azim"])
        ax.set_title(vdef["label"], fontsize=11, fontweight="semibold", pad=2)

    # Subplot 8: Specification block
    ax_info = fig.add_subplot(2, 4, 8)
    ax_info.axis("off")
    info_text = (
        f"PART: {part_name}\n"
        f"FACETS: {len(faces):,}\n"
        f"VERTICES: {len(vertices):,}\n"
        f"PROJECTION: Orthographic\n"
        f"ANGLES: 6 Canonical + Iso\n"
        f"STANDARD: CadForge Vision Dataset"
    )
    ax_info.text(
        0.1, 0.5, info_text,
        fontsize=10, family="monospace",
        verticalalignment="center",
        bbox=dict(boxstyle="round,pad=0.8", facecolor="#ffffff", edgecolor="#ced4da", linewidth=1.5),
    )

    plt.tight_layout(rect=[0.02, 0.02, 0.98, 0.93])
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(str(output_path), dpi=dpi, facecolor="#f8f9fa")
    plt.close(fig)


def process_cad_file(
    file_path: Path,
    output_dir: Path = None,
    views: list = None,
    resolution: int = 512,
    generate_sheet: bool = True,
    freecad_path: str = None,
    transparent: bool = False,
):
    """Processes a single CAD model and renders all requested canonical views."""
    print(f"\n[Processing] {file_path.name}")
    if views is None:
        views = list(VIEW_DEFINITIONS.keys())

    if output_dir is None:
        output_dir = file_path.parent

    # Load and normalize mesh
    try:
        mesh = load_mesh(file_path, freecad_path)
    except Exception as e:
        print(f"  [ERROR] Failed to load {file_path.name}: {e}")
        return []

    if len(mesh.faces) == 0:
        print(f"  [WARNING] Mesh {file_path.name} has 0 faces, skipping.")
        return []

    # Center at centroid and scale to unit bounds
    mesh.vertices -= mesh.bounding_box.centroid
    scale = np.max(mesh.extents)
    if scale > 1e-6:
        mesh.vertices /= scale
    vertices = mesh.vertices
    faces = mesh.faces
    normals = mesh.face_normals

    # Dual directional lighting (Key Light + Fill Light) for realistic CAD shading
    key_light = np.array([0.5, -0.7, 0.8])
    key_light /= np.linalg.norm(key_light)
    fill_light = np.array([-0.5, 0.6, 0.4])
    fill_light /= np.linalg.norm(fill_light)

    key_intensity = np.clip(np.dot(normals, key_light), 0.0, 1.0) * 0.75
    fill_intensity = np.clip(np.dot(normals, fill_light), 0.0, 1.0) * 0.25
    ambient = 0.25

    total_intensity = np.clip(key_intensity + fill_intensity + ambient, 0.2, 1.0)
    base_color = np.array([0.62, 0.70, 0.80])  # Clean engineering slate blue
    face_colors = total_intensity[:, None] * base_color

    stem = file_path.stem
    rendered_files = []

    # Render each canonical view
    for view_key in views:
        if view_key not in VIEW_DEFINITIONS:
            continue
        vdef = VIEW_DEFINITIONS[view_key]
        out_filename = f"{stem}-{view_key}.png"
        out_path = output_dir / out_filename
        render_single_view(
            vertices,
            faces,
            face_colors,
            vdef["elev"],
            vdef["azim"],
            out_path,
            resolution=resolution,
            transparent=transparent,
        )
        rendered_files.append(out_path)
        print(f"  + Rendered view [{view_key}]: {out_filename}")

    # Generate multi-view engineering sheet
    if generate_sheet:
        sheet_path = output_dir / f"{stem}-sheet.png"
        render_engineering_sheet(
            vertices,
            faces,
            face_colors,
            stem,
            sheet_path,
            resolution=max(1200, resolution * 2),
        )
        rendered_files.append(sheet_path)
        print(f"  + Rendered engineering sheet: {stem}-sheet.png")

    return rendered_files


def main():
    parser = argparse.ArgumentParser(
        description="Batch capture 6 canonical orthographic angles + isometric view for CAD files."
    )
    parser.add_argument(
        "-i", "--input",
        type=str,
        default="samples",
        help="Path to a CAD file or directory containing CAD files (.step, .stp, .stl, .obj)",
    )
    parser.add_argument(
        "-o", "--output",
        type=str,
        default=None,
        help="Output directory (defaults to alongside input files)",
    )
    parser.add_argument(
        "--views",
        nargs="+",
        default=["front", "back", "left", "right", "top", "bottom", "iso"],
        help="List of views to generate",
    )
    parser.add_argument(
        "--resolution",
        type=int,
        default=512,
        help="Resolution in pixels per side for individual view images (default 512)",
    )
    parser.add_argument(
        "--sheet",
        action="store_true",
        default=True,
        help="Generate a 6-view + iso combined engineering sheet (default: True)",
    )
    parser.add_argument(
        "--no-sheet",
        action="store_false",
        dest="sheet",
        help="Disable engineering sheet generation",
    )
    parser.add_argument(
        "--freecad",
        type=str,
        default=None,
        help="Path to freecadcmd.exe executable",
    )
    parser.add_argument(
        "--transparent",
        action="store_true",
        default=False,
        help="Render images with transparent backgrounds instead of white",
    )

    args = parser.parse_args()

    freecad_path = find_freecad(args.freecad)
    if freecad_path:
        print(f"[FreeCAD] Detected engine: {freecad_path}")
    else:
        print("[FreeCAD] Note: FreeCAD not found. Only .stl / .obj files can be rendered.")

    input_path = Path(args.input)
    if not input_path.exists():
        print(f"Error: Input path does not exist: {input_path}")
        sys.exit(1)

    out_dir = Path(args.output) if args.output else None

    # Collect CAD files
    supported_exts = {".step", ".stp", ".stl", ".obj"}
    cad_files = []
    if input_path.is_file():
        if input_path.suffix.lower() in supported_exts:
            cad_files.append(input_path)
    else:
        for ext in supported_exts:
            cad_files.extend(input_path.rglob(f"*{ext}"))
            cad_files.extend(input_path.rglob(f"*{ext.upper()}"))

    # Deduplicate
    cad_files = sorted(list(set(cad_files)))

    if not cad_files:
        print(f"No CAD files found with supported extensions ({', '.join(supported_exts)}) in {input_path}")
        return

    print(f"Found {len(cad_files)} CAD model(s) to process.")
    total_rendered = 0
    for cf in cad_files:
        imgs = process_cad_file(
            cf,
            output_dir=out_dir,
            views=args.views,
            resolution=args.resolution,
            generate_sheet=args.sheet,
            freecad_path=freecad_path,
            transparent=args.transparent,
        )
        total_rendered += len(imgs)

    print(f"\n[Done] Successfully generated {total_rendered} CAD view images across {len(cad_files)} models.")


if __name__ == "__main__":
    main()
