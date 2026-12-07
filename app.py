"""Video Indirici - Instagram, X (Twitter) ve TikTok linklerinden en yüksek kalitede mp4 indirir.

Çalıştırma:  python app.py   (veya gunicorn, Dockerfile'a bak)
Gereksinim:  ffmpeg (video + ses akışlarını birleştirmek için)
"""
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from collections import defaultdict, deque
from urllib.parse import urlparse

import yt_dlp
from flask import Flask, abort, jsonify, request, send_file, send_from_directory

# ---------------------------------------------------------------- ayarlar
ALLOWED_DOMAINS = ("instagram.com", "instagr.am", "twitter.com", "x.com", "tiktok.com")
TMP_ROOT = os.path.join(tempfile.gettempdir(), "video-indirici")
JOB_TTL = 15 * 60                 # dosyalar 15 dk sonra silinir
MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT", "3"))
RATE_LIMIT = (20, 10 * 60)        # IP başına 10 dakikada en fazla 20 indirme
COOKIES_FILE = os.environ.get("COOKIES_FILE")  # Instagram giriş isteyen videolar için (opsiyonel)

os.makedirs(TMP_ROOT, exist_ok=True)
app = Flask(__name__, static_folder="static", static_url_path="/static")

JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT)
HITS: dict[str, deque] = defaultdict(deque)

URL_RE = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


# ---------------------------------------------------------------- yardımcılar
def extract_url(text: str) -> str | None:
    """Paylaşım metninin içinden ilk linki çıkarır."""
    m = URL_RE.search(text or "")
    if not m:
        return None
    return m.group(0).rstrip(".,;:!?)]}»”'\"")


def is_allowed(url: str) -> bool:
    try:
        p = urlparse(url)
    except ValueError:
        return False
    if p.scheme not in ("http", "https") or not p.hostname:
        return False
    host = p.hostname.lower()
    return any(host == d or host.endswith("." + d) for d in ALLOWED_DOMAINS)


def friendly_error(msg: str) -> str:
    m = msg.lower()
    if any(k in m for k in ("login", "log in", "cookies", "sign in", "authentication")):
        return "Bu video giriş gerektiriyor (özel hesap ya da Instagram kısıtlaması). Sunucuya cookies.txt eklemen gerekebilir."
    if any(k in m for k in ("private", "protected", "not available", "unavailable", "removed", "deleted")):
        return "Video bulunamadı ya da herkese açık değil."
    if "no video" in m or "there is no video" in m:
        return "Bu gönderide video yok."
    if "unsupported url" in m:
        return "Bu link desteklenmiyor. Videonun kendi linkini yapıştır."
    if any(k in m for k in ("429", "too many", "rate")):
        return "Platform çok fazla istek gördü, biraz bekleyip tekrar dene."
    return "Video indirilemedi. Linkin herkese açık bir videoya ait olduğundan emin ol."


def rate_limited(ip: str) -> bool:
    limit, window = RATE_LIMIT
    now = time.time()
    q = HITS[ip]
    while q and now - q[0] > window:
        q.popleft()
    if len(q) >= limit:
        return True
    q.append(now)
    return False


def client_ip() -> str:
    fwd = request.headers.get("X-Forwarded-For", "")
    return fwd.split(",")[0].strip() if fwd else (request.remote_addr or "?")


