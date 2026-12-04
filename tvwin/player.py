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
from .hlsutil import pick_hls_variant
from .mediaset import DaiSessionKeeper
from .mediaset_drm import DrmPlayConfig, MediasetDrmSession
from .paths import vendor_ffmpeg
from .video_window import MonitorInfo, VideoWindow, list_monitors
from .vlc_player import VlcEngine

# Cache corta de manifiestos Atresplayer (evita re-resolver al zapear).
_ATRES_CACHE: dict[str, tuple[float, str]] = {}
_ATRES_CACHE_TTL = 90.0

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
    # Como TDTSpain: calidad máxima y buffers (ms).
    video_quality: str = "auto"  # auto|1080|720|480|360
    buffer_ms: int = 10000
    rebuffer_ms: int = 5000
    min_buffer_ms: int = 10000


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
        self._watch_mode: str | None = None  # "atres" | "mediaset" | None
        self._dai_keeper = DaiSessionKeeper()
        self._drm = MediasetDrmSession()
        self._using_drm = False
        self._switching = False

        try:
            self._engine = VlcEngine(
                network_caching_ms=self.options.buffer_ms,
                live_caching_ms=self.options.buffer_ms,
            )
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

    def _layout_window_sync(self, channel_name: str, *, force_place: bool = False) -> VideoWindow:
        win = self._ensure_window()
        win.set_title_channel(channel_name)
        win.hide_slate()
        monitors = list_monitors()
        # Al zappear, no recolocar la ventana (evita parpadeo / pérdida de FS).
        if force_place or not win.winfo_viewable():
            if self.options.projection and monitors:
                idx = max(0, min(self.options.monitor_index, len(monitors) - 1))
                mon: MonitorInfo = monitors[idx]
                win.place_on_monitor(mon, fullscreen=True)
            else:
                win.place_windowed(self.options.geometry)
                if self.options.fullscreen:
                    win.set_fullscreen(True)
        elif self.options.fullscreen and not self.options.projection:
            win.set_fullscreen(True)
        win.deiconify()
        win.lift()
        win.update_idletasks()
        assert self._engine is not None
        self._engine.set_hwnd(win.hwnd())
        return win

    def _layout_window(self, channel_name: str, *, force_place: bool = False) -> VideoWindow:
        return self._on_ui(
            lambda: self._layout_window_sync(channel_name, force_place=force_place)
        )

    def prepare_ui(self, channel_name: str) -> None:
        """Muestra la ventana de vídeo al instante (antes de resolver el stream)."""
        self._layout_window(channel_name, force_place=self._window is None)

    def stop(self, *, show_slate: bool = True) -> None:
        self._want_live = False
        self._watch_mode = None
        self._watch_stop.set()
        self._dai_keeper.stop()
        self._drm.stop()
        self._using_drm = False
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

        if not show_slate:
            return

        def slate() -> None:
            if self._window is not None:
                try:
                    if self._window.winfo_exists():
                        self._window.deiconify()
                        self._window.show_slate()
                except Exception:  # noqa: BLE001
                    pass

        try:
            self._on_ui(slate, timeout=3.0)
        except Exception:  # noqa: BLE001
            slate()

    def _quality_height(self) -> int:
        raw = (self.options.video_quality or "auto").strip().lower()
        if raw in {"1080", "720", "480", "360"}:
            return int(raw)
        return 0

    def _buffer_opts(self) -> list[str]:
        cache = max(1500, int(self.options.buffer_ms or 10000))
        return [
            f":network-caching={cache}",
            f":live-caching={cache}",
            ":clock-synchro=0",
            ":clock-jitter=0",
        ]

    def _bind_video_soon(self) -> None:
        """Rebind HWND + activar pista de vídeo tras el arranque (audio-only negro)."""

        def fix() -> None:
            if self._engine is None:
                return
            if self._window is not None:
                try:
                    if self._window.winfo_exists():
                        self._engine.set_hwnd(self._window.hwnd())
                except Exception:  # noqa: BLE001
                    pass
            self._engine.ensure_video_track()

        if self._master is not None:
            try:
                self._master.after(350, fix)
                self._master.after(1200, fix)
                return
            except Exception:  # noqa: BLE001
                pass
        threading.Timer(0.35, fix).start()

    def _play_url(
        self,
        channel: Channel,
        media_url: str,
        *,
        referer: str | None,
        extra_options: list[str] | None = None,
        pick_quality: bool = True,
    ) -> None:
        assert self._engine is not None
        self._layout_window(channel.name)
        if self._window is not None:
            try:
                self._engine.set_hwnd(self._window.hwnd())
            except Exception:  # noqa: BLE001
                pass

        play_url = media_url
        prefer = self._quality_height() or 720
        if pick_quality and ".m3u8" in media_url.lower():
            play_url = pick_hls_variant(
                media_url,
                prefer_height=prefer,
                min_height=360 if prefer and prefer <= 480 else 480,
                user_agent=_DEFAULT_UA,
                referer=referer,
            )

        opts = list(self._buffer_opts())
        if extra_options:
            opts.extend(extra_options)

        self._engine.play_url(
            play_url,
            title=f"TV-Win · {channel.name}",
            user_agent=_DEFAULT_UA,
            referer=referer,
            extra_options=opts,
            recreate=True,
        )
        self._bind_video_soon()
        self._last_channel = channel
        self._last_media_url = play_url
        self._piped = False

    def _play_direct(self, channel: Channel, media_url: str) -> None:
        self._play_url(channel, media_url, referer=channel.referer, pick_quality=True)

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

    def _cached_atres_url(self, channel: Channel) -> str | None:
        hit = _ATRES_CACHE.get(channel.id)
        if not hit:
            return None
        ts, url = hit
        if time.time() - ts > _ATRES_CACHE_TTL:
            _ATRES_CACHE.pop(channel.id, None)
            return None
        return url

    def _store_atres_url(self, channel: Channel, url: str) -> None:
        _ATRES_CACHE[channel.id] = (time.time(), url)

    def _play_streamlink_direct(self, channel: Channel) -> bool:
        """DASH/HLS directo en libVLC (mejor para live que el pipe TS)."""
        referer = channel.referer or "https://www.atresplayer.com/"
        manifest = self._cached_atres_url(channel)
        if not manifest:
            session = self._streamlink_session(channel, with_ffmpeg=False)
            streams = session.streams(channel.url)
            if not streams:
                return False
            stream = self._pick_stream(streams)
            manifest = self._manifest_url(stream)
            if not manifest:
                return False
            self._store_atres_url(channel, manifest)

        assert self._engine is not None
        self._play_url(
            channel,
            manifest,
            referer=referer,
            extra_options=[":demux=any"],
        )
        # Arranque rápido: basta con Opening/Buffering/Playing (~1s máx.)
        for _ in range(6):
            state = self._engine.get_state()
            State = self._engine.State
            if state in (State.Playing, State.Buffering, State.Opening):
                return True
            if state in (State.Error, State.Ended):
                _ATRES_CACHE.pop(channel.id, None)
                return False
            time.sleep(0.2)
        # Si aún no falló, dejar que el watchdog gestione
        return True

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

    def _start_watchdog(self, channel: Channel, *, mode: str) -> None:
        """Reconecta live con umbrales distintos por proveedor.

        - atres: tokens caducan → reconectar ante Ended/Error.
        - mediaset: NO reconectar en cortes SSAI (provoca slate Google); solo Error duro.
        """
        self._watch_stop.set()
        stop = threading.Event()
        self._watch_stop = stop
        self._want_live = True
        self._watch_mode = mode
        # Mediaset: ~20s de Error; Atres: ~6s Ended/Error
        need = 10 if mode == "mediaset" else 3
        interval = 2.0

        def watch() -> None:
            bad = 0
            while not stop.wait(interval):
                if not self._want_live or self._last_channel is not channel:
                    return
                if self._engine is None:
                    return

                # OTT DRM: vigilar el proceso WebView2, no libVLC.
                if mode == "mediaset" and self._using_drm:
                    if self._drm.active:
                        bad = 0
                        continue
                    bad += 1
                    if bad < need:
                        continue
                    if not self._reconnect_lock.acquire(blocking=False):
                        return
                    try:
                        if stop.is_set() or not self._want_live:
                            return
                        if self._last_channel is not channel:
                            return
                        self._open_channel(channel)
                    except Exception:  # noqa: BLE001
                        bad = 0
                        time.sleep(2.0)
                    finally:
                        try:
                            self._reconnect_lock.release()
                        except RuntimeError:
                            pass
                    continue

                state = self._engine.get_state()
                State = self._engine.State
                feed_dead = False
                if self._piped:
                    thread = self._relay_thread
                    relay = self._relay
                    feed_dead = (thread is not None and not thread.is_alive()) or (
                        relay is not None and relay.closed
                    )

                if mode == "mediaset":
                    # Buffering/Stopped son normales en DAI; Ended largo = stream muerto.
                    trouble = state in (State.Error, State.Ended) or feed_dead
                else:
                    trouble = feed_dead or state in (
                        State.Ended,
                        State.Error,
                        State.Stopped,
                    )

                if trouble:
                    bad += 1
                else:
                    bad = 0

                if bad < need:
                    continue
                if not self._reconnect_lock.acquire(blocking=False):
                    return
                try:
                    if stop.is_set() or not self._want_live:
                        return
                    if self._last_channel is not channel:
                        return
                    if mode == "atres":
                        _ATRES_CACHE.pop(channel.id, None)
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
        if self._play_streamlink_direct(channel):
            self._start_watchdog(channel, mode="atres")
            return
        self._play_streamlink_piped(channel)
        self._start_watchdog(channel, mode="atres")

    def _drm_geometry(self) -> tuple[int, int, int, int, bool]:
        """x, y, w, h, fullscreen para la ventana WebView2."""
        monitors = list_monitors()
        if self.options.projection and monitors:
            idx = max(0, min(self.options.monitor_index, len(monitors) - 1))
            mon = monitors[idx]
            return mon.left, mon.top, mon.width, mon.height, True

        def read_win() -> tuple[int, int, int, int, bool]:
            win = self._window
            if win is None or not win.winfo_exists():
                raise RuntimeError("no window")
            win.update_idletasks()
            return (
                int(win.winfo_rootx()),
                int(win.winfo_rooty()),
                max(640, int(win.winfo_width())),
                max(360, int(win.winfo_height())),
                bool(getattr(win, "_fullscreen", False) or self.options.fullscreen),
            )

        try:
            return self._on_ui(read_win, timeout=5.0)
        except Exception:  # noqa: BLE001
            primary = next((m for m in monitors if m.primary), monitors[0])
            w = int(primary.width * 0.8)
            h = int(primary.height * 0.8)
            x = primary.left + (primary.width - w) // 2
            y = primary.top + (primary.height - h) // 2
            return x, y, w, h, bool(self.options.fullscreen)

    def _play_mediaset(self, channel: Channel) -> None:
        from .mediaset import MediasetError, resolve_stream

        try:
            stream = resolve_stream(
                channel.url,
                name=channel.name,
                attributes=channel.attributes,
                prefer_ott=True,
            )
        except MediasetError as exc:
            raise PlayerError(str(exc)) from exc

        # Path APK c91: lineal CTV + Widevine (anuncios TDT de cadena).
        if stream.needs_drm:
            self._layout_window(channel.name)
            x, y, w, h, fs = self._drm_geometry()

            def hide_vlc_surface() -> None:
                if self._engine is not None:
                    self._engine.stop()
                if self._window is not None and self._window.winfo_exists():
                    # La ventana Tk queda detrás; el vídeo DRM va en WebView2.
                    self._window.withdraw()

            try:
                self._on_ui(hide_vlc_surface, timeout=5.0)
            except Exception:  # noqa: BLE001
                hide_vlc_surface()

            cfg = DrmPlayConfig(
                manifest=stream.manifest,
                license_url=stream.license_url or "",
                basic_auth=stream.basic_auth or "",
                title=f"TV-Win · {channel.name}",
                max_height=self._quality_height(),
                buffer_ms=int(self.options.buffer_ms or 10000),
                rebuffer_ms=int(self.options.rebuffer_ms or 5000),
                x=x,
                y=y,
                width=w,
                height=h,
                fullscreen=fs,
            )
            try:
                self._drm.start(stream, cfg)
            except Exception as exc:  # noqa: BLE001
                raise PlayerError(
                    f"No se pudo abrir el reproductor DRM Mediaset: {exc}"
                ) from exc
            self._using_drm = True
            self._last_channel = channel
            self._last_media_url = stream.manifest
            self._piped = False
            self._start_watchdog(channel, mode="mediaset")
            return

        # Fallback SSAI (cortinilla Google posible).
        self._using_drm = False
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
        self._play_url(
            patched,
            stream.manifest,
            referer=patched.referer,
            pick_quality=False,
            extra_options=[":avcodec-hw=none"],
        )
        self._dai_keeper.start(stream)
        self._start_watchdog(channel, mode="mediaset")

    def _open_channel(self, channel: Channel) -> None:
        """Arranca un canal (asume que el llamador gestiona el lock de reconexión)."""
        self._want_live = False
        self._watch_stop.set()
        # Al cambiar de canal no mostrar slate (evita negro / parpadeo).
        self.stop(show_slate=False)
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
