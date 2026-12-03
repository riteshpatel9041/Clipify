# Clipify launcher (PowerShell)
Set-Location -Path $PSScriptRoot
$Host.UI.RawUI.WindowTitle = "Clipify"

if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    Write-Host "[ERROR] Python not found. Install Python 3.10+ from https://python.org" -ForegroundColor Red
    Read-Host "Press Enter to exit"; exit 1
}

if (Test-Path ".venv\Scripts\Activate.ps1") { & ".venv\Scripts\Activate.ps1" }

# YouTube changes often; an outdated yt-dlp is the #1 cause of "HTTP 403" errors.
Write-Host "[INFO] Checking for yt-dlp updates..." -ForegroundColor Cyan
python -m pip install -U -q --disable-pip-version-check yt-dlp

if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue) -and -not (Test-Path "C:\ffmpeg\bin\ffmpeg.exe")) {
    Write-Host "[WARN] ffmpeg not found. Install it with: winget install Gyan.FFmpeg" -ForegroundColor Yellow
}

python app.py --open
