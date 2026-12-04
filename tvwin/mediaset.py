"""Resuelve streams Mediaset Infinity como TDTSpain.apk (stream10 / c91).

Path principal (Android):
  1) anonymous/login → sid + beToken
  2) playback/v3.0/check (LIVE) → mediaSelector
  3) thePlatform SMIL (attrs browser→ctv) → MPD lineal CENC
  4) Widevine license (theplatform) — anuncios TDT embebidos en el lineal

Fallback: SSAI Google (mediaSelectorAlt) si el OTT falla.
"""

from __future__ import annotations

import base64
import json
import re
import threading
import time
import uuid
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

NOWNEXT_URL = (
    "https://services-ott-prod-fe.mediaset.net/esp/static/nownext/v3.0/nownext.json"
)
LOGIN_URL = (
    "https://services-ott-prod-fe.mediaset.net/esp/idm/v3.0/anonymous/login"
)
CHECK_TMPL = (
    "https://services-ott-prod-fe.mediaset.net/esp/playback/v3.0/check?sid={sid}"
)
SSAI_TMPL = "https://pubads.g.doubleclick.net/ssai/event/{asset}/streams"
LICENSE_TMPL = (
    "https://widevine.entitlement.theplatform.eu/wv/web/ModularDrm/"
    "getRawWidevineLicense?releasePid={pid}"
    "&account=http%3A%2F%2Faccess.auth.theplatform.com%2Fdata%2FAccount%2F{aid}"
    "&schema=1.0&token={token}"
)
APP_NAME = "web//mediasetplay-web/1.2.1-d1b2024"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/137.0.0.0 Safari/537.36"
)
CACHE_TTL = 6 * 60 * 60
ORIGIN = "https://www.mediasetinfinity.es"

# Sustitución de atributos de canal (Cuatro: browser=ctv, mobile=ctv).
_DEFAULT_ATTR_REPLACEMENTS = {"browser": "ctv", "mobile": "ctv"}


class MediasetError(RuntimeError):
    pass


@dataclass(frozen=True)
class MediasetStream:
    manifest: str
    mode: str = "ott"  # "ott" | "ssai"
    session_update_url: str | None = None
    polling_frequency: float = 10.0
    stream_id: str | None = None
    license_url: str | None = None
    be_token: str | None = None
    basic_auth: str | None = None
    release_pid: str | None = None
    account_id: str | None = None
    channel_code: str | None = None
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def needs_drm(self) -> bool:
        return self.mode == "ott" and bool(self.license_url)


def _cache_path() -> Path:
    base = Path.home() / ".tv-win"
    base.mkdir(parents=True, exist_ok=True)
    return base / "mediaset_nownext.json"


def _http(
    url: str,
    *,
    data: bytes | dict | None = None,
    headers: dict[str, str] | None = None,
    form: bool = False,
) -> bytes:
    hdrs = {
        "User-Agent": USER_AGENT,
        "Origin": ORIGIN,
        "Referer": ORIGIN + "/",
        "Accept": "*/*",
    }
    if headers:
        hdrs.update(headers)
    body: bytes | None = None
    if isinstance(data, dict):
        if form:
            body = urllib.parse.urlencode(data).encode("utf-8")
            hdrs["Content-Type"] = "application/x-www-form-urlencoded;charset=UTF-8"
        else:
            body = json.dumps(data).encode("utf-8")
            hdrs["Content-Type"] = "application/json; charset=utf-8"
    elif isinstance(data, (bytes, bytearray)):
        body = bytes(data)

    request = urllib.request.Request(
        url,
        data=body,
        headers=hdrs,
        method="POST" if body is not None else "GET",
    )
    from .sslutil import urlopen

    try:
        with urlopen(request, timeout=30, allow_insecure_fallback=True) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:200].decode("utf-8", "replace")
        raise MediasetError(f"HTTP {exc.code} en Mediaset: {detail}") from exc
    except urllib.error.URLError as exc:
        raise MediasetError(f"No se pudo contactar con Mediaset: {exc}") from exc


def _http_json(
    url: str,
    *,
    data: bytes | dict | None = None,
    headers: dict[str, str] | None = None,
    form: bool = False,
) -> dict:
    return json.loads(_http(url, data=data, headers=headers, form=form).decode("utf-8"))


def fetch_nownext(force_refresh: bool = False) -> dict:
    cache = _cache_path()
    if (
        not force_refresh
        and cache.exists()
        and time.time() - cache.stat().st_mtime < CACHE_TTL
    ):
        return json.loads(cache.read_text(encoding="utf-8"))
    data = _http_json(NOWNEXT_URL)
    cache.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return data


def _stations(nownext: dict) -> list[dict]:
    listings = (nownext.get("response") or {}).get("listings") or {}
    out: list[dict] = []
    for block in listings.values():
        stations = (block or {}).get("stations") or {}
        if isinstance(stations, dict):
            out.extend(stations.values())
        elif isinstance(stations, list):
            out.extend(stations)
    return out


