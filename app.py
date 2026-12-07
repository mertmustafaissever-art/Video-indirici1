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
from flask import Flask, Response, abort, jsonify, request, send_file

# ---------------------------------------------------------------- ayarlar
ALLOWED_DOMAINS = ("instagram.com", "instagr.am", "twitter.com", "x.com", "tiktok.com")
TMP_ROOT = os.path.join(tempfile.gettempdir(), "video-indirici")
JOB_TTL = 15 * 60                 # dosyalar 15 dk sonra silinir
MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT", "3"))
RATE_LIMIT = (20, 10 * 60)        # IP başına 10 dakikada en fazla 20 indirme
COOKIES_FILE = os.environ.get("COOKIES_FILE")  # Instagram giriş isteyen videolar için (opsiyonel)

os.makedirs(TMP_ROOT, exist_ok=True)
app = Flask(__name__, static_folder=None)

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


ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def friendly_error(msg: str) -> str:
    detail = ANSI_RE.sub("", msg).replace("ERROR:", "").strip()
    detail = re.sub(r"\s*;?\s*please report this issue.*$", "", detail, flags=re.I | re.S)[:220]
    return _friendly(msg) + " (Ayrıntı: " + detail + ")"


def _friendly(msg: str) -> str:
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


# ---------------------------------------------------------------- sayfa
INDEX_HTML = r'''<!DOCTYPE html>
<html lang="tr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#ffd6e4">
<title>Fatma'nın Video İndiricisi 💕</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'%3E%3Ctext y='.9em' font-size='90'%3E💖%3C/text%3E%3C/svg%3E">
<style>
:root {
  --bg1: #ffe3ee;
  --bg2: #ffd0e2;
  --card: rgba(255, 255, 255, .78);
  --line: #ffc2d8;
  --text: #4a1f33;
  --muted: #a0607a;
  --pink: #ff4f8b;
  --pink2: #ff8fb1;
  --ok: #25d366;
  --err: #d6336c;
  --r: 24px;
}
* { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
html, body { margin: 0; color: var(--text);
  font: 16px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, system-ui, sans-serif; }
body { min-height: 100vh; background:
  radial-gradient(700px 420px at 90% -5%, #ffb3d1 0%, transparent 60%),
  radial-gradient(600px 400px at -10% 15%, #ffc9a8 0%, transparent 55%),
  linear-gradient(180deg, var(--bg1), var(--bg2)); background-attachment: fixed; }
.sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); }

/* arka planda yükselen kalpler */
.bg { position: fixed; inset: 0; overflow: hidden; pointer-events: none; z-index: 0; }
.bg span { position: absolute; bottom: -40px; opacity: 0; animation: rise linear infinite; }
@keyframes rise {
  0% { transform: translateY(0) rotate(-10deg); opacity: 0; }
  10% { opacity: .55; }
  90% { opacity: .35; }
  100% { transform: translateY(-115vh) rotate(14deg); opacity: 0; }
}

.wrap { position: relative; z-index: 1; max-width: 520px; margin: 0 auto;
  padding: calc(26px + env(safe-area-inset-top)) 18px calc(28px + env(safe-area-inset-bottom)); }

header { text-align: center; margin-bottom: 20px; }
.crown { font-size: 46px; display: inline-block; animation: beat 1.4s ease-in-out infinite; filter: drop-shadow(0 6px 10px rgba(255,79,139,.35)); }
@keyframes beat { 0%, 100% { transform: scale(1); } 15% { transform: scale(1.18); } 30% { transform: scale(1); } 45% { transform: scale(1.12); } }
h1 { margin: 6px 0 8px; font-size: 30px; line-height: 1.15; letter-spacing: -.02em; font-weight: 800; }
h1 span { background: linear-gradient(90deg, var(--pink), #ff8a5c); -webkit-background-clip: text; background-clip: text; color: transparent; }
.sub { margin: 0; color: var(--muted); font-weight: 600; }

.card { background: var(--card); border: 1.5px solid var(--line); border-radius: var(--r);
  padding: 16px; margin-bottom: 14px; display: flex; flex-direction: column; gap: 12px;
  backdrop-filter: blur(10px); -webkit-backdrop-filter: blur(10px);
  box-shadow: 0 10px 30px rgba(255, 79, 139, .15); animation: pop .45s cubic-bezier(.2, 1.4, .4, 1); }
.card[hidden] { display: none; }
@keyframes pop { from { transform: scale(.94) translateY(8px); opacity: 0; } to { transform: none; opacity: 1; } }

.field { position: relative; }
input[type=url] { width: 100%; padding: 15px 44px 15px 16px; border-radius: 16px; border: 1.5px solid var(--line);
  background: #fff; color: var(--text); font-size: 16px; outline: none; }
input[type=url]:focus { border-color: var(--pink); box-shadow: 0 0 0 4px rgba(255,79,139,.18); }
input::placeholder { color: #d6a3b7; }
.icon { position: absolute; right: 6px; top: 50%; transform: translateY(-50%); width: 36px; height: 36px;
  border: 0; border-radius: 50%; background: transparent; color: var(--muted); font-size: 16px; cursor: pointer; }
.icon[hidden] { display: none; }

.btn { border: 0; border-radius: 16px; padding: 13px 16px; font-size: 16px; font-weight: 700; cursor: pointer;
  color: var(--text); display: inline-flex; align-items: center; justify-content: center; gap: 8px;
  transition: transform .1s ease, opacity .15s, box-shadow .2s; position: relative; overflow: hidden; }
.btn:active { transform: scale(.96); }
.btn:disabled { opacity: .55; cursor: default; }
.btn.big { padding: 16px; font-size: 17px; }
.btn.primary { background: linear-gradient(135deg, var(--pink), #ff7ab0); color: #fff; box-shadow: 0 8px 20px rgba(255,79,139,.4); }
.btn.share { background: linear-gradient(135deg, #2bd96b, #19b857); color: #fff; box-shadow: 0 8px 20px rgba(37,211,102,.35); }
.btn.ghost { background: rgba(255,255,255,.7); border: 1.5px solid var(--line); color: var(--pink); }
.ico { font-size: 19px; }
.btn.primary .ico { animation: beat 1.4s ease-in-out infinite; }

.hint { margin: 0; font-size: 13.5px; color: var(--muted); text-align: center; }
.hint.err { color: var(--err); font-weight: 600; }

.row { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
.chip { padding: 4px 12px; border-radius: 999px; background: #ffe0ec; color: var(--pink); font-size: 13px; font-weight: 700; }
.label { color: var(--muted); font-size: 14.5px; font-weight: 600; }
.bar { height: 14px; border-radius: 99px; background: #ffe0ec; overflow: hidden; }
.fill { height: 100%; width: 0; border-radius: 99px; transition: width .3s ease;
  background: linear-gradient(90deg, var(--pink2), var(--pink), #ff8a5c); background-size: 200% 100%; animation: shimmer 1.6s linear infinite; }
@keyframes shimmer { to { background-position: -200% 0; } }
.meta { margin: 0; font-size: 13.5px; color: var(--muted); min-height: 1.3em; text-align: center; }
.done { margin: 0; text-align: center; font-size: 19px; font-weight: 800; color: var(--pink); }

video { width: 100%; max-height: 58vh; border-radius: 18px; background: #000; box-shadow: 0 8px 24px rgba(0,0,0,.18); }
.actions { display: flex; flex-direction: column; gap: 10px; }

.toast { position: fixed; z-index: 5; left: 50%; bottom: calc(24px + env(safe-area-inset-bottom)); transform: translateX(-50%);
  max-width: calc(100% - 32px); background: #fff; border: 1.5px solid var(--line); color: var(--text); padding: 11px 16px; border-radius: 14px;
  font-size: 14.5px; font-weight: 600; box-shadow: 0 10px 30px rgba(255,79,139,.25); }
.toast[hidden] { display: none; }
.toast.err { border-color: var(--err); color: var(--err); }

footer { margin-top: 22px; text-align: center; font-size: 17px; font-weight: 800; color: var(--pink); }

/* tıklayınca fışkıran kalpler */
.burst { position: fixed; z-index: 9; pointer-events: none; font-size: 22px; left: 0; top: 0;
  animation: fly var(--dur, 1.1s) cubic-bezier(.15, .7, .3, 1) forwards; }
@keyframes fly {
  0% { transform: translate(-50%, -50%) scale(.3); opacity: 1; }
  100% { transform: translate(calc(-50% + var(--dx)), calc(-50% + var(--dy))) scale(var(--s, 1)) rotate(var(--rot, 0deg)); opacity: 0; }
}

@media (prefers-reduced-motion: reduce) {
  .bg, .crown, .btn.primary .ico, .fill, .card { animation: none; }
  .burst { animation-duration: .01s; }
}

</style>
</head>
<body>
<div class="bg" id="bg" aria-hidden="true"></div>

<main class="wrap">
  <header>
    <div class="crown" aria-hidden="true">💖</div>
    <h1>Fatma'nın<br><span>Video İndiricisi</span></h1>
    <p class="sub">Kocan Mert, indirmene yardımcı oluyor 🥰</p>
  </header>

  <section class="card" id="inputCard">
    <label for="url" class="sr">Video linki</label>
    <div class="field">
      <input id="url" type="url" inputmode="url" autocomplete="off" autocapitalize="off" spellcheck="false"
             placeholder="Linki buraya yapıştır tatlım…">
      <button id="clearBtn" class="icon" type="button" aria-label="Temizle" hidden>✕</button>
    </div>

    <button id="pasteBtn" class="btn primary big" type="button">
      <span class="ico">💌</span> Son kopyalanan linki yapıştır
    </button>
    <button id="goBtn" class="btn ghost" type="button">İndir</button>

    <p class="hint" id="hint">Yapıştırır yapıştırmaz indirme kendiliğinden başlar ✨</p>
  </section>

  <section class="card" id="progressCard" hidden>
    <div class="row">
      <span class="chip" id="platform"></span>
      <span class="label" id="stage">Hazırlanıyor…</span>
    </div>
    <div class="bar"><div class="fill" id="fill"></div></div>
    <p class="meta" id="meta"></p>
  </section>

  <section class="card" id="resultCard" hidden>
    <p class="done">Videon hazır aşkım! 🎉</p>
    <video id="preview" controls playsinline preload="metadata"></video>
    <p class="meta" id="resultMeta"></p>
    <div class="actions">
      <button id="shareBtn" class="btn share big" type="button">
        <span class="ico">💞</span> WhatsApp / Instagram'da paylaş
      </button>
      <button id="saveBtn" class="btn ghost" type="button">Tekrar kaydet</button>
      <button id="newBtn" class="btn ghost" type="button">Yeni video 💕</button>
    </div>
    <p class="hint" id="shareHint"></p>
  </section>

  <p class="toast" id="toast" role="status" aria-live="polite" hidden></p>

  <footer>Mert sana çok aşık 💖</footer>
</main>
<script>
(() => {
  const $ = (id) => document.getElementById(id);
  const urlInput = $("url"), clearBtn = $("clearBtn"), pasteBtn = $("pasteBtn"), goBtn = $("goBtn");
  const hint = $("hint"), inputCard = $("inputCard");
  const progressCard = $("progressCard"), platformEl = $("platform"), stageEl = $("stage"), fill = $("fill"), meta = $("meta");
  const resultCard = $("resultCard"), preview = $("preview"), resultMeta = $("resultMeta");
  const shareBtn = $("shareBtn"), saveBtn = $("saveBtn"), newBtn = $("newBtn"), shareHint = $("shareHint");
  const toastEl = $("toast");

  const URL_RE = /https?:\/\/[^\s<>"']+/i;
  const PLATFORMS = [
    { name: "Instagram", hosts: ["instagram.com", "instagr.am"] },
    { name: "X (Twitter)", hosts: ["twitter.com", "x.com"] },
    { name: "TikTok", hosts: ["tiktok.com"] },
  ];

  let busy = false;
  let currentFile = null;      // File nesnesi (paylaşım için)
  let currentBlobUrl = null;


  // ---------- kalp efektleri
  const HEARTS = ["💖", "💕", "💗", "💘", "💝", "❤️", "💞", "🩷"];
  const reduce = window.matchMedia && matchMedia("(prefers-reduced-motion: reduce)").matches;
  function burst(x, y, count = 14, power = 1) {
    if (reduce) return;
    for (let i = 0; i < count; i++) {
      const el = document.createElement("span");
      el.className = "burst";
      el.textContent = HEARTS[Math.floor(Math.random() * HEARTS.length)];
      const ang = Math.random() * Math.PI * 2;
      const dist = (60 + Math.random() * 110) * power;
      el.style.left = x + "px";
      el.style.top = y + "px";
      el.style.setProperty("--dx", Math.cos(ang) * dist + "px");
      el.style.setProperty("--dy", Math.sin(ang) * dist - 70 * power + "px");
      el.style.setProperty("--s", (0.8 + Math.random() * 1.1).toFixed(2));
      el.style.setProperty("--rot", (Math.random() * 60 - 30).toFixed(0) + "deg");
      el.style.setProperty("--dur", (0.9 + Math.random() * 0.7).toFixed(2) + "s");
      document.body.appendChild(el);
      setTimeout(() => el.remove(), 1800);
    }
  }
  function burstFromEvent(e, n, p) {
    const r = e.currentTarget.getBoundingClientRect();
    burst(e.clientX || r.left + r.width / 2, e.clientY || r.top + r.height / 2, n, p);
  }
  function celebrate() {
    const w = innerWidth, h = innerHeight;
    [0.2, 0.5, 0.8].forEach((fx, i) => setTimeout(() => burst(w * fx, h * 0.4, 16, 1.4), i * 180));
  }
  (function floatingHearts() {
    if (reduce) return;
    const bg = document.getElementById("bg");
    for (let i = 0; i < 16; i++) {
      const s = document.createElement("span");
      s.textContent = HEARTS[i % HEARTS.length];
      s.style.left = Math.random() * 100 + "%";
      s.style.fontSize = 14 + Math.random() * 22 + "px";
      s.style.animationDuration = 9 + Math.random() * 10 + "s";
      s.style.animationDelay = -Math.random() * 14 + "s";
      bg.appendChild(s);
    }
  })();

  // ---------- yardımcılar
  function extractUrl(text) {
    const m = (text || "").match(URL_RE);
    return m ? m[0].replace(/[.,;:!?)\]}»”'"]+$/, "") : null;
  }
  function detectPlatform(url) {
    try {
      const host = new URL(url).hostname.toLowerCase();
      return PLATFORMS.find((p) => p.hosts.some((h) => host === h || host.endsWith("." + h))) || null;
    } catch { return null; }
  }
  let toastTimer;
  function toast(msg, isErr = false) {
    toastEl.textContent = msg;
    toastEl.className = "toast" + (isErr ? " err" : "");
    toastEl.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => (toastEl.hidden = true), 4200);
  }
  function setProgress(pct, stage, extra = "") {
    fill.style.width = Math.max(0, Math.min(100, pct)) + "%";
    if (stage) stageEl.textContent = stage;
    meta.textContent = extra;
  }
  function fmtMB(bytes) { return (bytes / 1048576).toFixed(1) + " MB"; }
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function resetUI() {
    busy = false;
    progressCard.hidden = true;
    resultCard.hidden = true;
    inputCard.hidden = false;
    pasteBtn.disabled = goBtn.disabled = false;
    if (currentBlobUrl) { URL.revokeObjectURL(currentBlobUrl); currentBlobUrl = null; }
    currentFile = null;
    preview.removeAttribute("src");
    preview.load();
  }
  function fail(msg) {
    toast(msg, true);
    hint.textContent = msg;
    hint.classList.add("err");
    progressCard.hidden = true;
    inputCard.hidden = false;
    pasteBtn.disabled = goBtn.disabled = false;
    busy = false;
  }

  // ---------- ana akış
  async function start(raw) {
    if (busy) return;
    const url = extractUrl(raw);
    hint.classList.remove("err");
    if (!url) return fail("Panoda bir link bulamadım tatlım, önce linki kopyala 💌");
    const platform = detectPlatform(url);
    if (!platform) return fail("Sadece Instagram, X (Twitter) ve TikTok linklerini indirebiliyorum 🥺");

    busy = true;
    pasteBtn.disabled = goBtn.disabled = true;
    urlInput.value = url;
    clearBtn.hidden = false;
    platformEl.textContent = platform.name;
    inputCard.hidden = true;
    resultCard.hidden = true;
    progressCard.hidden = false;
    setProgress(2, "Videon aranıyor… 🔍");

    try {
      const res = await fetch("/api/start", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ url }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "İstek başarısız.");

      // 1) sunucu videoyu indirir (0 → 80%)
      let st;
      for (;;) {
        await sleep(700);
        const r = await fetch("/api/status/" + data.id);
        st = await r.json();
        if (st.status === "error") throw new Error(st.error || "Video indirilemedi.");
        const q = st.height ? ` · ${st.height}p` : "";
        if (st.status === "done") break;
        if (st.status === "processing") setProgress(78, "Videon hazırlanıyor… 🎀", (st.title || "") + q);
        else if (st.status === "queued") setProgress(3, "Sırada bekliyoruz… ⏳");
        else setProgress(3 + (st.progress || 0) * 0.75, "En güzel kalitede indiriliyor… 💗", (st.title || "") + q);
      }

      // 2) cihaza aktar (80 → 100%)
      setProgress(80, "Telefonuna geliyor… 📲", st.title || "");
      const fileRes = await fetch("/api/file/" + data.id);
      if (!fileRes.ok) throw new Error("Dosya alınamadı.");
      const total = +fileRes.headers.get("Content-Length") || 0;
      const reader = fileRes.body.getReader();
      const chunks = [];
      let got = 0;
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        chunks.push(value);
        got += value.length;
        if (total) setProgress(80 + (got / total) * 20, "Telefonuna geliyor… 📲", `${fmtMB(got)} / ${fmtMB(total)}`);
      }
      const blob = new Blob(chunks, { type: "video/mp4" });
      currentFile = new File([blob], st.filename || "video.mp4", { type: "video/mp4" });
      currentBlobUrl = URL.createObjectURL(blob);

      setProgress(100, "Tamamlandı 🎉");
      showResult(st);
      celebrate();
      saveToDevice();               // indirme otomatik başlar
    } catch (e) {
      fail(e.message || "Bir şeyler ters gitti.");
    }
  }

  function showResult(st) {
    progressCard.hidden = true;
    resultCard.hidden = false;
    preview.src = currentBlobUrl;
    const q = st.height ? `${st.height}p · ` : "";
    resultMeta.textContent = `${q}${fmtMB(currentFile.size)} · ${currentFile.name}`;

    const canShare = !!(navigator.canShare && navigator.share && navigator.canShare({ files: [currentFile] }));
    shareHint.textContent = canShare
      ? "Paylaş'a bas, açılan listeden WhatsApp ya da Instagram'ı seç 💕"
      : "Bu tarayıcı dosya paylaşımını desteklemiyor. Video cihazına indirildi; WhatsApp veya Instagram'dan oradan ekleyebilirsin.";
    busy = false;
  }

  function saveToDevice() {
    if (!currentFile || !currentBlobUrl) return;
    const a = document.createElement("a");
    a.href = currentBlobUrl;
    a.download = currentFile.name;
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  async function share() {
    if (!currentFile) return;
    try {
      if (navigator.canShare && navigator.canShare({ files: [currentFile] })) {
        await navigator.share({ files: [currentFile], title: "Video" });
      } else {
        saveToDevice();
        toast("Bu tarayıcı paylaşımı desteklemiyor, video indirildi.");
      }
    } catch (e) {
      if (e.name !== "AbortError") toast("Paylaşım açılamadı: " + (e.message || e.name), true);
    }
  }

  // ---------- olaylar
  pasteBtn.addEventListener("click", async (e) => {
    burstFromEvent(e, 16, 1.1);
    try {
      if (!navigator.clipboard || !navigator.clipboard.readText) throw new Error("unsupported");
      const text = await navigator.clipboard.readText();
      start(text);
    } catch {
      urlInput.focus();
      fail("Pano okunamadı. Kutuya uzun basıp “Yapıştır”ı seç, indirme kendiliğinden başlar.");
    }
  });

  urlInput.addEventListener("paste", (e) => {
    const text = (e.clipboardData || window.clipboardData).getData("text");
    e.preventDefault();
    burst(innerWidth / 2, urlInput.getBoundingClientRect().top, 12, 1);
    start(text);
  });
  urlInput.addEventListener("input", () => {
    clearBtn.hidden = !urlInput.value;
    hint.classList.remove("err");
  });
  urlInput.addEventListener("keydown", (e) => { if (e.key === "Enter") start(urlInput.value); });
  goBtn.addEventListener("click", (e) => { burstFromEvent(e, 12, 1); start(urlInput.value); });
  clearBtn.addEventListener("click", () => { urlInput.value = ""; clearBtn.hidden = true; urlInput.focus(); });

  shareBtn.addEventListener("click", (e) => { burstFromEvent(e, 18, 1.2); share(); });
  saveBtn.addEventListener("click", (e) => { burstFromEvent(e, 8, 0.8); saveToDevice(); });
  newBtn.addEventListener("click", (e) => { burstFromEvent(e, 10, 0.9); urlInput.value = ""; clearBtn.hidden = true; resetUI(); });
})();

</script>
</body>
</html>
'''


# ---------------------------------------------------------------- rotalar
@app.get("/")
def index():
    return Response(INDEX_HTML, mimetype="text/html")


@app.post("/api/start")
def api_start():
    data = request.get_json(silent=True) or {}
    url = extract_url(data.get("url", ""))
    if not url:
        return jsonify(error="Geçerli bir link bulunamadı."), 400
    if not is_allowed(url):
        return jsonify(error="Sadece Instagram, X (Twitter) ve TikTok linkleri destekleniyor."), 400
    p = urlparse(url)
    if p.hostname and p.hostname.lower().split(".")[-2:] in (["x", "com"], ["twitter", "com"]):
        mm = re.match(r"^(/[^/]+/status/\d+)", p.path)
        # ?s=46&t=... ve /video/1 gibi ekleri at: tweet'teki ilk videoyu kendisi bulsun
        url = f"https://{p.hostname}{mm.group(1) if mm else p.path}"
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
