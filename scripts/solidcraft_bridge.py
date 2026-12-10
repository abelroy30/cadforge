#!/usr/bin/env python3
"""Bridge between CadForge Studio (program JSON / prompts / images) and SolidCraft CLI/MCP.

Translates a CadForge parametric program JSON:
    {"version": 1, "units": "mm", "ops": [...]}
into a SolidCraft command batch script and runs it via solidcraft-cli.exe.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile

DEFAULT_CLI = r"C:\Program Files\SolidCraft\solidcraft-cli.exe"


def find_solidcraft_cli() -> str | None:
    env_cli = os.environ.get("SOLIDCRAFT_CLI")
    if env_cli and os.path.isfile(env_cli):
        return env_cli
    if os.path.isfile(DEFAULT_CLI):
        return DEFAULT_CLI
    return shutil.which("solidcraft-cli")


def _circle_center_and_radius(profile: dict):
    c = profile.get("center", [0.0, 0.0, 0.0])
    cx = float(c[0]) if len(c) > 0 else 0.0
    cy = float(c[1]) if len(c) > 1 else 0.0
    if "radius" in profile:
        r = float(profile["radius"])
    else:
        r = float(profile.get("diameter", 10.0)) / 2.0
    return [cx, cy], max(0.1, r)


def program_to_solidcraft_commands(program: dict) -> list[dict]:
    """Convert CadForge ops JSON into a SolidCraft batch command sequence."""
    cmds = []
    sketch_idx = 0
    body_height = 0.0

    for op in program.get("ops", []):
        if not isinstance(op, dict):
            continue
        kind = op.get("op", "")

        if kind == "extrude":
            sketch_idx += 1
            dist = float(op.get("distance", 10.0))
            body_height = max(body_height, dist)
            prof = op.get("profile", {}) or {}
            shape = prof.get("shape", "polygon")

            cmds.append({"command": "sketch.create", "params": {"plane": "XY"}})
            if shape == "circle":
                center, r = _circle_center_and_radius(prof)
                cmds.append({
                    "command": "sketch.circle.center",
                    "params": {"center": center, "radius": r},
                })
            else:
                pts = prof.get("points") or [[0, 0, 0], [40, 0, 0], [40, 30, 0], [0, 30, 0]]
                xs = [float(p[0]) for p in pts]
                ys = [float(p[1]) for p in pts]
                cx = (min(xs) + max(xs)) / 2.0
                cy = (min(ys) + max(ys)) / 2.0
                hx = max(0.5, (max(xs) - min(xs)) / 2.0)
                hy = max(0.5, (max(ys) - min(ys)) / 2.0)
                cmds.append({
                    "command": "sketch.rectangle.center",
                    "params": {"center": [cx, cy], "corner": [cx + hx, cy + hy]},
                })
            cmds.append({"command": "sketch.finish", "params": {}})
            cmds.append({
                "command": "solid.extrude",
                "params": {
                    "distance": str(dist),
                    "operation": "new_body" if sketch_idx == 1 else "join",
                },
            })

        elif kind in ("hole", "hole_pattern"):
            diam = float(op.get("diameter", 6.0))
            positions = op.get("positions") if kind == "hole_pattern" else [op.get("at", [0.0, 0.0, 0.0])]
            if not positions:
                positions = [[0.0, 0.0, 0.0]]
            cmds.append({"command": "sketch.create", "params": {"plane": "XY", "offset": str(body_height or 10.0)}})
            for pos in positions:
                px = float(pos[0]) if len(pos) > 0 else 0.0
                py = float(pos[1]) if len(pos) > 1 else 0.0
                cmds.append({
                    "command": "sketch.circle.center",
                    "params": {"center": [px, py], "radius": max(0.1, diam / 2.0)},
                })
            cmds.append({"command": "sketch.finish", "params": {}})
            cmds.append({
                "command": "solid.extrude",
                "params": {
                    "distance": str(-(body_height or 10.0) - 2.0),
                    "operation": "cut",
                },
            })

        elif kind == "fillet":
            radius = float(op.get("radius", 1.0))
            edges = op.get("edges") or []
            if edges:
                cmds.append({
                    "command": "solid.fillet",
                    "params": {"edges": edges, "radius": str(radius)},
                })

    return cmds


def run_in_solidcraft(program: dict, out_path: str | None = None, save_path: str | None = None) -> dict:
    cli = find_solidcraft_cli()
    if not cli:
        return {"ok": False, "error": "solidcraft-cli.exe not found"}

    commands = program_to_solidcraft_commands(program)
    if not commands:
        return {"ok": False, "error": "no translatable SolidCraft commands in program"}

    script = {"commands": commands}
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
        json.dump(script, tf, indent=2)
        script_path = tf.name

    try:
        args = [cli, "run", script_path, "--results", "--quiet"]
        if out_path:
            args.extend(["--out", out_path])
        if save_path:
            args.extend(["--save", save_path])
        proc = subprocess.run(args, capture_output=True, text=True, timeout=60)
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "cli": cli,
            "commands_count": len(commands),
            "commands": commands,
            "out": out_path,
            "save": save_path,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
        }
    finally:
        try:
            os.remove(script_path)
        except OSError:
            pass


def main():
    parser = argparse.ArgumentParser(description="CadForge -> SolidCraft CLI/MCP Bridge")
    parser.add_argument("--status", action="store_true", help="Check SolidCraft installation status")
    parser.add_argument("--program", help="Path to CadForge program JSON file (or - for stdin)")
    parser.add_argument("--out", help="Optional output CAD/mesh path (.step, .stl, .3mf)")
    parser.add_argument("--save", help="Optional output .sc SolidCraft design path")
    args = parser.parse_args()

    cli = find_solidcraft_cli()
    if args.status:
        print(json.dumps({
            "installed": cli is not None,
            "cli_path": cli,
            "mcp_args": ["mcp"] if cli else [],
        }))
        return

    if args.program:
        if args.program == "-":
            program = json.load(sys.stdin)
        else:
            with open(args.program, "r", encoding="utf-8") as f:
                program = json.load(f)
        res = run_in_solidcraft(program, out_path=args.out, save_path=args.save)
        print(json.dumps(res))
        sys.exit(0 if res.get("ok") else 1)

    parser.print_help()


if __name__ == "__main__":
    main()
