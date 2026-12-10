#!/usr/bin/env python3
"""SolidWorks Command Dictionary & Hit-Rate Lookup helper.

Loads `sw_commands_db.json` (preferring the copy bundled alongside the model
weights in `models/qwen3-vl-4b-bnb4bit/sw_commands_db.json`) and formats a
concise command + syntax primer for injection into training and inference.
"""

import json
import os
from pathlib import Path


def find_db_path(model_dir=None) -> Path | None:
    candidates = []
    if model_dir:
        candidates.append(Path(model_dir) / "sw_commands_db.json")
    candidates.extend([
        Path("models/qwen3-vl-4b-bnb4bit/sw_commands_db.json"),
        Path("data/sw_commands_db.json"),
        Path(__file__).resolve().parent.parent / "data" / "sw_commands_db.json",
    ])
    for c in candidates:
        if c.is_file():
            return c
    return None


def load_commands(model_dir=None) -> list[dict]:
    path = find_db_path(model_dir)
    if not path:
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        cmds = data.get("commands", [])
        return sorted(cmds, key=lambda c: c.get("usage_hit_rate_pct", 0.0), reverse=True)
    except Exception:
        return []


def build_primer(model_dir=None, max_commands: int = 10) -> str:
    """Compact prompt primer summarizing top SolidWorks ops, hit rates, and SolidCraft MCP."""
    cmds = load_commands(model_dir)[:max_commands]
    if not cmds:
        return ""
    lines = ["Supported CAD/SolidWorks operations (by usage %):"]
    for c in cmds:
        where = "/".join(c.get("where_to_use", []))
        lines.append(
            f"- {c.get('cadforge_op')} [{c.get('usage_hit_rate_pct', 0):.0f}%, {where}]: {c.get('ui_name')}"
        )
    sc_candidates = [
        Path(model_dir) / "solidcraft_commands_db.json" if model_dir else None,
        Path("data/solidcraft_commands_db.json"),
        Path(__file__).resolve().parent.parent / "data" / "solidcraft_commands_db.json",
    ]
    for sc in sc_candidates:
        if sc and sc.is_file():
            lines.append(
                "SolidCraft MCP target: mm/deg units, XY base plane (+Z extrude), "
                "batch stages (sketch -> solid.extrude -> solid.fillet/shell -> solid.hole/pattern -> measure)."
            )
            break
    return "\n".join(lines)
