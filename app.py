"""
Clipify - Local YouTube-to-Vertical-Clip Engine (lightweight edition)

Zero web-framework dependencies: runs on Python's built-in http.server.
Only external requirements: yt-dlp (pip) and ffmpeg/ffprobe (on PATH).

Finished clips are saved permanently on this PC (default: ~/Videos/Clipify)
and can also be downloaded through the browser.
"""

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import queue
import traceback
import uuid
import zipfile
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import quote, unquote, urlparse

# Make console output safe for any video title
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("clipify")

# ---------------------------------------------------------------- config
HOST = os.environ.get("CLIPIFY_HOST", "127.0.0.1")
PORT = int(os.environ.get("CLIPIFY_PORT", "8000"))

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
WORK_DIR = BASE_DIR / "work"            # temporary files, wiped on start
HISTORY_FILE = BASE_DIR / "history.json"
COOKIES_FILE = BASE_DIR / "cookies.txt"  # optional Netscape cookie file

OUTPUT_DIR = Path(
    os.environ.get("CLIPIFY_OUTPUT_DIR") or (Path.home() / "Videos" / "Clipify")
).expanduser()

MAX_HEIGHT = int(os.environ.get("CLIPIFY_MAX_HEIGHT", "1080"))
MAX_HISTORY = 50

OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
shutil.rmtree(WORK_DIR, ignore_errors=True)
WORK_DIR.mkdir(exist_ok=True)

NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
CHILD_ENV = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}

# ---------------------------------------------------------------- tools


def _find_exe(name: str) -> Optional[str]:
    found = shutil.which(name)
    if found:
        return found
    candidates = [Path(sys.prefix) / "Scripts", Path(sys.prefix) / "bin"]
    try:
        import site
        candidates.append(Path(site.getusersitepackages()).parent / "Scripts")
    except Exception:
        pass
    for drive in ("C:", "D:"):
        candidates += [Path(f"{drive}/ffmpeg/bin"), Path(f"{drive}/yt-dlp")]
    for d in candidates:
        for ext in ("", ".exe"):
            p = d / f"{name}{ext}"
            if p.is_file():
                return str(p)
    return None


def _yt_dlp_cmd() -> Optional[list[str]]:
    exe = _find_exe("yt-dlp")
    if exe:
        return [exe]
    try:
        import yt_dlp  # noqa: F401
        return [sys.executable, "-m", "yt_dlp"]
    except ImportError:
        return None


YT_DLP = _yt_dlp_cmd()
FFMPEG = _find_exe("ffmpeg")
FFPROBE = _find_exe("ffprobe")
NODE = _find_exe("node") or _find_exe("deno")

for _name, _val in (("yt-dlp", YT_DLP), ("ffmpeg", FFMPEG), ("ffprobe", FFPROBE)):
    if _val:
        log.info("found %-8s %s", _name, " ".join(_val) if isinstance(_val, list) else _val)
    else:
        log.warning("MISSING %s - clipping will fail until it is installed", _name)


