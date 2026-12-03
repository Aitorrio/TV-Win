# Descarga runtime VLC Windows x64 (libvlc + plugins) para embebido.
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$PlayerDir = Join-Path $Root "player"
$VlcDir = Join-Path $PlayerDir "vlc"
New-Item -ItemType Directory -Force -Path $VlcDir | Out-Null

$Lib = Join-Path $VlcDir "libvlc.dll"
if ((Test-Path $Lib) -and (Test-Path (Join-Path $VlcDir "plugins"))) {
    Write-Host "VLC runtime ya existe en player\vlc\"
    exit 0
}

$LocalCandidates = @(
    "C:\Program Files\VideoLAN\VLC",
    "C:\Program Files (x86)\VideoLAN\VLC"
) | Where-Object { Test-Path (Join-Path $_ "libvlc.dll") } | Select-Object -First 1

function Copy-VlcRuntime([string]$SrcRoot) {
    Copy-Item (Join-Path $SrcRoot "libvlc.dll") $VlcDir -Force
    Get-ChildItem $SrcRoot -Filter "libvlc*.dll" | Copy-Item -Destination $VlcDir -Force
    Get-ChildItem $SrcRoot -Filter "*.dll" | Copy-Item -Destination $VlcDir -Force
    $Plugins = Join-Path $SrcRoot "plugins"
    if (Test-Path $Plugins) {
        Copy-Item $Plugins (Join-Path $VlcDir "plugins") -Recurse -Force
    }
}

if ($LocalCandidates) {
    Write-Host "Copiando VLC desde $LocalCandidates"
    Copy-VlcRuntime $LocalCandidates
    Write-Host "VLC listo (local): $VlcDir"
    exit 0
}

Write-Host "Descargando VLC 3.0.x win64 desde download.videolan.org..."
$Base = "https://download.videolan.org/pub/videolan/vlc/last/win64/"
$Index = Invoke-WebRequest -Uri $Base -UseBasicParsing -Headers @{ "User-Agent" = "TV-Win-CI" }
$Match = [regex]::Match($Index.Content, "href=`"(vlc-[0-9.]+-win64\.zip)`"")
if (-not $Match.Success) {
    throw "No se encontró vlc-*-win64.zip en $Base"
}
$ZipName = $Match.Groups[1].Value
$Url = $Base + $ZipName
Write-Host "URL: $Url"

$Tmp = Join-Path $env:TEMP ("tvwin-vlc-" + [guid]::NewGuid())
New-Item -ItemType Directory -Force -Path $Tmp | Out-Null
$Archive = Join-Path $Tmp $ZipName
Invoke-WebRequest -Uri $Url -OutFile $Archive -UseBasicParsing
$sizeMb = [math]::Round((Get-Item $Archive).Length / 1MB)
if ($sizeMb -lt 20) {
    throw "Descarga sospechosamente pequeña ($sizeMb MB). ¿mirror HTML?"
}
Expand-Archive -Path $Archive -DestinationPath $Tmp -Force

$FoundLib = Get-ChildItem -Path $Tmp -Recurse -Filter "libvlc.dll" | Select-Object -First 1
if (-not $FoundLib) { throw "libvlc.dll no encontrado tras extraer" }
Copy-VlcRuntime $FoundLib.Directory.FullName

$Total = [math]::Round(((Get-ChildItem $VlcDir -Recurse -File | Measure-Object Length -Sum).Sum) / 1MB)
Write-Host "VLC listo: $VlcDir ($Total MB)"
