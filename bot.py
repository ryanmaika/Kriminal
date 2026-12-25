import asyncio
import base64
import html
import io
import json
import os
import re
import time
import unicodedata
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlparse

import feedparser
import requests
from atproto import Client, client_utils, models
from bs4 import BeautifulSoup

try:
    from PIL import Image  # type: ignore
except Exception:
    Image = None

try:
    from googlenewsdecoder import gnewsdecoder  # type: ignore
except Exception:
    gnewsdecoder = None

try:
    from threads_api.src.threads_api import ThreadsAPI  # type: ignore
except Exception as _e1:
    print(f"[THREADS] Import #1 gagal: {_e1}", flush=True)
    try:
        from threads_api import ThreadsAPI  # type: ignore
    except Exception as _e2:
        print(f"[THREADS] Import #2 gagal: {_e2}", flush=True)
        ThreadsAPI = None

# === KONFIGURASI ===
POSTED_FILE = "posted.json"
MAX_HISTORY = 1000
MAX_AGE_MINUTES = float(os.environ.get("MAX_AGE_MINUTES", "60"))
MAX_POSTS_PER_RUN = int(os.environ.get("MAX_POSTS_PER_RUN", "10"))
POST_DELAY_SECONDS = int(os.environ.get("POST_DELAY_SECONDS", "300"))  # 300 detik = 5 menit
MAX_BLUESKY_CHARS = 300  # Batas resmi Bluesky (grapheme)
MAX_THREADS_CHARS = 500  # Batas resmi Threads
MAX_IMAGE_BYTES = 950_000  # Aman di bawah batas blob Bluesky (1MB)
MIN_IMAGE_WIDTH = 300

# === KONFIGURASI FACEBOOK PAGE & THREADS ===
FB_PAGE_ID = os.environ.get("FB_PAGE_ID", "").strip()
FB_PAGE_TOKEN = os.environ.get("FB_PAGE_TOKEN", "").strip()
THREADS_USERNAME = os.environ.get("THREADS_USERNAME", "").strip()
THREADS_PASSWORD = os.environ.get("THREADS_PASSWORD", "").strip()
THREADS_TOKEN_PATH = "threads_token.json"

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

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "id-ID,id;q=0.9,en-US;q=0.8,en;q=0.7",
}

IMAGE_HEADERS = {
    "User-Agent": BROWSER_HEADERS["User-Agent"],
    "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
    "Accept-Language": "id-ID,id;q=0.9,en-US;q=0.8,en;q=0.7",
}

# "amp" dihapus karena sering memblokir URL valid (timestamp, tampak, sampai, dll.)
IMAGE_SKIP_TOKENS = (
    "logo",
    "favicon",
    "avatar",
    "sprite",
    "placeholder",
    "og_default",
    "pixel",
    "tracking",
    ".svg",
    "data:image",
    "doubleclick",
    "googlesyndication",
)

ARTICLE_CONTAINER_SELECTORS = [
    "article",
    "main",
    "[itemprop='articleBody']",
    ".detail__body-text",
    ".detail-text",
    ".read__content",
    ".article-content",
    ".post-content",
    ".entry-content",
]


