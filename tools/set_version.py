"""Schreibt version.py aus HOPGRID_VERSION (z. B. 'v0.8.0' oder '0.8.0'), falls gesetzt."""
import os
import pathlib
import re

value = os.environ.get("HOPGRID_VERSION", "").strip().lstrip("vV")
if re.fullmatch(r"\d+(\.\d+){0,2}", value):
    path = pathlib.Path(__file__).resolve().parent.parent / "version.py"
    path.write_text("# Wird beim Build aus dem Git-Tag gesetzt (HOPGRID_VERSION).\n"
                    f'VERSION = "{value}"\n', encoding="utf-8")
    print(f"Version {value}")
