import base64
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from functools import wraps
from pathlib import Path

from flask import (
    Flask,
    Response,
    abort,
    jsonify,
    redirect,
    render_template_string,
    request,
    send_from_directory,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

# ==============================================================================
# CONFIGURATION
# ==============================================================================
APP_TITLE = "RithKHMovie"
APP_SUBTITLE = "មើលរឿងអនឡាញ"
HOST = "0.0.0.0"
PORT = int(os.environ.get("PORT", 5000))
SECRET_KEY = os.environ.get("SECRET_KEY", "cinekh-vip-local-secret-key-change-me")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "Dbunrith168GG")

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", str(BASE_DIR)))
DB_PATH = DATA_DIR / "cinekh.db"
UPLOAD_DIR = DATA_DIR / "uploads"
POSTER_DIR = UPLOAD_DIR / "posters"
VIDEO_DIR = UPLOAD_DIR / "videos"

MAX_UPLOAD_MB = 10240  # 10 GB max upload size
ALLOWED_IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".jfif", ".bmp", ".avif"}
ALLOWED_VIDEO_EXTS = {".mp4", ".webm", ".ogg", ".mov", ".m4v", ".mkv", ".avi"}

CATEGORIES = [
    "ទាំងអស់",
    "សកម្មភាព",
    "ស្នេហា",
    "កំប្លែង",
    "រន្ធត់",
    "រឿងភាគ",
    "គំនូរជីវចល",
]

# Bakong KHQR config (works with ACLEDA Mobile, Bakong, ABA, and all KHQR banks)
BAKONG_ACCOUNT_ID = os.environ.get("BAKONG_ACCOUNT_ID", "bunrith_deab@bkrt").strip()
BAKONG_MERCHANT_NAME = os.environ.get("BAKONG_MERCHANT_NAME", "BUNRITH DEAB").strip()
BAKONG_MERCHANT_CITY = os.environ.get("BAKONG_MERCHANT_CITY", "PHNOM PENH").strip()
BAKONG_TOKEN = os.environ.get("BAKONG_TOKEN", "").strip()
BAKONG_API_URL = "https://api-bakong.nbc.gov.kh/v1/check_transaction_by_md5"

# Optional PostgreSQL URL (set DATABASE_URL on Render so data never resets on redeploy)
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)

# ==============================================================================
# APP & STORAGE INIT
# ==============================================================================
POSTER_DIR.mkdir(parents=True, exist_ok=True)
VIDEO_DIR.mkdir(parents=True, exist_ok=True)

app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024


class _DBConn:
    """Unified context-managed wrapper for PostgreSQL (psycopg2) and SQLite."""

    def __init__(self):
        self.is_pg = bool(DATABASE_URL)
        if self.is_pg:
            import psycopg2
            from psycopg2.extras import RealDictCursor

            self._conn = psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)
        else:
            self._conn = sqlite3.connect(DB_PATH)
            self._conn.row_factory = sqlite3.Row

    def execute(self, sql: str, params=()):
        if self.is_pg:
            cur = self._conn.cursor()
            if params:
                pg_sql = sql.replace("%", "%%").replace("?", "%s")
                cur.execute(pg_sql, params)
            else:
                cur.execute(sql)
            return cur
        return self._conn.execute(sql, params)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, _exc, _tb):
        if exc_type is None:
            self._conn.commit()
        else:
            self._conn.rollback()
        self._conn.close()


def get_db() -> _DBConn:
    return _DBConn()


def init_db() -> None:
    statements = [
        """
        CREATE TABLE IF NOT EXISTS movies (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'សកម្មភាព',
            description TEXT NOT NULL DEFAULT '',
            price DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            poster_url TEXT NOT NULL DEFAULT '',
            poster_file TEXT NOT NULL DEFAULT '',
            video_url TEXT NOT NULL DEFAULT '',
            video_file TEXT NOT NULL DEFAULT '',
            views INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS users (
            uid TEXT PRIMARY KEY,
            password_hash TEXT NOT NULL DEFAULT '',
            balance DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS purchases (
            uid TEXT NOT NULL,
            movie_id TEXT NOT NULL,
            price_paid DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            purchased_at TEXT NOT NULL,
            PRIMARY KEY (uid, movie_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS deposits (
            dep_id TEXT PRIMARY KEY,
            uid TEXT NOT NULL,
            amount DOUBLE PRECISION NOT NULL,
            qr_str TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING',
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS visits (
            id TEXT PRIMARY KEY,
            visitor_key TEXT NOT NULL,
            uid TEXT NOT NULL DEFAULT '',
            ip TEXT NOT NULL DEFAULT '',
            device TEXT NOT NULL DEFAULT '',
            visited_at TEXT NOT NULL
        )
        """,
    ]
    with get_db() as conn:
        for stmt in statements:
            conn.execute(stmt)
        # Safe migration for existing databases created before password_hash existed
        try:
            if conn.is_pg:
                conn.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS password_hash TEXT NOT NULL DEFAULT ''")
            else:
                cols = [r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()]
                if "password_hash" not in cols:
                    conn.execute("ALTER TABLE users ADD COLUMN password_hash TEXT NOT NULL DEFAULT ''")
        except Exception:
            pass


def normalize_phone(raw: str) -> str:
    digits = re.sub(r"[^0-9]", "", (raw or "").strip())
    if len(digits) < 8 or len(digits) > 15:
        return ""
    return digits


def detect_device(ua: str) -> str:
    u = (ua or "").lower()
    if "iphone" in u or "ipad" in u:
        return "iPhone / iPad"
    if "android" in u:
        return "Android"
    if "windows" in u or "macintosh" in u or "linux" in u:
        return "កុំព្យូទ័រ (PC)"
    return "ផ្សេងៗ"


def record_visit() -> None:
    try:
        ua = request.headers.get("User-Agent", "")
        if any(bot in ua.lower() for bot in ("uptimerobot", "bot", "crawler", "spider")):
            return
        xff = request.headers.get("X-Forwarded-For", "")
        ip = (xff.split(",")[0].strip() if xff else (request.remote_addr or "")).strip()[:64]
        uid = (session.get("user_uid") or "").strip()
        visitor_key = uid or ip or "unknown"
        device = detect_device(ua)
        with get_db() as conn:
            conn.execute(
                "INSERT INTO visits (id, visitor_key, uid, ip, device, visited_at) VALUES (?, ?, ?, ?, ?, ?)",
                (uuid.uuid4().hex[:16], visitor_key, uid, ip, device, datetime.utcnow().isoformat()),
            )
    except Exception:
        pass


def encode_poster_data_uri(file_storage) -> str:
    """Encode an uploaded poster image into a persistent base64 data URI."""
    if not file_storage or not file_storage.filename:
        return ""
    ext = Path(file_storage.filename).suffix.lower()
    if not ext:
        ext = Path(secure_filename(file_storage.filename)).suffix.lower()
    if ext not in ALLOWED_IMAGE_EXTS:
        raise ValueError(f"ប្រភេទឯកសារ {ext or 'មិនស្គាល់'} មិនត្រូវបានអនុញ្ញាតទេ")
    raw = file_storage.read()
    if not raw:
        return ""
    if len(raw) > 5 * 1024 * 1024:
        raise ValueError("រូបភាព Poster ធំពេក (អតិបរមា 5MB)")
    mime = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".jfif": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".gif": "image/gif",
        ".bmp": "image/bmp",
        ".avif": "image/avif",
    }.get(ext, "image/jpeg")
    b64 = base64.b64encode(raw).decode("ascii")
    return f"data:{mime};base64,{b64}"


def ensure_user(conn: sqlite3.Connection, uid: str) -> float:
    uid = uid.strip()
    row = conn.execute("SELECT balance FROM users WHERE uid = ?", (uid,)).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO users (uid, balance, created_at) VALUES (?, 0.0, ?)",
            (uid, datetime.utcnow().isoformat()),
        )
        return 0.0
    return float(row["balance"])


def is_allowed(filename: str, allowed_exts: set[str]) -> bool:
    return Path(filename).suffix.lower() in allowed_exts


def save_upload(file_storage, dest_dir: Path, allowed_exts: set[str]) -> str:
    if not file_storage or not file_storage.filename:
        return ""
    ext = Path(file_storage.filename).suffix.lower()
    if not ext:
        ext = Path(secure_filename(file_storage.filename)).suffix.lower()
    if ext not in allowed_exts:
        raise ValueError(f"ប្រភេទឯកសារ {ext or 'មិនស្គាល់'} មិនត្រូវបានអនុញ្ញាតទេ")
    unique_name = f"{uuid.uuid4().hex}{ext}"
    dest_dir.mkdir(parents=True, exist_ok=True)
    file_storage.save(dest_dir / unique_name)
    return unique_name


def normalize_embed_url(url: str) -> tuple[str, str]:
    """Return (player_type, resolved_url): 'video', 'hls', 'youtube', or 'iframe'."""
    url = (url or "").strip()
    if not url:
        return ("video", "")

    # YouTube watch / short / youtu.be links -> Plyr YouTube provider
    yt_match = re.search(
        r"(?:youtube\.com/(?:watch\?v=|shorts/|embed/)|youtu\.be/)([A-Za-z0-9_-]{11})",
        url,
    )
    if yt_match:
        return ("youtube", yt_match.group(1))

    # Google Drive file link -> preview iframe
    gd_match = re.search(r"drive\.google\.com/file/d/([A-Za-z0-9_-]+)", url)
    if gd_match:
        return ("iframe", f"https://drive.google.com/file/d/{gd_match.group(1)}/preview")

    # HLS (.m3u8) or direct media files -> Plyr HTML5 player
    lower = url.split("?")[0].lower()
    if lower.endswith(".m3u8"):
        return ("hls", url)
    if any(lower.endswith(ext) for ext in (".mp4", ".webm", ".ogg", ".mov", ".m4v")):
        return ("video", url)

    # Default external embed URL
    return ("iframe", url)


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not session.get("is_admin"):
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "error": "សូមចូលគណនី Admin ជាមុនសិន"}), 401
            return redirect(url_for("admin_login"))
        return fn(*args, **kwargs)

    return wrapper


def _tlv(tag: str, value: str) -> str:
    return f"{tag}{len(value):02d}{value}"


def _crc16_ccitt(data: str) -> str:
    crc = 0xFFFF
    for byte in data.encode("utf-8"):
        crc ^= byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return f"{crc:04X}"


def build_bakong_khqr(
    account_id: str,
    merchant_name: str,
    merchant_city: str,
    amount: float,
    bill_number: str,
) -> tuple[str, str]:
    """Build NBC Bakong Individual Dynamic KHQR string (USD) and its MD5 hash."""
    amt_str = f"{amount:.2f}"
    name = (merchant_name or "RITHKHMOVIE")[:25]
    city = (merchant_city or "PHNOM PENH")[:15]
    now_ms = int(time.time() * 1000)
    exp_ms = now_ms + 15 * 60 * 1000  # 15 minutes expiry

    payload = (
        _tlv("00", "01")
        + _tlv("01", "12")
        + _tlv("29", _tlv("00", account_id))
        + _tlv("52", "5999")
        + _tlv("53", "840")
        + _tlv("54", amt_str)
        + _tlv("58", "KH")
        + _tlv("59", name)
        + _tlv("60", city)
        + _tlv("62", _tlv("01", bill_number[:25]))
        + _tlv("99", _tlv("00", str(now_ms)) + _tlv("01", str(exp_ms)))
        + "6304"
    )
    qr_str = payload + _crc16_ccitt(payload)
    md5_hash = hashlib.md5(qr_str.encode("utf-8")).hexdigest()
    return qr_str, md5_hash


