# Mediaset Infinity en TV-Win (OTT lineal + Widevine)

Documento de referencia para **no volver a romper** el path que muestra
**publicidad TDT de cadena** (no la cortinilla Google “En estos momentos hay
una pausa en TV…”). Validado contra la APK **TDTSpain** y TV-Win **≥ 1.4.9**.

## Resumen ejecutivo

| Pregunta | Respuesta |
|----------|-----------|
| ¿Cómo lo hace Android (TDTSpain)? | `stream10` → login anónimo → `playback/check` → SMIL → **MPD lineal CTV cifrado (Widevine)** |
| ¿Qué NO es el path bueno? | Solo Google SSAI (`pubads…/ssai/event/…`) como path principal |
| ¿Por qué la cortinilla Google? | SSAI sin spot digital rellena con slate; no es el lineal TDT |
| ¿Cómo lo reproduce Windows? | Proxy local (Akamai) + Shaka + Widevine en **WebView2 (proceso STA)**, HWND **reparentado** al panel de `VideoWindow` (como libVLC) |

**Regla de oro:** si Mediaset “funciona” pero en publicidad sale la cortinilla
de internet, **no** estáis en el path OTT de la APK. Revisad este documento
antes de tocar `tvwin/mediaset.py` o `tvwin/mediaset_drm.py`.

---

## 1. Hallazgos en la APK TDTSpain

Fuente de catálogo remota (también usada por TV-Win):

- `https://www.tdtspain.com/canales/canalesv2.json`
- Tipo de stream Mediaset: **`stream10`**
- Ejemplo Cuatro: `"streamtype": "stream10"`, attrs `browser=ctv`, `mobile=ctv`

### Config `streamstype.stream10` (extracto)

```json
{
  "atributtes": {
    "appname": "web//mediasetplay-web/1.2.1-d1b2024",
    "initUrl": "https://services-ott-prod-fe.mediaset.net/esp/static/nownext/v3.0/nownext.json",
    "station": "mediasetstation$videoPageUrl",
    "idstation": "callSign",
    "idasset": "mediasetstation$daiAssetKeyMap",
    "idtoken": "infinity2",
    "urltoken": "https://services-ott-prod-fe.mediaset.net/esp/idm/v3.0/anonymous/login",
    "mediaSelector": "https://services-ott-prod-fe.mediaset.net/esp/playback/v3.0/check?sid=${token.clave}",
    "mediaSelectorAlt": "https://pubads.g.doubleclick.net/ssai/event/$assetdai/streams",
    "datamediaSelectorAlt": "ppid=$token.guid&vpa=auto&wta=1&vpmute=0&cust_params=device%3Ddesktop%26os%3Ddesktop%26userType%3Dinfinity%26…&url=",
    "license": "https://widevine.entitlement.theplatform.eu/wv/web/ModularDrm/getRawWidevineLicense?releasePid=${stream.releasePID}&account=http%3A%2F%2Faccess.auth.theplatform.com%2Fdata%2FAccount%2F${stream.accountID}&schema=1.0&token=${token.token}"
  },
  "headers": {
    "Origin": "https://www.mediasetinfinity.es",
    "Referer": "https://www.mediasetinfinity.es/"
  }
}
```

### Dos resolvers en el código decompilado

| Clase APK | Token / id | Endpoint | Resultado |
|-----------|------------|----------|-----------|
| **`c91`** (LIVE) | `stream10es` | `mediaSelector` → check OTT → SMIL thePlatform | **Lineal CTV** con anuncios TDT embebidos; DRM Widevine |
| **`b91`** | `stream10DAI` | `mediaSelectorAlt` → Google SSAI | HLS DAI; si no hay ad → **slate Google** |

En LIVE, la APK construye el body del check así (simplificado):

```json
{
  "channelCode": "<callSign, p.ej. CT>",
  "streamType": "LIVE",
  "delivery": "Streaming",
  "createDevice": true,
  "overrideAppName": "web//mediasetplay-web/1.2.1-d1b2024"
}
```

Tras el check, monta la URL SMIL con los params de `mediaSelector` y **sustituye
atributos del canal** (`browser` → `ctv` en Cuatro/Telecinco). Eso cambia el
MPD de `…/web.mpd` a `…/ctv.mpd` (perfil CTV).

El SMIL trae `trackingData` con `pid=` (releasePid) y `aid=` (accountId) para
la licencia Widevine. El fetch del SMIL usa `Authorization: Basic` con
`":" + beToken` (usuario vacío).

