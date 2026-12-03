"""Reproductor TV-Win: libVLC embebido + Streamlink/ffmpeg para Atresplayer."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterator

from .channels import Channel
from .paths import vendor_ffmpeg
from .video_window import MonitorInfo, VideoWindow, list_monitors
from .vlc_player import VlcEngine

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/137.0.0.0 Safari/537.36"
)


class PlayerError(RuntimeError):
    pass


@contextmanager
def _hidden_console_subprocesses() -> Iterator[None]:
    if os.name != "nt":
        yield
        return

    original = subprocess.Popen

    def patched(*args: Any, **kwargs: Any):  # noqa: ANN401
        flags = kwargs.get("creationflags", 0) or 0
        kwargs["creationflags"] = flags | _CREATE_NO_WINDOW
        startupinfo = kwargs.get("startupinfo")
        if startupinfo is None:
            startupinfo = subprocess.STARTUPINFO()
            kwargs["startupinfo"] = startupinfo
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW  # type: ignore[attr-defined]
        startupinfo.wShowWindow = 0  # SW_HIDE
        return original(*args, **kwargs)

    subprocess.Popen = patched  # type: ignore[misc, assignment]
    try:
        yield
    finally:
        subprocess.Popen = original  # type: ignore[misc]


@dataclass
class PlayerOptions:
    geometry: str = "80%"
    fullscreen: bool = False
    projection: bool = False
    monitor_index: int = 0
    slate_color: str = "#000000"
    show_slate_logo: bool = True


class _TsRelay:
    """Sirve un MPEG-TS en vivo por HTTP local para que libVLC lo reproduzca."""

    def __init__(self) -> None:
        self._chunks: list[bytes] = []
        self._cond = threading.Condition()
        self._closed = False
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.url = ""

    def start(self) -> str:
        relay = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Type", "video/mp2t")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                index = 0
                try:
                    while True:
                        with relay._cond:
                            while index >= len(relay._chunks) and not relay._closed:
                                relay._cond.wait(timeout=1.0)
                            if index >= len(relay._chunks):
                                if relay._closed:
                                    break
                                continue
                            chunk = relay._chunks[index]
                            index += 1
                        self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

            def log_message(self, *_args: Any) -> None:  # noqa: ANN401
                return

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()

        self._server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.url = f"http://127.0.0.1:{port}/live.ts"
        return self.url

    def push(self, data: bytes) -> None:
        if not data:
            return
        with self._cond:
            self._chunks.append(data)
            # limitar RAM (~32 MB)
            total = sum(len(c) for c in self._chunks)
            while total > 32 * 1024 * 1024 and len(self._chunks) > 8:
                dropped = self._chunks.pop(0)
                total -= len(dropped)
            self._cond.notify_all()

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        if self._server is not None:
            try:
                self._server.shutdown()
            except Exception:  # noqa: BLE001
                pass
            try:
                self._server.server_close()
            except Exception:  # noqa: BLE001
                pass
        self._server = None


class StreamPlayer:
    def __init__(
        self,
        options: PlayerOptions | None = None,
        *,
        master: Any = None,
        on_window_close: Callable[[], None] | None = None,
    ) -> None:
        self.options = options or PlayerOptions()
        self._master = master
        self._on_window_close = on_window_close
        self._engine: VlcEngine | None = None
        self._window: VideoWindow | None = None
        self._last_channel: Channel | None = None
        self._last_media_url: str | None = None
        self._piped = False
        self._relay: _TsRelay | None = None
        self._relay_stop = threading.Event()
        self._relay_thread: threading.Thread | None = None
        self._stream_fd: Any | None = None
        self._ui_lock = threading.Lock()
        self._watch_stop = threading.Event()
        self._watch_stop.set()
        self._watch_thread: threading.Thread | None = None
        self._reconnect_lock = threading.Lock()
        self._want_live = False

        try:
            self._engine = VlcEngine()
        except FileNotFoundError as exc:
            raise PlayerError(str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            from .vlc_runtime import vlc_dir

            found = vlc_dir()
            where = str(found) if found else "(no encontrado)"
            raise PlayerError(
                "No se pudo iniciar libVLC.\n"
                f"Runtime: {where}\n"
                f"Detalle: {exc}\n\n"
                "Si acabas de descargar el ZIP: clic derecho → Propiedades → "
                "Desbloquear, o extrae de nuevo todo el contenido "
                "(debe existir player\\vlc\\libvlc.dll)."
            ) from exc

    @property
    def backend_name(self) -> str:
        return "libvlc"

    @property
    def backend_path(self) -> Path:
        from .vlc_runtime import vlc_dir

        return vlc_dir() or Path(".")

    def _ffmpeg(self) -> Path | None:
        bundled = vendor_ffmpeg()
        if bundled is not None:
            return bundled
        found = shutil.which("ffmpeg")
        return Path(found) if found else None

    def _on_ui(self, fn: Callable[[], Any], timeout: float = 15.0) -> Any:
        """Ejecuta callbacks de Tk en el hilo principal."""
        if self._master is None:
            return fn()
        try:
            if threading.current_thread() is threading.main_thread():
                return fn()
        except Exception:  # noqa: BLE001
            pass

        done = threading.Event()
        box: dict[str, Any] = {}

        def wrap() -> None:
            try:
                box["value"] = fn()
            except Exception as exc:  # noqa: BLE001
                box["error"] = exc
            finally:
                done.set()

        with self._ui_lock:
            self._master.after(0, wrap)
            if not done.wait(timeout=timeout):
                raise PlayerError("La interfaz de vídeo no respondió a tiempo.")
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def _ensure_window(self) -> VideoWindow:
        if self._master is None:
            raise PlayerError("Ventana de vídeo no inicializada.")
        if self._window is None or not self._window.winfo_exists():
            self._window = VideoWindow(
                self._master,
                slate_color=self.options.slate_color,
                show_logo=self.options.show_slate_logo,
                on_close=self._handle_video_close,
            )
        assert self._engine is not None
        self._engine.set_hwnd(self._window.hwnd())
        return self._window

    def _handle_video_close(self) -> None:
        self.stop()
        if self._window is not None:
            try:
                self._window.withdraw()
            except Exception:  # noqa: BLE001
                pass
        if self._on_window_close is not None:
            self._on_window_close()

    def _layout_window_sync(self, channel_name: str) -> VideoWindow:
        win = self._ensure_window()
        win.set_title_channel(channel_name)
        win.hide_slate()
        monitors = list_monitors()
        if self.options.projection and monitors:
            idx = max(0, min(self.options.monitor_index, len(monitors) - 1))
            mon: MonitorInfo = monitors[idx]
            win.place_on_monitor(mon, fullscreen=True)
        else:
            win.place_windowed(self.options.geometry)
            if self.options.fullscreen:
                win.set_fullscreen(True)
        win.deiconify()
        win.lift()
        win.update_idletasks()
        assert self._engine is not None
        self._engine.set_hwnd(win.hwnd())
        return win

    def _layout_window(self, channel_name: str) -> VideoWindow:
        return self._on_ui(lambda: self._layout_window_sync(channel_name))

    def stop(self) -> None:
        self._want_live = False
        self._watch_stop.set()
        self._relay_stop.set()
        fd = self._stream_fd
        self._stream_fd = None
        if fd is not None:
            try:
                fd.close()
            except Exception:  # noqa: BLE001
                pass
        if self._relay is not None:
            self._relay.close()
            self._relay = None
        if self._engine is not None:
            self._engine.stop()
        self._piped = False
        self._relay_thread = None

        def slate() -> None:
            if self._window is not None:
                try:
                    if self._window.winfo_exists():
                        self._window.show_slate()
                except Exception:  # noqa: BLE001
                    pass

        try:
            self._on_ui(slate, timeout=3.0)
        except Exception:  # noqa: BLE001
            slate()

    def _play_url(self, channel: Channel, media_url: str, *, referer: str | None) -> None:
        assert self._engine is not None
        self._layout_window(channel.name)
        self._engine.play_url(
            media_url,
            title=f"TV-Win · {channel.name}",
            user_agent=_DEFAULT_UA,
            referer=referer,
        )
        self._last_channel = channel
        self._last_media_url = media_url
        self._piped = False

    def _play_direct(self, channel: Channel, media_url: str) -> None:
        self._play_url(channel, media_url, referer=channel.referer)

    def _feed_relay(self, fd: Any, first: bytes, relay: _TsRelay) -> None:
        empty = 0
        try:
            relay.push(first)
            while not self._relay_stop.is_set():
                try:
                    chunk = fd.read(64 * 1024)
                except Exception:  # noqa: BLE001
                    break
                if not chunk:
                    empty += 1
                    # Live: unos vacíos pueden ser jitter; no cortar al primero
                    if empty >= 8:
                        break
                    self._relay_stop.wait(0.25)
                    continue
                empty = 0
                relay.push(chunk)
        finally:
            try:
                fd.close()
            except Exception:  # noqa: BLE001
                pass
            relay.close()

    def _streamlink_session(self, channel: Channel, *, with_ffmpeg: bool) -> Any:
        try:
            from streamlink import Streamlink
        except ImportError as exc:
            raise PlayerError(
                "Falta el paquete streamlink.\npython -m pip install streamlink"
            ) from exc

        session = Streamlink()
        session.set_option(
            "http-headers",
            {
                "User-Agent": _DEFAULT_UA,
                "Referer": channel.referer or "https://www.atresplayer.com/",
            },
        )
        if with_ffmpeg:
            ffmpeg = self._ffmpeg()
            if ffmpeg is None:
                raise PlayerError(
                    "Atresplayer necesita ffmpeg embebido para unir vídeo y audio.\n"
                    "Descarga la release latest-stable o ejecuta scripts\\fetch_ffmpeg.ps1."
                )
            session.set_option("ffmpeg-ffmpeg", str(ffmpeg))
            session.set_option("ffmpeg-fout", "mpegts")
            session.set_option("ffmpeg-no-validation", True)
        return session

    def _pick_stream(self, streams: dict[str, Any]) -> Any:
        return (
            streams.get("best")
            or streams.get("1080p")
            or streams.get("720p")
            or next(iter(streams.values()))
        )

    def _manifest_url(self, stream: Any) -> str | None:
        to_url = getattr(stream, "to_url", None)
        if callable(to_url):
            try:
                url = to_url()
                if isinstance(url, str) and url.startswith("http"):
                    return url
            except Exception:  # noqa: BLE001
                pass
        url = getattr(stream, "url", None)
        if isinstance(url, str) and url.startswith("http"):
            return url
        return None

    def _play_streamlink_direct(self, channel: Channel) -> bool:
        """DASH/HLS directo en libVLC (mejor para live que el pipe TS)."""
        session = self._streamlink_session(channel, with_ffmpeg=False)
        streams = session.streams(channel.url)
        if not streams:
            return False
        stream = self._pick_stream(streams)
        manifest = self._manifest_url(stream)
        if not manifest:
            return False

        referer = channel.referer or "https://www.atresplayer.com/"
        assert self._engine is not None
        self._layout_window(channel.name)
        self._engine.play_url(
            manifest,
            title=f"TV-Win · {channel.name}",
            user_agent=_DEFAULT_UA,
            referer=referer,
            extra_options=[":demux=any"],
        )
        # Esperar a que arranque (evita quedarnos en Error/Ended inmediato)
        for _ in range(24):
            state = self._engine.get_state()
            State = self._engine.State
            if state in (State.Playing, State.Buffering):
                self._last_channel = channel
                self._last_media_url = manifest
                self._piped = False
                return True
            if state in (State.Error, State.Ended):
                break
            time.sleep(0.25)
        return False

    def _play_streamlink_piped(self, channel: Channel) -> None:
        session = self._streamlink_session(channel, with_ffmpeg=True)
        streams = session.streams(channel.url)
        if not streams:
            raise PlayerError("Sin stream (¿IP fuera de España o canal restringido?).")
        stream = self._pick_stream(streams)

        try:
            with _hidden_console_subprocesses():
                fd = stream.open()
                first = fd.read(256 * 1024)
        except PlayerError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise PlayerError(f"No se pudo abrir el stream: {exc}") from exc

        if not first:
            try:
                fd.close()
            except Exception:  # noqa: BLE001
                pass
            raise PlayerError("Streamlink no generó medios (¿falta ffmpeg o GEO?).")

        relay = _TsRelay()
        local_url = relay.start()
        self._relay = relay
        self._relay_stop.clear()
        self._stream_fd = fd
        self._relay_thread = threading.Thread(
            target=self._feed_relay,
            args=(fd, first, relay),
            daemon=True,
        )
        self._relay_thread.start()

        assert self._engine is not None
        self._layout_window(channel.name)
        self._engine.play_url(
            local_url,
            title=f"TV-Win · {channel.name}",
            user_agent=_DEFAULT_UA,
            referer=None,
            extra_options=[":demux=ts", ":network-caching=3000"],
        )
        self._last_channel = channel
        self._last_media_url = None
        self._piped = True

    def _start_watchdog(self, channel: Channel) -> None:
        """Reconecta live si VLC termina o el pipe TS se corta (tokens Atres caducan)."""
        self._watch_stop.set()
        stop = threading.Event()
        self._watch_stop = stop
        self._want_live = True

        def watch() -> None:
            bad = 0
            while not stop.wait(2.0):
                if not self._want_live or self._last_channel is not channel:
                    return
                if self._engine is None:
                    return

                state = self._engine.get_state()
                State = self._engine.State
                feed_dead = False
                if self._piped:
                    thread = self._relay_thread
                    relay = self._relay
                    feed_dead = (thread is not None and not thread.is_alive()) or (
                        relay is not None and relay.closed
                    )

                healthy = state in (State.Playing, State.Buffering, State.Opening)
                if feed_dead or state in (State.Ended, State.Error, State.Stopped):
                    bad += 1
                elif not healthy and not self._engine.is_playing():
                    bad += 1
                else:
                    bad = 0

                if bad < 3:
                    continue
                if not self._reconnect_lock.acquire(blocking=False):
                    return
                try:
                    if stop.is_set() or not self._want_live:
                        return
                    if self._last_channel is not channel:
                        return
                    # Reabrir sin pasar por play() para no pelear el mismo lock.
                    self._open_channel(channel)
                except Exception:  # noqa: BLE001
                    bad = 0
                    time.sleep(2.0)
                finally:
                    try:
                        self._reconnect_lock.release()
                    except RuntimeError:
                        pass
                return

        self._watch_thread = threading.Thread(target=watch, daemon=True)
        self._watch_thread.start()

    def _play_via_streamlink(self, channel: Channel) -> None:
        # Preferir manifiesto DASH/HLS en libVLC; el pipe TS solo como respaldo.
        if self._play_streamlink_direct(channel):
            self._start_watchdog(channel)
            return
        self._play_streamlink_piped(channel)
        self._start_watchdog(channel)

    def _play_mediaset(self, channel: Channel) -> None:
        from .mediaset import MediasetError, resolve_hls

        try:
            media_url = resolve_hls(channel.url, name=channel.name)
        except MediasetError as exc:
            raise PlayerError(str(exc)) from exc

        patched = Channel(
            id=channel.id,
            name=channel.name,
            group=channel.group,
            url=channel.url,
            logo=channel.logo,
            epg_id=channel.epg_id,
            referer="https://www.mediasetinfinity.es/",
            starover=channel.starover,
            attributes=channel.attributes,
            streamtype=channel.streamtype,
            international=channel.international,
        )
        self._play_direct(patched, media_url)
        self._start_watchdog(channel)

    def _open_channel(self, channel: Channel) -> None:
        """Arranca un canal (asume que el llamador gestiona el lock de reconexión)."""
        self._want_live = False
        self._watch_stop.set()
        self.stop()
        if channel.is_mediaset:
            self._play_mediaset(channel)
            return
        if not channel.playable:
            raise PlayerError(
                f"{channel.name} no tiene un stream directo usable "
                f"(URL: {channel.url[:80]})."
            )
        if channel.via_streamlink:
            self._play_via_streamlink(channel)
        else:
            self._play_direct(channel, channel.url)

    def play(self, channel: Channel) -> None:
        with self._reconnect_lock:
            self._open_channel(channel)

    def set_fullscreen(self, enabled: bool) -> None:
        self.options.fullscreen = enabled
        if self.options.projection:
            return

        def apply() -> None:
            if self._window is not None and self._window.winfo_exists():
                self._window.set_fullscreen(enabled)

        try:
            self._on_ui(apply, timeout=3.0)
            return
        except Exception:  # noqa: BLE001
            pass
        channel = self._last_channel
        if channel is None:
            return
        if self._piped or self._last_media_url is None:
            self.play(channel)
            return
        media = self._last_media_url
        self.stop()
        self._play_direct(channel, media)

    def toggle_fullscreen(self) -> bool:
        if self.options.projection:
            return True

        def toggle() -> bool:
            if self._window is not None and self._window.winfo_exists():
                enabled = self._window.toggle_fullscreen()
                self.options.fullscreen = enabled
                return enabled
            self.options.fullscreen = not self.options.fullscreen
            return self.options.fullscreen

        try:
            return bool(self._on_ui(toggle, timeout=3.0))
        except Exception:  # noqa: BLE001
            self.set_fullscreen(not self.options.fullscreen)
            return self.options.fullscreen

    def is_running(self) -> bool:
        if self._engine is None:
            return False
        return self._engine.is_playing() or (
            self._last_channel is not None and self._window is not None
        )

    def destroy(self) -> None:
        self.stop()

        def kill_window() -> None:
            if self._window is not None:
                try:
                    self._window.destroy()
                except Exception:  # noqa: BLE001
                    pass
                self._window = None

        try:
            self._on_ui(kill_window, timeout=3.0)
        except Exception:  # noqa: BLE001
            kill_window()
        if self._engine is not None:
            self._engine.release()
            self._engine = None