def check_bakong_payment(md5_hash: str) -> bool:
    """Verify KHQR payment via NBC Bakong Open API when BAKONG_TOKEN is configured."""
    if not BAKONG_TOKEN:
        return False
    body = json.dumps({"md5": md5_hash}).encode("utf-8")
    req = urllib.request.Request(
        BAKONG_API_URL,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {BAKONG_TOKEN}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data.get("responseCode") == 0 and bool(data.get("data"))
    except Exception:
        return False


# ==============================================================================
# HTML TEMPLATES
# ==============================================================================
INDEX_HTML = r"""<!DOCTYPE html>
<html lang="km">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{{ app_title }} - {{ app_subtitle }}</title>
  <link rel="icon" href="/logo.jpg" type="image/jpeg" />
  <script src="https://cdn.tailwindcss.com"></script>
  <script src="https://cdnjs.cloudflare.com/ajax/libs/qrcodejs/1.0.0/qrcode.min.js"></script>
  <link rel="stylesheet" href="https://cdn.plyr.io/3.7.8/plyr.css" />
  <script src="https://cdn.plyr.io/3.7.8/plyr.polyfilled.js"></script>
  <script src="https://cdn.jsdelivr.net/npm/hls.js@1.5.15/dist/hls.min.js"></script>
  <link href="https://fonts.googleapis.com/css2?family=Kantumruy+Pro:wght@400;600;700&display=swap" rel="stylesheet">
  <style>
    :root { --plyr-color-main: #ef4444; --plyr-video-background: #000; }
    body { font-family: 'Kantumruy Pro', sans-serif; background-color: #0b0f19; color: #f1f5f9; }
    .no-scrollbar::-webkit-scrollbar { display: none; }
    .no-scrollbar { -ms-overflow-style: none; scrollbar-width: none; }
    .plyr { width: 100%; height: 100%; }
  </style>
</head>
<body class="min-h-screen flex flex-col">

  <!-- Navbar -->
  <header class="bg-slate-900/90 border-b border-slate-800 sticky top-0 z-40 backdrop-blur">
    <div class="max-w-6xl mx-auto px-4 py-3 flex flex-wrap items-center justify-between gap-3">
      <a href="/" class="flex items-center gap-2.5">
        <img src="/logo.jpg" alt="{{ app_title }}" class="w-9 h-9 rounded-lg object-cover shadow" />
        <h1 class="text-xl font-bold text-amber-400">{{ app_title }}</h1>
      </a>

      <div class="flex items-center gap-2 sm:gap-3">
        <div id="userControls" class="hidden items-center gap-2 sm:gap-3">
          <span id="userPhoneBadge" class="hidden sm:inline-block bg-slate-800/80 text-amber-300 px-2.5 py-1.5 rounded-lg text-xs font-semibold border border-slate-700"></span>
          <div class="bg-slate-800 px-3 py-1.5 rounded-lg text-sm border border-slate-700">
            💳 <span class="hidden sm:inline">សមតុល្យ: </span><span id="userBalance" class="font-bold text-emerald-400">$0.00</span>
          </div>
          <button onclick="openDepositModal()" class="bg-emerald-500 hover:bg-emerald-600 text-slate-950 font-bold px-3 py-1.5 rounded-lg text-sm transition">
            + ដាក់លុយ
          </button>
          <button onclick="logoutUser()" class="bg-slate-800 hover:bg-rose-500/20 text-slate-300 hover:text-rose-300 border border-slate-700 px-2.5 py-1.5 rounded-lg text-xs font-semibold transition">
            ចាកចេញ
          </button>
        </div>

        <button id="authOpenBtn" onclick="openAuthModal('login')" class="bg-amber-500 hover:bg-amber-600 text-slate-950 font-bold px-3.5 py-1.5 rounded-lg text-sm transition">
          👤 ចូលគណនី / ចុះឈ្មោះ
        </button>

        {% if is_admin %}
        <a href="/admin" class="bg-slate-800 hover:bg-slate-700 text-amber-400 border border-amber-500/40 font-semibold px-3 py-1.5 rounded-lg text-sm transition">
          ⚙ ផុសរឿង
        </a>
        {% endif %}
      </div>
    </div>
  </header>

  <!-- Search & Categories -->
  <section class="max-w-6xl mx-auto px-4 pt-6 w-full">
    <div class="flex flex-col sm:flex-row gap-3 items-stretch sm:items-center justify-between">
      <div class="flex gap-2 overflow-x-auto no-scrollbar pb-1" id="categoryBar">
        {% for cat in categories %}
        <button onclick="selectCategory('{{ cat }}')" data-cat="{{ cat }}"
          class="cat-btn whitespace-nowrap px-3.5 py-1.5 rounded-full text-xs font-semibold border transition {{ 'bg-amber-500 text-slate-950 border-amber-500' if loop.first else 'bg-slate-900 text-slate-300 border-slate-700 hover:border-amber-400' }}">
          {{ cat }}
        </button>
        {% endfor %}
      </div>
      <div class="relative sm:w-64">
        <input id="searchInput" type="text" oninput="renderMovies()" placeholder="ស្វែងរកឈ្មោះរឿង..."
          class="w-full bg-slate-900 border border-slate-700 rounded-xl px-3.5 py-2 text-sm focus:outline-none focus:border-amber-400" />
      </div>
    </div>
  </section>

  <!-- Main Movie Grid -->
  <main class="max-w-6xl mx-auto px-4 py-6 flex-1 w-full">
    <div class="flex flex-wrap items-center justify-between gap-2 mb-5">
      <h2 class="text-xl font-bold">🔥 រឿងថ្មីៗប្រចាំថ្ងៃ</h2>
    </div>

    <div id="moviesGrid" class="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 gap-5"></div>
  </main>

  <footer class="border-t border-slate-800/80 py-5 text-center text-xs text-slate-500">
    © {{ year }} {{ app_title }} — {{ app_subtitle }}
  </footer>

  <!-- Video Player Modal -->
  <div id="playerModal" class="fixed inset-0 bg-black/95 hidden items-center justify-center z-50 p-0 sm:p-4">
    <div class="bg-slate-900 sm:border border-slate-700 rounded-none sm:rounded-2xl max-w-5xl w-full overflow-hidden shadow-2xl">
      <div class="flex items-center justify-between gap-2 px-3 sm:px-4 py-2.5 border-b border-slate-800">
        <h3 id="playerTitle" class="font-bold text-amber-400 text-sm sm:text-base line-clamp-1 flex-1">កំពុងចាក់រឿង</h3>
        <button onclick="openFullscreenPlayer()" class="bg-slate-800 hover:bg-amber-500 hover:text-slate-950 text-amber-300 text-xs font-semibold px-2.5 py-1.5 rounded-lg shrink-0 transition">
          ⛶ មើលពេញអេក្រង់
        </button>
        <button onclick="closePlayer()" class="text-slate-400 hover:text-white text-xl px-2 shrink-0">✕</button>
      </div>
      <div id="playerContainer" class="bg-black aspect-video min-h-[260px] w-full flex items-center justify-center relative">
      </div>
    </div>
  </div>

  <!-- Bakong KHQR Deposit Modal -->
  <div id="depositModal" class="fixed inset-0 bg-black/80 hidden items-center justify-center z-50 p-4">
    <div class="bg-slate-900 border border-slate-700 rounded-2xl max-w-sm w-full p-6 text-center shadow-2xl">
      <div class="flex justify-between items-center mb-4">
        <h3 class="text-lg font-bold text-emerald-400">💳 ដាក់ប្រាក់តាម Bakong KHQR</h3>
        <button onclick="closeDepositModal()" class="text-slate-400 hover:text-white">✕</button>
      </div>

      <div id="depositStep1">
        <p class="text-sm text-slate-300 mb-3">ជ្រើសរើសចំនួនទឹកប្រាក់ (USD)៖</p>
        <div class="grid grid-cols-3 gap-2 mb-3">
          <button onclick="setDepAmt(0.5)" class="bg-slate-800 hover:bg-slate-700 py-2 rounded-lg font-semibold">$0.50</button>
          <button onclick="setDepAmt(1)" class="bg-slate-800 hover:bg-slate-700 py-2 rounded-lg font-semibold">$1.00</button>
          <button onclick="setDepAmt(2)" class="bg-slate-800 hover:bg-slate-700 py-2 rounded-lg font-semibold">$2.00</button>
          <button onclick="setDepAmt(5)" class="bg-slate-800 hover:bg-slate-700 py-2 rounded-lg font-semibold">$5.00</button>
          <button onclick="setDepAmt(10)" class="bg-slate-800 hover:bg-slate-700 py-2 rounded-lg font-semibold">$10.00</button>
          <button onclick="setDepAmt(20)" class="bg-slate-800 hover:bg-slate-700 py-2 rounded-lg font-semibold">$20.00</button>
        </div>
        <input id="depAmountInput" type="number" step="0.1" min="0.5" value="1.00"
          class="w-full bg-slate-800 border border-slate-700 rounded-lg px-3 py-2 text-center font-bold mb-4" />
        <button onclick="generateKHQR()" class="w-full bg-emerald-500 hover:bg-emerald-600 text-slate-950 font-bold py-2.5 rounded-xl transition">
          បង្កើត QR ទូទាត់
        </button>
      </div>

      <div id="depositStep2" class="hidden">
        <p class="text-sm text-amber-400 font-semibold mb-1">ស្កេន KHQR តាម AC Mobile / Bakong / ABA</p>
        <p class="text-xs text-slate-300 mb-2">ចំនួនត្រូវផ្ទេរ: <span id="depPayAmount" class="font-bold text-emerald-400"></span> • <span id="depBillId" class="text-slate-400 font-mono"></span></p>
        {% if use_static_khqr %}
        <div class="bg-white p-2 rounded-xl inline-block mx-auto mb-3 max-w-[240px]">
          <img src="/khqr.jpg" alt="Bakong KHQR - {{ bakong_merchant_name }}" class="w-full h-auto rounded-lg" />
        </div>
        {% else %}
        <div id="qrcodeBox" class="bg-white p-3 rounded-xl inline-block mx-auto mb-3"></div>
        {% endif %}
        <p id="depStatusText" class="text-xs text-slate-300 animate-pulse">⏳ កំពុងរង់ចាំការទូទាត់...</p>
      </div>
    </div>
  </div>

  <!-- Auth Modal (Login / Register by Phone + Password) -->
  <div id="authModal" class="fixed inset-0 bg-black/80 hidden items-center justify-center z-50 p-4">
    <div class="bg-slate-900 border border-slate-700 rounded-2xl max-w-sm w-full p-6 shadow-2xl">
      <div class="flex justify-between items-center mb-4">
        <h3 id="authModalTitle" class="text-lg font-bold text-amber-400">👤 ចូលគណនី</h3>
        <button onclick="closeAuthModal()" class="text-slate-400 hover:text-white">✕</button>
      </div>

      <div class="grid grid-cols-2 gap-2 mb-4 bg-slate-800 p-1 rounded-xl">
        <button id="tabLoginBtn" onclick="switchAuthTab('login')" class="py-1.5 rounded-lg text-xs font-bold bg-amber-500 text-slate-950 transition">
          ចូលគណនី
        </button>
        <button id="tabRegisterBtn" onclick="switchAuthTab('register')" class="py-1.5 rounded-lg text-xs font-bold text-slate-300 hover:text-white transition">
          ចុះឈ្មោះថ្មី
        </button>
      </div>

      <form onsubmit="submitAuth(event)" class="space-y-3">
        <div>
          <label class="block text-xs text-slate-300 mb-1">លេខទូរស័ព្ទ</label>
          <input id="authPhoneInput" type="tel" required placeholder="ឧ. 012345678"
            class="w-full bg-slate-800 border border-slate-700 rounded-xl px-3 py-2 text-sm focus:outline-none focus:border-amber-400" />
        </div>
        <div>
          <label class="block text-xs text-slate-300 mb-1">ពាក្យសម្ងាត់</label>
          <input id="authPassInput" type="password" required minlength="4" placeholder="យ៉ាងតិច 4 ខ្ទង់..."
            class="w-full bg-slate-800 border border-slate-700 rounded-xl px-3 py-2 text-sm focus:outline-none focus:border-amber-400" />
        </div>
        <p id="authErrorText" class="text-xs text-rose-400 hidden"></p>
        <button id="authSubmitBtn" type="submit" class="w-full bg-amber-500 hover:bg-amber-600 text-slate-950 font-bold py-2.5 rounded-xl text-sm transition">
          ចូលគណនី
        </button>
      </form>
    </div>
  </div>

  <script>
    function escapeHtml(str) {
      return String(str || "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }

    const IS_ADMIN = {{ 'true' if is_admin else 'false' }};
    let currentUid = {{ user_uid|tojson }};
    let authMode = "login";
    let allMovies = [];
    let activeCategory = "ទាំងអស់";
    let pollTimer = null;
    let activeDepId = null;

    function updateAuthUI() {
      const ctrl = document.getElementById("userControls");
      const openBtn = document.getElementById("authOpenBtn");
      const badge = document.getElementById("userPhoneBadge");
      if (currentUid) {
        ctrl.classList.remove("hidden");
        ctrl.classList.add("flex");
        openBtn.classList.add("hidden");
        badge.innerText = "📱 " + currentUid;
      } else {
        ctrl.classList.add("hidden");
        ctrl.classList.remove("flex");
        openBtn.classList.remove("hidden");
      }
    }

    function openAuthModal(mode = "login") {
      switchAuthTab(mode);
      document.getElementById("authErrorText").classList.add("hidden");
      document.getElementById("authModal").classList.remove("hidden");
      document.getElementById("authModal").classList.add("flex");
    }

    function closeAuthModal() {
      document.getElementById("authModal").classList.add("hidden");
      document.getElementById("authModal").classList.remove("flex");
    }

    function switchAuthTab(mode) {
      authMode = mode;
      const isLogin = mode === "login";
      document.getElementById("authModalTitle").innerText = isLogin ? "👤 ចូលគណនី" : "📝 ចុះឈ្មោះគណនីថ្មី";
      document.getElementById("authSubmitBtn").innerText = isLogin ? "ចូលគណនី" : "ចុះឈ្មោះឥឡូវ";
      document.getElementById("tabLoginBtn").className = "py-1.5 rounded-lg text-xs font-bold transition " +
        (isLogin ? "bg-amber-500 text-slate-950" : "text-slate-300 hover:text-white");
      document.getElementById("tabRegisterBtn").className = "py-1.5 rounded-lg text-xs font-bold transition " +
        (!isLogin ? "bg-amber-500 text-slate-950" : "text-slate-300 hover:text-white");
      document.getElementById("authErrorText").classList.add("hidden");
    }

    async function submitAuth(e) {
      e.preventDefault();
      const phone = document.getElementById("authPhoneInput").value.trim();
      const password = document.getElementById("authPassInput").value;
      const errEl = document.getElementById("authErrorText");
      errEl.classList.add("hidden");

      const endpoint = authMode === "login" ? "/api/auth/login" : "/api/auth/register";
      const res = await fetch(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ phone, password })
      });
      const data = await res.json();
      if (!data.ok) {
        errEl.innerText = data.error || "មានបញ្ហាក្នុងការចូលគណនី";
        errEl.classList.remove("hidden");
        return;
      }
      currentUid = data.uid;
      document.getElementById("authPassInput").value = "";
      closeAuthModal();
      updateAuthUI();
      loadMovies();
    }

    async function logoutUser() {
      if (!confirm("តើអ្នកចង់ចាកចេញពីគណនីមែនទេ?")) return;
      await fetch("/api/auth/logout", { method: "POST" });
      currentUid = "";
      updateAuthUI();
      loadMovies();
    }

    function selectCategory(cat) {
      activeCategory = cat;
      document.querySelectorAll(".cat-btn").forEach(btn => {
        const isActive = btn.dataset.cat === cat;
        btn.className = "cat-btn whitespace-nowrap px-3.5 py-1.5 rounded-full text-xs font-semibold border transition " +
          (isActive
            ? "bg-amber-500 text-slate-950 border-amber-500"
            : "bg-slate-900 text-slate-300 border-slate-700 hover:border-amber-400");
      });
      renderMovies();
    }

    async function loadMovies() {
      const res = await fetch(`/api/movies?uid=${encodeURIComponent(currentUid)}`);
      const data = await res.json();
      if (!data.ok) return;

      document.getElementById("userBalance").innerText = `$${Number(data.balance).toFixed(2)}`;
      allMovies = data.movies || [];
      renderMovies();
    }

    function renderMovies() {
      const q = (document.getElementById("searchInput").value || "").trim().toLowerCase();
      const grid = document.getElementById("moviesGrid");
      grid.innerHTML = "";

      const filtered = allMovies.filter(m => {
        const matchCat = activeCategory === "ទាំងអស់" || m.category === activeCategory;
        const matchQuery = !q || m.title.toLowerCase().includes(q) || (m.desc || "").toLowerCase().includes(q);
        return matchCat && matchQuery;
      });

      if (filtered.length === 0) {
        const adminBtn = IS_ADMIN
          ? `<a href="/admin" class="inline-block mt-3 bg-amber-500 hover:bg-amber-600 text-slate-950 font-bold px-4 py-2 rounded-xl text-sm">+ ចូលទៅផុសរឿងដំបូង</a>`
          : "";
        grid.innerHTML = `
          <div class="col-span-full text-center text-slate-400 py-14 bg-slate-900/50 border border-slate-800 rounded-2xl">
            <p>មិនទាន់មានរឿងបង្ហោះនៅឡើយទេ។</p>
            ${adminBtn}
          </div>`;
        return;
      }

      filtered.forEach(m => {
        const isFree = Number(m.price) <= 0;
        const badge = isFree
          ? `<span class="bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 backdrop-blur text-xs px-2 py-0.5 rounded">🆓 ឥតគិតថ្លៃ</span>`
          : m.unlocked
            ? `<span class="bg-emerald-500/20 text-emerald-300 border border-emerald-500/40 backdrop-blur text-xs px-2 py-0.5 rounded">✅ អាចមើលបាន</span>`
            : `<span class="bg-rose-500/20 text-rose-300 border border-rose-500/40 backdrop-blur text-xs px-2 py-0.5 rounded">🔒 $${Number(m.price).toFixed(2)}</span>`;

        const safeTitle = escapeHtml(m.title);
        const safeDesc = escapeHtml(m.desc || "រឿងពិសេសកម្រិត HD");
        const safeCat = escapeHtml(m.category || "សកម្មភាព");
        const safePoster = escapeHtml(m.poster_url);

        const btn = (isFree || m.unlocked)
          ? `<button onclick="watchMovie('${m.id}')" class="w-full mt-3 bg-emerald-500 hover:bg-emerald-600 text-slate-950 font-bold py-2 rounded-xl text-sm transition">▶ ចាក់មើលឥឡូវ</button>`
          : `<button onclick="buyMovie('${m.id}', ${Number(m.price)})" class="w-full mt-3 bg-amber-500 hover:bg-amber-600 text-slate-950 font-bold py-2 rounded-xl text-sm transition">🔓 ទិញមើល ($${Number(m.price).toFixed(2)})</button>`;

        grid.innerHTML += `
          <div class="bg-slate-900 border border-slate-800 hover:border-amber-500/50 rounded-2xl overflow-hidden flex flex-col justify-between shadow-lg transition group">
            <div>
              <div class="relative aspect-[2/3] bg-slate-800 overflow-hidden">
                <img src="${safePoster}" alt="${safeTitle}" loading="lazy" class="w-full h-full object-cover group-hover:scale-105 transition duration-300" />
                <div class="absolute top-2 right-2">${badge}</div>
                <div class="absolute bottom-2 left-2 bg-slate-950/75 text-amber-300 text-[11px] px-2 py-0.5 rounded">${safeCat}</div>
              </div>
              <div class="p-3">
                <h3 class="font-bold text-base line-clamp-1">${safeTitle}</h3>
                <p class="text-xs text-slate-400 mt-1 line-clamp-2">${safeDesc}</p>
              </div>
            </div>
            <div class="px-3 pb-3">${btn}</div>
          </div>
        `;
      });
    }

    async function buyMovie(movieId, price) {
      if (!currentUid) {
        openAuthModal("login");
        return;
      }
      if (!confirm(`តើអ្នកចង់ចំណាយ $${price.toFixed(2)} ដើម្បីដោះសោរមើលរឿងនេះមែនទេ?`)) return;

      const res = await fetch("/api/buy_movie", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ uid: currentUid, movie_id: movieId })
      });
      const data = await res.json();

      if (!data.ok) {
        alert(data.error);
        if (data.need_deposit) openDepositModal();
        return;
      }
      alert("🎉 ទិញរឿងជោគជ័យ! អ្នកអាចចាក់មើលបានហើយ។");
      loadMovies();
    }

    let currentPlayerSrc = "";
    let currentPlayerType = "";
    let plyrInstance = null;
    let hlsInstance = null;

    const PLYR_OPTIONS = {
      controls: [
        "play-large",
        "rewind",
        "play",
        "fast-forward",
        "progress",
        "current-time",
        "duration",
        "mute",
        "volume",
        "settings",
        "fullscreen"
      ],
      settings: ["quality", "speed"],
      seekTime: 10,
      fullscreen: { enabled: true, fallback: true, iosNative: true },
      youtube: { noCookie: true, rel: 0, modestbranding: 1, playsinline: 1 }
    };

    function destroyPlayerInstances() {
      if (hlsInstance) {
        hlsInstance.destroy();
        hlsInstance = null;
      }
      if (plyrInstance) {
        plyrInstance.destroy();
        plyrInstance = null;
      }
      document.getElementById("playerContainer").innerHTML = "";
    }

    async function watchMovie(movieId) {
      const res = await fetch(`/api/play/${movieId}?uid=${encodeURIComponent(currentUid)}`);
      const data = await res.json();
      if (!data.ok) return alert(data.error || "មិនអាចចាក់រឿងនេះបានទេ");

      destroyPlayerInstances();
      currentPlayerSrc = data.src || "";
      currentPlayerType = data.player_type || "";
      document.getElementById("playerTitle").innerText = data.title;
      const container = document.getElementById("playerContainer");

      if (data.player_type === "youtube") {
        container.className = "bg-black aspect-video w-full flex items-center justify-center relative";
        const div = document.createElement("div");
        div.setAttribute("data-plyr-provider", "youtube");
        div.setAttribute("data-plyr-embed-id", data.src);
        container.appendChild(div);
        plyrInstance = new Plyr(div, PLYR_OPTIONS);
      } else if (data.player_type === "video" || data.player_type === "hls") {
        container.className = "bg-black aspect-video w-full flex items-center justify-center relative";
        const video = document.createElement("video");
        video.setAttribute("playsinline", "");
        video.setAttribute("controls", "");
        video.setAttribute("controlsList", "nodownload");
        video.className = "w-full h-full";
        container.appendChild(video);

        if (data.player_type === "hls" && window.Hls && Hls.isSupported()) {
          hlsInstance = new Hls();
          hlsInstance.loadSource(data.src);
          hlsInstance.attachMedia(video);
        } else {
          video.src = data.src;
        }
        plyrInstance = new Plyr(video, PLYR_OPTIONS);
      } else {
        container.className = "bg-black w-full h-[360px] sm:h-auto sm:aspect-video relative overflow-hidden";
        const iframe = document.createElement("iframe");
        iframe.src = data.src;
        iframe.className = "absolute inset-0 w-full h-full border-0";
        iframe.setAttribute("allowfullscreen", "");
        iframe.setAttribute("webkitallowfullscreen", "");
        iframe.setAttribute("mozallowfullscreen", "");
        iframe.setAttribute("allow", "autoplay; fullscreen; picture-in-picture");
        container.appendChild(iframe);
        // Hide Google Drive pop-out button in top-right corner
        if (data.src.includes("drive.google.com")) {
          const mask = document.createElement("div");
          mask.className = "absolute top-0 right-0 w-14 h-12 bg-black/95 z-10";
          container.appendChild(mask);
        }
      }

      document.getElementById("playerModal").classList.remove("hidden");
      document.getElementById("playerModal").classList.add("flex");
    }

    function openFullscreenPlayer() {
      if (plyrInstance && plyrInstance.fullscreen) {
        plyrInstance.fullscreen.enter();
        return;
      }
      const container = document.getElementById("playerContainer");
      if (container.requestFullscreen) {
        container.requestFullscreen().catch(() => {
          if (currentPlayerSrc) window.open(currentPlayerSrc, "_blank", "noopener");
        });
      } else if (currentPlayerSrc) {
        window.open(currentPlayerSrc, "_blank", "noopener");
      }
    }

    function closePlayer() {
      destroyPlayerInstances();
      currentPlayerSrc = "";
      currentPlayerType = "";
      document.getElementById("playerModal").classList.add("hidden");
      document.getElementById("playerModal").classList.remove("flex");
    }

    function openDepositModal() {
      if (!currentUid) {
        openAuthModal("login");
        return;
      }
      document.getElementById("depositStep1").classList.remove("hidden");
      document.getElementById("depositStep2").classList.add("hidden");
      document.getElementById("depositModal").classList.remove("hidden");
      document.getElementById("depositModal").classList.add("flex");
    }

    function closeDepositModal() {
      if (pollTimer) clearInterval(pollTimer);
      activeDepId = null;
      document.getElementById("depositModal").classList.add("hidden");
      document.getElementById("depositModal").classList.remove("flex");
    }

    function setDepAmt(val) {
      document.getElementById("depAmountInput").value = val.toFixed(2);
    }

    async function generateKHQR() {
      const amount = parseFloat(document.getElementById("depAmountInput").value);
      const res = await fetch("/api/create_khqr", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ uid: currentUid, amount })
      });
      const data = await res.json();
      if (!data.ok) return alert(data.error);

      activeDepId = data.dep_id;
      document.getElementById("depBillId").innerText = data.dep_id;
      document.getElementById("depPayAmount").innerText = `$${amount.toFixed(2)}`;
      document.getElementById("depositStep1").classList.add("hidden");
      document.getElementById("depositStep2").classList.remove("hidden");

      const qrBox = document.getElementById("qrcodeBox");
      if (qrBox) {
        qrBox.innerHTML = "";
        new QRCode(qrBox, { text: data.qr_str, width: 200, height: 200 });
      }

      if (pollTimer) clearInterval(pollTimer);
      pollTimer = setInterval(async () => {
        if (!activeDepId) return;
        const chk = await fetch(`/api/check_khqr/${activeDepId}`);
        const chkData = await chk.json();
        if (chkData.ok && chkData.status === "PAID") {
          clearInterval(pollTimer);
          alert(`✅ ដាក់ទឹកប្រាក់ជោគជ័យ! សមតុល្យថ្មី: $${Number(chkData.balance).toFixed(2)}`);
          closeDepositModal();
          loadMovies();
        }
      }, 2500);
    }

    async function confirmDemoDeposit() {
      if (!activeDepId) return;
      const res = await fetch(`/api/demo_confirm_khqr/${activeDepId}`, { method: "POST" });
      const data = await res.json();
      if (!data.ok) return alert(data.error);
      clearInterval(pollTimer);
      alert(`✅ ដាក់ទឹកប្រាក់ជោគជ័យ! សមតុល្យថ្មី: $${Number(data.balance).toFixed(2)}`);
      closeDepositModal();
      loadMovies();
    }

    updateAuthUI();
    loadMovies();
  </script>
</body>
</html>
"""

ADMIN_LOGIN_HTML = r"""<!DOCTYPE html>
<html lang="km">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Admin Login - {{ app_title }}</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <link href="https://fonts.googleapis.com/css2?family=Kantumruy+Pro:wght@400;600;700&display=swap" rel="stylesheet">
  <style>body { font-family: 'Kantumruy Pro', sans-serif; background-color: #0b0f19; color: #f1f5f9; }</style>
</head>
<body class="min-h-screen flex items-center justify-center p-4">
  <div class="bg-slate-900 border border-slate-800 rounded-2xl p-6 max-w-sm w-full shadow-2xl">
    <div class="text-center mb-5">
      <div class="text-3xl mb-1">🔐</div>
      <h1 class="text-xl font-bold text-amber-400">ចូលគ្រប់គ្រង {{ app_title }}</h1>
      <p class="text-xs text-slate-400 mt-1">បញ្ចូលពាក្យសម្ងាត់ Admin ដើម្បីផុស និងគ្រប់គ្រងរឿង</p>
    </div>

    {% if error %}
    <div class="bg-rose-500/15 border border-rose-500/40 text-rose-300 text-xs rounded-xl px-3 py-2 mb-4">
      {{ error }}
    </div>
    {% endif %}

    <form method="POST" class="space-y-4">
      <div>
        <label class="block text-xs text-slate-300 mb-1">ពាក្យសម្ងាត់ Admin</label>
        <input name="password" type="password" required autofocus placeholder="បញ្ចូលពាក្យសម្ងាត់..."
          class="w-full bg-slate-800 border border-slate-700 rounded-xl px-3.5 py-2.5 text-sm focus:outline-none focus:border-amber-400" />
      </div>
      <button type="submit" class="w-full bg-amber-500 hover:bg-amber-600 text-slate-950 font-bold py-2.5 rounded-xl text-sm transition">
        ចូលប្រព័ន្ធ
      </button>
    </form>

    <a href="/" class="block text-center text-xs text-slate-400 hover:text-amber-400 mt-4">← ត្រឡប់ទៅទំព័រដើម</a>
  </div>
</body>
</html>
"""

ADMIN_HTML = r"""<!DOCTYPE html>
<html lang="km">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>ផុសរឿង & គ្រប់គ្រង - {{ app_title }}</title>
  <script src="https://cdn.tailwindcss.com"></script>
  <link href="https://fonts.googleapis.com/css2?family=Kantumruy+Pro:wght@400;600;700&display=swap" rel="stylesheet">
  <style>body { font-family: 'Kantumruy Pro', sans-serif; background-color: #0b0f19; color: #f1f5f9; }</style>
</head>
<body class="min-h-screen flex flex-col">

  <!-- Top Bar -->
  <header class="bg-slate-900/90 border-b border-slate-800 sticky top-0 z-40 backdrop-blur">
    <div class="max-w-6xl mx-auto px-4 py-3 flex items-center justify-between gap-3">
      <div class="flex items-center gap-2">
        <span class="text-2xl">⚙</span>
        <h1 class="text-lg font-bold text-amber-400">Admin Panel — {{ app_title }}</h1>
      </div>
      <div class="flex items-center gap-2">
        <a href="/" class="bg-slate-800 hover:bg-slate-700 px-3 py-1.5 rounded-lg text-xs font-semibold">🏠 មើលគេហទំព័រ</a>
        <a href="/admin/logout" class="bg-rose-500/20 hover:bg-rose-500/30 text-rose-300 border border-rose-500/40 px-3 py-1.5 rounded-lg text-xs font-semibold">ចាកចេញ</a>
      </div>
    </div>
  </header>

  <!-- Stats Summary Cards -->
  <section class="max-w-6xl mx-auto px-4 pt-6 w-full">
    <div class="grid grid-cols-2 md:grid-cols-4 gap-3">
      <div class="bg-slate-900 border border-slate-800 rounded-2xl p-4">
        <div class="text-xs text-slate-400">👁 ចូលមើលថ្ងៃនេះ</div>
        <div class="text-2xl font-bold text-amber-400 mt-1" id="statVisitsToday">0</div>
        <div class="text-[11px] text-slate-500 mt-0.5">មនុស្សផ្សេងគ្នា: <span id="statUniqueToday">0</span></div>
      </div>
      <div class="bg-slate-900 border border-slate-800 rounded-2xl p-4">
        <div class="text-xs text-slate-400">🌐 ចូលមើលសរុប</div>
        <div class="text-2xl font-bold text-sky-400 mt-1" id="statVisitsTotal">0</div>
        <div class="text-[11px] text-slate-500 mt-0.5">មនុស្សផ្សេងគ្នា: <span id="statUniqueTotal">0</span></div>
      </div>
      <div class="bg-slate-900 border border-slate-800 rounded-2xl p-4">
        <div class="text-xs text-slate-400">👥 សមាជិកសរុប</div>
        <div class="text-2xl font-bold text-emerald-400 mt-1" id="statUsersTotal">0</div>
        <div class="text-[11px] text-slate-500 mt-0.5">គណនីក្នុងប្រព័ន្ធ</div>
      </div>
      <div class="bg-slate-900 border border-slate-800 rounded-2xl p-4">
        <div class="text-xs text-slate-400">💰 ចំណូលសរុប (PAID)</div>
        <div class="text-2xl font-bold text-emerald-300 mt-1" id="statRevenueTotal">$0.00</div>
        <div class="text-[11px] text-slate-500 mt-0.5">ពីការដាក់ប្រាក់ KHQR</div>
      </div>
    </div>
  </section>

  <main class="max-w-6xl mx-auto px-4 py-6 w-full grid grid-cols-1 lg:grid-cols-3 gap-6">

    <!-- Left Column: Post / Edit Movie Form + Topup -->
    <div class="space-y-6">
      <section class="bg-slate-900 border border-slate-800 rounded-2xl p-5 shadow-lg">
        <div class="flex items-center justify-between mb-4">
          <h2 id="formHeading" class="text-base font-bold text-amber-400">➕ ផុសរឿងថ្មី</h2>
          <button id="cancelEditBtn" onclick="resetForm()" class="hidden text-xs text-slate-400 hover:text-white">បោះបង់ការកែ</button>
        </div>

        <form id="movieForm" onsubmit="submitMovie(event)" class="space-y-3.5">
          <input type="hidden" id="editMovieId" value="" />

          <div>
            <label class="block text-xs text-slate-300 mb-1">ចំណងជើងរឿង *</label>
            <input id="titleInput" name="title" type="text" required placeholder="ឧ. សង្គ្រាមដណ្តើមរាជ្យ..."
              class="w-full bg-slate-800 border border-slate-700 rounded-xl px-3 py-2 text-sm focus:outline-none focus:border-amber-400" />
          </div>

          <div class="grid grid-cols-2 gap-3">
            <div>
              <label class="block text-xs text-slate-300 mb-1">ប្រភេទរឿង</label>
              <select id="categoryInput" name="category"
                class="w-full bg-slate-800 border border-slate-700 rounded-xl px-3 py-2 text-sm focus:outline-none focus:border-amber-400">
                {% for cat in categories %}
                {% if cat != 'ទាំងអស់' %}
                <option value="{{ cat }}">{{ cat }}</option>
                {% endif %}
                {% endfor %}
              </select>
            </div>
            <div>
              <label class="block text-xs text-slate-300 mb-1">តម្លៃ (USD, 0 = ឥតគិតថ្លៃ)</label>
              <input id="priceInput" name="price" type="number" step="0.01" min="0" value="0.00"
                class="w-full bg-slate-800 border border-slate-700 rounded-xl px-3 py-2 text-sm focus:outline-none focus:border-amber-400" />
            </div>
          </div>

          <div>
            <label class="block text-xs text-slate-300 mb-1">ការពិពណ៌នាសង្ខេប</label>
            <textarea id="descInput" name="description" rows="2" placeholder="សាច់រឿងសង្ខេប..."
              class="w-full bg-slate-800 border border-slate-700 rounded-xl px-3 py-2 text-sm focus:outline-none focus:border-amber-400"></textarea>
          </div>

          <div class="border-t border-slate-800 pt-3">
            <label class="block text-xs text-amber-300 font-semibold mb-1">🖼 រូបភាព Poster (Upload ឬ ដាក់ Link)</label>
            <input id="posterFileInput" name="poster_file" type="file" accept="image/*"
              class="w-full text-xs text-slate-300 file:mr-3 file:py-1.5 file:px-3 file:rounded-lg file:border-0 file:bg-slate-800 file:text-amber-400 hover:file:bg-slate-700 mb-2" />
            <input id="posterUrlInput" name="poster_url" type="url" placeholder="ឬបិទភ្ជាប់ Link រូបភាព (https://...)"
              class="w-full bg-slate-800 border border-slate-700 rounded-xl px-3 py-2 text-xs focus:outline-none focus:border-amber-400" />
          </div>

          <div class="border-t border-slate-800 pt-3">
            <label class="block text-xs text-emerald-300 font-semibold mb-1">🎥 វីដេអូរឿង (Upload MP4 ឬ ដាក់ Link YouTube / Drive / MP4)</label>
            <input id="videoFileInput" name="video_file" type="file" accept="video/*"
              class="w-full text-xs text-slate-300 file:mr-3 file:py-1.5 file:px-3 file:rounded-lg file:border-0 file:bg-slate-800 file:text-emerald-400 hover:file:bg-slate-700 mb-2" />
            <input id="videoUrlInput" name="video_url" type="url" placeholder="ឬបិទភ្ជាប់ Link វីដេអូ (MP4 / YouTube / Google Drive)"
              class="w-full bg-slate-800 border border-slate-700 rounded-xl px-3 py-2 text-xs focus:outline-none focus:border-amber-400" />
          </div>

          <div id="uploadProgressWrap" class="hidden">
            <div class="w-full bg-slate-800 rounded-full h-2 overflow-hidden">
              <div id="uploadProgressBar" class="bg-amber-500 h-2 transition-all" style="width: 0%"></div>
            </div>
            <p id="uploadProgressText" class="text-[11px] text-slate-400 mt-1 text-center">កំពុងបង្ហោះ...</p>
          </div>

          <button id="submitBtn" type="submit"
            class="w-full bg-amber-500 hover:bg-amber-600 text-slate-950 font-bold py-2.5 rounded-xl text-sm transition">
            🚀 បង្ហោះរឿងឥឡូវ
          </button>
        </form>
      </section>

      <!-- Pending KHQR Deposits Approval -->
      <section class="bg-slate-900 border border-slate-800 rounded-2xl p-5 shadow-lg">
        <div class="flex items-center justify-between mb-3">
          <h2 class="text-base font-bold text-amber-400">🧾 សំណើដាក់ប្រាក់ KHQR</h2>
          <div class="flex items-center gap-2">
            <button onclick="clearAllDeposits()" class="text-[11px] text-rose-400 hover:text-rose-300">🗑 លុបទាំងអស់</button>
            <button onclick="loadPendingDeposits()" class="text-xs text-slate-400 hover:text-amber-400">🔄</button>
          </div>
        </div>
        <div id="pendingDepositsList" class="space-y-2 text-xs"></div>
      </section>

      <!-- Manual Member Top-up -->
      <section class="bg-slate-900 border border-slate-800 rounded-2xl p-5 shadow-lg">
        <h2 class="text-base font-bold text-emerald-400 mb-3">💳 បន្ថែមសមតុល្យសមាជិក</h2>
        <form onsubmit="topupMember(event)" class="space-y-3">
          <input id="topupUid" type="text" required placeholder="លេខទូរស័ព្ទសមាជិក (ឧ. 012345678)"
            class="w-full bg-slate-800 border border-slate-700 rounded-xl px-3 py-2 text-sm focus:outline-none focus:border-emerald-400" />
          <input id="topupAmount" type="number" step="0.01" min="0.01" required placeholder="ចំនួនទឹកប្រាក់ (USD)"
            class="w-full bg-slate-800 border border-slate-700 rounded-xl px-3 py-2 text-sm focus:outline-none focus:border-emerald-400" />
          <button type="submit" class="w-full bg-emerald-500 hover:bg-emerald-600 text-slate-950 font-bold py-2 rounded-xl text-sm transition">
            + បញ្ចូលលុយអោយសមាជិក
          </button>
        </form>
      </section>
    </div>

    <!-- Right Column: Movie List + Users + Recent Visitors -->
    <div class="lg:col-span-2 space-y-6">
      <section class="bg-slate-900 border border-slate-800 rounded-2xl p-5 shadow-lg">
        <div class="flex items-center justify-between mb-4">
          <h2 class="text-base font-bold">📚 រឿងដែលបានផុសទាំងអស់ (<span id="movieCount">0</span>)</h2>
          <button onclick="loadAdminMovies()" class="text-xs text-slate-400 hover:text-amber-400">🔄 ផ្ទុកឡើងវិញ</button>
        </div>
        <div id="adminMoviesList" class="space-y-3"></div>
      </section>

      <div class="grid grid-cols-1 md:grid-cols-2 gap-6">
        <!-- Registered Users -->
        <section class="bg-slate-900 border border-slate-800 rounded-2xl p-5 shadow-lg">
          <div class="flex items-center justify-between mb-3">
            <h2 class="text-base font-bold text-emerald-400">👥 បញ្ជីសមាជិក</h2>
            <button onclick="loadAdminStats()" class="text-xs text-slate-400 hover:text-amber-400">🔄</button>
          </div>
          <div id="adminUsersList" class="space-y-2 max-h-80 overflow-y-auto text-xs"></div>
        </section>

        <!-- Recent Visitors -->
        <section class="bg-slate-900 border border-slate-800 rounded-2xl p-5 shadow-lg">
          <div class="flex items-center justify-between mb-3">
            <h2 class="text-base font-bold text-sky-400">🕒 អ្នកទើបចូលមើលថ្មីៗ</h2>
            <button onclick="loadAdminStats()" class="text-xs text-slate-400 hover:text-amber-400">🔄</button>
          </div>
          <div id="adminVisitsList" class="space-y-2 max-h-80 overflow-y-auto text-xs"></div>
        </section>
      </div>
    </div>

  </main>

  <script>
    let adminMovies = [];

    function escapeHtml(str) {
      return String(str || "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
    }

    async function loadAdminMovies() {
      const res = await fetch("/api/admin/movies");
      const data = await res.json();
      if (!data.ok) return;
      adminMovies = data.movies || [];
      document.getElementById("movieCount").innerText = adminMovies.length;

      const list = document.getElementById("adminMoviesList");
      list.innerHTML = "";
      if (adminMovies.length === 0) {
        list.innerHTML = `<p class="text-center text-slate-400 py-10 text-sm">មិនទាន់មានរឿងនៅឡើយទេ។ សូមផុសរឿងនៅខាងឆ្វេង។</p>`;
        return;
      }

      adminMovies.forEach(m => {
        const priceTag = Number(m.price) <= 0
          ? `<span class="text-emerald-400 font-semibold">ឥតគិតថ្លៃ</span>`
          : `<span class="text-amber-400 font-semibold">$${Number(m.price).toFixed(2)}</span>`;

        list.innerHTML += `
          <div class="flex gap-3 bg-slate-800/60 border border-slate-800 rounded-xl p-3 items-center">
            <img src="${escapeHtml(m.poster_url)}" alt="${escapeHtml(m.title)}" class="w-14 h-20 object-cover rounded-lg bg-slate-800 shrink-0" />
            <div class="flex-1 min-w-0">
              <div class="flex items-center gap-2">
                <h3 class="font-bold text-sm truncate">${escapeHtml(m.title)}</h3>
                <span class="text-[11px] bg-slate-900 text-slate-300 px-2 py-0.5 rounded">${escapeHtml(m.category)}</span>
              </div>
              <p class="text-xs text-slate-400 line-clamp-1 mt-0.5">${escapeHtml(m.desc || "គ្មានការពិពណ៌នា")}</p>
              <div class="text-xs text-slate-400 mt-1 flex flex-wrap gap-3">
                <span>តម្លៃ: ${priceTag}</span>
                <span>👁 មើល: ${m.views || 0}</span>
                <span>ប្រភព: ${m.video_file ? "ឯកសារ Upload" : "Link វីដេអូ"}</span>
              </div>
            </div>
            <div class="flex flex-col gap-1.5 shrink-0">
              <button onclick="startEdit('${m.id}')" class="bg-slate-700 hover:bg-slate-600 text-xs px-3 py-1.5 rounded-lg font-semibold">✏ កែ</button>
              <button onclick="deleteMovie('${m.id}')" class="bg-rose-500/20 hover:bg-rose-500/30 text-rose-300 text-xs px-3 py-1.5 rounded-lg font-semibold">🗑 លុប</button>
            </div>
          </div>
        `;
      });
    }

    function startEdit(movieId) {
      const m = adminMovies.find(x => x.id === movieId);
      if (!m) return;
      document.getElementById("editMovieId").value = m.id;
      document.getElementById("titleInput").value = m.title;
      document.getElementById("categoryInput").value = m.category;
      document.getElementById("priceInput").value = Number(m.price).toFixed(2);
      document.getElementById("descInput").value = m.desc || "";
      document.getElementById("posterUrlInput").value = (m.poster_file || (m.poster_url || "").startsWith("/media/poster_db/")) ? "" : (m.poster_url || "");
      document.getElementById("videoUrlInput").value = m.video_url || "";
      document.getElementById("formHeading").innerText = "✏ កែប្រែព័ត៌មានរឿង";
      document.getElementById("submitBtn").innerText = "💾 រក្សាទុកការកែប្រែ";
      document.getElementById("cancelEditBtn").classList.remove("hidden");
      window.scrollTo({ top: 0, behavior: "smooth" });
    }

    function resetForm() {
      document.getElementById("movieForm").reset();
      document.getElementById("editMovieId").value = "";
      document.getElementById("formHeading").innerText = "➕ ផុសរឿងថ្មី";
      document.getElementById("submitBtn").innerText = "🚀 បង្ហោះរឿងឥឡូវ";
      document.getElementById("cancelEditBtn").classList.add("hidden");
    }

    function submitMovie(e) {
      e.preventDefault();
      const editId = document.getElementById("editMovieId").value;
      const formData = new FormData(document.getElementById("movieForm"));
      const endpoint = editId ? `/api/admin/movies/${editId}` : "/api/admin/movies";

      const xhr = new XMLHttpRequest();
      const wrap = document.getElementById("uploadProgressWrap");
      const bar = document.getElementById("uploadProgressBar");
      const txt = document.getElementById("uploadProgressText");
      const btn = document.getElementById("submitBtn");

      wrap.classList.remove("hidden");
      btn.disabled = true;

      xhr.upload.onprogress = (ev) => {
        if (ev.lengthComputable) {
          const pct = Math.round((ev.loaded / ev.total) * 100);
          bar.style.width = pct + "%";
          txt.innerText = `កំពុងបង្ហោះ ${pct}%...`;
        }
      };

      xhr.onload = () => {
        btn.disabled = false;
        wrap.classList.add("hidden");
        bar.style.width = "0%";
        if (xhr.status === 401) {
          alert("Session Admin ផុតកំណត់ សូមចូលម្តងទៀត!");
          window.location.href = "/admin/login";
          return;
        }
        try {
          const data = JSON.parse(xhr.responseText);
          if (!data.ok) return alert(data.error || "បង្ហោះមិនបានជោគជ័យ");
          alert(editId ? "✅ កែប្រែរឿងជោគជ័យ!" : "✅ ផុសរឿងថ្មីជោគជ័យ!");
          resetForm();
          loadAdminMovies();
        } catch {
          alert(`មានបញ្ហាពេលបង្ហោះឯកសារ (HTTP ${xhr.status})`);
        }
      };

      xhr.onerror = () => {
        btn.disabled = false;
        wrap.classList.add("hidden");
        alert("បាត់ការតភ្ជាប់ទៅម៉ាស៊ីនមេ");
      };

      xhr.open("POST", endpoint);
      xhr.send(formData);
    }

    async function deleteMovie(movieId) {
      if (!confirm("តើអ្នកប្រាកដជាចង់លុបរឿងនេះមែនទេ?")) return;
      const res = await fetch(`/api/admin/movies/${movieId}`, { method: "DELETE" });
      const data = await res.json();
      if (!data.ok) return alert(data.error);
      loadAdminMovies();
    }

    async function topupMember(e) {
      e.preventDefault();
      const uid = document.getElementById("topupUid").value.trim();
      const amount = parseFloat(document.getElementById("topupAmount").value);
      const res = await fetch("/api/admin/topup", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ uid, amount })
      });
      const data = await res.json();
      if (!data.ok) return alert(data.error);
      alert(`✅ បន្ថែម $${amount.toFixed(2)} អោយ ${uid} ជោគជ័យ! សមតុល្យថ្មី: $${Number(data.balance).toFixed(2)}`);
      document.getElementById("topupAmount").value = "";
    }

    async function loadPendingDeposits() {
      const res = await fetch("/api/admin/deposits");
      const data = await res.json();
      if (!data.ok) return;
      const box = document.getElementById("pendingDepositsList");
      box.innerHTML = "";
      if (!data.deposits.length) {
        box.innerHTML = `<p class="text-slate-400">គ្មានសំណើដាក់ប្រាក់រង់ចាំទេ។</p>`;
        return;
      }
      data.deposits.forEach(d => {
        box.innerHTML += `
          <div class="flex items-center justify-between gap-2 bg-slate-800/70 border border-slate-700 rounded-xl p-2.5">
            <div class="min-w-0">
              <div class="font-bold text-emerald-400">$${Number(d.amount).toFixed(2)} <span class="text-slate-300 font-normal">(${escapeHtml(d.uid)})</span></div>
              <div class="text-[11px] text-slate-400 font-mono truncate">${escapeHtml(d.dep_id)}</div>
            </div>
            <div class="flex items-center gap-1.5 shrink-0">
              <button onclick="approveDeposit('${d.dep_id}')" class="bg-emerald-500 hover:bg-emerald-600 text-slate-950 font-bold px-2.5 py-1.5 rounded-lg">
                ✅ អនុម័ត
              </button>
              <button onclick="deleteDeposit('${d.dep_id}')" class="bg-rose-500/20 hover:bg-rose-500/30 text-rose-300 font-bold px-2 py-1.5 rounded-lg" title="លុបចោល">
                🗑
              </button>
            </div>
          </div>`;
      });
    }

    async function approveDeposit(depId) {
      if (!confirm("បញ្ជាក់ថាបានទទួលប្រាក់ក្នុង AC / Bakong ហើយ?")) return;
      const res = await fetch(`/api/admin/deposits/${depId}/approve`, { method: "POST" });
      const data = await res.json();
      if (!data.ok) return alert(data.error);
      alert("✅ អនុម័តការដាក់ប្រាក់ជោគជ័យ!");
      loadPendingDeposits();
    }

    async function deleteDeposit(depId) {
      if (!confirm("តើអ្នកចង់លុបសំណើដាក់ប្រាក់នេះចោលមែនទេ?")) return;
      const res = await fetch(`/api/admin/deposits/${depId}`, { method: "DELETE" });
      const data = await res.json();
      if (!data.ok) return alert(data.error);
      loadPendingDeposits();
    }

    async function clearAllDeposits() {
      if (!confirm("តើអ្នកចង់លុបសំណើដាក់ប្រាក់រង់ចាំទាំងអស់ចោលមែនទេ?")) return;
      const res = await fetch("/api/admin/deposits", { method: "DELETE" });
      const data = await res.json();
      if (!data.ok) return alert(data.error);
      loadPendingDeposits();
    }

    async function loadAdminStats() {
      const res = await fetch("/api/admin/stats");
      const data = await res.json();
      if (!data.ok) return;

      document.getElementById("statVisitsToday").innerText = data.visits_today;
      document.getElementById("statUniqueToday").innerText = data.unique_today;
      document.getElementById("statVisitsTotal").innerText = data.visits_total;
      document.getElementById("statUniqueTotal").innerText = data.unique_total;
      document.getElementById("statUsersTotal").innerText = data.users_total;
      document.getElementById("statRevenueTotal").innerText = `$${Number(data.revenue_total).toFixed(2)}`;

      const uBox = document.getElementById("adminUsersList");
      uBox.innerHTML = "";
      if (!data.users.length) {
        uBox.innerHTML = `<p class="text-slate-400">មិនទាន់មានសមាជិកនៅឡើយទេ។</p>`;
      } else {
        data.users.forEach(u => {
          const safeUid = escapeHtml(u.uid);
          uBox.innerHTML += `
            <div class="flex items-center justify-between gap-2 bg-slate-800/60 border border-slate-800 rounded-xl p-2.5">
              <div class="min-w-0">
                <div class="font-bold text-slate-100 truncate">📱 ${safeUid}</div>
                <div class="text-[11px] text-slate-400">សមតុល្យ: <span class="text-emerald-400 font-semibold">$${Number(u.balance).toFixed(2)}</span> • ទិញរឿង: ${u.movies_bought}</div>
              </div>
              <button onclick="document.getElementById('topupUid').value='${safeUid}'; document.getElementById('topupAmount').focus();"
                class="bg-slate-700 hover:bg-emerald-500 hover:text-slate-950 text-[11px] px-2 py-1 rounded-lg font-semibold shrink-0 transition">
                + លុយ
              </button>
            </div>`;
        });
      }

      const vBox = document.getElementById("adminVisitsList");
      vBox.innerHTML = "";
      if (!data.recent_visits.length) {
        vBox.innerHTML = `<p class="text-slate-400">មិនទាន់មានអ្នកចូលមើលនៅឡើយទេ។</p>`;
      } else {
        data.recent_visits.forEach(v => {
          const who = v.uid ? `📱 ${escapeHtml(v.uid)}` : `👤 ភ្ញៀវ`;
          const timeStr = (v.visited_at || "").replace("T", " ").slice(0, 16);
          vBox.innerHTML += `
            <div class="bg-slate-800/60 border border-slate-800 rounded-xl p-2.5">
              <div class="flex items-center justify-between gap-2">
                <span class="font-semibold text-slate-200">${who}</span>
                <span class="text-[11px] text-sky-300">${escapeHtml(v.device || "ផ្សេងៗ")}</span>
              </div>
              <div class="flex items-center justify-between text-[11px] text-slate-400 mt-0.5">
                <span class="font-mono">${escapeHtml(v.ip || "-")}</span>
                <span>${escapeHtml(timeStr)}</span>
              </div>
            </div>`;
        });
      }
    }

    loadAdminMovies();
    loadPendingDeposits();
    loadAdminStats();
  </script>
</body>
</html>
"""


# ==============================================================================
# PUBLIC ROUTES
# ==============================================================================
@app.route("/health")
def health():
    return jsonify({"ok": True, "service": APP_TITLE}), 200


@app.route("/logo.jpg")
def serve_logo_image():
    if not (BASE_DIR / "logo.jpg").is_file():
        abort(404)
    return send_from_directory(BASE_DIR, "logo.jpg")


@app.route("/khqr.jpg")
def serve_khqr_image():
    if not (BASE_DIR / "khqr.jpg").is_file():
        abort(404)
    return send_from_directory(BASE_DIR, "khqr.jpg")


@app.route("/")
def index():
    record_visit()
    use_static_khqr = (BASE_DIR / "khqr.jpg").is_file() and not BAKONG_TOKEN
    return render_template_string(
        INDEX_HTML,
        app_title=APP_TITLE,
        app_subtitle=APP_SUBTITLE,
        categories=CATEGORIES,
        bakong_merchant_name=BAKONG_MERCHANT_NAME,
        use_static_khqr=use_static_khqr,
        is_admin=bool(session.get("is_admin")),
        user_uid=session.get("user_uid", ""),
        year=datetime.now().year,
    )


@app.route("/api/auth/register", methods=["POST"])
def api_auth_register():
    payload = request.get_json(silent=True) or {}
    phone = normalize_phone(payload.get("phone") or "")
    password = payload.get("password") or ""
    if not phone:
        return jsonify({"ok": False, "error": "សូមបញ្ចូលលេខទូរស័ព្ទអោយត្រឹមត្រូវ (8–15 ខ្ទង់)"}), 400
    if len(password) < 4:
        return jsonify({"ok": False, "error": "ពាក្យសម្ងាត់ត្រូវមានយ៉ាងតិច 4 ខ្ទង់"}), 400

    pw_hash = generate_password_hash(password)
    with get_db() as conn:
        row = conn.execute("SELECT password_hash, balance FROM users WHERE uid = ?", (phone,)).fetchone()
        if row and row["password_hash"]:
            return jsonify({"ok": False, "error": "លេខទូរស័ព្ទនេះបានចុះឈ្មោះរួចហើយ! សូមចូលគណនី"}), 409
        if row:
            conn.execute("UPDATE users SET password_hash = ? WHERE uid = ?", (pw_hash, phone))
            balance = float(row["balance"])
        else:
            conn.execute(
                "INSERT INTO users (uid, password_hash, balance, created_at) VALUES (?, ?, 0.0, ?)",
                (phone, pw_hash, datetime.utcnow().isoformat()),
            )
            balance = 0.0
    session["user_uid"] = phone
    return jsonify({"ok": True, "uid": phone, "balance": balance})


@app.route("/api/auth/login", methods=["POST"])
def api_auth_login():
    payload = request.get_json(silent=True) or {}
    phone = normalize_phone(payload.get("phone") or "")
    password = payload.get("password") or ""
    if not phone or not password:
        return jsonify({"ok": False, "error": "សូមបញ្ចូលលេខទូរស័ព្ទ និងពាក្យសម្ងាត់"}), 400

    with get_db() as conn:
        row = conn.execute("SELECT password_hash, balance FROM users WHERE uid = ?", (phone,)).fetchone()
        if not row or not row["password_hash"] or not check_password_hash(row["password_hash"], password):
            return jsonify({"ok": False, "error": "លេខទូរស័ព្ទ ឬពាក្យសម្ងាត់មិនត្រឹមត្រូវទេ"}), 401
        balance = float(row["balance"])
    session["user_uid"] = phone
    return jsonify({"ok": True, "uid": phone, "balance": balance})


@app.route("/api/auth/logout", methods=["POST"])
def api_auth_logout():
    session.pop("user_uid", None)
    return jsonify({"ok": True})


@app.route("/api/movies")
def api_movies():
    uid = (request.args.get("uid") or "").strip()
    with get_db() as conn:
        balance = ensure_user(conn, uid) if uid else 0.0
        unlocked_ids = set()
        if uid:
            rows = conn.execute(
                "SELECT movie_id FROM purchases WHERE uid = ?", (uid,)
            ).fetchall()
            unlocked_ids = {r["movie_id"] for r in rows}

        movies = conn.execute(
            """
            SELECT id, title, category, description, price, poster_file, views,
                   CASE WHEN SUBSTR(poster_url, 1, 5) = 'data:' THEN '' ELSE poster_url END AS poster_url,
                   CASE WHEN SUBSTR(poster_url, 1, 5) = 'data:' THEN 1 ELSE 0 END AS has_db_poster
            FROM movies
            ORDER BY created_at DESC
            """
        ).fetchall()

        result = []
        for m in movies:
            if m["poster_file"]:
                poster = f"/media/poster/{m['poster_file']}"
            elif m["has_db_poster"]:
                poster = f"/media/poster_db/{m['id']}"
            else:
                poster = m["poster_url"] or "https://placehold.co/400x600/1e293b/fbbf24?text=RithKHMovie"
            price = float(m["price"])
            result.append(
                {
                    "id": m["id"],
                    "title": m["title"],
                    "category": m["category"],
                    "desc": m["description"],
                    "price": price,
                    "poster_url": poster,
                    "unlocked": (price <= 0) or (m["id"] in unlocked_ids),
                    "views": m["views"],
                }
            )
    return jsonify({"ok": True, "balance": balance, "movies": result})


@app.route("/api/buy_movie", methods=["POST"])
def api_buy_movie():
    payload = request.get_json(silent=True) or {}
    uid = (payload.get("uid") or "").strip()
    movie_id = (payload.get("movie_id") or "").strip()
    if not uid or not movie_id:
        return jsonify({"ok": False, "error": "ព័ត៌មានមិនគ្រប់គ្រាន់"}), 400

    with get_db() as conn:
        movie = conn.execute("SELECT * FROM movies WHERE id = ?", (movie_id,)).fetchone()
        if not movie:
            return jsonify({"ok": False, "error": "រកមិនឃើញរឿងនេះទេ"}), 404

        price = float(movie["price"])
        if price <= 0:
            return jsonify({"ok": True})

        already = conn.execute(
            "SELECT 1 FROM purchases WHERE uid = ? AND movie_id = ?", (uid, movie_id)
        ).fetchone()
        if already:
            return jsonify({"ok": True})

        balance = ensure_user(conn, uid)
        if balance < price:
            return jsonify(
                {
                    "ok": False,
                    "need_deposit": True,
                    "error": f"សមតុល្យមិនគ្រប់គ្រាន់ទេ! ត្រូវការ ${price:.2f} (បច្ចុប្បន្ន ${balance:.2f})",
                }
            )

        conn.execute("UPDATE users SET balance = balance - ? WHERE uid = ?", (price, uid))
        conn.execute(
            "INSERT INTO purchases (uid, movie_id, price_paid, purchased_at) VALUES (?, ?, ?, ?)",
            (uid, movie_id, price, datetime.utcnow().isoformat()),
        )
    return jsonify({"ok": True})


@app.route("/api/play/<movie_id>")
def api_play_movie(movie_id: str):
    uid = (request.args.get("uid") or "").strip()
    with get_db() as conn:
        movie = conn.execute("SELECT * FROM movies WHERE id = ?", (movie_id,)).fetchone()
        if not movie:
            return jsonify({"ok": False, "error": "រកមិនឃើញរឿងនេះទេ"}), 404

        price = float(movie["price"])
        if price > 0:
            purchased = conn.execute(
                "SELECT 1 FROM purchases WHERE uid = ? AND movie_id = ?", (uid, movie_id)
            ).fetchone()
            if not purchased:
                return jsonify({"ok": False, "error": "សូមទិញរឿងនេះជាមុនសិន"}), 403

        conn.execute("UPDATE movies SET views = views + 1 WHERE id = ?", (movie_id,))

        if movie["video_file"] and (VIDEO_DIR / movie["video_file"]).is_file():
            return jsonify(
                {
                    "ok": True,
                    "title": movie["title"],
                    "player_type": "video",
                    "src": f"/media/video/{movie_id}?uid={uid}",
                }
            )

        player_type, resolved = normalize_embed_url(movie["video_url"])
        if not resolved:
            return jsonify({"ok": False, "error": "មិនទាន់មានវីដេអូសម្រាប់រឿងនេះទេ"}), 404

        return jsonify(
            {
                "ok": True,
                "title": movie["title"],
                "player_type": player_type,
                "src": resolved,
            }
        )


@app.route("/api/create_khqr", methods=["POST"])
def api_create_khqr():
    payload = request.get_json(silent=True) or {}
    uid = (payload.get("uid") or "").strip()
    try:
        amount = round(float(payload.get("amount", 0)), 2)
    except (TypeError, ValueError):
        amount = 0.0

    if not uid:
        return jsonify({"ok": False, "error": "សូមបញ្ចូលលេខកូដសមាជិកជាមុនសិន"}), 400
    if amount < 0.5:
        return jsonify({"ok": False, "error": "ចំនួនទឹកប្រាក់អប្បបរមាគឺ $0.50"}), 400

    dep_id = f"DEP{uuid.uuid4().hex[:10].upper()}"
    qr_str, _md5 = build_bakong_khqr(
        BAKONG_ACCOUNT_ID,
        BAKONG_MERCHANT_NAME,
        BAKONG_MERCHANT_CITY,
        amount,
        dep_id,
    )

    with get_db() as conn:
        ensure_user(conn, uid)
        conn.execute("DELETE FROM deposits WHERE uid = ? AND status = 'PENDING'", (uid,))
        conn.execute(
            "INSERT INTO deposits (dep_id, uid, amount, qr_str, status, created_at) VALUES (?, ?, ?, ?, 'PENDING', ?)",
            (dep_id, uid, amount, qr_str, datetime.utcnow().isoformat()),
        )
    return jsonify({"ok": True, "dep_id": dep_id, "qr_str": qr_str})


@app.route("/api/check_khqr/<dep_id>")
def api_check_khqr(dep_id: str):
    with get_db() as conn:
        dep = conn.execute("SELECT * FROM deposits WHERE dep_id = ?", (dep_id,)).fetchone()
        if not dep:
            return jsonify({"ok": False, "error": "រកមិនឃើញវិក្កយបត្រ"}), 404

        status = dep["status"]
        if status == "PENDING" and BAKONG_TOKEN:
            md5_hash = hashlib.md5(dep["qr_str"].encode("utf-8")).hexdigest()
            if check_bakong_payment(md5_hash):
                conn.execute("UPDATE deposits SET status = 'PAID' WHERE dep_id = ?", (dep_id,))
                conn.execute(
                    "UPDATE users SET balance = balance + ? WHERE uid = ?",
                    (float(dep["amount"]), dep["uid"]),
                )
                status = "PAID"

        user = conn.execute("SELECT balance FROM users WHERE uid = ?", (dep["uid"],)).fetchone()
        balance = float(user["balance"]) if user else 0.0
    return jsonify({"ok": True, "status": status, "balance": balance})


@app.route("/api/admin/stats")
@admin_required
def api_admin_stats():
    today_prefix = datetime.utcnow().strftime("%Y-%m-%d") + "%"
    with get_db() as conn:
        visits_today = conn.execute(
            "SELECT COUNT(*) AS cnt FROM visits WHERE visited_at LIKE ?", (today_prefix,)
        ).fetchone()["cnt"]
        unique_today = conn.execute(
            "SELECT COUNT(DISTINCT visitor_key) AS cnt FROM visits WHERE visited_at LIKE ?", (today_prefix,)
        ).fetchone()["cnt"]
        visits_total = conn.execute("SELECT COUNT(*) AS cnt FROM visits").fetchone()["cnt"]
        unique_total = conn.execute("SELECT COUNT(DISTINCT visitor_key) AS cnt FROM visits").fetchone()["cnt"]
        users_total = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()["cnt"]
        rev_row = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS total FROM deposits WHERE status = 'PAID'"
        ).fetchone()
        revenue_total = float(rev_row["total"] or 0.0)

        user_rows = conn.execute(
            """
            SELECT u.uid, u.balance, u.created_at, COUNT(p.movie_id) AS movies_bought
            FROM users u
            LEFT JOIN purchases p ON p.uid = u.uid
            GROUP BY u.uid, u.balance, u.created_at
            ORDER BY u.created_at DESC
            LIMIT 50
            """
        ).fetchall()

        visit_rows = conn.execute(
            "SELECT uid, ip, device, visited_at FROM visits ORDER BY visited_at DESC LIMIT 25"
        ).fetchall()

    return jsonify(
        {
            "ok": True,
            "visits_today": int(visits_today),
            "unique_today": int(unique_today),
            "visits_total": int(visits_total),
            "unique_total": int(unique_total),
            "users_total": int(users_total),
            "revenue_total": revenue_total,
            "users": [
                {
                    "uid": r["uid"],
                    "balance": float(r["balance"]),
                    "movies_bought": int(r["movies_bought"]),
                    "created_at": r["created_at"],
                }
                for r in user_rows
            ],
            "recent_visits": [dict(r) for r in visit_rows],
        }
    )


