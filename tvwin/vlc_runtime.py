"""Localiza y prepara el runtime libVLC embebido."""

from __future__ import annotations

import ctypes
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
        if (path / "libvlc.dll").is_file() and (path / "plugins").is_dir():
            return path
    return None


def _unblock_file(path: Path) -> None:
    """Quita Zone.Identifier (Mark of the Web) tras extraer un ZIP."""
    if os.name != "nt" or not path.is_file():
        return
    try:
        os.remove(f"{path}:Zone.Identifier")
    except OSError:
        pass


def _unblock_vlc_tree(root: Path) -> None:
    for dll in root.glob("*.dll"):
        _unblock_file(dll)
    plugins = root / "plugins"
    if plugins.is_dir():
        for dll in plugins.rglob("*.dll"):
            _unblock_file(dll)


def prepare_vlc_env() -> Path:
    """Asegura PATH / plugin path / DLL dirs antes de `import vlc`."""
    root = vlc_dir()
    if root is None:
        searched = [
            app_dir() / "player" / "vlc",
            app_dir() / "_internal" / "player" / "vlc",
            resource_dir() / "player" / "vlc",
        ]
        detail = "\n".join(f"  - {p}" for p in searched)
        raise FileNotFoundError(
            "No se encontró libVLC junto a TV-Win.\n"
            "Buscado en:\n"
            f"{detail}\n\n"
            "Vuelve a extraer el ZIP completo (debe existir player\\vlc\\libvlc.dll\n"
            "y la carpeta player\\vlc\\plugins)."
        )

    _unblock_vlc_tree(root)
    lib = root / "libvlc.dll"

    # python-vlc: LIB_PATH evita que find_library coja el libvlc.dll huérfano
    # que PyInstaller deja en _internal/ (sin carpeta plugins).
    os.environ["PYTHON_VLC_LIB_PATH"] = str(lib)
    os.environ["PYTHON_VLC_MODULE_PATH"] = str(root)
    os.environ["VLC_PLUGIN_PATH"] = str(root / "plugins")

    path = os.environ.get("PATH", "")
    prefix = str(root)
    parts = [p for p in path.split(os.pathsep) if p]
    if not any(p.lower() == prefix.lower() for p in parts):
        os.environ["PATH"] = prefix + os.pathsep + path

    if os.name == "nt":
        try:
            ctypes.windll.kernel32.SetDllDirectoryW(str(root))
        except Exception:  # noqa: BLE001
            pass
        if hasattr(os, "add_dll_directory"):
            try:
                os.add_dll_directory(str(root))
            except (FileNotFoundError, OSError):
                pass

    return root