def _dai_asset(station: dict, *, prefer: str = "browser") -> str | None:
    mapping = station.get("mediasetstation$daiAssetKeyMap") or {}
    raw = mapping.get(f"*|{prefer}") or mapping.get("*|browser") or mapping.get("*|mobile")
    if not raw:
        return None
    if "|" in raw:
        return raw.split("|", 1)[1].strip() or None
    return raw.strip() or None


def find_station(page_url: str = "", name: str = "") -> dict | None:
    nownext = fetch_nownext()
    stations = _stations(nownext)
    page = (page_url or "").rstrip("/").lower()
    name_l = (name or "").strip().lower()

    for station in stations:
        video = (station.get("mediasetstation$videoPageUrl") or "").rstrip("/").lower()
        if page and video and page == video:
            return station

    for station in stations:
        video = (station.get("mediasetstation$videoPageUrl") or "").rstrip("/").lower()
        if page and video and (page in video or video in page):
            return station

    for station in stations:
        title = (station.get("title") or "").strip().lower()
        if name_l and title == name_l:
            return station

    slug = ""
    if "/directo/" in page:
        slug = page.rsplit("/directo/", 1)[-1].strip("/")
    if slug:
        for station in stations:
            video = (station.get("mediasetstation$videoPageUrl") or "").lower()
            if slug in video:
                return station
            title = (station.get("title") or "").lower().replace(" ", "")
            if slug.replace("-", "") in title.replace(" ", ""):
                return station
    return None


def _parse_channel_attrs(attributes: str | None) -> dict[str, str]:
    out = dict(_DEFAULT_ATTR_REPLACEMENTS)
    if not attributes:
        return out
    for part in attributes.split(";"):
        if "=" not in part:
            continue
        key, val = part.split("=", 1)
        key, val = key.strip(), val.strip()
        if key and val:
            out[key] = val
    return out


def _apply_attr_replacements(text: str, replacements: dict[str, str]) -> str:
    # Como la APK (channel.k): sustituye claves en la URL construida (browser→ctv).
    for key, val in replacements.items():
        if key and val and key != val:
            text = text.replace(key, val)
    return text


def _build_selector_url(media_selector: dict, replacements: dict[str, str]) -> str:
    base = str(media_selector.get("url") or "")
    if not base:
        raise MediasetError("mediaSelector sin url")
    params = {k: v for k, v in media_selector.items() if k != "url"}
    query = urllib.parse.urlencode(params, safe=":,|")
    return _apply_attr_replacements(f"{base}?{query}", replacements)


def _parse_smil(smil_xml: str) -> tuple[str, str, str]:
    """Devuelve (mpd_url, release_pid, account_id)."""
    # Preferir <video src> / <ref src>
    src_match = re.search(r'<video[^>]+src="([^"]+)"', smil_xml)
    if not src_match:
        src_match = re.search(r'<ref[^>]+src="([^"]+)"', smil_xml)
    if not src_match:
        raise MediasetError("SMIL sin URL de vídeo")
    mpd = src_match.group(1)

    pid = ""
    aid = ""
    track = re.search(r'trackingData"\s+value="([^"]+)"', smil_xml)
    if not track:
        track = re.search(r'name="trackingData"\s+value="([^"]+)"', smil_xml)
    blob = track.group(1) if track else smil_xml
    m_pid = re.search(r"(?:^|[|&])pid=([^|&\"']+)", blob)
    m_aid = re.search(r"(?:^|[|&])aid=([^|&\"']+)", blob)
    if m_pid:
        pid = m_pid.group(1)
    if m_aid:
        aid = m_aid.group(1)

    if not pid or not aid:
        # Fallback XML parse
        try:
            root = ET.fromstring(smil_xml)
            for param in root.iter():
                if param.tag.endswith("param") and param.attrib.get("name") == "trackingData":
                    value = param.attrib.get("value") or ""
                    for piece in value.split("|"):
                        if piece.startswith("pid="):
                            pid = piece[4:]
                        if piece.startswith("aid="):
                            aid = piece[4:]
        except ET.ParseError:
            pass

    if not pid or not aid:
        raise MediasetError("SMIL sin pid/aid Widevine")
    return mpd, pid, aid


def _anonymous_login() -> tuple[str, str, str]:
    """sid, beToken, basic Authorization value."""
    client_id = str(uuid.uuid4())
    data = _http_json(
        LOGIN_URL,
        data={"appName": APP_NAME, "client_id": client_id},
    )
    resp = data.get("response") or {}
    sid = str(resp.get("sid") or "")
    be = str(resp.get("beToken") or "")
    if not sid or not be:
        raise MediasetError("Login anónimo Mediaset incompleto")
    basic = "Basic " + base64.b64encode(f":{be}".encode("utf-8")).decode("ascii")
    return sid, be, basic


