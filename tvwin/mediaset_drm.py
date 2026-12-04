"""Mediaset OTT (DASH + Widevine) dentro de la VideoWindow.

WebView2 necesita hilo STA (Tk suele ser MTA), así que el motor DRM vive en un
proceso hijo. Tras arrancar, se hace SetParent del HWND al panel de vídeo
(igual que libVLC con set_hwnd). El proceso se reutiliza al zappear.
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from .mediaset import ORIGIN, USER_AGENT, MediasetStream
from .sslutil import urlopen

CDN_HOST = "https://directos.mediasetinfinity.es"
_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_user32 = ctypes.windll.user32
SW_HIDE = 0
SW_SHOW = 5
GWL_STYLE = -16
WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
WS_POPUP = 0x80000000
WS_CHILD = 0x40000000
WS_VISIBLE = 0x10000000


@dataclass
class DrmPlayConfig:
    manifest: str
    license_url: str
    basic_auth: str
    title: str = "Mediaset"
    max_height: int = 0
    buffer_ms: int = 10000
    rebuffer_ms: int = 5000
    x: int = 0
    y: int = 0
    width: int = 1280
    height: int = 720
    fullscreen: bool = False


def _fetch(
    url: str,
    *,
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[bytes, dict[str, str], int]:
    hdrs = {
        "User-Agent": USER_AGENT,
        "Origin": ORIGIN,
        "Referer": ORIGIN + "/",
        "Accept": "*/*",
    }
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(
        url,
        data=data,
        headers=hdrs,
        method="POST" if data is not None else "GET",
    )
    with urlopen(req, timeout=30, allow_insecure_fallback=True) as resp:
        return (
            resp.read(),
            {k: v for k, v in resp.headers.items()},
            int(getattr(resp, "status", 200) or 200),
        )


def _player_html(cfg: DrmPlayConfig, port: int) -> str:
    mpd_path = cfg.manifest
    if mpd_path.startswith(CDN_HOST):
        mpd_local = f"http://127.0.0.1:{port}/proxy" + mpd_path[len(CDN_HOST) :]
    else:
        mpd_local = mpd_path
    buffering = max(2.0, cfg.buffer_ms / 1000.0)
    rebuffer = max(1.0, cfg.rebuffer_ms / 1000.0)
    abr: dict[str, Any] = {"enabled": True}
    if cfg.max_height and cfg.max_height > 0:
        abr["restrictions"] = {"maxHeight": int(cfg.max_height)}
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1"/>
<style>
html,body{{margin:0;padding:0;background:#000;width:100%;height:100%;overflow:hidden}}
video{{position:fixed;inset:0;width:100%;height:100%;object-fit:contain;background:#000}}
</style>
<script src="https://cdnjs.cloudflare.com/ajax/libs/shaka-player/4.14.9/shaka-player.compiled.min.js"></script>
</head><body>
<video id="v" autoplay playsinline></video>
<script>
window.__status = "init";
const CFG = {json.dumps({
    "mpd": mpd_local,
    "license": f"http://127.0.0.1:{port}/license",
    "abr": abr,
    "buffering": buffering,
    "rebuffer": rebuffer,
}, ensure_ascii=False)};
async function main(){{
  shaka.polyfill.installAll();
  if (!shaka.Player.isBrowserSupported()) {{ window.__status = "unsupported"; return; }}
  const video = document.getElementById("v");
  const player = new shaka.Player();
  await player.attach(video);
  player.configure({{
    drm: {{
      servers: {{ "com.widevine.alpha": CFG.license }},
      advanced: {{
        "com.widevine.alpha": {{
          videoRobustness: "SW_SECURE_CRYPTO",
          audioRobustness: "SW_SECURE_CRYPTO"
        }}
      }}
    }},
    streaming: {{ bufferingGoal: CFG.buffering, rebufferingGoal: CFG.rebuffer, bufferBehind: 30 }},
    abr: CFG.abr
  }});
  player.addEventListener("error", (e) => {{
    window.__status = "error:" + ((e.detail && e.detail.code) || "");
  }});
  try {{
    window.__status = "loading";
    await player.load(CFG.mpd);
    await video.play();
    window.__status = "playing";
  }} catch (err) {{
    window.__status = "fail:" + err;
  }}
}}
main();
</script></body></html>"""