def clean_html(raw_text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw_text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def extract_clean_snippet(raw_summary: str, title: str, source: str) -> str:
    no_font = re.sub(r"<font[^>]*>.*?</font>", " ", raw_summary or "", flags=re.S | re.I)
    text = clean_html(no_font)
    if source and text.lower().endswith(source.lower()):
        text = text[: -len(source)].strip(" -|")
    if text.lower() == (title or "").lower():
        return ""
    return text


def sanitize_text(text: str) -> str:
    out = text or ""
    for pattern, replacement in SENSITIVE_REPLACEMENTS:
        out = re.sub(pattern, replacement, out, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", out).strip()


def fetch_article_html(url):
    # Lewati link redirect Google News agar tidak kena 429
    if "news.google.com/rss/articles" in url or "google.com/sorry" in url:
        print(f"[Skip HTML] Link redirect Google, langsung pakai data RSS: {url}")
        return ""

    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
        if r.status_code == 429:
            print(f"[Skip HTML] Kena rate-limit 429 dari web: {url}")
            return ""
        r.raise_for_status()
        return r.text
    except Exception as e:
        print(f"[HTML] Gagal mengambil {url}: {e}")
        return ""


def resolve_google_news_url(url: str) -> str:
    """Ubah URL redirect Google News RSS menjadi URL artikel asli."""
    parsed = urlparse(url or "")
    if "news.google.com" not in parsed.netloc:
        return url

    if callable(gnewsdecoder):
        try:
            decoded = gnewsdecoder(url, interval=1)
            if isinstance(decoded, dict) and (decoded.get("status") or decoded.get("success")) and decoded.get("decoded_url"):
                resolved = str(decoded["decoded_url"]).strip()
                print(f"[URL] Decode berhasil -> {resolved}", flush=True)
                return resolved
            print(f"[URL] gnewsdecoder gagal: {decoded}", flush=True)
        except Exception as exc:
            print(f"[URL] Error gnewsdecoder: {exc}", flush=True)
    else:
        print("[URL] Peringatan: 'googlenewsdecoder' belum terpasang.", flush=True)

    # Fallback ringan untuk path /rss/articles/<base64>
    match = re.search(r"/articles/([A-Za-z0-9\-_]+)", parsed.path)
    if match:
        token = match.group(1)
        padded = token + "=" * (-len(token) % 4)
        try:
            raw = base64.urlsafe_b64decode(padded.encode("ascii"))
            urls = re.findall(rb"https?://[^\s\x00-\x1f\"'<>]+", raw)
            for candidate in urls:
                cand_str = candidate.decode("utf-8", errors="ignore")
                if "news.google.com" not in cand_str and "google.com" not in cand_str:
                    return cand_str
        except Exception:
            pass

    return url


def fetch_article_page(url: str, timeout: int = 12) -> tuple[str, str]:
    """Ambil HTML dan final URL artikel; ('', url) jika gagal."""
    resolved_url = resolve_google_news_url(url)
    try:
        req = urllib.request.Request(resolved_url, headers=BROWSER_HEADERS)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            html_bytes = resp.read()
            final_url = resp.geturl() or resolved_url
    except Exception as exc:
        print(f"[HTML] Gagal mengambil {resolved_url}: {exc}", flush=True)
        return "", resolved_url

    try:
        html_text = html_bytes.decode("utf-8", errors="replace")
    except Exception:
        return "", final_url
    return html_text, final_url


def find_article_container(soup: BeautifulSoup):
    for selector in ARTICLE_CONTAINER_SELECTORS:
        found = soup.select_one(selector)
        if found and len(found.get_text(" ", strip=True)) > 120:
            return found
    return soup.body or soup


def extract_first_paragraph_from_html(html_text: str) -> str:
    """Ambil paragraf pertama utuh dari HTML artikel; '' jika tidak ada."""
    if not html_text:
        return ""
    try:
        soup = BeautifulSoup(html_text, "html.parser")
        container = find_article_container(soup)
        for p in container.find_all("p"):
            if p.find_parent(["aside", "nav", "footer", "header"]):
                continue
            text = re.sub(r"\s+", " ", p.get_text(" ", strip=True)).strip()
            if len(text) < 50:
                continue
            if any(
                skip in text.lower()
                for skip in (
                    "copyright",
                    "baca juga",
                    "advertisement",
                    "simak juga",
                    "cookie",
                )
            ):
                continue
            return text
    except Exception:
        return ""
    return ""


def _pick_largest_from_srcset(srcset: str) -> str:
    if not srcset:
        return ""
    best_url = ""
    best_score = -1
    for part in srcset.split(","):
        tokens = part.strip().split()
        if not tokens:
            continue
        url = tokens[0].strip()
        if not url or url.startswith("data:image"):
            continue
        score = 0
        if len(tokens) > 1:
            num_match = re.search(r"(\d+)", tokens[1])
            if num_match:
                score = int(num_match.group(1))
        if score >= best_score:
            best_score = score
            best_url = url
    return best_url


def _pick_src_from_tag(tag) -> str:
    for attr in ("data-src", "data-lazy-src", "data-original", "src"):
        val = (tag.get(attr) or "").strip()
        if val and not val.startswith("data:image"):
            return val
    for attr in ("data-srcset", "srcset"):
        best = _pick_largest_from_srcset(tag.get(attr) or "")
        if best:
            return best
    return ""


def _extract_json_ld_images(soup: BeautifulSoup) -> list[str]:
    found: list[str] = []
    for script in soup.find_all("script", type="application/ld+json"):
        raw = (script.string or script.get_text() or "").strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except Exception:
            continue

        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                img = node.get("image")
                if isinstance(img, str) and img.startswith(("http", "//")):
                    found.append(img.strip())
                elif isinstance(img, dict) and isinstance(img.get("url"), str):
                    found.append(img["url"].strip())
                elif isinstance(img, list):
                    for item in img:
                        if isinstance(item, str) and item.startswith(("http", "//")):
                            found.append(item.strip())
                        elif isinstance(item, dict) and isinstance(item.get("url"), str):
                            found.append(item["url"].strip())
                for v in node.values():
                    if isinstance(v, (dict, list)):
                        stack.append(v)
    return found


def _is_noisy_image_url(url: str) -> bool:
    low = (url or "").lower()
    return any(tok in low for tok in IMAGE_SKIP_TOKENS)


def _download_image_bytes(img_url: str, page_url: str, timeout: int = 12) -> tuple[bytes, str] | None:
    """Coba download gambar dengan Referer halaman, lalu fallback tanpa Referer."""
    header_variants = [
        {**IMAGE_HEADERS, "Referer": page_url},
        {**IMAGE_HEADERS},
    ]
    for headers in header_variants:
        try:
            req = urllib.request.Request(img_url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                content_type = (
                    (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                )
                if content_type and not content_type.startswith("image/"):
                    print(f"[IMG] Bukan image ({content_type}): {img_url}", flush=True)
                    return None
                raw_bytes = resp.read(MAX_IMAGE_BYTES * 6)
                if raw_bytes:
                    return raw_bytes, content_type
        except Exception as exc:
            print(f"[IMG] Gagal download {img_url} ({exc})", flush=True)
    return None


def _prepare_image_bytes(img_bytes: bytes, content_type: str) -> tuple[bytes, str, int, int] | None:
    """Validasi dimensi/rasio & kompres jika perlu agar sesuai batas Bluesky."""
    if not img_bytes:
        return None

    if Image is not None:
        try:
            with Image.open(io.BytesIO(img_bytes)) as im:
                im.load()
                width, height = im.size
                if width < MIN_IMAGE_WIDTH or height < 150:
                    print(f"[IMG] Skip resolusi terlalu kecil ({width}x{height})", flush=True)
                    return None
                ratio = width / max(height, 1)
                if ratio > 3.5 or ratio < 0.30:
                    print(f"[IMG] Skip rasio ekstrem ({width}x{height})", flush=True)
                    return None

                if im.mode in ("RGBA", "LA", "P"):
                    bg = Image.new("RGB", im.size, (255, 255, 255))
                    if im.mode == "P":
                        im = im.convert("RGBA")
                    bg.paste(im, mask=im.split()[-1] if "A" in im.mode else None)
                    im = bg
                elif im.mode != "RGB":
                    im = im.convert("RGB")

                # Perkecil jika terlalu lebar
                if width > 1600:
                    new_h = max(1, int(height * (1600 / width)))
                    im = im.resize((1600, new_h), Image.Resampling.LANCZOS)
                    width, height = im.size

                for quality in (85, 75, 65, 55, 45):
                    buf = io.BytesIO()
                    im.save(buf, format="JPEG", quality=quality, optimize=True)
                    data = buf.getvalue()
                    if len(data) <= MAX_IMAGE_BYTES:
                        return data, "image/jpeg", width, height
                print("[IMG] Gagal kompres di bawah batas byte Bluesky.", flush=True)
                return None
        except Exception as exc:
            print(f"[IMG] Gagal proses Pillow: {exc}", flush=True)
            return None

    if len(img_bytes) > MAX_IMAGE_BYTES:
        print(f"[IMG] File terlalu besar ({len(img_bytes)} bytes) & Pillow tidak tersedia.", flush=True)
        return None
    mime = content_type if content_type in ("image/jpeg", "image/png", "image/webp") else "image/jpeg"
    return img_bytes, mime, 0, 0


def fetch_article_image(
    html_text: str, final_url: str, title: str = "", timeout: int = 12
) -> tuple[bytes, str, int, int] | None:
    """Ambil gambar utama artikel (og:image -> JSON-LD -> <img> artikel)."""
    if not html_text:
        print("[IMG] HTML kosong.", flush=True)
        return None
    if "news.google.com" in urlparse(final_url).netloc:
        print(f"[IMG] Masih di domain Google News, tidak bisa ambil gambar: {final_url}", flush=True)
        return None

    try:
        soup = BeautifulSoup(html_text, "html.parser")
    except Exception as exc:
        print(f"[IMG] Gagal parse HTML: {exc}", flush=True)
        return None

    candidates: list[tuple[int, str]] = []

    # 1. Prioritas tertinggi: meta og:image / twitter:image
    meta_specs = [
        ("property", "og:image:secure_url", 130),
        ("property", "og:image", 125),
        ("name", "twitter:image:src", 120),
        ("name", "twitter:image", 118),
        ("itemprop", "image", 115),
    ]
    for attr_name, attr_val, base_score in meta_specs:
        meta = soup.find("meta", attrs={attr_name: attr_val})
        if meta and meta.get("content"):
            abs_url = urljoin(final_url, meta["content"].strip())
            if not _is_noisy_image_url(abs_url):
                candidates.append((base_score, abs_url))

    # 2. Prioritas kedua: JSON-LD NewsArticle.image
    for idx, raw_url in enumerate(_extract_json_ld_images(soup)[:5]):
        abs_url = urljoin(final_url, raw_url)
        if not _is_noisy_image_url(abs_url):
            candidates.append((110 - idx, abs_url))

    # 3. Prioritas ketiga: <picture><source> & <img> di dalam konten artikel
    container = find_article_container(soup)
    for source_tag in container.find_all("source")[:6]:
        if source_tag.find_parent(["aside", "nav", "footer", "header"]):
            continue
        best = _pick_largest_from_srcset(source_tag.get("srcset") or source_tag.get("data-srcset") or "")
        if best:
            abs_url = urljoin(final_url, best)
            if not _is_noisy_image_url(abs_url):
                candidates.append((95, abs_url))

    for idx, img in enumerate(container.find_all("img")[:12]):
        if img.find_parent(["aside", "nav", "footer", "header"]):
            continue
        raw_src = _pick_src_from_tag(img)
        if not raw_src:
            continue
        abs_url = urljoin(final_url, raw_src)
        if _is_noisy_image_url(abs_url):
            continue

        score = 90 - idx * 4
        alt = (img.get("alt") or "").lower()
        if any(tok in alt for tok in ("logo", "iklan", "banner")):
            score -= 40
        try:
            w = int(re.sub(r"\D", "", str(img.get("width") or "")))
            if w >= 500:
                score += 15
            elif 0 < w < MIN_IMAGE_WIDTH:
                score -= 60
        except Exception:
            pass
        candidates.append((score, abs_url))

    if not candidates:
        print(f"[IMG] Tidak ada kandidat gambar di {final_url}", flush=True)
        return None

    candidates.sort(key=lambda item: item[0], reverse=True)
    seen_urls: set[str] = set()

    for _score, img_url in candidates:
        if img_url in seen_urls:
            continue
        seen_urls.add(img_url)

        downloaded = _download_image_bytes(img_url, final_url, timeout=timeout)
        if not downloaded:
            continue
        raw_bytes, content_type = downloaded
        prepared = _prepare_image_bytes(raw_bytes, content_type)
        if prepared is not None:
            print(f"[IMG] Berhasil ambil gambar: {img_url}", flush=True)
            return prepared

    print(f"[IMG] Semua kandidat gambar gagal diunduh/divalidasi untuk {final_url}", flush=True)
    return None


def parse_pub_timestamp(entry: dict) -> float | None:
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
    try:
        with open(POSTED_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return []
    if isinstance(data, list):
        return [str(x) for x in data if x]
    return []


def save_posted(keys_ordered: list[str]) -> None:
    with open(POSTED_FILE, "w", encoding="utf-8") as f:
        json.dump(keys_ordered[-MAX_HISTORY:], f, ensure_ascii=False, indent=2)


def collect_fresh_news(posted_set: set[str]) -> list[dict]:
    now_dt = datetime.now(timezone.utc)
    now_ts = now_dt.timestamp()
    max_age_sec = MAX_AGE_MINUTES * 60.0

    seen_in_run: set[str] = set()
    candidates: list[dict] = []
    skipped_old = 0
    skipped_no_date = 0
    skipped_dup = 0

    for idx, feed_url in enumerate(RSS_FEEDS, start=1):
        feed = feedparser.parse(feed_url)
        if getattr(feed, "bozo", False) and not feed.entries:
            print(f"Peringatan RSS feed #{idx} gagal diparse.", flush=True)
            continue

        for entry in feed.entries[:20]:
            ts = parse_pub_timestamp(entry)
            if ts is None:
                skipped_no_date += 1
                continue

            age_sec = now_ts - ts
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
                continue

            seen_in_run.update(keys)
            snippet = extract_clean_snippet(entry.get("summary", ""), title, source)

            candidates.append(
                {
                    "title": title,
                    "source": source,
                    "snippet": snippet,
                    "url": link,
                    "ts": ts,
                    "age_min": round(age_sec / 60.0, 1),
                    "keys": keys,
                }
            )

    candidates.sort(key=lambda item: item["ts"], reverse=True)
    print(
        f"[{now_dt.isoformat()}] Filter maks {MAX_AGE_MINUTES:.0f} menit -> "
        f"lolos: {len(candidates)}, skip lama: {skipped_old}, "
        f"skip tanpa tanggal: {skipped_no_date}, skip duplikat: {skipped_dup}",
        flush=True,
    )
    return candidates


def count_graphemes(text: str) -> int:
    fn = getattr(client_utils, "count_graphemes", None)
    if callable(fn):
        try:
            return int(fn(text))
        except Exception:
            pass
    return sum(1 for ch in text if unicodedata.category(ch) != "Mn")


def trim_to_grapheme_limit(text: str, limit: int) -> str:
    clean = re.sub(r"[ \t]+", " ", (text or "").strip())
    clean = re.sub(r"\n{3,}", "\n\n", clean)
    if count_graphemes(clean) <= limit:
        return clean

    words = clean.split(" ")
    while len(words) > 1:
        words.pop()
        candidate = " ".join(words).rstrip(" ,;:-") + "…"
        if count_graphemes(candidate) <= limit:
            return candidate

    raw = clean
    while raw and count_graphemes(raw + "…") > limit:
        raw = raw[:-1]
    return (raw + "…") if raw else ""


def post_to_bluesky(
    client: Client,
    news: dict,
    target_url: str,
    body_paragraph: str,
    image_data: tuple[bytes, str, int, int] | None,
) -> None:
    link_label = "Baca berita"
    separator = "\n\n"

    max_body_graphemes = (
        MAX_BLUESKY_CHARS
        - count_graphemes(separator)
        - count_graphemes(link_label)
    )
    body_text = trim_to_grapheme_limit(
        sanitize_text(body_paragraph),
        max(20, max_body_graphemes),
    )

    builder = client_utils.TextBuilder()
    builder.text(f"{body_text}{separator}")
    builder.link(link_label, target_url)

    final_text = builder.build_text()
    if count_graphemes(final_text) > MAX_BLUESKY_CHARS:
        excess = count_graphemes(final_text) - MAX_BLUESKY_CHARS
        body_text = trim_to_grapheme_limit(
            body_text,
            max(10, count_graphemes(body_text) - excess - 2),
        )
        builder = client_utils.TextBuilder()
        builder.text(f"{body_text}{separator}")
        builder.link(link_label, target_url)
        final_text = builder.build_text()

    embed = None
    has_image = False
    if image_data:
        img_bytes, _mime, width, height = image_data
        try:
            upload = client.upload_blob(img_bytes)
            aspect = (
                models.AppBskyEmbedDefs.AspectRatio(width=width, height=height)
                if width > 0 and height > 0
                else None
            )
            embed = models.AppBskyEmbedImages.Main(
                images=[
                    models.AppBskyEmbedImages.Image(
                        alt=(news["title"] or "Gambar berita")[:200],
                        image=upload.blob,
                        aspect_ratio=aspect,
                    )
                ]
            )
            has_image = True
        except Exception as exc:
            print(f"[BSKY] Skip upload gambar: {exc}", flush=True)

    response = client.send_post(builder, embed=embed)
    if not getattr(response, "uri", None):
        raise RuntimeError("Respons send_post Bluesky tidak mengembalikan URI.")
    print(
        f"Terkirim ({news['age_min']} menit lalu, {count_graphemes(final_text)} grapheme, "
        f"gambar={'ya' if has_image else 'tidak'}) | URI: {response.uri}",
        flush=True,
    )


def post_to_facebook_page(
    news: dict,
    target_url: str,
    body_paragraph: str,
    image_data: tuple[bytes, str, int, int] | None,
) -> None:
    """Posting berita ke Facebook Page via Graph API resmi."""
    if not FB_PAGE_ID or not FB_PAGE_TOKEN:
        print("[FB] Skip: FB_PAGE_ID atau FB_PAGE_TOKEN belum diset.", flush=True)
        return

    body_text = sanitize_text(body_paragraph)
    caption = f"{body_text}\n\nBaca berita: {target_url}"

    try:
        if image_data:
            img_bytes, mime, _w, _h = image_data
            url = f"https://graph.facebook.com/v21.0/{FB_PAGE_ID}/photos"
            res = requests.post(
                url,
                data={"caption": caption, "access_token": FB_PAGE_TOKEN},
                files={"source": ("news.jpg", img_bytes, mime or "image/jpeg")},
                timeout=30,
            )
        else:
            url = f"https://graph.facebook.com/v21.0/{FB_PAGE_ID}/feed"
            res = requests.post(
                url,
                data={"message": caption, "link": target_url, "access_token": FB_PAGE_TOKEN},
                timeout=30,
            )

        res.raise_for_status()
        post_id = res.json().get("id") or res.json().get("post_id")
        print(f"[FB] Terkirim ke Facebook Page | ID: {post_id}", flush=True)
    except Exception as exc:
        print(f"[FB] Gagal kirim ke Facebook Page ({news['title'][:50]}): {exc}", flush=True)


async def _post_threads_async(
    caption: str,
    image_path: str | None = None,
) -> None:
    api = ThreadsAPI()
    try:
        await api.login(
            username=THREADS_USERNAME,
            password=THREADS_PASSWORD,
            cached_token_path=THREADS_TOKEN_PATH,
        )
        if image_path and os.path.exists(image_path):
            await api.post(caption=caption, image_path=image_path)
        else:
            await api.post(caption=caption)
    finally:
        await api.close_gracefully()


def post_to_threads(
    news: dict,
    target_url: str,
    body_paragraph: str,
    image_data: tuple[bytes, str, int, int] | None,
) -> None:
    """Posting berita ke Threads via library unofficial GitHub."""
    if ThreadsAPI is None:
        print("[THREADS] Skip: library 'threads-api' belum terpasang.", flush=True)
        return
    if not THREADS_USERNAME or not THREADS_PASSWORD:
        print("[THREADS] Skip: THREADS_USERNAME atau THREADS_PASSWORD belum diset.", flush=True)
        return

    link_suffix = f"\n\nBaca berita: {target_url}"
    max_body = max(20, MAX_THREADS_CHARS - len(link_suffix))
    body_text = trim_to_grapheme_limit(sanitize_text(body_paragraph), max_body)
    caption = f"{body_text}{link_suffix}"

    temp_image_path = None
    try:
        if image_data:
            img_bytes, _mime, _w, _h = image_data
            temp_image_path = "temp_threads_img.jpg"
            with open(temp_image_path, "wb") as f:
                f.write(img_bytes)

        asyncio.run(_post_threads_async(caption, temp_image_path))
        print(f"[THREADS] Terkirim | Judul: {news['title'][:50]}", flush=True)
    except Exception as exc:
        print(f"[THREADS] Gagal kirim ({news['title'][:50]}): {exc}", flush=True)
    finally:
        if temp_image_path and os.path.exists(temp_image_path):
            try:
                os.remove(temp_image_path)
            except Exception:
                pass


def main() -> None:
    print("START bot.py", flush=True)
    posted_list = load_posted()
    posted_set = set(posted_list)
    fresh_news = collect_fresh_news(posted_set)

    if not fresh_news:
        print("Tidak ada berita baru dalam rentang waktu yang diminta.", flush=True)
        return

    handle = os.environ["BLUESKY_HANDLE"].strip().lstrip("@")
    password = os.environ["BLUESKY_APP_PASSWORD"].strip()
    client = Client()
    profile = client.login(handle, password)
    print(f"Login Bluesky berhasil sebagai: {profile.handle}", flush=True)

    batch = fresh_news[:MAX_POSTS_PER_RUN]
    posted_count = 0
    failed_count = 0
    for idx, news in enumerate(batch):
        html_text, final_url = fetch_article_page(news["url"])
        paragraph = extract_first_paragraph_from_html(html_text)
        if not paragraph:
            paragraph = news["snippet"] or news["title"]

        image_data = fetch_article_image(html_text, final_url, title=news["title"])
        target_url = final_url if "news.google.com" not in urlparse(final_url).netloc else news["url"]

        try:
            post_to_bluesky(client, news, target_url, paragraph, image_data)
        except Exception as exc:
            failed_count += 1
            print(f"Gagal kirim item ({news['title'][:60]}): {exc}", flush=True)
            continue

        # Cross-post ke Facebook Page & Threads (tidak menggagalkan Bluesky jika error)
        post_to_facebook_page(news, target_url, paragraph, image_data)
        post_to_threads(news, target_url, paragraph, image_data)

        posted_list.extend(news["keys"])
        posted_set.update(news["keys"])
        posted_count += 1

        # Beri jeda 5 menit sebelum posting berikutnya (kecuali di berita terakhir)
        if idx < len(batch) - 1 and POST_DELAY_SECONDS > 0:
            print(
                f"Menunggu {POST_DELAY_SECONDS} detik ({POST_DELAY_SECONDS // 60} menit) sebelum posting berikutnya...",
                flush=True,
            )
            time.sleep(POST_DELAY_SECONDS)

    save_posted(posted_list)
    print(
        f"Selesai. Total posting baru: {posted_count}, gagal: {failed_count}",
        flush=True,
    )


if __name__ == "__main__":
    main()
