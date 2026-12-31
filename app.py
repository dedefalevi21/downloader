import ipaddress
import os
import re
import secrets
import socket
import time
from urllib.parse import urlsplit

from flask import Flask, abort, jsonify, request, send_file, send_from_directory

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)

app = Flask(__name__, static_folder="assets")
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024
app.config["JSON_SORT_KEYS"] = False

try:
    import yt_dlp
    YTDLP_OK = True
except ImportError:
    yt_dlp = None
    YTDLP_OK = False

TASK_ID_RE = re.compile(r"^[0-9a-f]{16}$")
TEMP_SUFFIXES = (".part", ".ytdl", ".temp")


def valid_url(value):
    """Accept public HTTP(S) URLs only; reject local/private literal IPs."""
    if not isinstance(value, str) or not value or len(value) > 2048:
        return False
    try:
        parsed = urlsplit(value.strip())
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            return False
        if parsed.username or parsed.password:
            return False
        host = parsed.hostname.rstrip(".").lower()
        if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
            return False
        try:
            address = ipaddress.ip_address(host)
            if not address.is_global:
                return False
        except ValueError:
            # A hostname is allowed; local-only names are not.
            if "." not in host:
                return False
        return True
    except (ValueError, UnicodeError):
        return False


def detect_site(url):
    host = (urlsplit(url).hostname or "").lower()
    if host == "instagram.com" or host.endswith(".instagram.com") or host == "instagr.am":
        return "instagram"
    if host == "tiktok.com" or host.endswith(".tiktok.com"):
        return "tiktok"
    if host in ("t.me", "telegram.me") or host.endswith(".telegram.me"):
        return "telegram"
    if host in ("facebook.com", "fb.watch") or host.endswith(".facebook.com"):
        return "facebook"
    if host in ("twitter.com", "x.com") or host.endswith((".twitter.com", ".x.com")):
        return "twitter"
    if host in ("youtube.com", "youtu.be", "youtube-nocookie.com") or host.endswith((".youtube.com", ".youtube-nocookie.com")):
        return "youtube"
    return "unknown"


def error_response(message, status=400):
    return jsonify({"error": str(message)[:500]}), status


def get_task_files(task_id):
    return [
        name for name in os.listdir(DOWNLOAD_DIR)
        if name.startswith(task_id)
        and not name.lower().endswith(TEMP_SUFFIXES)
        and os.path.isfile(os.path.join(DOWNLOAD_DIR, name))
    ]


@app.route("/")
def index():
    return send_from_directory(BASE_DIR, "index.html")


@app.route("/assets/<path:subpath>")
def assets(subpath):
    return send_from_directory(os.path.join(BASE_DIR, "assets"), subpath)


@app.route("/api/health")
def health():
    return jsonify({"status": "ok", "yt_dlp": YTDLP_OK})


@app.route("/api/info", methods=["POST"])
def info():
    if not YTDLP_OK:
        return error_response("yt-dlp belum terinstal di server.", 500)
    body = request.get_json(silent=True) or {}
    url = body.get("url", "")
    if not valid_url(url):
        return error_response("URL tidak valid atau mengarah ke alamat lokal/private.")

    try:
        opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 20}
        with yt_dlp.YoutubeDL(opts) as ydl:
            data = ydl.extract_info(url.strip(), download=False)

        videos, audios = [], []
        for fmt in data.get("formats") or []:
            ext = fmt.get("ext")
            if not ext or ext == "mhtml":
                continue
            vcodec = fmt.get("vcodec")
            acodec = fmt.get("acodec")
            item = {
                "format_id": str(fmt.get("format_id") or ""),
                "ext": ext,
                "resolution": fmt.get("format_note") or fmt.get("resolution") or "Audio",
                "filesize": fmt.get("filesize") or fmt.get("filesize_approx"),
                "fps": fmt.get("fps"),
                "tbr": fmt.get("tbr"),
                "has_audio": acodec not in (None, "none"),
            }
            if vcodec not in (None, "none"):
                videos.append(item)
            elif acodec not in (None, "none"):
                audios.append(item)

        # Show a useful spread of qualities, not simply the largest duplicate formats.
        videos.sort(key=lambda x: (x.get("height") or 0, x.get("filesize") or 0), reverse=True)
        audios.sort(key=lambda x: x.get("tbr") or 0, reverse=True)
        return jsonify({
            "title": data.get("title") or "Video",
            "duration": data.get("duration"),
            "thumbnail": data.get("thumbnail"),
            "uploader": data.get("uploader") or "",
            "videos": videos[:12],
            "audios": audios[:6],
            "detected_site": detect_site(url),
        })
    except Exception as exc:
        app.logger.exception("Metadata extraction failed")
        return error_response("Gagal mengambil informasi media. Periksa URL atau coba lagi nanti.", 502)


