import html
import json
import os
import re
import time

import feedparser
from atproto import Client, client_utils
from google import genai
from google.genai import errors, types

# === KONFIGURASI ===
POSTED_FILE = "posted.json"
MAX_HISTORY = 200  # Batasi ukuran file agar tetap ringan

DEFAULT_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.0-flash",
    "gemini-3.8-flash",
]

RSS_FEEDS = [
    # 1. Kekerasan & Nyawa
    "https://news.google.com/rss/search?q=(pembunuhan+OR+penganiayaan+OR+pengeroyokan+OR+penusukan+OR+penembakan+OR+begal+OR+perampokan)+(Polri+OR+Polda+OR+Polres)&hl=id&gl=ID&ceid=ID:id",
    # 2. Seksual & Perlindungan Anak
    "https://news.google.com/rss/search?q=(pemerkosaan+OR+pencabulan+OR+%22kekerasan+seksual%22+OR+tpks+OR+%22eksploitasi+anak%22+OR+tppo)+(Polri+OR+Polda+OR+Polres)&hl=id&gl=ID&ceid=ID:id",
    # 3. Harta Benda & Jalanan
    "https://news.google.com/rss/search?q=(pencurian+OR+curanmor+OR+%22bobol+rumah%22+OR+penjambretan+OR+penipuan+OR+penggelapan)+(Polri+OR+Polda+OR+Polres)&hl=id&gl=ID&ceid=ID:id",
    # 4. Narkoba & Siber
    "https://news.google.com/rss/search?q=(narkoba+OR+sabu+OR+ganja+OR+judol+OR+%22judi+online%22+OR+%22penipuan+online%22+OR+peretasan)+(Polri+OR+Bareskrim+OR+Polda)&hl=id&gl=ID&ceid=ID:id",
    # 5. Korupsi, Lingkungan & Penindakan Khusus
    "https://news.google.com/rss/search?q=(korupsi+OR+%22ott+kpk%22+OR+%22pembalakan+liar%22+OR+%22tambang+ilegal%22+OR+%22senjata+api+ilegal%22+OR+terorisme+OR+%22densus+88%22)&hl=id&gl=ID&ceid=ID:id",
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
Tugasmu: tulis ulang judul dan cuplikan singkat berita agar aman dari moderasi sosial media.
Aturan wajib:
1. Terapkan asas praduga tak bersalah (gunakan "diduga", "terduga pelaku", atau "ditetapkan tersangka").
2. Ganti kata sensitif dengan istilah hukum/jurnalistik netral:
   - pembunuhan -> tindak pidana penghilangan nyawa
   - pemerkosaan/pencabulan -> dugaan tindak pidana kekerasan seksual (TPKS)
   - narkoba/sabu/ganja -> narkotika / barang terlarang
   - judol/judi online -> aktivitas perjudian daring ilegal
   - begal/perampokan -> pencurian dengan kekerasan (curas)
3. Jangan sebut nama lengkap korban (terutama anak).
4. Kembalikan HANYA format teks polos 2 baris berikut tanpa markdown atau tanda bintang:
JUDUL: <judul aman maks 85 karakter>
RINGKASAN: <cuplikan singkat 1 kalimat maks 120 karakter>
""".strip()


def clean_html(raw_text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw_text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def load_posted() -> list[str]:
    if not os.path.exists(POSTED_FILE):
        return []
    with open(POSTED_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, list) else []


def save_posted(links: list[str]) -> None:
    with open(POSTED_FILE, "w", encoding="utf-8") as f:
        json.dump(links[-MAX_HISTORY:], f, ensure_ascii=False, indent=2)


def sanitize_fallback(news: dict) -> tuple[str, str]:
    title = news["title"]
    snippet = news["snippet"] or title
    for pattern, replacement in SENSITIVE_REPLACEMENTS:
        title = re.sub(pattern, replacement, title, flags=re.IGNORECASE)
        snippet = re.sub(pattern, replacement, snippet, flags=re.IGNORECASE)
    return title[:85].strip(), snippet[:120].strip()


def get_latest_news(posted_links: list[str]) -> dict | None:
    """Ambil 1 berita terbaru yang belum pernah diposting."""
    posted_set = set(posted_links)
    total_entries = 0

    for idx, feed_url in enumerate(RSS_FEEDS, start=1):
        feed = feedparser.parse(feed_url)
        if getattr(feed, "bozo", False) and not feed.entries:
            print(f"Peringatan RSS feed #{idx} gagal diparse.")
            continue

        total_entries += len(feed.entries)
        for entry in feed.entries[:5]:
            link = (entry.get("link") or "").strip()
            if not link or link in posted_set:
                continue

            title = clean_html(entry.get("title", ""))
            source_obj = entry.get("source")
            source = (
                source_obj.get("title", "Media Nasional")
                if isinstance(source_obj, dict)
                else "Media Nasional"
            )
            pub_date = clean_html(entry.get("published", ""))
            snippet = clean_html(entry.get("summary", ""))

            if source and title.endswith(f" - {source}"):
                title = title[: -(len(source) + 3)].strip()

            return {
                "title": title,
                "source": source,
                "pub_date": pub_date,
                "snippet": snippet,
                "url": link,
            }

    print(f"Total entri RSS terbaca: {total_entries}, riwayat tersimpan: {len(posted_set)}.")
    return None


def rewrite_with_gemini(news: dict) -> tuple[str, str]:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("GEMINI_API_KEY kosong; memakai sanitasi fallback.")
        return sanitize_fallback(news)

    client = genai.Client(api_key=api_key)
    env_models = os.environ.get("GEMINI_MODELS", "")
    models = [m.strip() for m in env_models.split(",") if m.strip()] or DEFAULT_MODELS

    prompt = (
        f"Judul: {news['title']}\n"
        f"Media: {news['source']}\n"
        f"Cuplikan: {news['snippet']}"
    )

    for model_name in models:
        for attempt in range(2):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_INSTRUCTION,
                        temperature=0.2,
                        max_output_tokens=150,
                    ),
                )
                raw_output = (response.text or "").strip()
                safe_title, safe_snippet = sanitize_fallback(news)

                for line in raw_output.splitlines():
                    clean_line = line.strip()
                    if clean_line.startswith("JUDUL:"):
                        parsed_title = clean_line.replace("JUDUL:", "", 1).strip()[:85]
                        if parsed_title:
                            safe_title = parsed_title
                    elif clean_line.startswith("RINGKASAN:"):
                        parsed_snippet = clean_line.replace("RINGKASAN:", "", 1).strip()[:120]
                        if parsed_snippet:
                            safe_snippet = parsed_snippet

                return safe_title, safe_snippet
            except errors.APIError as exc:
                status = getattr(exc, "code", None)
                if status in (429, 500, 503, 504):
                    if attempt == 0:
                        time.sleep(2)
                        continue
                    print(f"Model {model_name} gagal ({status}), coba model berikutnya...")
                    break
                print(f"APIError pada {model_name} ({status}); memakai sanitasi fallback.")
                return sanitize_fallback(news)
            except Exception as exc:
                print(f"Error tak terduga pada {model_name}: {exc}")
                break

    print("Semua model Gemini sibuk; memakai sanitasi fallback.")
    return sanitize_fallback(news)


def post_to_bluesky(news: dict, safe_title: str, safe_snippet: str) -> None:
    handle = os.environ["BLUESKY_HANDLE"].strip().lstrip("@")
    password = os.environ["BLUESKY_APP_PASSWORD"].strip()

    client = Client()
    profile = client.login(handle, password)
    print(f"Login Bluesky berhasil sebagai: {profile.handle} ({profile.did})")

    link_label = "Baca Berita"
    pub_short = news["pub_date"][:25] if news["pub_date"] else ""
    meta_line = f"Sumber: {news['source']}" + (f" | {pub_short}" if pub_short else "")
    header = f"{safe_title}\n\n"
    footer = f"\n\n{meta_line}\n"

    max_snippet_len = 290 - len(header) - len(footer) - len(link_label)
    if max_snippet_len < 20:
        snippet_final = ""
    elif len(safe_snippet) > max_snippet_len:
        snippet_final = safe_snippet[: max_snippet_len - 3].rstrip() + "..."
    else:
        snippet_final = safe_snippet

    body_text = f"{header}{snippet_final}{footer}"

    text_builder = client_utils.TextBuilder()
    text_builder.text(body_text)
    text_builder.link(link_label, news["url"])

    response = client.send_post(text_builder)
    if not getattr(response, "uri", None):
        raise RuntimeError("Respons send_post Bluesky tidak mengembalikan URI.")
    print(f"Terkirim ke Bluesky! URI: {response.uri} | CID: {response.cid}")


def main() -> None:
    posted_links = load_posted()
    news = get_latest_news(posted_links)

    if not news:
        print("Tidak ada berita baru.")
        return

    safe_title, safe_snippet = rewrite_with_gemini(news)
    post_to_bluesky(news, safe_title, safe_snippet)

    posted_links.append(news["url"])
    save_posted(posted_links)
    print(f"Berhasil diposting: {safe_title} ({news['source']})")


if __name__ == "__main__":
    main()
