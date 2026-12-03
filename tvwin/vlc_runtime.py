"""Localiza y prepara el runtime libVLC embebido."""

from __future__ import annotations

import os
from pathlib import Path

from .paths import app_dir, resource_dir


def vlc_dir() -> Path | None:
    candidates = (
        app_dir() / "player" / "vlc",
        app_dir() / "_internal" / "player" / "vlc",
        resource_dir() / "player" / "vlc",
        Path(r"C:\Program Files\VideoLAN\VLC"),
        Path(r"C:\Program Files (x86)\VideoLAN\VLC"),
    )
    for path in candidates:
        if (path / "libvlc.dll").is_file():
            return path
    return None


def prepare_vlc_env() -> Path:
    """Asegura PATH / plugin path antes de `import vlc`."""
    root = vlc_dir()
    if root is None:
        raise FileNotFoundError(
            "No se encontró libVLC. Ejecuta scripts\\fetch_vlc.ps1 "
            "o instala VLC 64-bit."
        )
    # python-vlc busca libvlc.dll en PATH / PYTHON_VLC_MODULE_PATH
    os.environ["PYTHON_VLC_MODULE_PATH"] = str(root)
    os.environ["VLC_PLUGIN_PATH"] = str(root / "plugins")
    path = os.environ.get("PATH", "")
    prefix = str(root)
    if not path.lower().startswith(prefix.lower()):
        os.environ["PATH"] = prefix + os.pathsep + path
    return root
