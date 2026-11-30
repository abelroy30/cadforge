import os
from pathlib import Path

def count_cad_files(root_dir):
    p = Path(root_dir)
    if not p.exists():
        return 0, []
    cad_exts = {".sldprt", ".step", ".stp", ".stl"}
    matches = []
    try:
        for f in p.rglob("*"):
            try:
                if f.is_file() and f.suffix.lower() in cad_exts:
                    matches.append(str(f))
            except (PermissionError, OSError):
                continue
    except (PermissionError, OSError):
        pass
    return len(matches), matches

dirs = [
    r"C:\Program Files\Dassault Systemes",
    r"C:\ProgramData\SOLIDWORKS",
    r"C:\Users\terminator\Desktop",
    r"C:\Users\terminator\Downloads",
]

total = 0
all_files = []
for d in dirs:
    count, files = count_cad_files(d)
    print(f"Directory: {d} -> {count} CAD parts found")
    total += count
    all_files.extend(files)

print(f"\nTOTAL CAD PARTS DISCOVERED ACROSS MACHINE: {total}")
with open("data/all_discovered_cad_files.txt", "w", encoding="utf-8") as f:
    for item in all_files:
        f.write(item + "\n")
print("Saved file list to data/all_discovered_cad_files.txt")
