# Clipify

Turn YouTube videos into 9:16 vertical clips for TikTok, Reels and Shorts. Everything runs on your own PC, and the clips are saved straight to a folder on your disk.

- **Lightweight**: the only Python package is `yt-dlp`. The web server is Python's built-in `http.server`, so there's no FastAPI, uvicorn or pydantic.
- **Saved locally**: clips go to `Videos\Clipify\<video title>_<date>\` and stay there. You can also download them from the browser, with an on-demand ZIP for multiple clips.
- **Manual mode** fetches only the time ranges you ask for. It streams them straight into FFmpeg and cuts, crops and encodes them in one pass.
- **Auto mode** downloads the video once, capped at 1080p, and splits it into N equal clips.
- **NVENC GPU encoding** on NVIDIA cards, with automatic fallback to CPU (libx264 `veryfast`).
- Jobs run one at a time to keep CPU, GPU and network load low. History survives restarts.

## Requirements

| Tool | Install |
|---|---|
| Python 3.10+ | [python.org](https://www.python.org/downloads/) |
| yt-dlp | `pip install -U yt-dlp` (the launchers do this for you) |
| FFmpeg 8+ and ffprobe | `winget install Gyan.FFmpeg`, or extract to `C:\ffmpeg\bin`. Older versions work, but HD clips may need a full download first |
| Node.js (recommended) | Used by yt-dlp to solve YouTube's JS challenges |

## Run

Double-click `run.bat`, or run `.\run.ps1`, or:

```powershell
python app.py --open
```

The app is at <http://127.0.0.1:8000>. Press Ctrl+C in the window to stop it.

## Settings (environment variables, all optional)

| Variable | Default | Meaning |
|---|---|---|
| `CLIPIFY_OUTPUT_DIR` | `%USERPROFILE%\Videos\Clipify` | Where clips are saved |
| `CLIPIFY_MAX_HEIGHT` | `1080` | Max source resolution to download |
| `CLIPIFY_PORT` | `8000` | Port |
| `CLIPIFY_HOST` | `127.0.0.1` | Bind address (keep it local) |

Example:

```powershell
$env:CLIPIFY_OUTPUT_DIR = "D:\MyClips"; python app.py --open
```

## YouTube "confirm you're not a bot"

Pick your browser in the **YouTube Authentication** dropdown, with that browser fully closed. If that doesn't work, export your YouTube cookies to `cookies.txt` in this folder. It is used automatically and is git-ignored. Never share it, because it contains your login.

## Files

```
app.py            backend (stdlib HTTP server + yt-dlp + ffmpeg)
static/index.html web UI
run.bat / run.ps1 launchers
history.json      job history (auto-created, git-ignored)
work/             temp files, wiped on every start
```

"Remove" and "Clear" in the UI only clear the history list. Your saved videos are never deleted. Use **Open Folder** to find them.