Buffers por defecto en el objeto de stream de la APK (`x91`): tras OTT LIVE
suelen quedar ~`minbufferms=10000`, `bufferforplaybackms=5000`.

---

## 2. Por qué fallaron los intentos solo-SSAI

1. **SSAI mobile/desktop** puede devolver un `stream_manifest` reproducible en
   libVLC, pero en cortes publicitarios el DAI inserta la **cortinilla** si no
   rellena spot digital. Eso **no** es la publi TDT del lineal.
2. El lineal OTT (`directos.mediasetinfinity.es/…/mpd-cenc/…`) es **CENC +
   Widevine** (y PlayReady). libVLC en Windows **no** reproduce ese Modular DRM.
3. Pedir el MPD **directo desde el motor Edge** sin proxy suele acabar en
   **403 Akamai**. El cliente Python (Origin/Referer/UA correctos + a veces
   Basic) sí obtiene 200 → hace falta **proxy local** de CDN + licencia.
4. Embeber WebView2 **en el mismo hilo que Tk** provoca
   `RPC_E_CHANGED_MODE` (Tk MTA vs WebView2 STA). Por eso el host DRM va en
   **proceso hijo STA** y luego se hace `SetParent` al panel.

---

## 3. Arquitectura actual en TV-Win

```
Canal stream10 (Cuatro, Telecinco, FDF…)
        │
        ▼
tvwin/mediaset.py :: resolve_stream(prefer_ott=True)
        │
        ├─ resolve_ott()     ← path bueno (c91)
        │     1) POST anonymous/login → sid, beToken
        │     2) POST playback/check?sid=… (Bearer beToken)
        │     3) GET SMIL thePlatform (Basic ":"+beToken)
        │        + replace attrs browser→ctv
        │     4) MPD + license_url Widevine
        │
        └─ resolve_ssai()    ← SOLO fallback (b91); puede slate Google
        │
        ▼
stream.needs_drm == True
        │
        ▼
tvwin/player.py :: _play_mediaset()
        │  detiene libVLC, deja VideoWindow visible
        ▼
tvwin/mediaset_drm.py :: MediasetDrmSession
        │
        ├─ Proceso hijo STA: python -m tvwin.mediaset_drm --host …
        │     (o TV-Win.exe --mediaset-drm <status.json> si frozen)
        │     · WebView2 frameless + Shaka Player
        │     · HTTP local: /play /hide /proxy/… /license /ping
        │
        └─ Proceso UI: lee hwnd+port del status JSON
              SetParent(hwnd_webview, panel.winfo_id())
              MoveWindow → llena el panel (como set_hwnd de VLC)
```

### Ficheros clave

| Fichero | Rol |
|---------|-----|
| `tvwin/mediaset.py` | Resolve OTT (+ fallback SSAI), tokens, SMIL, license URL |
| `tvwin/mediaset_drm.py` | Proxy Akamai, host WebView2 STA, SetParent, zap reutilizando proceso |
| `tvwin/player.py` | `_play_mediaset`, watchdog DRM, calidad/buffer |
| `tvwin/channels.py` | Catálogo v2; `is_mediaset` si `streamtype == stream10` |
| `main.py` | Flag `--mediaset-drm` para el host en el .exe portable |
| `tvwin/app.py` | Prefs `video_quality`, `buffer_ms`, `rebuffer_ms` |

### Flujo de zapping Mediaset→Mediaset

1. `stop(kill=False)`: oculta HWND hijo, `/hide` (página negra); **no** mata el proceso.
2. Nuevo `resolve_ott` + `POST /play` con la config nueva.
3. Mismo `pid` del host; segundo zap ~instantáneo si el host ya está caliente.

Matar el host solo en `StreamPlayer.destroy()` (`stop(kill=True)`).

---

## 4. Checklist de regresión (si “se rompe otra vez”)

### Síntoma: cortinilla Google en publicidad

- [ ] ¿`resolve_stream` sigue con `prefer_ott=True`?
- [ ] ¿El stream activo tiene `mode == "ott"` y `needs_drm`?
- [ ] ¿Los attrs del canal aplican `browser→ctv`? (sin eso puede ir a `web.mpd`)
- [ ] ¿No se ha vuelto a forzar solo SSAI “porque VLC lo abre más fácil”?

### Síntoma: ventana web aparte / se cierra al cambiar de canal / HUD “OK 1280x720”

