# TV-Win

**Televisión en abierto para Windows**, sin navegador, sin cookies de webs y sin publicidad de apps.

Desarrollado por **[Aitor Riolobos (EA4HBL)](https://github.com/Aitorrio)**.

El catálogo se obtiene de la misma fuente pública que usa [TDT Spain](https://www.tdtspain.com/) (`canalesv2`). La reproducción usa **libVLC embebido** (ventana propia, modo proyección).

## Descargar

Ve a [Releases](https://github.com/Aitorrio/TV-Win/releases):

| Canal | Tag | Rama |
|-------|-----|------|
| **Estable** | [`latest-stable`](https://github.com/Aitorrio/TV-Win/releases/tag/latest-stable) | `main` |
| **Beta** | [`latest-beta`](https://github.com/Aitorrio/TV-Win/releases/tag/latest-beta) | `beta` |

1. Extrae la carpeta  
2. Ejecuta `TV-Win.exe`  
3. Elige un canal (doble clic o *Ver canal*)

La app puede comprobar y aplicar actualizaciones sola (Ajustes → canal Estable/Beta).

## Qué reproduce

| Tipo | Ejemplos | Cómo |
|------|----------|------|
| HLS directo | La 1, La 2, TRECE | libVLC |
| Atresmedia | Antena 3, laSexta, Neox… | Streamlink → DASH en libVLC (reconexión automática) |
| Mediaset | Cuatro, Telecinco, FDF… | stream10 OTT lineal CTV + Widevine (publi TDT de cadena; ver [docs](docs/mediaset-ott-drm.md)) |

Algunos canales pueden exigir IP en España (GEO).

Documentación técnica (para no romper paths delicados):

- [Mediaset OTT + Widevine](docs/mediaset-ott-drm.md) — path APK, por qué no SSAI, embed WebView2, checklist de regresión

## Controles

| Tecla | Acción |
|-------|--------|
| `Enter` | Ver canal |
| `Esc` | Detener |
| `F5` | Actualizar catálogo |
| `F` | Marcar / quitar favorito |
| `F11` | Pantalla completa |
| `PgUp` / `PgDn` | Canal anterior / siguiente |
| `Ctrl` + `,` | Ajustes |

En **Ajustes** puedes activar el modo proyección (vídeo a pantalla completa en otro monitor).

También: filtro **Favoritos**, clic en ★/☆ de la lista y bandeja del sistema (opcional).

## Desarrollo

Requisitos: Python 3.12+, Windows.

```bat
python -m pip install -r requirements.txt
powershell -ExecutionPolicy Bypass -File scripts\fetch_vlc.ps1
powershell -ExecutionPolicy Bypass -File scripts\fetch_ffmpeg.ps1
```

Ejecuta:

```bat
run.bat
```

Portable local:

```bat
build_portable.bat
```

## Release automática

- Push a **`main`** → release rolling **`latest-stable`**
- Push a **`beta`** → release rolling **`latest-beta`** (prerelease)

Cada build embebe libVLC, ffmpeg, iconos y `version.txt`.

## Aviso legal

TV-Win no aloja ni redistribuye emisiones: enlaza fuentes públicas de cada cadena / listas de TDT Spain. Respeta los términos de cada emisora. Uso personal / educativo.

## Licencia

MIT.
