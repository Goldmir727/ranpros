# RanProS - Arranque del radar en Windows (PowerShell)
# Ejecutar desde la raiz del proyecto con el entorno virtual activado

$ErrorActionPreference = "Stop"

$venv = Join-Path -Path $PSScriptRoot -ChildPath "..\env\Scripts\Activate.ps1" | Resolve-Path
if (-not (Test-Path $venv)) {
    Write-Error "No se encuentra el entorno virtual en env\"
    exit 1
}

& $venv

$envFile = Join-Path -Path $PSScriptRoot -ChildPath "..\.env" | Resolve-Path
if (-not (Test-Path $envFile)) {
    Write-Warning "No se encuentra .env. Copia .env.example a .env y rellena las credenciales."
}

Write-Host "Iniciando RanProS..." -ForegroundColor Cyan
python -u main.py
