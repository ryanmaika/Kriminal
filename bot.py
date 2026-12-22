import html
import json
import os
import re
import time
from datetime import datetime, timezone

import feedparser
from atproto import Client, client_utils
from google import genai
from google.genai import errors, types

# === KONFIGURASI ===
POSTED_FILE = "posted.json"
MAX_HISTORY = 1000
MAX_AGE_MINUTES = float(os.environ.get("MAX_AGE_MINUTES", "20"))  # Hanya 20 menit terakhir
MAX_POSTS_PER_RUN = int(os.environ.get("MAX_POSTS_PER_RUN", "10"))  # Pengaman durasi & rate limit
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
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if not parsed or len(parsed) < 6:
        return None
    try:
        dt = datetime(*parsed[:6], tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def title_fingerprint(title: str) -> str:
    """Normalisasi judul agar berita sama dari beda feed/sumber terdeteksi duplikat."""
    t = (title or "").lower()
    t = re.sub(r"[^\w\s]", " ", t)
    tokens = [w for w in t.split() if len(w) > 2]
    return " ".join(tokens[:12])


def load_posted() -> set[str]:
    if not os.path.exists(POSTED_FILE):
        return set()
    with open(POSTED_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, list):
        return {str(x) for x in data if x}
    return set()


def save_posted(keys_ordered: list[str]) -> None:
    with open(POSTED_FILE, "w", encoding="utf-8") as f:
        json.dump(keys_ordered[-MAX_HISTORY:], f, ensure_ascii=False, indent=2)


def sanitize_fallback(news: dict) -> tuple[str, str, str]:
    title = news["title"]
    snippet = news["snippet"]
    for pattern, replacement in SENSITIVE_REPLACEMENTS:
        title = re.sub(pattern, replacement, title, flags=re.IGNORECASE)
        snippet = re.sub(pattern, replacement, snippet, flags=re.IGNORECASE)

    if not snippet or snippet.lower() == title.lower():
        snippet = f"Pantauan {news['source']} terkait penanganan kasus."
    hook = "Simak kronologi dan keterangan resminya."
    return title[:80].strip(), snippet[:95].strip(), hook


def collect_fresh_news(posted_set: set[str]) -> list[dict]:
    """Ambil semua berita valid dalam MAX_AGE_MINUTES terakhir, diurutkan dari terbaru."""
    now_ts = datetime.now(timezone.utc).timestamp()
    max_age_sec = MAX_AGE_MINUTES * 60.0

    seen_in_run: set[str] = set()
    candidates: list[dict] = []
    skipped_old = 0
    skipped_no_date = 0
    skipped_dup = 0

    for idx, feed_url in enumerate(RSS_FEEDS, start=1):
        feed = feedparser.parse(feed_url)
        if getattr(feed, "bozo", False) and not feed.entries:
            print(f"Peringatan RSS feed #{idx} gagal diparse.")
            continue

        for entry in feed.entries[:15]:
            ts = parse_pub_timestamp(entry)
            if ts is None:
                skipped_no_date += 1
                continue

            age_sec = now_ts - ts
            # Tolak berita lama (termasuk 2023) & tolak skew masa depan > 2 menit
            if age_sec > max_age_sec or age_sec < -120:
                skipped_old += 1
                continue

            link = (entry.get("link") or "").strip()
            if not link:
                continue

            title = clean_html(entry.get("title", ""))
            source_obj = entry.get("source")
            source = (
                source_obj.get("title", "Media Nasional")
                if isinstance(source_obj, dict)
                else "Media Nasional"
            )
            if source and title.endswith(f" - {source}"):
                title = title[: -(len(source) + 3)].strip()

            fp = title_fingerprint(title)
            keys = [k for k in (f"url:{link}", f"fp:{fp}" if fp else "") if k]

            if any(k in posted_set or k in seen_in_run for k in keys):
                skipped_dup += 1
