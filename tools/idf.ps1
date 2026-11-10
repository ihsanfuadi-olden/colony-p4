# Runs idf.py inside an exported ESP-IDF v5.5.5 environment.
# v5.5.5, not 5.5.6: in 5.5.6 the MIPI-CSI driver rejects RAW->RGB/YUV output on
# ESP32-P4 silicon before v3.0, and esp_video 2.5 still takes that path there.
# Usage: powershell -ExecutionPolicy Bypass -File tools\idf.ps1 <idf.py args>
$ErrorActionPreference = 'Continue'
$idfPath = Join-Path $env:USERPROFILE 'esp\v5.5.5\esp-idf'
# ESP-IDF refuses to run when launched from Git Bash (MSYS); drop its markers.
foreach ($v in 'MSYSTEM', 'MSYSTEM_PREFIX', 'MINGW_PREFIX') { Remove-Item "Env:$v" -ErrorAction SilentlyContinue }
. (Join-Path $idfPath 'export.ps1') *> $null
Set-Location (Split-Path $PSScriptRoot -Parent)
idf.py @args
exit $LASTEXITCODE