def _tool_version(cmd: list[str], flag: str) -> Optional[str]:
    try:
        r = subprocess.run(cmd + [flag], capture_output=True, text=True, timeout=15,
                           encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
        line = r.stdout.strip().splitlines()
        return line[0][:80] if line else None
    except Exception:
        return None


_versions: dict[str, Optional[str]] = {}
_nvenc: Optional[bool] = None


def nvenc_available() -> bool:
    """Probe once whether the NVIDIA hardware encoder works."""
    global _nvenc
    if _nvenc is None:
        _nvenc = False
        if FFMPEG:
            try:
                r = subprocess.run(
                    [FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                     "-i", "color=black:s=256x256:d=0.2", "-c:v", "h264_nvenc",
                     "-f", "null", "-"],
                    capture_output=True, timeout=20, creationflags=NO_WINDOW)
                _nvenc = r.returncode == 0
            except Exception:
                pass
        log.info("Encoder: %s", "NVENC (GPU)" if _nvenc else "libx264 (CPU)")
    return _nvenc


# ---------------------------------------------------------------- helpers


def ts_to_seconds(ts: str) -> float:
    try:
        parts = [float(p) for p in ts.strip().split(":")]
    except ValueError:
        parts = []
    if 1 <= len(parts) <= 3:
        total = 0.0
        for p in parts:
            total = total * 60 + p
        return total
    raise ValueError(f"Invalid timestamp '{ts}' - use HH:MM:SS, MM:SS or SS")


def sanitize(name: str) -> str:
    cleaned = name.encode("ascii", errors="ignore").decode("ascii")
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", cleaned)
    cleaned = re.sub(r"\s+", "_", cleaned).strip("_.")[:60]
    return cleaned or "clip"


YT_URL_RE = re.compile(
    r"^(https?://)?((www|m|music)\.)?(youtube\.com/(watch\?|shorts/|live/)|youtu\.be/)",
    re.I,
)


def cookie_args(browser: Optional[str]) -> list[str]:
    # yt-dlp rewrites the cookie file it is given, so hand it a throwaway copy:
    # the user's cookies.txt is never modified (or corrupted if yt-dlp is killed).
    if COOKIES_FILE.is_file() and COOKIES_FILE.stat().st_size > 0:
        fd, tmp = tempfile.mkstemp(prefix="cookies_", suffix=".txt", dir=WORK_DIR)
        os.close(fd)
        shutil.copyfile(COOKIES_FILE, tmp)
        return ["--cookies", tmp]
    if browser:
        return ["--cookies-from-browser", browser]
    return []


def ytdlp_base(browser: Optional[str]) -> list[str]:
    if not YT_DLP:
        raise RuntimeError("yt-dlp is not installed. Install it with: pip install yt-dlp")
    cmd = YT_DLP + ["--no-playlist", "--no-warnings", "--no-mtime"]
    if NODE:
        cmd += ["--js-runtimes", Path(NODE).stem.lower()]
    return cmd + cookie_args(browser)


FORMAT = (
    f"bv*[height<={MAX_HEIGHT}][vcodec^=avc1]+ba[ext=m4a]/"
    f"bv*[height<={MAX_HEIGHT}][ext=mp4]+ba[ext=m4a]/"
    f"b[height<={MAX_HEIGHT}][ext=mp4]/b[height<={MAX_HEIGHT}]/b"
)

# Center-crop to 9:16 (even width; untouched if the video is already narrow)
CROP = "crop=w='min(iw,trunc(ih*9/16/2)*2)':h=ih"


def friendly_ytdlp_error(output: str) -> str:
    low = output.lower()
    if "could not copy" in low and "cookie" in low:
        return "Could not read browser cookies. Close that browser completely or pick another one."
    if "dpapi" in low:
        return "Could not decrypt browser cookies. Pick a different browser, or export cookies.txt."
    if "private video" in low:
        return "This video is private and cannot be downloaded."
    if "sign in to confirm" in low or "not a bot" in low:
        return "YouTube wants a sign-in (bot check). Select your browser for cookies and retry."
    if "age" in low and "sign in" in low:
        return "This video is age-restricted. Select a signed-in browser for cookies and retry."
    if "429" in low or "too many requests" in low:
        return "YouTube rate limit hit. Wait a few minutes and try again."
    if "video unavailable" in low:
        return "This video is unavailable - removed or region-locked."
    tail = "\n".join(output.strip().splitlines()[-6:])
    return f"yt-dlp failed: {tail[-500:]}"


def run(cmd: list[str], timeout: int = 1800) -> subprocess.CompletedProcess:
    log.info("run: %s", " ".join(Path(cmd[0]).name if i == 0 else c for i, c in enumerate(cmd[:6])))
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=timeout, env=CHILD_ENV, creationflags=NO_WINDOW)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout or f"exit code {r.returncode}").strip()[-800:])
    return r


# ---------------------------------------------------------------- jobs

jobs: dict[str, dict] = {}
jobs_lock = threading.Lock()
work_queue: "queue.Queue[tuple[str, dict]]" = queue.Queue()


def save_history() -> None:
    with jobs_lock:
        data = list(jobs.values())[-MAX_HISTORY:]
    try:
        tmp = HISTORY_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        tmp.replace(HISTORY_FILE)
    except Exception as e:
        log.warning("Could not save history: %s", e)


