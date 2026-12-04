"""Utilidades HLS: elegir variante de calidad sin pasar por ABR progresivo."""

from __future__ import annotations

import re
import urllib.parse
import urllib.request

from .sslutil import urlopen

_STREAM_INF = re.compile(
    r"#EXT-X-STREAM-INF:([^\n]+)\n([^\n#][^\n]*)",
    re.IGNORECASE,
)
_RES = re.compile(r"RESOLUTION=(\d+)x(\d+)", re.IGNORECASE)
_BW = re.compile(r"BANDWIDTH=(\d+)", re.IGNORECASE)


def pick_hls_variant(
    master_url: str,
    *,
    prefer_height: int = 720,
    min_height: int = 480,
    user_agent: str = "TV-Win",
    referer: str | None = None,
    timeout: float = 12.0,
) -> str:
    """
    Si `master_url` es un master playlist, devuelve la variante más cercana
    a `prefer_height` (por defecto 720p). Si falla, devuelve la URL original.
    """
    headers = {
        "User-Agent": user_agent,
        "Accept": "application/vnd.apple.mpegurl,application/x-mpegURL,*/*",
    }
    if referer:
        headers["Referer"] = referer

    try:
        req = urllib.request.Request(master_url, headers=headers)
        with urlopen(req, timeout=timeout, allow_insecure_fallback=True) as resp:
            final_url = resp.geturl() or master_url
            body = resp.read(64_000).decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return master_url

    if "#EXT-X-STREAM-INF" not in body:
        return master_url

    candidates: list[tuple[int, int, str]] = []
    for match in _STREAM_INF.finditer(body):
        meta, uri = match.group(1), match.group(2).strip()
        if not uri or uri.startswith("#"):
            continue
        res = _RES.search(meta)
        bw = _BW.search(meta)
        height = int(res.group(2)) if res else 0
        bandwidth = int(bw.group(1)) if bw else 0
        absolute = urllib.parse.urljoin(final_url, uri)
        candidates.append((height, bandwidth, absolute))

    if not candidates:
        return master_url

    # Preferir altura >= min_height, lo más cerca de prefer_height; si no, la más alta.
    viable = [c for c in candidates if c[0] >= min_height] or candidates
    viable.sort(key=lambda c: (abs((c[0] or prefer_height) - prefer_height), -c[1]))
    return viable[0][2]