class _DrmProxyServer:
    def __init__(self) -> None:
        self.cfg = DrmPlayConfig(manifest="", license_url="", basic_auth="")
        self.port = 0
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.on_play: Callable[[DrmPlayConfig], None] | None = None
        self.on_hide: Callable[[], None] | None = None
        self.on_shutdown: Callable[[], None] | None = None

    def start(self) -> int:
        if self._httpd is not None:
            return self.port
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def _cors(self) -> None:
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Headers", "*")
                self.send_header("Access-Control-Allow-Methods", "GET,POST,OPTIONS")
                self.send_header("Cache-Control", "no-store")

            def _send(self, status: int, body: bytes, content_type: str) -> None:
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", content_type)
                    self._cors()
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError, OSError):
                    pass

            def do_OPTIONS(self) -> None:  # noqa: N802
                self._send(204, b"", "text/plain")

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                path = self.path.split("?", 1)[0]

                if path == "/play":
                    try:
                        data = json.loads(body.decode("utf-8"))
                        cfg = DrmPlayConfig(**data)
                        owner.cfg = cfg

                        # No bloquear el hilo HTTP: load_url debe ir al GUI.
                        def _go() -> None:
                            try:
                                if owner.on_play:
                                    owner.on_play(cfg)
                            except Exception:  # noqa: BLE001
                                pass

                        threading.Thread(target=_go, daemon=True).start()
                        self._send(200, b'{"ok":true}', "application/json")
                    except Exception as exc:  # noqa: BLE001
                        self._send(400, str(exc).encode("utf-8"), "text/plain")
                    return

                if path == "/license":
                    try:
                        raw, headers, status = _fetch(
                            owner.cfg.license_url,
                            data=body,
                            headers={
                                "Content-Type": self.headers.get("Content-Type")
                                or "application/octet-stream",
                                "Origin": ORIGIN,
                                "Referer": ORIGIN + "/",
                            },
                        )
                        self._send(
                            status,
                            raw,
                            headers.get("Content-Type") or "application/octet-stream",
                        )
                    except Exception as exc:  # noqa: BLE001
                        self._send(502, str(exc).encode("utf-8"), "text/plain")
                    return

                self._send(404, b"missing", "text/plain")

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]
                if path.startswith("/proxy/"):
                    rel = path[len("/proxy") :]
                    target = CDN_HOST + rel
                    try:
                        raw, headers, status = _fetch(
                            target,
                            headers={"Authorization": owner.cfg.basic_auth},
                        )
                        ct = (
                            headers.get("Content-Type")
                            or headers.get("content-type")
                            or "application/octet-stream"
                        )
                        if status == 200 and (
                            ".mpd" in rel or b"<MPD" in raw[:240] or "dash+xml" in ct
                        ):
                            text = raw.decode("utf-8", "replace").replace(
                                CDN_HOST, f"http://127.0.0.1:{owner.port}/proxy"
                            )
                            raw = text.encode("utf-8")
                            ct = "application/dash+xml"
                        self._send(status, raw, ct)
                    except Exception as exc:  # noqa: BLE001
                        self._send(502, str(exc).encode("utf-8"), "text/plain")
                    return

                if path == "/hide":
                    if owner.on_hide:
                        owner.on_hide()
                    self._send(200, b"ok", "text/plain")
                    return

                if path == "/shutdown":
                    self._send(200, b"bye", "text/plain")
                    if owner.on_shutdown:
                        threading.Thread(target=owner.on_shutdown, daemon=True).start()
                    return

                if path == "/ping":
                    self._send(200, b"pong", "text/plain")
                    return

                html = _player_html(owner.cfg, owner.port).encode("utf-8")
                self._send(200, html, "text/html; charset=utf-8")

            def log_message(self, *_args: Any) -> None:  # noqa: ANN401
                return

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd = httpd
        self.port = int(httpd.server_address[1])
        self._thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        self._thread.start()
        return self.port

    def stop(self) -> None:
        httpd = self._httpd
        self._httpd = None
        if httpd is None:
            return
        try:
            httpd.shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            httpd.server_close()
        except Exception:  # noqa: BLE001
            pass