def load_history() -> None:
    if not HISTORY_FILE.is_file():
        return
    try:
        for j in json.loads(HISTORY_FILE.read_text(encoding="utf-8")):
            if j.get("status") not in ("done", "failed"):
                j["status"] = "failed"
                j["error"] = j["progress"] = "Interrupted (server was stopped)"
            if j.get("status") == "done":
                # Drop clips that the user deleted from disk
                out = Path(j.get("output_dir") or "")
                names = [unquote(c.rsplit("/", 1)[-1]) for c in j.get("clips", [])]
                if not any((out / n).is_file() for n in names if n.endswith(".mp4")):
                    continue
            jobs[j["job_id"]] = j
    except Exception as e:
        log.warning("Could not read history: %s", e)


def new_job(url: str) -> dict:
    job_id = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    return {
        "job_id": job_id, "url": url, "status": "queued", "progress": "Queued...",
        "clips": [], "error": None, "error_detail": None, "video_title": None,
        "thumbnail": None, "output_dir": None,
        "created_at": datetime.now(timezone.utc).isoformat(), "elapsed_sec": 0, "logs": [],
    }


def jlog(job: dict, msg: str) -> None:
    job["logs"].append(f"[{datetime.now():%H:%M:%S}] {msg}")
    del job["logs"][:-60]
    log.info("[%s] %s", job["job_id"][-6:], msg)


def fetch_info(url: str, browser: Optional[str]) -> dict:
    r = subprocess.run(
        ytdlp_base(browser) + ["-f", FORMAT, "-J", url],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=120, env=CHILD_ENV, creationflags=NO_WINDOW,
    )
    if r.returncode != 0:
        raise RuntimeError(friendly_ytdlp_error(r.stderr + r.stdout))
    return json.loads(r.stdout)


def encoder_args(nvenc: bool) -> list[str]:
    if nvenc:
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "21", "-pix_fmt", "yuv420p"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p"]


_ranged: Optional[bool] = None


def ranged_reads() -> bool:
    """Whether this ffmpeg can request web streams in small ranges (FFmpeg 8+)."""
    global _ranged
    if _ranged is None:
        try:
            r = subprocess.run([FFMPEG, "-hide_banner", "-h", "protocol=http"], capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=15,
                               creationflags=NO_WINDOW)
            _ranged = "-initial_request_size" in r.stdout
        except Exception:
            _ranged = False
        if not _ranged:
            log.warning("FFmpeg 8+ is needed for fast clip streaming - HD videos may be downloaded in full")
    return _ranged


def stream_args() -> list[str]:
    """ffmpeg options for reading a YouTube stream URL. YouTube throttles open-ended requests
    to a crawl, so ask for 4 MB ranges (like yt-dlp does) and retry occasional refusals."""
    args = ["-rw_timeout", "15000000"]  # give up after 15 s without data
    if ranged_reads():
        args += ["-request_size", str(4 << 20), "-initial_request_size", str(1 << 20), "-seekable", "1"]
    return args + ["-reconnect", "1", "-reconnect_on_http_error", "403,429,5xx",
                   "-reconnect_delay_max", "8"]


def check_length(path: Path, expected: float) -> None:
    """ffmpeg can exit successfully after a web stream ends early; treat that as a failure."""
    if not FFPROBE:
        return
    r = run([FFPROBE, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=duration",
             "-of", "csv=p=0", str(path)], timeout=30)
    try:
        got = float(r.stdout.strip().strip(","))
    except ValueError:
        raise RuntimeError("streamed clip has no readable video")
    if got < min(expected * 0.9, expected - 0.5):
        raise RuntimeError(f"stream ended early ({got:.1f}s of {expected:.1f}s)")