def resolve_ott(
    page_url: str,
    *,
    name: str = "",
    attributes: str | None = None,
) -> MediasetStream:
    """Path c91 de la APK: lineal CTV con DRM (anuncios TDT de cadena)."""
    station = find_station(page_url, name)
    if station is None:
        raise MediasetError(
            f"No se encontró la emisora Mediaset para {name or page_url}."
        )
    channel_code = str(station.get("callSign") or "").strip()
    if not channel_code:
        raise MediasetError(
            f"{station.get('title') or name} no publica callSign OTT."
        )

    sid, be, basic = _anonymous_login()
    check = _http_json(
        CHECK_TMPL.format(sid=sid),
        data={
            "channelCode": channel_code,
            "streamType": "LIVE",
            "delivery": "Streaming",
            "createDevice": True,
            "overrideAppName": APP_NAME,
        },
        headers={"Authorization": f"Bearer {be}"},
    )
    media_selector = (check.get("response") or {}).get("mediaSelector") or {}
    if not media_selector:
        raise MediasetError("playback/check sin mediaSelector")

    replacements = _parse_channel_attrs(attributes)
    selector_url = _build_selector_url(media_selector, replacements)
    smil = _http(
        selector_url,
        headers={"authorization": basic, "Authorization": basic},
    ).decode("utf-8", "replace")
    mpd, pid, aid = _parse_smil(smil)
    license_url = LICENSE_TMPL.format(
        pid=urllib.parse.quote(pid, safe=""),
        aid=urllib.parse.quote(aid, safe=""),
        token=urllib.parse.quote(be, safe=""),
    )
    return MediasetStream(
        manifest=mpd,
        mode="ott",
        license_url=license_url,
        be_token=be,
        basic_auth=basic,
        release_pid=pid,
        account_id=aid,
        channel_code=channel_code,
        headers={
            "User-Agent": USER_AGENT,
            "Origin": ORIGIN,
            "Referer": ORIGIN + "/",
            "Authorization": basic,
        },
    )


def resolve_ssai(page_url: str, *, name: str = "") -> MediasetStream:
    """Fallback mediaSelectorAlt (Google SSAI) — puede mostrar cortinilla."""
    station = find_station(page_url, name)
    if station is None:
        raise MediasetError(
            f"No se encontró la emisora Mediaset para {name or page_url}."
        )
    asset = _dai_asset(station, prefer="browser")
    if not asset:
        raise MediasetError(
            f"{station.get('title') or name} no publica asset DAI/HLS abierto."
        )

    page = page_url or (station.get("mediasetstation$videoPageUrl") or "")
    guid = str(uuid.uuid4())
    form = {
        "ppid": guid,
        "vpa": "auto",
        "wta": "1",
        "vpmute": "0",
        "cust_params": (
            f"device=desktop&os=desktop&userType=infinity"
            f"&raw_ppid={guid}&puid={guid}&tad=0"
        ),
        "url": page,
    }
    data = _http_json(SSAI_TMPL.format(asset=asset), data=form, form=True)
    manifest = data.get("stream_manifest")
    if not manifest:
        raise MediasetError("Mediaset no devolvió stream_manifest.")

    poll = data.get("polling_frequency")
    try:
        freq = float(poll) if poll is not None else 10.0
    except (TypeError, ValueError):
        freq = 10.0

    return MediasetStream(
        manifest=str(manifest),
        mode="ssai",
        session_update_url=(data.get("session_update_url") or None),
        polling_frequency=max(5.0, freq),
        stream_id=(str(data["stream_id"]) if data.get("stream_id") else None),
        headers={
            "User-Agent": USER_AGENT,
            "Origin": ORIGIN,
            "Referer": ORIGIN + "/",
        },
    )


def resolve_stream(
    page_url: str,
    *,
    name: str = "",
    attributes: str | None = None,
    prefer_ott: bool = True,
) -> MediasetStream:
    """OTT lineal (APK c91) primero; SSAI solo si falla."""
    errors: list[str] = []
    if prefer_ott:
        try:
            return resolve_ott(page_url, name=name, attributes=attributes)
        except MediasetError as exc:
            errors.append(f"OTT: {exc}")
    try:
        return resolve_ssai(page_url, name=name)
    except MediasetError as exc:
        errors.append(f"SSAI: {exc}")
        raise MediasetError(" | ".join(errors)) from exc


def resolve_hls(page_url: str, *, name: str = "") -> str:
    return resolve_stream(page_url, name=name).manifest


class DaiSessionKeeper:
    """Mantiene viva la sesión DAI (solo modo SSAI)."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self, stream: MediasetStream) -> None:
        self.stop()
        if stream.mode != "ssai":
            return
        url = stream.session_update_url
        if not url:
            return
        interval = stream.polling_frequency
        stop = threading.Event()
        self._stop = stop

        def loop() -> None:
            from .sslutil import urlopen

            while not stop.wait(interval):
                try:
                    req = urllib.request.Request(
                        url,
                        headers={
                            "User-Agent": USER_AGENT,
                            "Origin": ORIGIN,
                            "Referer": ORIGIN + "/",
                            "Accept": "*/*",
                        },
                        method="GET",
                    )
                    with urlopen(req, timeout=15, allow_insecure_fallback=True) as resp:
                        resp.read(256)
                except Exception:  # noqa: BLE001
                    pass

        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread = None