@app.route("/api/admin/deposits", methods=["GET", "DELETE"])
@admin_required
def api_admin_deposits():
    with get_db() as conn:
        if request.method == "DELETE":
            conn.execute("DELETE FROM deposits WHERE status = 'PENDING'")
            return jsonify({"ok": True})
        rows = conn.execute(
            "SELECT dep_id, uid, amount, status, created_at FROM deposits WHERE status = 'PENDING' ORDER BY created_at DESC LIMIT 30"
        ).fetchall()
    return jsonify({"ok": True, "deposits": [dict(r) for r in rows]})


@app.route("/api/admin/deposits/<dep_id>", methods=["DELETE"])
@admin_required
def api_admin_delete_deposit(dep_id: str):
    with get_db() as conn:
        conn.execute("DELETE FROM deposits WHERE dep_id = ? AND status = 'PENDING'", (dep_id,))
    return jsonify({"ok": True})


@app.route("/api/admin/deposits/<dep_id>/approve", methods=["POST"])
@admin_required
def api_admin_approve_deposit(dep_id: str):
    with get_db() as conn:
        dep = conn.execute("SELECT * FROM deposits WHERE dep_id = ?", (dep_id,)).fetchone()
        if not dep:
            return jsonify({"ok": False, "error": "រកមិនឃើញវិក្កយបត្រ"}), 404
        if dep["status"] != "PAID":
            conn.execute("UPDATE deposits SET status = 'PAID' WHERE dep_id = ?", (dep_id,))
            conn.execute(
                "UPDATE users SET balance = balance + ? WHERE uid = ?",
                (float(dep["amount"]), dep["uid"]),
            )
    return jsonify({"ok": True})


