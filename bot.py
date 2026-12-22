import html
import json
import os
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import feedparser
from atproto import Client, client_utils
from google import genai
from google.genai import errors, types

# === KONFIGURASI ===
POSTED_FILE = "posted.json"
MAX_HISTORY = 1000
MAX_AGE_MINUTES = float(os.environ.get("MAX_AGE_MINUTES", "60"))  # Maksimal 1 jam (60 menit)
MAX_POSTS_PER_RUN = int(os.environ.get("MAX_POSTS_PER_RUN", "10"))
MAX_BLUESKY_CHARS = 300

DEFAULT_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.0-flash",
    "gemini-3.8-flash",
]

RSS_FEEDS = [
    # 1. Kekerasan & Nyawa
    "https://news.google.com/rss/search?q=(pembunuhan+OR+penganiayaan+OR+pengeroyokan+OR+penusukan+OR+penembakan+OR+begal+OR+perampokan)+(Polri+OR+Polda+OR+Polres)+when:1h&hl=id&gl=ID&ceid=ID:id",
    # 2. Seksual & Perlindungan Anak
    "https://news.google.com/rss/search?q=(pemerkosaan+OR+pencabulan+OR+%22kekerasan+seksual%22+OR+tpks+OR+%22eksploitasi+anak%22+OR+tppo)+(Polri+OR+Polda+OR+Polres)+when:1h&hl=id&gl=ID&ceid=ID:id",
    # 3. Harta Benda & Jalanan
    "https://news.google.com/rss/search?q=(pencurian+OR+curanmor+OR+%22bobol+rumah%22+OR+penjambretan+OR+penipuan+OR+penggelapan)+(Polri+OR+Polda+OR+Polres)+when:1h&hl=id&gl=ID&ceid=ID:id",
    # 4. Narkoba & Siber
    "https://news.google.com/rss/search?q=(narkoba+OR+sabu+OR+ganja+OR+judol+OR+%22judi+online%22+OR+%22penipuan+online%22+OR+peretasan)+(Polri+OR+Bareskrim+OR+Polda)+when:1h&hl=id&gl=ID&ceid=ID:id",
    # 5. Korupsi, Lingkungan & Penindakan Khusus
    "https://news.google.com/rss/search?q=(korupsi+OR+%22ott+kpk%22+OR+%22pembalakan+liar%22+OR+%22tambang+ilegal%22+OR+%22senjata+api+ilegal%22+OR+terorisme+OR+%22densus+88%22)+when:1h&hl=id&gl=ID&ceid=ID:id",
]

SENSITIVE_REPLACEMENTS = [
    (r"\bpembunuhan\b", "tindak pidana penghilangan nyawa"),
    (
        r"\b(pemerkosaan|pencabulan|kekerasan seksual)\b",
        "dugaan tindak pidana kekerasan seksual (TPKS)",
    ),
    (r"\b(narkoba|sabu|ganja)\b", "narkotika / barang terlarang"),
    (r"\b(judol|judi online)\b", "aktivitas perjudian daring ilegal"),
    (r"\b(begal|perampokan)\b", "pencurian dengan kekerasan (curas)"),
]

SYSTEM_INSTRUCTION = """
Kamu adalah editor berita kriminal dan kepolisian Indonesia untuk Bluesky.
Tugasmu: tulis ulang judul, cuplikan singkat, dan 1 kalimat narasi ajakan klik yang aman dari moderasi sosial media.
Aturan wajib:
1. Terapkan asas praduga tak bersalah (gunakan "diduga", "terduga pelaku", atau "ditetapkan tersangka").
2. Ganti kata sensitif dengan istilah hukum/jurnalistik netral.
3. Jangan sebut nama lengkap korban (terutama anak).
4. RINGKASAN tidak boleh mengulang judul atau nama media.
5. HOOK harus singkat, faktual, dan memicu pembaca klik (tanpa clickbait berlebihan).
6. Kembalikan HANYA format teks polos 3 baris berikut tanpa markdown:
JUDUL: <maks 80 karakter>
RINGKASAN: <1 kalimat maks 95 karakter>
HOOK: <ajakan klik maks 55 karakter>
""".strip()


def clean_html(raw_text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw_text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def extract_clean_snippet(raw_summary: str, title: str, source: str) -> str:
    no_font = re.sub(r"<font[^>]*>.*?</font>", " ", raw_summary or "", flags=re.S | re.I)
    text = clean_html(no_font)

    if source and text.lower().endswith(source.lower()):
        text = text[: -len(source)].strip(" -|")

    norm_text = re.sub(r"\W+", " ", text).strip().lower()
    norm_title = re.sub(r"\W+", " ", title).strip().lower()
    if (
        not norm_text
        or norm_text == norm_title
        or (norm_title in norm_text and len(norm_text) < len(norm_title) + 25)
    ):
        return ""
    return text


def parse_pub_timestamp(entry: dict) -> float | None:
    """Parse tanggal terbit secara ketat (UTC timestamp)."""
    raw_date = entry.get("published") or entry.get("updated") or ""
    if raw_date:
        try:
            dt = parsedate_to_datetime(raw_date)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).timestamp()
        except Exception:
            pass

    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed and len(parsed) >= 6:
        try:
            dt = datetime(*parsed[:6], tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None
    return None


def title_fingerprint(title: str) -> str:
    t = (title or "").lower()
    t = re.sub(r"[^\w\s]", " ", t)
    tokens = [w for w in t.split() if len(w) > 2]
    return " ".join(tokens[:12])


def load_posted() -> list[str]:
    if not os.path.exists(POSTED_FILE):
        return []
    with open(POSTED_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