- [ ] Debe usarse `MediasetDrmSession` con **SetParent** al `VideoWindow.panel`, no `webview.create_window` suelto como UI principal.
- [ ] El HTML del player **no** debe mostrar HUD de depuración.
- [ ] El proceso host debe **reutilizarse** (`/play`), no `Popen`+`terminate` en cada zap.

### Síntoma: negro total / no arranca DRM

- [ ] Runtime **WebView2** instalado en Windows.
- [ ] `pywebview` empaquetado (`--collect-all webview` en CI / `build_portable.bat`).
- [ ] Status file `~/.tv-win/mediaset_drm_host.json` con `port` y `hwnd`.
- [ ] Proxy: MPD vía `/proxy/…` (no URL Akamai cruda en el browser).
- [ ] No intentar crear EdgeChrome en el hilo MTA de Tk (`RPC_E_CHANGED_MODE`).

### Síntoma: 403 en CDN

- [ ] Proxy debe pedir con `Origin`/`Referer` `https://www.mediasetinfinity.es` y UA desktop.
- [ ] SMIL con `Authorization: Basic` (`:` + beToken).
- [ ] Reescritura de URLs absolutas del CDN a `http://127.0.0.1:<port>/proxy…` dentro del MPD.

### Síntoma: captura de pantalla negra

- Esperado con Widevine (protección de contenido). No indica fallo de vídeo.

### Prueba manual rápida

1. Abrir **Cuatro** o **Telecinco**.
2. Confirmar que el vídeo llena la **misma** ventana “TV-Win · …” (no otra).
3. Esperar bloque publicitario: debe verse **publi TDT**, no slate Google.
4. Zapear a otro Mediaset y volver: sin cerrar/abrir ventana rara; cambio razonable.
5. Zapear a La 1 (HLS): debe ocultarse el HWND DRM y volver libVLC.

### Prueba de resolve (dev)

```bat
python -c "from tvwin.mediaset import resolve_stream; s=resolve_stream('https://www.mediasetinfinity.es/directo/cuatro/', name='Cuatro', attributes='browser=ctv;mobile=ctv'); print(s.mode, s.needs_drm, s.manifest, bool(s.license_url))"
```

Esperado: `ott True …/ctv.mpd True`.

---

## 5. Preferencias (alineadas con la APK)

En **Ajustes** (prefs en `~/.tv-win/prefs.json`):

| Pref | Efecto |
|------|--------|
| `video_quality` | `auto` / `1080` / `720` / `480` / `360` → ABR maxHeight en Shaka; HLS variant pick en VLC |
| `buffer_ms` | Default 10000 → `bufferingGoal` Shaka y `:network-caching` VLC |
| `rebuffer_ms` | Default 5000 → `rebufferingGoal` Shaka |

No hace falta tocar estos valores para que la publi TDT sea correcta; afectan fluidez/calidad.

---

## 6. Qué no hacer en cambios futuros

1. **No** sustituir OTT por SSAI “para simplificar” o “porque VLC basta”.
2. **No** abrir el MPD cifrado directamente en libVLC.
3. **No** crear WebView2 embebido con `EdgeChrome` en el hilo principal de Tk sin proceso STA.
4. **No** matar el host DRM en cada `stop()` de zapping (`kill=False` por defecto).
5. **No** quitar el proxy local “porque en el navegador a veces carga”.
6. **No** ignorar attrs `browser=ctv` del catálogo v2.

---

## 7. Historial breve

| Versión | Cambio |
|---------|--------|
| ≤ 1.4.7 | SSAI (mobile/desktop) en libVLC → slate Google / tirones |
| 1.4.8 | OTT + Widevine vía WebView2 en **ventana aparte** (publi TDT OK, UX mala) |
| **1.4.9** | Mismo path OTT; WebView2 **reparentado** a `VideoWindow`; host reutilizado al zapear |

APK de referencia usada en el análisis: `TDTSpain.apk` (catálogo
`tdtspain.com/canales/canalesv*`, decompilación jadx: `c91` / `b91` / `l91` /
`x91`).

---

## 8. Contacto de mantenimiento

Si este path se rompe tras un cambio de Mediaset/thePlatform/Akamai:

1. Releer este doc y el checklist §4.
2. Re-probar `resolve_ott` y el SMIL/license a mano.
3. Solo si Mediaset retira el lineal anónimo: reanalizar APK/catálogo v2;
   **no** asumir que SSAI es equivalente a TDT.