def encode(inputs: list[str], start: Optional[float], dur: Optional[float], out: Path,
           headers: Optional[str] = None, timeout: int = 1800) -> None:
    """Cut + 9:16 crop + encode in one ffmpeg pass. Falls back to CPU if NVENC fails."""
    if not FFMPEG:
        raise RuntimeError("ffmpeg is not installed or not on PATH (https://ffmpeg.org)")
    remote = any(s.startswith("http") for s in inputs)
    cmd = [FFMPEG, "-hide_banner", "-loglevel", "error", "-y"]
    for src in inputs:
        if src.startswith("http"):
            cmd += stream_args()
            if headers:
                cmd += ["-headers", headers]
        if start:
            cmd += ["-ss", f"{start:.3f}"]
        cmd += ["-i", src]
    if dur:
        cmd += ["-t", f"{dur:.3f}"]
    if len(inputs) == 2:
        cmd += ["-map", "0:v:0", "-map", "1:a:0"]
    else:
        cmd += ["-map", "0:v:0", "-map", "0:a:0?"]
    tail = ["-vf", CROP, "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(out)]

    if nvenc_available():
        try:
            run(cmd + encoder_args(True) + tail, timeout)
            return
        except RuntimeError as e:
            msg = str(e).lower()
            if remote and any(k in msg for k in ("timed out", "403", "error opening", "i/o error",
                                                 "input/output")):
                raise  # network problem, not an encoder problem
            log.warning("NVENC failed (%s) - retrying on CPU", str(e)[:120])
    run(cmd + encoder_args(False) + tail, timeout)


def download_full(job: dict, url: str, browser: Optional[str], work: Path) -> Path:
    """Download the whole video (<= MAX_HEIGHT) with yt-dlp's reliable chunked downloader."""
    jlog(job, f"Downloading video (max {MAX_HEIGHT}p)...")
    job["status"] = "downloading"
    ytdlp_download(job, ytdlp_base(browser) + [
        "-f", FORMAT, "--merge-output-format", "mp4", "--newline",
        "-o", str(work / "source.%(ext)s"), url], "Downloading...")
    src = next((p for p in work.iterdir() if p.name.startswith("source.")
                and p.suffix in (".mp4", ".mkv", ".webm")), None)
    if not src:
        raise RuntimeError("yt-dlp finished but produced no video file")
    jlog(job, f"Downloaded {src.stat().st_size / 1e6:.1f} MB")
    job["status"] = "processing"
    return src


def ytdlp_download(job: dict, args: list[str], label: str) -> None:
    """Run yt-dlp, streaming its % progress into the job."""
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", errors="replace", env=CHILD_ENV,
                            creationflags=NO_WINDOW)
    tail: list[str] = []
    for line in proc.stdout:  # type: ignore[union-attr]
        line = line.strip()
        if not line:
            continue
        tail = (tail + [line])[-25:]
        m = re.search(r"\[download\]\s+(\d+(?:\.\d+)?)%", line)
        if m:
            job["progress"] = f"{label} {m.group(1)}%"
    if proc.wait() != 0:
        raise RuntimeError(friendly_ytdlp_error("\n".join(tail)))


