"""Reproductor Mediaset OTT (DASH + Widevine) vía WebView2 + proxy local.

Akamai bloquea el CDN desde el motor Edge directo; el proxy Python aporta
Origin/Authorization y Shaka gestiona Widevine (como ExoPlayer en la APK).
"""

from __future__ import annotations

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
from typing import Any

from .mediaset import ORIGIN, USER_AGENT, MediasetStream
from .sslutil import urlopen

CDN_HOST = "https://directos.mediasetinfinity.es"
_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


@dataclass
class DrmPlayConfig:
    manifest: str
    license_url: str
    basic_auth: str
    title: str = "Mediaset"
    max_height: int = 0  # 0 = auto
    buffer_ms: int = 10000
    rebuffer_ms: int = 5000
    x: int = 80
    y: int = 80
    width: int = 1280
    height: int = 720
    fullscreen: bool = False


def _fetch(url: str, *, data: bytes | None = None, headers: dict[str, str] | None = None) -> tuple[bytes, dict[str, str], int]:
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
        return resp.read(), {k: v for k, v in resp.headers.items()}, int(getattr(resp, "status", 200) or 200)


def _player_html(cfg: DrmPlayConfig, port: int) -> str:
    mpd_path = cfg.manifest
    if mpd_path.startswith(CDN_HOST):
        mpd_local = f"http://127.0.0.1:{port}/proxy" + mpd_path[len(CDN_HOST) :]
    else:
        mpd_local = mpd_path
    buffering = max(2.0, cfg.buffer_ms / 1000.0)
    rebuffer = max(1.0, cfg.rebuffer_ms / 1000.0)
    abr = {"enabled": True}
    if cfg.max_height and cfg.max_height > 0:
        abr["restrictions"] = {"maxHeight": int(cfg.max_height)}
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"/>
<style>
html,body{{margin:0;background:#000;height:100%;overflow:hidden;color:#fff}}
video{{width:100%;height:100%;object-fit:contain;background:#000}}
#hud{{position:fixed;left:10px;top:10px;z-index:5;font:12px/1.3 system-ui,sans-serif;
background:rgba(0,0,0,.45);padding:6px 8px;border-radius:4px;opacity:.0;transition:opacity .3s}}
body.showhud #hud{{opacity:1}}
</style>
<script src="https://cdnjs.cloudflare.com/ajax/libs/shaka-player/4.14.9/shaka-player.compiled.min.js"></script>
</head><body>
<div id="hud">Mediaset</div>
<video id="v" autoplay playsinline></video>
<script>
window.__status = "init";
const CFG = {json.dumps({
    "mpd": mpd_local,
    "license": f"http://127.0.0.1:{port}/license",
    "abr": abr,
    "buffering": buffering,
    "rebuffer": rebuffer,
    "title": cfg.title,
}, ensure_ascii=False)};
function setStatus(m){{
  window.__status = m;
  const h = document.getElementById("hud");
  if (h) h.textContent = m;
}}
document.body.addEventListener("mousemove", () => {{
  document.body.classList.add("showhud");
  clearTimeout(window.__hudT);
  window.__hudT = setTimeout(() => document.body.classList.remove("showhud"), 1600);
}});
async function main(){{
  shaka.polyfill.installAll();
  if (!shaka.Player.isBrowserSupported()) {{
    setStatus("WebView sin soporte DRM");
    return;
  }}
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
    streaming: {{
      bufferingGoal: CFG.buffering,
      rebufferingGoal: CFG.rebuffer,
      bufferBehind: 30
    }},
    abr: CFG.abr
  }});
  player.addEventListener("error", (e) => {{
    const d = e.detail || {{}};
    setStatus("Error " + (d.code || "") + " " + JSON.stringify((d.data||[]).slice(0,2)));
  }});
  try {{
    setStatus("Cargando " + CFG.title);
    await player.load(CFG.mpd);
    await video.play();
    setStatus("OK " + video.videoWidth + "x" + video.videoHeight);
    setInterval(() => {{
      if (!video.paused) {{
        window.__status = "playing";
      }}
    }}, 1500);
  }} catch (err) {{
    setStatus("Fallo: " + err);
  }}
}}
main();
</script></body></html>"""


class _DrmProxyServer:
    def __init__(self, cfg: DrmPlayConfig) -> None:
        self.cfg = cfg
        self.port = 0
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> int:
        cfg = self.cfg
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
                if not self.path.startswith("/license"):
                    self._send(404, b"missing", "text/plain")
                    return
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                try:
                    raw, headers, status = _fetch(
                        cfg.license_url,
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

            def do_GET(self) -> None:  # noqa: N802
                if self.path.startswith("/proxy/"):
                    rel = self.path[len("/proxy") :]
                    target = CDN_HOST + rel
                    try:
                        raw, headers, status = _fetch(
                            target,
                            headers={"Authorization": cfg.basic_auth},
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

                if self.path.startswith("/shutdown"):
                    self._send(200, b"bye", "text/plain")
                    threading.Thread(target=owner.stop, daemon=True).start()
                    return

                html = _player_html(cfg, owner.port).encode("utf-8")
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
        if httpd is not None:
            try:
                httpd.shutdown()
            except Exception:  # noqa: BLE001
                pass
            try:
                httpd.server_close()
            except Exception:  # noqa: BLE001
                pass


def run_webview_player(cfg: DrmPlayConfig) -> None:
    """Bloqueante: proxy + ventana WebView2 (proceso dedicado)."""
    import webview

    proxy = _DrmProxyServer(cfg)
    port = proxy.start()
    url = f"http://127.0.0.1:{port}/"
    window = webview.create_window(
        cfg.title,
        url,
        width=max(640, cfg.width),
        height=max(360, cfg.height),
        x=cfg.x,
        y=cfg.y,
        fullscreen=cfg.fullscreen,
        background_color="#000000",
    )

    def _poll_shutdown() -> None:
        # Permite cerrar desde el proceso padre tocando /shutdown
        while True:
            time.sleep(0.8)
            try:
                if not webview.windows:
                    break
            except Exception:  # noqa: BLE001
                break

    threading.Thread(target=_poll_shutdown, daemon=True).start()
    try:
        webview.start()
    finally:
        proxy.stop()
        try:
            window.destroy()
        except Exception:  # noqa: BLE001
            pass


class MediasetDrmSession:
    """Lanza el host DRM en un proceso hijo y lo detiene al cambiar de canal."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen[Any] | None = None
        self._cfg_path: Path | None = None

    @property
    def active(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self, stream: MediasetStream, cfg: DrmPlayConfig) -> None:
        self.stop()
        if not stream.license_url or not stream.basic_auth:
            raise RuntimeError("Stream OTT sin licencia Widevine")
        cfg.manifest = stream.manifest
        cfg.license_url = stream.license_url
        cfg.basic_auth = stream.basic_auth

        cache = Path.home() / ".tv-win"
        cache.mkdir(parents=True, exist_ok=True)
        cfg_path = cache / "mediaset_drm_session.json"
        cfg_path.write_text(
            json.dumps(asdict(cfg), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self._cfg_path = cfg_path

        creationflags = _CREATE_NO_WINDOW
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--mediaset-drm", str(cfg_path)]
            cwd = str(Path(sys.executable).resolve().parent)
        else:
            cmd = [sys.executable, "-m", "tvwin.mediaset_drm", str(cfg_path)]
            cwd = str(Path(__file__).resolve().parents[1])
        self._proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            creationflags=creationflags,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        # Intento amable: el host escucha /shutdown si conocemos el puerto;
        # como fallback, terminate.
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
        except Exception:  # noqa: BLE001
            pass
        if self._cfg_path is not None:
            try:
                self._cfg_path.unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                pass
            self._cfg_path = None


def main(argv: list[str] | None = None) -> int:
    args = list(argv if argv is not None else sys.argv[1:])
    if not args:
        print("Uso: python -m tvwin.mediaset_drm <config.json>", file=sys.stderr)
        return 2
    data = json.loads(Path(args[0]).read_text(encoding="utf-8"))
    cfg = DrmPlayConfig(**data)
    run_webview_player(cfg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
