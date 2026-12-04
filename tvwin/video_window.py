"""Ventana de vídeo (HWND para libVLC) y detección de monitores."""

from __future__ import annotations

import ctypes
import tkinter as tk
from ctypes import wintypes
from dataclasses import dataclass
from typing import Callable

from .paths import asset_path


@dataclass(frozen=True)
class MonitorInfo:
    index: int
    left: int
    top: int
    width: int
    height: int
    primary: bool

    @property
    def label(self) -> str:
        tag = "principal" if self.primary else f"monitor {self.index + 1}"
        return f"{tag} · {self.width}×{self.height}"


def list_monitors() -> list[MonitorInfo]:
    """Enumera monitores en Windows; un único monitor sintético si falla."""
    if os_name_is_not_windows():
        return [MonitorInfo(0, 0, 0, 1280, 720, True)]

    user32 = ctypes.windll.user32
    monitors: list[MonitorInfo] = []

    class RECT(ctypes.Structure):
        _fields_ = [
            ("left", wintypes.LONG),
            ("top", wintypes.LONG),
            ("right", wintypes.LONG),
            ("bottom", wintypes.LONG),
        ]

    class MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", RECT),
            ("rcWork", RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    MonitorEnumProc = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HMONITOR,
        wintypes.HDC,
        ctypes.POINTER(RECT),
        wintypes.LPARAM,
    )

    def _callback(hmon, _hdc, _lprect, _data):  # noqa: ANN001
        info = MONITORINFO()
        info.cbSize = ctypes.sizeof(MONITORINFO)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            r = info.rcMonitor
            monitors.append(
                MonitorInfo(
                    index=len(monitors),
                    left=int(r.left),
                    top=int(r.top),
                    width=int(r.right - r.left),
                    height=int(r.bottom - r.top),
                    primary=bool(info.dwFlags & 1),
                )
            )
        return True

    try:
        user32.EnumDisplayMonitors(0, 0, MonitorEnumProc(_callback), 0)
    except Exception:  # noqa: BLE001
        monitors.clear()

    if not monitors:
        width = user32.GetSystemMetrics(0)
        height = user32.GetSystemMetrics(1)
        monitors.append(MonitorInfo(0, 0, 0, int(width), int(height), True))
    return monitors


def monitor_at(x: int, y: int, monitors: list[MonitorInfo] | None = None) -> MonitorInfo:
    """Monitor que contiene el punto (coordenadas virtuales de escritorio)."""
    mons = monitors if monitors is not None else list_monitors()
    for mon in mons:
        if mon.left <= x < mon.left + mon.width and mon.top <= y < mon.top + mon.height:
            return mon
    return next((m for m in mons if m.primary), mons[0])


def os_name_is_not_windows() -> bool:
    import os

    return os.name != "nt"