def process(job: dict, req: dict) -> None:
    started = datetime.now(timezone.utc)
    work = WORK_DIR / job["job_id"]
    work.mkdir(exist_ok=True)
    browser = req.get("browser") or None
    url = req["url"]

    def tick() -> None:
        job["elapsed_sec"] = round((datetime.now(timezone.utc) - started).total_seconds(), 1)

    try:
        # 1. metadata (also gives direct stream URLs)
        job["status"], job["progress"] = "downloading", "Fetching video info..."
        jlog(job, f"URL: {url}")
        info = fetch_info(url, browser)
        title = info.get("title") or "video"
        job["video_title"], job["thumbnail"] = title, info.get("thumbnail")
        duration = float(info.get("duration") or 0)
        jlog(job, f"Video: {title} ({duration / 60:.1f} min)")

        out_dir = OUTPUT_DIR / f"{sanitize(title)}_{datetime.now():%Y%m%d_%H%M%S}"
        out_dir.mkdir(parents=True, exist_ok=True)
        job["output_dir"] = str(out_dir)
        jlog(job, f"Saving to: {out_dir}")
        jlog(job, f"Encoder: {'NVENC (GPU)' if nvenc_available() else 'libx264 (CPU)'}")
        base = sanitize(title)

        # 2. work out the segments
        if req["mode"] == "auto":
            n = int(req["num_clips"])
            if duration <= 0:
                raise RuntimeError("Could not read the video length (live streams are not supported)")
            seg = duration / n
            segments = [(i * seg, seg) for i in range(n)]
        else:
            segments = []
            for c in req["clips"]:
                s, e = ts_to_seconds(c["start"]), ts_to_seconds(c["end"])
                if e <= s:
                    raise RuntimeError(f"Start ({c['start']}) must be before end ({c['end']})")
                if duration and s >= duration:
                    raise RuntimeError(f"Start {c['start']} is past the end of the video")
                segments.append((s, (min(e, duration) if duration else e) - s))

        total = len(segments)
        clip_paths: list[Path] = []

        # 3. produce the clips
        if req["mode"] == "auto":
            # Whole video is needed anyway: download once (<= MAX_HEIGHT), then cut locally.
            src = download_full(job, url, browser, work)
            for i, (s, d) in enumerate(segments, 1):
                job["progress"] = f"Encoding clip {i} of {total}..."
                tick()
                out = out_dir / f"{base}_{i:02d}.mp4"
                encode([str(src)], s, d, out)
                clip_paths.append(out)
                jlog(job, f"Clip {i}/{total} saved: {out.name} ({out.stat().st_size / 1e6:.1f} MB)")
        else:
            # Fast path: stream only the requested ranges straight from YouTube into ffmpeg.
            # If YouTube throttles/blocks that, download the video once and cut locally.
            fmts = info.get("requested_formats") or [info]
            urls = [f["url"] for f in fmts if f.get("url")]
            hdrs = fmts[0].get("http_headers") or info.get("http_headers") or {}
            header_str = "".join(f"{k}: {v}\r\n" for k, v in hdrs.items())
            src: Optional[Path] = None
            for i, (s, d) in enumerate(segments, 1):
                job["status"] = "processing"
                job["progress"] = f"Downloading + encoding clip {i} of {total}..."
                tick()
                out = out_dir / f"{base}_{i:02d}.mp4"
                jlog(job, f"Clip {i}/{total}: {s:.0f}s -> {s + d:.0f}s ({d:.0f}s)")
                if src is None and urls:
                    try:
                        limit = max(60, d * 4) if ranged_reads() else max(30, d * 3)
                        encode(urls, s, d, out, header_str, timeout=int(limit))
                        check_length(out, d)
                    except (RuntimeError, subprocess.TimeoutExpired) as e:
                        out.unlink(missing_ok=True)
                        jlog(job, "Direct streaming is slow/blocked - downloading the video once instead")
                        log.info("direct stream failed: %s", str(e)[:200])
                        src = download_full(job, url, browser, work)
                if src is None and not urls:
                    src = download_full(job, url, browser, work)
                if src is not None:
                    job["progress"] = f"Encoding clip {i} of {total}..."
                    encode([str(src)], s, d, out)
                clip_paths.append(out)
                jlog(job, f"  saved {out.name} ({out.stat().st_size / 1e6:.1f} MB)")

        jid = job["job_id"]
        links = [f"/download/{jid}/{quote(p.name)}" for p in clip_paths]
        if len(links) > 1:
            links.insert(0, f"/download/{jid}/{quote(base + '_all_clips.zip')}")
        job["clips"] = links
        job["status"] = "done"
        job["progress"] = f"Done! {total} clip(s) saved to {out_dir}"
        jlog(job, "Job complete")
    except Exception as exc:
        job["status"] = "failed"
        job["error"] = str(exc)
        job["error_detail"] = traceback.format_exc()
        job["progress"] = f"Error: {exc}"
        jlog(job, f"FAILED: {exc}")
        log.exception("Job %s failed", job["job_id"])
    finally:
        tick()
        shutil.rmtree(work, ignore_errors=True)
        save_history()


def worker() -> None:
    """One job at a time keeps CPU/GPU/network load low."""
    while True:
        job_id, req = work_queue.get()
        job = jobs.get(job_id)
        if job:
            process(job, req)
        work_queue.task_done()


# ---------------------------------------------------------------- HTTP