# ---------------------------------------------------------------- indirme işi
def run_job(job_id: str, url: str) -> None:
    job = JOBS[job_id]
    workdir = os.path.join(TMP_ROOT, job_id)
    os.makedirs(workdir, exist_ok=True)

    state = {"done_streams": 0, "n": 1}

    def hook(d):
        if d["status"] == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            frac = (d.get("downloaded_bytes") or 0) / total if total else 0
            pct = (state["done_streams"] + min(frac, 1)) / state["n"] * 100
            job["progress"] = max(job["progress"], round(min(pct, 99), 1))
        elif d["status"] == "finished":
            state["done_streams"] += 1
            if state["done_streams"] >= state["n"]:
                job["status"] = "processing"

    opts = {
        "outtmpl": os.path.join(workdir, "%(extractor)s_%(id)s.%(ext)s"),
        # En yüksek çözünürlük; eşitlikte H.264 + AAC (WhatsApp/Instagram ile uyumlu) ve en yüksek bitrate
        "format": "bv*+ba/b",
        "format_sort": ["res", "fps", "vcodec:h264", "acodec:aac", "br"],
        "merge_output_format": "mp4",
        "noplaylist": True,
        "restrictfilenames": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 3,
        "socket_timeout": 20,
        "progress_hooks": [hook],
    }
    if COOKIES_FILE and os.path.exists(COOKIES_FILE):
        opts["cookiefile"] = COOKIES_FILE

    with SLOTS:
        try:
            job["status"] = "downloading"
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                # Karusel / çoklu gönderilerde ilk videoyu al
                if info.get("entries"):
                    entries = [e for e in info["entries"] if e]
                    if not entries:
                        raise yt_dlp.utils.DownloadError("There is no video in this post")
                    info = entries[0]
                state["n"] = max(len(info.get("requested_formats") or []), 1)
                job["title"] = (info.get("title") or "video")[:120]
                job["height"] = info.get("height")
                done = ydl.process_ie_result(info, download=True)

            path = None
            for rd in (done.get("requested_downloads") or []):
                if rd.get("filepath") and os.path.exists(rd["filepath"]):
                    path = rd["filepath"]
                    break
            if not path:
                files = [f for f in os.listdir(workdir) if f.lower().endswith((".mp4", ".mov", ".webm", ".mkv"))]
                if files:
                    path = os.path.join(workdir, files[0])
            if not path:
                raise RuntimeError("Dosya oluşturulamadı")

            job["path"] = path
            job["filename"] = os.path.basename(path)
            job["progress"] = 100
            job["status"] = "done"
        except Exception as e:  # noqa: BLE001
            job["status"] = "error"
            job["error"] = friendly_error(str(e))
            shutil.rmtree(workdir, ignore_errors=True)


def cleanup_loop() -> None:
    while True:
        time.sleep(60)
        now = time.time()
        with JOBS_LOCK:
            old = [jid for jid, j in JOBS.items() if now - j["created"] > JOB_TTL]
            for jid in old:
                JOBS.pop(jid, None)
        for jid in old:
            shutil.rmtree(os.path.join(TMP_ROOT, jid), ignore_errors=True)


# açılışta eski artıkları temizle
for _d in os.listdir(TMP_ROOT):
    shutil.rmtree(os.path.join(TMP_ROOT, _d), ignore_errors=True)
threading.Thread(target=cleanup_loop, daemon=True).start()


# ---------------------------------------------------------------- rotalar
@app.get("/")
def index():
    return send_from_directory("static", "index.html")


@app.post("/api/start")
def api_start():
    data = request.get_json(silent=True) or {}
    url = extract_url(data.get("url", ""))
    if not url:
        return jsonify(error="Geçerli bir link bulunamadı."), 400
    if not is_allowed(url):
        return jsonify(error="Sadece Instagram, X (Twitter) ve TikTok linkleri destekleniyor."), 400
    if rate_limited(client_ip()):
        return jsonify(error="Çok fazla istek gönderdin, birkaç dakika sonra tekrar dene."), 429

    job_id = uuid.uuid4().hex
    JOBS[job_id] = {
        "id": job_id, "status": "queued", "progress": 0, "created": time.time(),
        "title": None, "height": None, "filename": None, "path": None, "error": None,
    }
    threading.Thread(target=run_job, args=(job_id, url), daemon=True).start()
    return jsonify(id=job_id)


@app.get("/api/status/<job_id>")
def api_status(job_id):
    job = JOBS.get(job_id)
    if not job:
        return jsonify(status="error", error="İşlem bulunamadı ya da süresi doldu."), 404
    return jsonify({k: job[k] for k in ("status", "progress", "title", "height", "filename", "error")})


@app.get("/api/file/<job_id>")
def api_file(job_id):
    job = JOBS.get(job_id)
    if not job or job["status"] != "done" or not job["path"] or not os.path.exists(job["path"]):
        abort(404)
    return send_file(job["path"], mimetype="video/mp4", as_attachment=True, download_name=job["filename"])


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), threaded=True)