class VideoWindow(tk.Toplevel):
    """Ventana dedicada al vídeo; expone HWND del panel de dibujo."""

    def __init__(
        self,
        master: tk.Misc,
        *,
        title: str = "TV-Win",
        slate_color: str = "#000000",
        show_logo: bool = True,
        on_close: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(master)
        self.title(title)
        self.configure(bg=slate_color)
        self._slate_color = slate_color
        self._on_close = on_close
        self._logo_img: tk.PhotoImage | None = None
        self._fullscreen = False
        self._geometry_normal = "960x540"

        self.protocol("WM_DELETE_WINDOW", self._handle_close)
        try:
            ico = asset_path("tv-win.ico")
            if ico.is_file():
                self.iconbitmap(default=str(ico))
        except tk.TclError:
            pass

        self.panel = tk.Frame(self, bg=slate_color, highlightthickness=0)
        self.panel.pack(fill=tk.BOTH, expand=True)

        self._logo_label = tk.Label(self.panel, bg=slate_color, borderwidth=0)
        if show_logo:
            self._place_logo()
        else:
            self._logo_label.place_forget()

        self.geometry(self._geometry_normal)
        self.minsize(480, 270)
        self.update_idletasks()

    def _place_logo(self) -> None:
        for name in ("tv-win-64.png", "tv-win.png"):
            path = asset_path(name)
            if path.is_file():
                try:
                    self._logo_img = tk.PhotoImage(file=str(path))
                    self._logo_label.configure(image=self._logo_img)
                    break
                except tk.TclError:
                    continue
        self._logo_label.place(relx=0.5, rely=0.5, anchor=tk.CENTER)

    def hwnd(self) -> int:
        self.update_idletasks()
        return int(self.panel.winfo_id())

    def set_title_channel(self, name: str) -> None:
        self.title(f"TV-Win · {name}" if name else "TV-Win")

    def show_slate(self) -> None:
        """Muestra el fondo (logo) cuando no hay vídeo."""
        if self._logo_img is not None:
            self._logo_label.place(relx=0.5, rely=0.5, anchor=tk.CENTER)
        self.panel.configure(bg=self._slate_color)
        self._logo_label.configure(bg=self._slate_color)
        self.lift()

    def hide_slate(self) -> None:
        self._logo_label.place_forget()

    def place_on_monitor(self, monitor: MonitorInfo, *, fullscreen: bool = True) -> None:
        self.deiconify()
        self.geometry(f"{monitor.width}x{monitor.height}+{monitor.left}+{monitor.top}")
        self.update_idletasks()
        if fullscreen:
            self.set_fullscreen(True)
        else:
            self.set_fullscreen(False)

    def place_windowed(self, geometry: str = "80%") -> None:
        self.set_fullscreen(False)
        self.deiconify()
        monitors = list_monitors()
        # Si la ventana ya está en un monitor, conservar ese; si no, el principal.
        try:
            self.update_idletasks()
            cx = int(self.winfo_rootx()) + max(1, int(self.winfo_width())) // 2
            cy = int(self.winfo_rooty()) + max(1, int(self.winfo_height())) // 2
            target = monitor_at(cx, cy, monitors)
        except tk.TclError:
            target = next((m for m in monitors if m.primary), monitors[0])
        pct = 80
        raw = (geometry or "80%").strip()
        if raw.endswith("%"):
            try:
                pct = max(40, min(100, int(raw[:-1])))
            except ValueError:
                pct = 80
            w = int(target.width * pct / 100)
            h = int(target.height * pct / 100)
        else:
            w, h = 960, 540
        x = target.left + max(0, (target.width - w) // 2)
        y = target.top + max(0, (target.height - h) // 2)
        self._geometry_normal = f"{w}x{h}+{x}+{y}"
        self.geometry(self._geometry_normal)

    def current_monitor(self) -> MonitorInfo:
        """Monitor donde está ahora el centro de la ventana de vídeo."""
        monitors = list_monitors()
        try:
            self.update_idletasks()
            cx = int(self.winfo_rootx()) + max(1, int(self.winfo_width())) // 2
            cy = int(self.winfo_rooty()) + max(1, int(self.winfo_height())) // 2
            return monitor_at(cx, cy, monitors)
        except tk.TclError:
            return next((m for m in monitors if m.primary), monitors[0])

    def set_fullscreen(self, enabled: bool) -> None:
        """Pantalla completa en el monitor actual (no salta al de proyección)."""
        if enabled == self._fullscreen and enabled:
            return
        if enabled:
            # Guardar geometría ventana antes de FS.
            if not self._fullscreen:
                try:
                    self.update_idletasks()
                    self._geometry_normal = (
                        f"{max(480, int(self.winfo_width()))}x"
                        f"{max(270, int(self.winfo_height()))}+"
                        f"{int(self.winfo_rootx())}+{int(self.winfo_rooty())}"
                    )
                except tk.TclError:
                    pass
            mon = self.current_monitor()
            # Anclar al monitor actual ANTES de -fullscreen: en Windows multi-monitor
            # Tk suele mandar FS al principal si no está ya en el destino.
            try:
                self.attributes("-fullscreen", False)
            except tk.TclError:
                pass
            self.geometry(f"{mon.width}x{mon.height}+{mon.left}+{mon.top}")
            self.update_idletasks()
            self._fullscreen = True
            try:
                self.attributes("-fullscreen", True)
            except tk.TclError:
                self.state("zoomed")
            return

        self._fullscreen = False
        try:
            self.attributes("-fullscreen", False)
        except tk.TclError:
            try:
                self.state("normal")
            except tk.TclError:
                pass
        self.geometry(self._geometry_normal)
        self.update_idletasks()

    def toggle_fullscreen(self) -> bool:
        self.set_fullscreen(not self._fullscreen)
        return self._fullscreen

    def _handle_close(self) -> None:
        if self._on_close is not None:
            self._on_close()
        else:
            self.withdraw()
