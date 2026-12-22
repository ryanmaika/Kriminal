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
MAX_HISTORY = 300
MAX_AGE_HOURS = float(os.environ.get("MAX_AGE_HOURS", "6"))
MAX_BLUESKY_CHARS = 300  # Batas resmi Bluesky (grapheme/karakter)

DEFAULT_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.0-flash",
    "gemini-3.8-flash",
]

RSS_FEEDS = [
    # 1. Kekerasan & Nyawa
    "https://news.google.com/rss/search?q=(pembunuhan+OR+penganiayaan+OR+pengeroyokan+OR+penusukan+OR+penembakan+OR+begal+OR+perampokan)+(Polri+OR+Polda+OR+Polres)+when:1d&hl=id&gl=ID&ceid=ID:id",
    # 2. Seksual & Perlindungan Anak
    "https://news.google.com/rss/search?q=(pemerkosaan+OR+pencabulan+OR+%22kekerasan+seksual%22+OR+tpks+OR+%22eksploitasi+anak%22+OR+tppo)+(Polri+OR+Polda+OR+Polres)+when:1d&hl=id&gl=ID&ceid=ID:id",
    # 3. Harta Benda & Jalanan
    "https://news.google.com/rss/search?q=(pencurian+OR+curanmor+OR+%22bobol+rumah%22+OR+penjambretan+OR+penipuan+OR+penggelapan)+(Polri+OR+Polda+OR+Polres)+when:1d&hl=id&gl=ID&ceid=ID:id",
    # 4. Narkoba & Siber
    "https://news.google.com/rss/search?q=(narkoba+OR+sabu+OR+ganja+OR+judol+OR+%22judi+online%22+OR+%22penipuan+online%22+OR+peretasan)+(Polri+OR+Bareskrim+OR+Polda)+when:1d&hl=id&gl=ID&ceid=ID:id",
    # 5. Korupsi, Lingkungan & Penindakan Khusus
    "https://news.google.com/rss/search?q=(korupsi+OR+%22ott+kpk%22+OR+%22pembalakan+liar%22+OR+%22tambang+ilegal%22+OR+%22senjata+api+ilegal%22+OR+terorisme+OR+%22densus+88%22)+when:1d&hl=id&gl=ID&ceid=ID:id",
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


def parse_pub_timestamp(entry: dict) -> float:
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed:
        return datetime(*parsed[:6], tzinfo=timezone.utc).timestamp()
    return 0.0


def normalize_key(title: str, url: str) -> str:
    clean_title = re.sub(r"\W+", "", (title or "").lower())
    return clean_title[:80] or url


def load_posted() -> list[str]:
    if not os.path.exists(POSTED_FILE):
        return []
    with open(POSTED_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, list) else []


def save_posted(keys: list[str]) -> None:
    with open(POSTED_FILE, "w", encoding="utf-8") as f:
        json.dump(keys[-MAX_HISTORY:], f, ensure_ascii=False, indent=2)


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


def get_latest_news(posted_keys: list[str]) -> dict | None:
    posted_set = set(posted_keys)
    now_ts = datetime.now(timezone.utc).timestamp()
    max_age_sec = MAX_AGE_HOURS * 3600
    candidates: list[dict] = []

    for idx, feed_url in enumerate(RSS_FEEDS, start=1):
        feed = feedparser.parse(feed_url)
        if getattr(feed, "bozo", False) and not feed.entries:
            print(f"Peringatan RSS feed #{idx} gagal diparse.")
            continue

        for entry in feed.entries[:10]:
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

            key = normalize_key(title, link)
            if link in posted_set or key in posted_set:
                continue

            ts = parse_pub_timestamp(entry)
            if ts and (now_ts - ts) > max_age_sec:
                continue

            pub_date = clean_html(entry.get("published", ""))
            snippet = extract_clean_snippet(entry.get("summary", ""), title, source)

            candidates.append(
                {
                    "title": title,
                    "source": source,
                    "pub_date": pub_date,
                    "snippet": snippet,
                    "url": link,
                    "ts": ts,
                    "key": key,
                }
            )

    if not candidates:
        print(
            f"Tidak ada berita baru dalam {MAX_AGE_HOURS} jam terakhir "
            f"(riwayat tersimpan: {len(posted_set)})."
        )
        return None

    candidates.sort(key=lambda item: item["ts"], reverse=True)
    return candidates[0]


def rewrite_with_gemini(news: dict) -> tuple[str, str, str]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return sanitize_fallback(news)

    client = genai.Client(api_key=api_key)
    env_models = os.environ.get("GEMINI_MODELS", "")
    models = [m.strip() for m in env_models.split(",") if m.strip()] or DEFAULT_MODELS

    prompt = (
        f"Judul: {news['title']}\n"
        f"Media: {news['source']}\n"
        f"Cuplikan: {news['snippet'] or '(tidak ada cuplikan tambahan)'}"
    )

    for model_name in models:
        for attempt in range(2):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_INSTRUCTION,
                        temperature=0.25,
                        max_output_tokens=200,
                    ),
                )
                raw_output = (response.text or "").strip()
                safe_title, safe_snippet, safe_hook = sanitize_fallback(news)

                for line in raw_output.splitlines():
                    clean_line = line.strip()
                    if clean_line.startswith("JUDUL:"):
                        val = clean_line.replace("JUDUL:", "", 1).strip()[:80]
                        if val:
                            safe_title = val
                    elif clean_line.startswith("RINGKASAN:"):
                        val = clean_line.replace("RINGKASAN:", "", 1).strip()[:95]
                        if val:
                            safe_snippet = val
                    elif clean_line.startswith("HOOK:"):
                        val = clean_line.replace("HOOK:", "", 1).strip()[:55]
                        if val:
                            safe_hook = val

                if safe_snippet.lower() == safe_title.lower():
                    safe_snippet = f"Update {news['source']} terkait penanganan perkara."
                return safe_title, safe_snippet, safe_hook
            except errors.APIError as exc:
                status = getattr(exc, "code", None)
                if status in (429, 500, 503, 504):
                    if attempt == 0:
                        time.sleep(2)
                        continue
                    print(f"Model {model_name} gagal ({status}), coba model berikutnya...")
                    break
                return sanitize_fallback(news)
            except Exception as exc:
                print(f"Error tak terduga pada {model_name}: {exc}")
                break

    return sanitize_fallback(news)


