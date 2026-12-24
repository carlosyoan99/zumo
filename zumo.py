#!/usr/bin/env python3
"""Punto de entrada de Zumo.

Antes de importar yt-dlp, decide si debe usar la copia privada actualizada
(~/.local/share/zumo/pylibs) o la del sistema, quedándose siempre con la más nueva.
"""
from __future__ import annotations

import importlib.metadata
import os
import re
import sys
from pathlib import Path


def _version_tuple(text: str) -> tuple[int, ...]:
    parts = [int(x) for x in re.findall(r"\d+", text or "")]
    return tuple(parts) if parts else (0,)


def _prepend_private_pylibs() -> None:
    data_dir = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share")) / "zumo"
    pylibs = data_dir / "pylibs"
    version_file = pylibs / "yt_dlp" / "version.py"
    if not version_file.is_file():
        return
    try:
        match = re.search(r"__version__\s*=\s*['\"]([^'\"]+)['\"]", version_file.read_text(encoding="utf-8"))
        private_version = match.group(1) if match else ""
        try:
            system_version = importlib.metadata.version("yt-dlp")
        except importlib.metadata.PackageNotFoundError:
            system_version = ""
    except Exception:
        private_version, system_version = "", ""
    if private_version and (not system_version or _version_tuple(private_version) >= _version_tuple(system_version)):
        sys.path.insert(0, str(pylibs))


if __name__ == "__main__":
    _prepend_private_pylibs()
    from zumo_ui import main

    raise SystemExit(main(sys.argv))