def detect_browsers() -> list[str]:
    if os.name != "nt":
        return [b for b in ("chrome", "firefox", "brave", "chromium", "edge", "safari")
                if shutil.which(b)]
    checks = {
        "chrome": r"Google\Chrome\Application\chrome.exe",
        "edge": r"Microsoft\Edge\Application\msedge.exe",
        "firefox": r"Mozilla Firefox\firefox.exe",
        "brave": r"BraveSoftware\Brave-Browser\Application\brave.exe",
        "opera": r"Opera\opera.exe",
        "vivaldi": r"Vivaldi\Application\vivaldi.exe",
    }
    roots = [os.environ.get(k, "") for k in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")]
    return [b for b, rel in checks.items() if any(r and Path(r, rel).exists() for r in roots)]


BROWSERS = detect_browsers()


def job_file(job_id: str, name: str) -> Optional[Path]:
    job = jobs.get(job_id)
    if not job or not job.get("output_dir"):
        return None
    p = Path(job["output_dir"]) / Path(name).name
    return p if p.is_file() else None


class Handler(BaseHTTPRequestHandler):
    server_version = "Clipify"

    def log_message(self, fmt, *args):  # keep the console quiet (polling is noisy)
        pass

    # -- responses
    def send_json(self, data, status: int = 200) -> None:
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def error(self, status: int, msg: str) -> None:
        self.send_json({"detail": msg}, status)

    def send_file(self, path: Path, ctype: str, download_name: Optional[str] = None) -> None:
        size = path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(size))
        if download_name:
            self.send_header("Content-Disposition",
                             f"attachment; filename*=UTF-8''{quote(download_name)}")
        self.end_headers()
        with open(path, "rb") as f:
            shutil.copyfileobj(f, self.wfile, 1024 * 256)

    # -- routing
    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                return self.send_file(STATIC_DIR / "index.html", "text/html; charset=utf-8")
            if path == "/api/health":
                return self.health()
            if path == "/api/auth/browsers":
                return self.send_json({"browsers": BROWSERS})
            if path == "/api/jobs":
                with jobs_lock:
                    return self.send_json(list(reversed(jobs.values())))
            m = re.fullmatch(r"/api/status/([\w-]+)", path)
            if m:
                job = jobs.get(m.group(1))
                return self.send_json(job) if job else self.error(404, "Job not found")
            m = re.fullmatch(r"/download/([\w-]+)/([^/]+)", path)
            if m:
                return self.download(m.group(1), unquote(m.group(2)))
            m = re.fullmatch(r"/static/([\w.-]+)", path)
            if m and (STATIC_DIR / m.group(1)).is_file():
                return self.send_file(STATIC_DIR / m.group(1), "application/octet-stream")
            self.error(404, "Not found")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/api/clip":
            return self.create_clip()
        m = re.fullmatch(r"/api/open/([\w-]+)", path)
        if m:
            job = jobs.get(m.group(1))
            target = Path(job["output_dir"]) if job and job.get("output_dir") else OUTPUT_DIR
            if not target.is_dir():
                target = OUTPUT_DIR
            open_folder(target)
            return self.send_json({"opened": str(target)})
        if path == "/api/open":
            open_folder(OUTPUT_DIR)
            return self.send_json({"opened": str(OUTPUT_DIR)})
        self.error(404, "Not found")

    def do_DELETE(self):
        # Removes jobs from the history list only - saved videos stay on disk.
        path = urlparse(self.path).path
        if path == "/api/cleanup":
            with jobs_lock:
                done = [k for k, j in jobs.items() if j["status"] in ("done", "failed")]
                for k in done:
                    jobs.pop(k)
            save_history()
            return self.send_json({"detail": "history cleared", "folders_removed": len(done)})
        m = re.fullmatch(r"/api/job/([\w-]+)", path)
        if m:
            with jobs_lock:
                jobs.pop(m.group(1), None)
            save_history()
            return self.send_json({"detail": "removed"})
        self.error(404, "Not found")

    # -- handlers
    def health(self):
        if not _versions:
            _versions["yt-dlp"] = _tool_version(YT_DLP, "--version") if YT_DLP else None
            _versions["ffmpeg"] = _tool_version([FFMPEG], "-version") if FFMPEG else None
            _versions["ffprobe"] = _tool_version([FFPROBE], "-version") if FFPROBE else None
        tools = {
            "yt-dlp": {"found": bool(YT_DLP), "version": _versions.get("yt-dlp")},
            "ffmpeg": {"found": bool(FFMPEG), "version": _versions.get("ffmpeg")},
            "ffprobe": {"found": bool(FFPROBE), "version": _versions.get("ffprobe")},
        }
        self.send_json({
            "status": "ok" if YT_DLP and FFMPEG else "degraded",
            "tools": tools, "nvenc": nvenc_available(), "browsers": BROWSERS,
            "output_dir": str(OUTPUT_DIR),
        })

    def create_clip(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            return self.error(400, "Invalid JSON body")

        url = str(req.get("url") or "").strip()
        if not YT_URL_RE.match(url):
            return self.error(422, "Not a valid YouTube URL")
        if not YT_DLP:
            return self.error(503, "yt-dlp is not installed. Install it with: pip install yt-dlp")
        if not FFMPEG:
            return self.error(503, "ffmpeg is not installed or not on PATH (https://ffmpeg.org)")

        mode = req.get("mode")
        if mode == "manual":
            clips = req.get("clips") or []
            if not clips:
                return self.error(400, "Add at least one clip")
            try:
                for c in clips:
                    if ts_to_seconds(c["start"]) >= ts_to_seconds(c["end"]):
                        return self.error(400, f"Start ({c['start']}) must be before end ({c['end']})")
            except (ValueError, KeyError, TypeError) as e:
                return self.error(400, str(e))
        elif mode == "auto":
            try:
                n = int(req.get("num_clips") or 0)
            except (TypeError, ValueError):
                n = 0
            if not 1 <= n <= 20:
                return self.error(400, "Number of clips must be between 1 and 20")
            req["num_clips"] = n
        else:
            return self.error(400, "mode must be 'manual' or 'auto'")

        browser = req.get("browser")
        if browser and browser not in BROWSERS:
            return self.error(400, f"Unknown browser '{browser}'")

        req["url"] = url
        job = new_job(url)
        with jobs_lock:
            jobs[job["job_id"]] = job
        if work_queue.qsize() or any(j["status"] in ("downloading", "processing") for j in jobs.values()):
            job["progress"] = "Waiting for the current job to finish..."
        work_queue.put((job["job_id"], req))
        log.info("Queued job %s [%s]", job["job_id"], mode)
        self.send_json(job)

    def download(self, job_id: str, name: str):
        if name.endswith(".zip"):
            job = jobs.get(job_id)
            if not job or job["status"] != "done":
                return self.error(404, "File not found")
            files = [job_file(job_id, unquote(c.rsplit("/", 1)[-1])) for c in job["clips"]
                     if c.endswith(".mp4")]
            files = [f for f in files if f]
            if not files:
                return self.error(404, "Clips were moved or deleted")
            # Build on demand (no compression - mp4 is already compressed), then discard.
            fd, tmp = tempfile.mkstemp(suffix=".zip", dir=WORK_DIR)
            os.close(fd)
            try:
                with zipfile.ZipFile(tmp, "w", zipfile.ZIP_STORED) as zf:
                    for f in files:
                        zf.write(f, f.name)
                return self.send_file(Path(tmp), "application/zip", Path(name).name)
            finally:
                os.unlink(tmp)
        f = job_file(job_id, name)
        if not f:
            return self.error(404, "File not found (moved or deleted?)")
        self.send_file(f, "video/mp4", f.name)


def open_folder(path: Path) -> None:
    try:
        if os.name == "nt":
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
    except Exception as e:
        log.warning("Could not open folder: %s", e)


def main() -> None:
    load_history()
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=nvenc_available, daemon=True).start()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    log.info("Clips are saved to: %s", OUTPUT_DIR)
    log.info("Clipify running at http://%s:%d  (Ctrl+C to stop)", HOST, PORT)
    if "--open" in sys.argv:
        import webbrowser
        threading.Timer(1.0, webbrowser.open, [f"http://{HOST}:{PORT}"]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Stopping...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