def _style_as_child(hwnd: int) -> None:
    """Quita borde/caption y marca la ventana como hija."""
    try:
        style = _user32.GetWindowLongW(hwnd, GWL_STYLE)
        style = (style & ~WS_POPUP & ~WS_CAPTION & ~WS_THICKFRAME) | WS_CHILD | WS_VISIBLE
        _user32.SetWindowLongW(hwnd, GWL_STYLE, style)
    except Exception:  # noqa: BLE001
        pass


def run_host(status_path: Path) -> int:
    """Proceso STA: WebView2 frameless + API /play /hide."""
    import webview

    proxy = _DrmProxyServer()
    port = proxy.start()
    window = webview.create_window(
        "TV-Win DRM",
        html="<html><body style='background:#000;margin:0'></body></html>",
        width=960,
        height=540,
        frameless=True,
        easy_drag=False,
        on_top=False,
        background_color="#000000",
        text_select=False,
        shadow=False,
        focus=False,
    )

    def navigate_player(cfg: DrmPlayConfig) -> None:
        proxy.cfg = cfg
        url = f"http://127.0.0.1:{port}/?t={int(time.time() * 1000)}"
        # Cedemos el hilo HTTP antes de tocar el GUI.
        time.sleep(0.05)
        try:
            window.load_url(url)
        except Exception:  # noqa: BLE001
            pass
        try:
            window.show()
        except Exception:  # noqa: BLE001
            pass

    def hide_player() -> None:
        try:
            window.load_html("<html><body style='background:#000;margin:0'></body></html>")
        except Exception:  # noqa: BLE001
            pass

    def shutdown() -> None:
        try:
            window.destroy()
        except Exception:  # noqa: BLE001
            pass
        proxy.stop()

    proxy.on_play = navigate_player
    proxy.on_hide = hide_player
    proxy.on_shutdown = shutdown

    def on_start() -> None:
        hwnd = 0
        for _ in range(50):
            try:
                native = window.native
                if native is not None and hasattr(native, "Handle"):
                    hwnd = int(native.Handle.ToInt32())
                    if hwnd:
                        break
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.05)
        status_path.write_text(
            json.dumps({"port": port, "hwnd": hwnd}, ensure_ascii=False),
            encoding="utf-8",
        )

    webview.start(on_start)
    proxy.stop()
    return 0