def fit_bluesky_text(
    title: str, snippet: str, hook: str, meta_line: str, link_label: str
) -> str:
    """Susun teks agar selalu <= 300 karakter/grapheme termasuk label link."""
    reserve = len(link_label) + 2
    max_body = MAX_BLUESKY_CHARS - reserve

    def build(t: str, s: str, h: str) -> str:
        blocks = [t.strip()]
        if s.strip() and s.strip().lower() != t.strip().lower():
            blocks.append(s.strip())
        if h.strip():
            blocks.append(h.strip())
        blocks.append(meta_line.strip())
        return "\n\n".join(blocks) + "\n"

    text = build(title, snippet, hook)
    if len(text) <= max_body:
        return text

    # Pangkas bertahap: hook -> snippet -> title
    hook_trim = hook
    snippet_trim = snippet
    title_trim = title

    for _ in range(120):
        text = build(title_trim, snippet_trim, hook_trim)
        if len(text) <= max_body:
            return text
        if len(hook_trim) > 20:
            hook_trim = hook_trim[:-4].rstrip() + "..."
        elif len(snippet_trim) > 25:
            snippet_trim = snippet_trim[:-4].rstrip() + "..."
        elif len(title_trim) > 30:
            title_trim = title_trim[:-4].rstrip() + "..."
        else:
            break

    return text[:max_body]


def post_to_bluesky(news: dict, title: str, snippet: str, hook: str) -> None:
    handle = os.environ["BLUESKY_HANDLE"].strip().lstrip("@")
    password = os.environ["BLUESKY_APP_PASSWORD"].strip()

    client = Client()
    profile = client.login(handle, password)
    print(f"Login Bluesky berhasil sebagai: {profile.handle} ({profile.did})")

    link_label = "Baca selengkapnya"
    pub_short = news["pub_date"][:16] if news["pub_date"] else ""
    meta_line = f"Sumber: {news['source']}" + (f" | {pub_short}" if pub_short else "")

    body_text = fit_bluesky_text(title, snippet, hook, meta_line, link_label)

    text_builder = client_utils.TextBuilder()
    text_builder.text(body_text)
    text_builder.link(link_label, news["url"])

    response = client.send_post(text_builder)
    if not getattr(response, "uri", None):
        raise RuntimeError("Respons send_post Bluesky tidak mengembalikan URI.")
    print(f"Terkirim ke Bluesky! URI: {response.uri} | CID: {response.cid}")


def main() -> None:
    posted_keys = load_posted()
    news = get_latest_news(posted_keys)
    if not news:
        return

    title, snippet, hook = rewrite_with_gemini(news)
    post_to_bluesky(news, title, snippet, hook)

    posted_keys.extend([news["url"], news["key"]])
    save_posted(posted_keys)
    print(f"Berhasil diposting: {title} ({news['source']})")


if __name__ == "__main__":
    main()
