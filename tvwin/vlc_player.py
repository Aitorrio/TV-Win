"""Wrapper fino sobre libVLC (python-vlc)."""

from __future__ import annotations

from typing import Any

from .vlc_runtime import prepare_vlc_env

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/137.0.0.0 Safari/537.36"
)


class VlcEngine:
    def __init__(
        self,
        *,
        network_caching_ms: int = 2500,
        live_caching_ms: int = 2500,
    ) -> None:
        prepare_vlc_env()
        import vlc  # noqa: WPS433 — import tras PATH

        self._vlc = vlc
        self._default_cache = max(1000, int(network_caching_ms))
        self._default_live_cache = max(1000, int(live_caching_ms))
        # bandwidth (no highest): evita cortes cuando baja la red.
        # clock-synchro=0: menos “ebabajador” / micro-retrocesos en live.
        self._instance = vlc.Instance(
            "--intf",
            "dummy",
            "--no-video-title-show",
            f"--network-caching={self._default_cache}",
            f"--live-caching={self._default_live_cache}",
            "--file-caching=1000",
            "--clock-jitter=0",
            "--clock-synchro=0",
            "--adaptive-logic=bandwidth",
            "--avcodec-hw=any",
            "--quiet",
        )
        if self._instance is None:
            raise RuntimeError("No se pudo crear instancia VLC")
        self._player = self._instance.media_player_new()
        self._media: Any = None
        self._hwnd: int | None = None

    @property
    def raw_player(self) -> Any:
        return self._player

    @property
    def State(self) -> Any:
        return self._vlc.State

    def get_state(self) -> Any:
        try:
            return self._player.get_state()
        except Exception:  # noqa: BLE001
            return None

    def set_hwnd(self, hwnd: int) -> None:
        self._hwnd = int(hwnd)
        set_hwnd = getattr(self._player, "set_hwnd", None)
        if callable(set_hwnd):
            set_hwnd(self._hwnd)
            return
        set_xwindow = getattr(self._player, "set_xwindow", None)
        if callable(set_xwindow):
            set_xwindow(self._hwnd)

    def _recreate_player(self) -> None:
        """Nuevo MediaPlayer: evita vídeo negro / vout roto al cambiar de canal."""
        try:
            self._player.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._player.release()
        except Exception:  # noqa: BLE001
            pass
        self._player = self._instance.media_player_new()
        self._media = None
        if self._hwnd is not None:
            self.set_hwnd(self._hwnd)

    def play_url(
        self,
        url: str,
        *,
        title: str = "TV-Win",
        user_agent: str = _DEFAULT_UA,
        referer: str | None = None,
        extra_options: list[str] | None = None,
        recreate: bool = True,
    ) -> None:
        opts: list[str] = [
            f":http-user-agent={user_agent}",
            ":no-video-title-show",
            f":network-caching={self._default_cache}",
            f":live-caching={self._default_live_cache}",
            ":clock-jitter=0",
            ":clock-synchro=0",
        ]
        if referer:
            opts.append(f":http-referrer={referer}")
            opts.append(f":http-extra-headers=Referer: {referer}\r\n")
        if extra_options:
            opts.extend(extra_options)

        if recreate:
            self._recreate_player()
        else:
            try:
                self._player.stop()
            except Exception:  # noqa: BLE001
                pass

        media = self._instance.media_new(url)
        for opt in opts:
            media.add_option(opt)
        media.set_meta(self._vlc.Meta.Title, title)
        self._media = media
        self._player.set_media(media)
        if self._hwnd is not None:
            self.set_hwnd(self._hwnd)
        if self._player.play() == -1:
            raise RuntimeError("VLC no pudo iniciar la reproducción")
        if self._hwnd is not None:
            self.set_hwnd(self._hwnd)

    def stop(self) -> None:
        try:
            self._player.stop()
        except Exception:  # noqa: BLE001
            pass
        self._media = None

    def pause(self, do_pause: bool = True) -> None:
        self._player.set_pause(1 if do_pause else 0)

    def is_playing(self) -> bool:
        try:
            return bool(self._player.is_playing())
        except Exception:  # noqa: BLE001
            return False

    def video_track_count(self) -> int:
        try:
            return int(self._player.video_get_track_count() or 0)
        except Exception:  # noqa: BLE001
            return 0

    def ensure_video_track(self) -> None:
        """Si hay audio pero track de vídeo desactivado, forzar el primero."""
        try:
            if self._player.video_get_track() >= 0:
                return
            count = self.video_track_count()
            if count > 1:
                self._player.video_set_track(1)
        except Exception:  # noqa: BLE001
            pass

    def release(self) -> None:
        self.stop()
        try:
            self._player.release()
        except Exception:  # noqa: BLE001
            pass
        try:
            self._instance.release()
        except Exception:  # noqa: BLE001
            pass