@app.route("/api/download", methods=["POST"])
def download():
    if not YTDLP_OK:
        return error_response("yt-dlp belum terinstal di server.", 500)

    body = request.get_json(silent=True) or {}
    url = body.get("url", "")
    kind = body.get("kind", "video")
    raw_format_id = str(body.get("format_id") or "").strip()
    if not valid_url(url):
        return error_response("URL tidak valid atau mengarah ke alamat lokal/private.")
    if kind not in ("video", "audio"):
        return error_response("Jenis unduhan tidak valid.")
    if raw_format_id and (len(raw_format_id) > 80 or not re.fullmatch(r"[A-Za-z0-9_.-]+", raw_format_id)):
        return error_response("Pilihan format tidak valid.")

    site = detect_site(url)
    task_id = secrets.token_hex(8)
    outtmpl = os.path.join(DOWNLOAD_DIR, task_id + ".%(ext)s")
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "continuedl": True,
        "overwrites": False,
        "outtmpl": outtmpl,
        "restrictfilenames": True,
        "windowsfilenames": True,
    }

    if kind == "audio":
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]
    else:
        # A selected format may be video-only. Add best audio and merge; if unavailable,
        # fall back to the best single-file format.
        if raw_format_id:
            opts["format"] = f"{raw_format_id}+bestaudio/best"
        elif site in ("instagram", "tiktok", "facebook", "twitter", "telegram"):
            opts["format"] = "best[ext=mp4]/best"
        else:
            opts["format"] = "bestvideo+bestaudio/best"
        opts["merge_output_format"] = "mp4"

    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            meta = ydl.extract_info(url.strip(), download=True)

        produced = get_task_files(task_id)
        if not produced:
            app.logger.error("yt-dlp completed but produced no final file for task %s", task_id)
            return error_response("Proses selesai tetapi file hasil unduhan tidak ditemukan. Coba format lain.", 500)
        # Prefer the largest completed output; temporary/partial files are excluded above.
        produced.sort(key=lambda name: os.path.getsize(os.path.join(DOWNLOAD_DIR, name)), reverse=True)
        filename = produced[0]
        path = os.path.join(DOWNLOAD_DIR, filename)
        size = os.path.getsize(path)
        if size <= 0:
            return error_response("File hasil unduhan kosong. Silakan coba lagi.", 500)

        return jsonify({
            "task_id": task_id,
            "filename": filename,
            "title": meta.get("title") or "download",
            "ext": os.path.splitext(filename)[1].lstrip("."),
            "size": size,
            "detected_site": site,
        })
    except Exception as exc:
        app.logger.exception("Download failed for task %s", task_id)
        # Remove incomplete files from this task only.
        for name in os.listdir(DOWNLOAD_DIR):
            if name.startswith(task_id):
                try:
                    os.remove(os.path.join(DOWNLOAD_DIR, name))
                except OSError:
                    pass
        message = str(exc).lower()
        if "ffmpeg" in message:
            return error_response("FFmpeg belum tersedia atau gagal memproses file. Pastikan FFmpeg terpasang di server.", 500)
        return error_response("Download gagal. Coba perbarui yt-dlp, pilih kualitas lain, atau coba lagi nanti.", 502)


@app.route("/api/file/<task_id>")
def file(task_id):
    if not TASK_ID_RE.fullmatch(task_id):
        abort(400)
    files = get_task_files(task_id)
    if not files:
        abort(404)
    files.sort(key=lambda name: os.path.getsize(os.path.join(DOWNLOAD_DIR, name)), reverse=True)
    filename = files[0]
    return send_file(
        os.path.join(DOWNLOAD_DIR, filename),
        as_attachment=True,
        download_name=filename,
        conditional=True,
        max_age=0,
    )


def cleanup_old(minutes=60):
    cutoff = time.time() - minutes * 60
    for name in os.listdir(DOWNLOAD_DIR):
        path = os.path.join(DOWNLOAD_DIR, name)
        try:
            if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                os.remove(path)
        except OSError:
            app.logger.warning("Could not clean old download file: %s", name)


if __name__ == "__main__":
    cleanup_old()
    app.run(host="0.0.0.0", port=8000, debug=False, threaded=True)
