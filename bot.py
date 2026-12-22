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
MAX_AGE_MINUTES = float(os.environ.get("MAX_AGE_MINUTES", "60"))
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
    if isinstance(data, list):
        return [str(x) for x in data if x]
    return []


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
        snippet = f"Pantauan {news['source']} terkait penanganan perkara."
    hook = "Simak kronologi dan keterangan resminya."
    return title[:80].strip(), snippet[:95].strip(), hook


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
                    break
                return sanitize_fallback(news)
            except Exception as exc:
                print(f"Error pada {model_name}: {exc}", flush=True)
                break

    return sanitize_fallback(news)


def fit_bluesky_text(
    title: str, snippet: str, hook: str, meta_line: str, link_label: str
) -> str:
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

    hook_trim, snippet_trim, title_trim = hook, snippet, title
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


def post_to_bluesky(client: Client, news: dict, title: str, snippet: str, hook: str) -> None:
    link_label = "Baca selengkapnya"
    pub_short = news["pub_date"][:22] if news["pub_date"] else ""
    meta_line = f"Sumber: {news['source']}" + (f" | {pub_short}" if pub_short else "")
    body_text = fit_bluesky_text(title, snippet, hook, meta_line, link_label)

    text_builder = client_utils.TextBuilder()
    text_builder.text(body_text)
    text_builder.link(link_label, news["url"])

    response = client.send_post(text_builder)
    if not getattr(response, "uri", None):
        raise RuntimeError("Respons send_post Bluesky tidak mengembalikan URI.")
    print(f"Terkirim ({news['age_min']} menit lalu) | URI: {response.uri}", flush=True)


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
    for news in fresh_news[:MAX_POSTS_PER_RUN]:
        title, snippet, hook = rewrite_with_gemini(news)
        post_to_bluesky(client, news, title, snippet, hook)

        posted_list.extend(news["keys"])
        posted_set.update(news["keys"])
        posted_count += 1
        time.sleep(1.5)

    save_posted(posted_list)
    print(f"Selesai. Total posting baru: {posted_count}", flush=True)


if __name__ == "__main__":
    main()