# ==============================================================================
# MEDIA ROUTES (Range-enabled video streaming)
# ==============================================================================
@app.route("/media/poster/<filename>")
def serve_poster(filename: str):
    return send_from_directory(POSTER_DIR, filename)


@app.route("/media/poster_db/<movie_id>")
def serve_poster_db(movie_id: str):
    with get_db() as conn:
        row = conn.execute("SELECT poster_url FROM movies WHERE id = ?", (movie_id,)).fetchone()
    if not row or not (row["poster_url"] or "").startswith("data:"):
        abort(404)
    header, _, b64_data = row["poster_url"].partition(",")
    mime = "image/jpeg"
    if ";" in header and ":" in header:
        mime = header.split(":", 1)[1].split(";", 1)[0] or "image/jpeg"
    try:
        raw = base64.b64decode(b64_data)
    except Exception:
        abort(404)
    resp = Response(raw, mimetype=mime)
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.route("/media/video/<movie_id>")
def serve_video(movie_id: str):
    uid = (request.args.get("uid") or "").strip()
    with get_db() as conn:
        movie = conn.execute("SELECT * FROM movies WHERE id = ?", (movie_id,)).fetchone()
        if not movie or not movie["video_file"]:
            abort(404)
        if float(movie["price"]) > 0:
            purchased = conn.execute(
                "SELECT 1 FROM purchases WHERE uid = ? AND movie_id = ?", (uid, movie_id)
            ).fetchone()
            if not purchased:
                abort(403)
        file_path = VIDEO_DIR / movie["video_file"]

    if not file_path.is_file():
        abort(404)

    file_size = file_path.stat().st_size
    ext = file_path.suffix.lower()
    mime = {
        ".mp4": "video/mp4",
        ".m4v": "video/mp4",
        ".webm": "video/webm",
        ".ogg": "video/ogg",
        ".mov": "video/quicktime",
    }.get(ext, "application/octet-stream")

    range_header = request.headers.get("Range")
    if not range_header:
        return send_from_directory(VIDEO_DIR, movie["video_file"], mimetype=mime)

    match = re.search(r"bytes=(\d+)-(\d*)", range_header)
    if not match:
        return send_from_directory(VIDEO_DIR, movie["video_file"], mimetype=mime)

    start = int(match.group(1))
    end = int(match.group(2)) if match.group(2) else min(start + 2 * 1024 * 1024 - 1, file_size - 1)
    end = min(end, file_size - 1)
    if start >= file_size:
        return Response(status=416)

    length = end - start + 1

    def generate():
        with open(file_path, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                chunk = f.read(min(65536, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    resp = Response(generate(), status=206, mimetype=mime, direct_passthrough=True)
    resp.headers["Content-Range"] = f"bytes {start}-{end}/{file_size}"
    resp.headers["Accept-Ranges"] = "bytes"
    resp.headers["Content-Length"] = str(length)
    return resp


# ==============================================================================
# ADMIN ROUTES (POST / EDIT / DELETE MOVIES)
# ==============================================================================
@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    error = None
    if request.method == "POST":
        if request.form.get("password", "") == ADMIN_PASSWORD:
            session["is_admin"] = True
            return redirect(url_for("admin_panel"))
        error = "ពាក្យសម្ងាត់មិនត្រឹមត្រូវទេ!"
    return render_template_string(ADMIN_LOGIN_HTML, app_title=APP_TITLE, error=error)


@app.route("/admin/logout")
def admin_logout():
    session.pop("is_admin", None)
    return redirect(url_for("index"))


@app.route("/admin")
@admin_required
def admin_panel():
    return render_template_string(ADMIN_HTML, app_title=APP_TITLE, categories=CATEGORIES)


@app.route("/api/admin/movies", methods=["GET", "POST"])
@admin_required
def api_admin_movies():
    if request.method == "GET":
        with get_db() as conn:
            rows = conn.execute(
                """
                SELECT id, title, category, description, price, poster_file, video_url, video_file, views,
                       CASE WHEN SUBSTR(poster_url, 1, 5) = 'data:' THEN '' ELSE poster_url END AS poster_url,
                       CASE WHEN SUBSTR(poster_url, 1, 5) = 'data:' THEN 1 ELSE 0 END AS has_db_poster
                FROM movies
                ORDER BY created_at DESC
                """
            ).fetchall()
            movies = []
            for m in rows:
                if m["poster_file"]:
                    poster = f"/media/poster/{m['poster_file']}"
                elif m["has_db_poster"]:
                    poster = f"/media/poster_db/{m['id']}"
                else:
                    poster = m["poster_url"] or "https://placehold.co/400x600/1e293b/fbbf24?text=RithKHMovie"
                movies.append(
                    {
                        "id": m["id"],
                        "title": m["title"],
                        "category": m["category"],
                        "desc": m["description"],
                        "price": float(m["price"]),
                        "poster_url": poster,
                        "poster_file": m["poster_file"],
                        "video_url": m["video_url"],
                        "video_file": m["video_file"],
                        "views": m["views"],
                    }
                )
        return jsonify({"ok": True, "movies": movies})

    title = (request.form.get("title") or "").strip()
    category = (request.form.get("category") or "សកម្មភាព").strip()
    description = (request.form.get("description") or "").strip()
    poster_url = (request.form.get("poster_url") or "").strip()
    video_url = (request.form.get("video_url") or "").strip()
    try:
        price = max(0.0, round(float(request.form.get("price") or 0), 2))
    except ValueError:
        price = 0.0

    if not title:
        return jsonify({"ok": False, "error": "សូមបញ្ចូលចំណងជើងរឿង"}), 400

    try:
        poster_upload = request.files.get("poster_file")
        if DATABASE_URL and poster_upload and poster_upload.filename:
            poster_url = encode_poster_data_uri(poster_upload)
            poster_file = ""
        else:
            poster_file = save_upload(poster_upload, POSTER_DIR, ALLOWED_IMAGE_EXTS)
        video_file = save_upload(request.files.get("video_file"), VIDEO_DIR, ALLOWED_VIDEO_EXTS)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    if not video_file and not video_url:
        return jsonify({"ok": False, "error": "សូម Upload ឯកសារវីដេអូ ឬ បញ្ចូល Link វីដេអូ"}), 400

    movie_id = uuid.uuid4().hex[:12]
    with get_db() as conn:
        conn.execute(
            """
            INSERT INTO movies (id, title, category, description, price, poster_url, poster_file, video_url, video_file, views, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                movie_id,
                title,
                category,
                description,
                price,
                poster_url,
                poster_file,
                video_url,
                video_file,
                datetime.utcnow().isoformat(),
            ),
        )
    return jsonify({"ok": True, "id": movie_id})


@app.route("/api/admin/movies/<movie_id>", methods=["POST", "DELETE"])
@admin_required
def api_admin_movie_item(movie_id: str):
    with get_db() as conn:
        movie = conn.execute("SELECT * FROM movies WHERE id = ?", (movie_id,)).fetchone()
        if not movie:
            return jsonify({"ok": False, "error": "រកមិនឃើញរឿងនេះទេ"}), 404

        if request.method == "DELETE":
            if movie["poster_file"]:
                (POSTER_DIR / movie["poster_file"]).unlink(missing_ok=True)
            if movie["video_file"]:
                (VIDEO_DIR / movie["video_file"]).unlink(missing_ok=True)
            conn.execute("DELETE FROM movies WHERE id = ?", (movie_id,))
            conn.execute("DELETE FROM purchases WHERE movie_id = ?", (movie_id,))
            return jsonify({"ok": True})

        title = (request.form.get("title") or movie["title"]).strip()
        category = (request.form.get("category") or movie["category"]).strip()
        description = (request.form.get("description") or "").strip()
        poster_url = (request.form.get("poster_url") or movie["poster_url"]).strip()
        video_url = (request.form.get("video_url") or movie["video_url"]).strip()
        try:
            price = max(0.0, round(float(request.form.get("price") or 0), 2))
        except ValueError:
            price = float(movie["price"])

        try:
            poster_upload = request.files.get("poster_file")
            if DATABASE_URL and poster_upload and poster_upload.filename:
                poster_url = encode_poster_data_uri(poster_upload)
                new_poster = ""
            else:
                new_poster = save_upload(poster_upload, POSTER_DIR, ALLOWED_IMAGE_EXTS)
            new_video = save_upload(request.files.get("video_file"), VIDEO_DIR, ALLOWED_VIDEO_EXTS)
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

        poster_file = movie["poster_file"]
        if new_poster:
            if poster_file:
                (POSTER_DIR / poster_file).unlink(missing_ok=True)
            poster_file = new_poster

        video_file = movie["video_file"]
        if new_video:
            if video_file:
                (VIDEO_DIR / video_file).unlink(missing_ok=True)
            video_file = new_video
        elif video_url:
            if video_file:
                (VIDEO_DIR / video_file).unlink(missing_ok=True)
            video_file = ""

        conn.execute(
            """
            UPDATE movies
            SET title = ?, category = ?, description = ?, price = ?,
                poster_url = ?, poster_file = ?, video_url = ?, video_file = ?
            WHERE id = ?
            """,
            (title, category, description, price, poster_url, poster_file, video_url, video_file, movie_id),
        )
    return jsonify({"ok": True})


@app.route("/api/admin/topup", methods=["POST"])
@admin_required
def api_admin_topup():
    payload = request.get_json(silent=True) or {}
    uid = (payload.get("uid") or "").strip()
    try:
        amount = round(float(payload.get("amount", 0)), 2)
    except (TypeError, ValueError):
        amount = 0.0

    if not uid or amount <= 0:
        return jsonify({"ok": False, "error": "សូមបញ្ចូលលេខកូដសមាជិក និងចំនួនទឹកប្រាក់អោយត្រឹមត្រូវ"}), 400

    with get_db() as conn:
        ensure_user(conn, uid)
        conn.execute("UPDATE users SET balance = balance + ? WHERE uid = ?", (amount, uid))
        row = conn.execute("SELECT balance FROM users WHERE uid = ?", (uid,)).fetchone()
    return jsonify({"ok": True, "balance": float(row["balance"])})


@app.errorhandler(413)
def handle_file_too_large(_err):
    return jsonify({"ok": False, "error": f"ឯកសារធំពេក (អតិបរមា {MAX_UPLOAD_MB // 1024}GB)"}), 413


@app.errorhandler(Exception)
def handle_api_exception(err):
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": f"កំហុសម៉ាស៊ីនមេ: {err}"}), 500
    raise err


# ==============================================================================
# ENTRYPOINT
# ==============================================================================
init_db()

if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(f"[{APP_TITLE}] Running at http://127.0.0.1:{PORT}")
    print(f"[{APP_TITLE}] Admin Panel: http://127.0.0.1:{PORT}/admin  (password: {ADMIN_PASSWORD})")
    app.run(host=HOST, port=PORT, debug=True, use_reloader=False)
