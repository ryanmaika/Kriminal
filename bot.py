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

# === KONFIGURASI ===
POSTED_FILE = "posted.json"
MAX_HISTORY = 1000
MAX_AGE_MINUTES = float(os.environ.get("MAX_AGE_MINUTES", "60"))
MAX_POSTS_PER_RUN = int(os.environ.get("MAX_POSTS_PER_RUN", "10"))
MAX_BLUESKY_CHARS = 300  # Batas resmi Bluesky (grapheme)
MAX_IMAGE_BYTES = 950_000  # Aman di bawah batas blob Bluesky
MIN_IMAGE_WIDTH = 300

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

IMAGE_SKIP_TOKENS = (
    "logo",
    "icon",
    "favicon",
    "avatar",
    "sprite",
    "placeholder",
    "default",
    "og_default",
    "share",
    "social",
    "banner",
    "ads",
    "advert",
    "sponsor",
    "widget",
    "related",
    "trending",
    "amp",
    "pixel",
    "tracking",
    ".svg",
    "data:image",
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


def resolve_google_news_url(url: str) -> str:
    """Coba ubah URL redirect Google News RSS menjadi URL artikel asli."""
    parsed = urlparse(url or "")
    if "news.google.com" not in parsed.netloc:
        return url

    if callable(gnewsdecoder):
        try:
            decoded = gnewsdecoder(url, interval=1)
            if isinstance(decoded, dict) and decoded.get("status") and decoded.get("decoded_url"):
                return str(decoded["decoded_url"]).strip()
        except Exception:
            pass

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


def fetch_article_page(url: str, timeout: int = 8) -> tuple[str, str]:
    """Ambil HTML dan final URL artikel; ('', url) jika gagal."""
    resolved_url = resolve_google_news_url(url)
    try:
        req = urllib.request.Request(resolved_url, headers=BROWSER_HEADERS)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            html_bytes = resp.read()
            final_url = resp.geturl() or resolved_url
    except Exception:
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


def _pick_src_from_tag(tag) -> str:
    for attr in ("data-src", "data-lazy-src", "data-original", "src"):
        val = (tag.get(attr) or "").strip()
        if val and not val.startswith("data:image"):
            return val
    srcset = (tag.get("srcset") or tag.get("data-srcset") or "").strip()
    if srcset:
        parts = [p.strip().split(" ")[0] for p in srcset.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return ""


def _is_noisy_image_url(url: str) -> bool:
    low = (url or "").lower()
    return any(tok in low for tok in IMAGE_SKIP_TOKENS)


def _prepare_image_bytes(img_bytes: bytes, content_type: str) -> tuple[bytes, str] | None:
    """Validasi dimensi/rasio & kompres jika perlu agar sesuai batas Bluesky."""
    if not img_bytes:
        return None

    if Image is not None:
        try:
            with Image.open(io.BytesIO(img_bytes)) as im:
                im.load()
                width, height = im.size
                if width < MIN_IMAGE_WIDTH or height < 150:
                    return None
                ratio = width / max(height, 1)
                if ratio > 3.2 or ratio < 0.35:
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

                for quality in (85, 75, 65, 55):
                    buf = io.BytesIO()
                    im.save(buf, format="JPEG", quality=quality, optimize=True)
                    data = buf.getvalue()
                    if len(data) <= MAX_IMAGE_BYTES:
                        return data, "image/jpeg"
                return None
        except Exception:
            return None

    if len(img_bytes) > MAX_IMAGE_BYTES:
        return None
    mime = content_type if content_type in ("image/jpeg", "image/png", "image/webp") else "image/jpeg"
    return img_bytes, mime


def fetch_article_image(
    html_text: str, final_url: str, title: str = "", timeout: int = 8
) -> tuple[bytes, str] | None:
    """Ambil gambar utama yang paling sesuai dengan artikel; None jika gagal/tidak valid."""
    if not html_text or "news.google.com" in urlparse(final_url).netloc:
        return None

    try:
        soup = BeautifulSoup(html_text, "html.parser")
    except Exception:
        return None

    title_tokens = {
        w for w in re.findall(r"[a-z0-9]{4,}", (title or "").lower())
        if w not in ("yang", "dari", "dan", "untuk", "dengan", "atas", "kasus", "polisi", "polres", "polda")
    }

    candidates: list[tuple[int, str]] = []
    container = find_article_container(soup)

    # 1. Prioritaskan <img> di dalam konten artikel
    for idx, img in enumerate(container.find_all("img")[:12]):
        if img.find_parent(["aside", "nav", "footer", "header"]):
            continue
        raw_src = _pick_src_from_tag(img)
        if not raw_src:
            continue
        abs_url = urljoin(final_url, raw_src)
        if _is_noisy_image_url(abs_url):
            continue

        score = 100 - idx * 5
        alt = (img.get("alt") or "").lower()
        if any(tok in alt for tok in ("ilustrasi", "dok", "arsip", "logo", "iklan")):
            score -= 25
        if title_tokens and any(tok in abs_url.lower() or tok in alt for tok in title_tokens):
            score += 30

        try:
            w = int(re.sub(r"\D", "", str(img.get("width") or "")))
            if w >= 400:
                score += 20
            elif 0 < w < MIN_IMAGE_WIDTH:
                score -= 60
        except Exception:
            pass

        candidates.append((score, abs_url))

    # 2. Fallback ke og:image / twitter:image bila belum ada kandidat kuat
    for attr_name, attr_val in (("property", "og:image"), ("name", "twitter:image")):
        meta = soup.find("meta", attrs={attr_name: attr_val})
        if meta and meta.get("content"):
            abs_url = urljoin(final_url, meta["content"].strip())
            if not _is_noisy_image_url(abs_url):
                score = 75
                if title_tokens and any(tok in abs_url.lower() for tok in title_tokens):
                    score += 20
                candidates.append((score, abs_url))

    candidates.sort(key=lambda item: item[0], reverse=True)
    seen_urls: set[str] = set()

    for _score, img_url in candidates:
        if img_url in seen_urls:
            continue
        seen_urls.add(img_url)

        try:
            img_req = urllib.request.Request(
                img_url, headers={**BROWSER_HEADERS, "Referer": final_url}
            )
            with urllib.request.urlopen(img_req, timeout=timeout) as img_resp:
                content_type = (
                    (img_resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                )
                if content_type and not content_type.startswith("image/"):
                    continue
                raw_bytes = img_resp.read(MAX_IMAGE_BYTES * 5)
        except Exception:
            continue

        prepared = _prepare_image_bytes(raw_bytes, content_type)
        if prepared is not None:
            return prepared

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
    image_data: tuple[bytes, str] | None,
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
        img_bytes, _mime = image_data
        try:
            upload = client.upload_blob(img_bytes)
            embed = models.AppBskyEmbedImages.Main(
                images=[
                    models.AppBskyEmbedImages.Image(
                        alt=(news["title"] or "Gambar berita")[:200],
                        image=upload.blob,
                    )
                ]
            )
            has_image = True
        except Exception as exc:
            print(f"Skip upload gambar: {exc}", flush=True)

    response = client.send_post(builder, embed=embed)
    if not getattr(response, "uri", None):
        raise RuntimeError("Respons send_post Bluesky tidak mengembalikan URI.")
    print(
        f"Terkirim ({news['age_min']} menit lalu, {count_graphemes(final_text)} grapheme, "
        f"gambar={'ya' if has_image else 'tidak'}) | URI: {response.uri}",
        flush=True,
    )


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

    posted_count = 0
    failed_count = 0
    for news in fresh_news[:MAX_POSTS_PER_RUN]:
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

        posted_list.extend(news["keys"])
        posted_set.update(news["keys"])
        posted_count += 1
        time.sleep(1.5)

    save_posted(posted_list)
    print(
        f"Selesai. Total posting baru: {posted_count}, gagal: {failed_count}",
        flush=True,
    )


if __name__ == "__main__":
    main()