class MediasetDrmSession:
    """Proceso DRM reutilizable, reparentado al panel de VideoWindow."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen[Any] | None = None
        self._port: int | None = None
        self._hwnd: int | None = None
        self._panel: Any = None
        self._parented = False
        self._visible = False
        self._status_path = Path.home() / ".tv-win" / "mediaset_drm_host.json"
        self._configure_bound = False

    @property
    def active(self) -> bool:
        return (
            self._visible
            and self._proc is not None
            and self._proc.poll() is None
            and self._port is not None
        )

    def _http(self, path: str, *, data: bytes | None = None, timeout: float = 8.0) -> bytes:
        if not self._port:
            raise RuntimeError("Host DRM no arrancado")
        url = f"http://127.0.0.1:{self._port}{path}"
        req = urllib.request.Request(
            url,
            data=data,
            method="POST" if data is not None else "GET",
            headers={"Content-Type": "application/json"} if data is not None else {},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()

    def _ensure_host(self) -> None:
        if self._proc is not None and self._proc.poll() is None and self._port:
            try:
                self._http("/ping", timeout=2.0)
                return
            except Exception:  # noqa: BLE001
                self.stop(kill=True)

        self._status_path.parent.mkdir(parents=True, exist_ok=True)
        if self._status_path.exists():
            try:
                self._status_path.unlink()
            except Exception:  # noqa: BLE001
                pass

        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--mediaset-drm", str(self._status_path)]
            cwd = str(Path(sys.executable).resolve().parent)
        else:
            cmd = [
                sys.executable,
                "-m",
                "tvwin.mediaset_drm",
                "--host",
                str(self._status_path),
            ]
            cwd = str(Path(__file__).resolve().parents[1])

        self._proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            creationflags=_CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        deadline = time.time() + 20.0
        while time.time() < deadline:
            if self._proc.poll() is not None:
                raise RuntimeError("El host DRM terminó al arrancar")
            if self._status_path.exists():
                try:
                    data = json.loads(self._status_path.read_text(encoding="utf-8"))
                    port = int(data.get("port") or 0)
                    hwnd = int(data.get("hwnd") or 0)
                    if port:
                        self._port = port
                        self._hwnd = hwnd or None
                        return
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(0.1)
        raise RuntimeError("Timeout arrancando host DRM")

    def _bind_configure(self, panel: Any) -> None:
        if self._configure_bound and self._panel is panel:
            return

        def on_configure(_event: Any = None) -> None:
            if self._visible:
                self._fit_to_panel()

        panel.bind("<Configure>", on_configure, add="+")
        self._configure_bound = True
        self._panel = panel

    def _fit_to_panel(self) -> None:
        if self._hwnd is None or self._panel is None:
            return
        try:
            self._panel.update_idletasks()
            parent = int(self._panel.winfo_id())
            w = max(2, int(self._panel.winfo_width()))
            h = max(2, int(self._panel.winfo_height()))
            if not self._parented:
                _style_as_child(self._hwnd)
                _user32.SetParent(self._hwnd, parent)
                self._parented = True
            _user32.MoveWindow(self._hwnd, 0, 0, w, h, True)
            _user32.ShowWindow(self._hwnd, SW_SHOW)
        except Exception:  # noqa: BLE001
            pass

    def start(
        self,
        stream: MediasetStream,
        cfg: DrmPlayConfig,
        *,
        panel: Any,
        on_ui: Callable[[Callable[[], Any]], Any] | None = None,
    ) -> None:
        if not stream.license_url or not stream.basic_auth:
            raise RuntimeError("Stream OTT sin licencia Widevine")
        cfg.manifest = stream.manifest
        cfg.license_url = stream.license_url
        cfg.basic_auth = stream.basic_auth

        self._ensure_host()
        payload = json.dumps(asdict(cfg), ensure_ascii=False).encode("utf-8")
        self._http("/play", data=payload, timeout=10.0)

        def show() -> None:
            self._bind_configure(panel)
            self._panel = panel
            self._visible = True
            self._fit_to_panel()
            # Reintentos: el HWND a veces llega un poco después.
            if self._hwnd is None and self._status_path.exists():
                try:
                    data = json.loads(self._status_path.read_text(encoding="utf-8"))
                    self._hwnd = int(data.get("hwnd") or 0) or self._hwnd
                except Exception:  # noqa: BLE001
                    pass
            self._fit_to_panel()

        if on_ui is not None:
            on_ui(show)
        else:
            show()

    def stop(self, *, kill: bool = False) -> None:
        self._visible = False
        if self._hwnd is not None:
            try:
                _user32.ShowWindow(self._hwnd, SW_HIDE)
            except Exception:  # noqa: BLE001
                pass
        if self._port and self._proc is not None and self._proc.poll() is None:
            try:
                self._http("/hide", timeout=2.0)
            except Exception:  # noqa: BLE001
                pass
        if not kill:
            return
        if self._port:
            try:
                self._http("/shutdown", timeout=2.0)
            except Exception:  # noqa: BLE001
                pass
        proc = self._proc
        self._proc = None
        self._port = None
        self._hwnd = None
        self._parented = False
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            except Exception:  # noqa: BLE001
                pass


def main(argv: list[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    if len(args) >= 2 and args[0] in {"--host", "--mediaset-drm"}:
        return run_host(Path(args[1]))
    if len(args) == 1 and not args[0].startswith("-"):
        # Compat: ruta de status como único argumento.
        return run_host(Path(args[0]))
    print("Uso: python -m tvwin.mediaset_drm --host <status.json>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
