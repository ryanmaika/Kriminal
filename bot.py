import os
import json
import re
import html
import feedparser
from google import genai
from google.genai import types
from atproto import Client, client_utils

# === KONFIGURASI ===
POSTED_FILE = "posted.json"
MAX_HISTORY = 200  # Batasi ukuran file agar tetap ringan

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
        return json.load(f)


def save_posted(links: list[str]) -> None:
    with open(POSTED_FILE, "w", encoding="utf-8") as f:
        json.dump(links[-MAX_HISTORY:], f, ensure_ascii=False, indent=2)


def get_latest_news(posted_links: list[str]) -> dict | None:
    """Ambil 1 berita terbaru yang belum pernah diposting."""
    posted_set = set(posted_links)
    for feed_url in RSS_FEEDS:
        feed = feedparser.parse(feed_url)
        for entry in feed.entries[:5]:
            link = entry.get("link", "").strip()
            if not link or link in posted_set:
                continue

            title = clean_html(entry.get("title", ""))
            source = entry.get("source", {}).get("title", "Media Nasional")
            pub_date = entry.get("published", "")
            snippet = clean_html(entry.get("summary", ""))

            # Hapus akhiran " - Nama Media" pada judul Google News
            if source and title.endswith(f" - {source}"):
                title = title[: -(len(source) + 3)].strip()

            return {
                "title": title,
                "source": source,
                "pub_date": pub_date,
                "snippet": snippet,
                "url": link,
            }
    return None


def rewrite_with_gemini(news: dict) -> tuple[str, str]:
    api_key = os.environ["GEMINI_API_KEY"]
    client = genai.Client(api_key=api_key)

    prompt = (
        f"Judul: {news['title']}\n"
        f"Media: {news['source']}\n"
        f"Cuplikan: {news['snippet']}"
    )

    response = client.models.generate_content(
        model="gemini-3.8-flash",
        contents=prompt,
        config=types.GenerateContentConfig(
            system_instruction=SYSTEM_INSTRUCTION,
            temperature=0.2,
            max_output_tokens=150,
        ),
    )

    raw_output = (response.text or "").strip()
    safe_title = news["title"][:85]
    safe_snippet = news["snippet"][:120]

    for line in raw_output.splitlines():
        if line.startswith("JUDUL:"):
            safe_title = line.replace("JUDUL:", "", 1).strip()
        elif line.startswith("RINGKASAN:"):
            safe_snippet = line.replace("RINGKASAN:", "", 1).strip()

    return safe_title, safe_snippet


def post_to_bluesky(news: dict, safe_title: str, safe_snippet: str) -> None:
    handle = os.environ["BLUESKY_HANDLE"]
    password = os.environ["BLUESKY_APP_PASSWORD"]

    client = Client()
    client.login(handle, password)

    # Susun teks maksimal 300 karakter Bluesky dengan link yang bisa diklik
    body_text = (
        f"{safe_title}\n\n"
        f"{safe_snippet}\n\n"
        f"Sumber: {news['source']} | {news['pub_date']}\n"
    )
    # Jaga agar tidak melebihi batas 300 karakter Bluesky
    if len(body_text) + 12 > 295:
        allowed_snippet = max(40, len(safe_snippet) - (len(body_text) + 12 - 295))
        safe_snippet = safe_snippet[:allowed_snippet].rstrip() + "..."
        body_text = (
            f"{safe_title}\n\n"
            f"{safe_snippet}\n\n"
            f"Sumber: {news['source']} | {news['pub_date']}\n"
        )

    text_builder = client_utils.TextBuilder()
    text_builder.text(body_text)
    text_builder.link("Baca Berita", news["url"])

    client.send_post(text_builder)


def main():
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
