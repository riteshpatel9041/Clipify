@echo off
title Clipify
cd /d "%~dp0"

python --version >nul 2>&1
if errorlevel 1 (
    echo  [ERROR] Python not found. Install Python 3.10+ from https://python.org
    pause
    exit /b 1
)

if exist ".venv\Scripts\activate.bat" call .venv\Scripts\activate.bat

:: YouTube changes often; an outdated yt-dlp is the #1 cause of "HTTP 403" errors.
echo  [INFO] Checking for yt-dlp updates...
python -m pip install -U -q --disable-pip-version-check yt-dlp

ffmpeg -version >nul 2>&1
if errorlevel 1 if not exist "C:\ffmpeg\bin\ffmpeg.exe" (
    echo  [WARN] ffmpeg not found. Install it with: winget install Gyan.FFmpeg
)

python app.py --open
pause
