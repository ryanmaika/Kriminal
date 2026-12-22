import time
from google.genai import errors

DEFAULT_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.0-flash",
    "gemini-3.8-flash",
]

SENSITIVE_REPLACEMENTS = [
    (r"\bpembunuhan\b", "tindak pidana penghilangan nyawa"),
    (r"\b(pemerkosaan|pencabulan|kekerasan seksual)\b", "dugaan tindak pidana kekerasan seksual (TPKS)"),
    (r"\b(narkoba|sabu|ganja)\b", "narkotika / barang terlarang"),
    (r"\b(judol|judi online)\b", "aktivitas perjudian daring ilegal"),
    (r"\b(begal|perampokan)\b", "pencurian dengan kekerasan (curas)"),
]


def sanitize_fallback(news: dict) -> tuple[str, str]:
    title = news["title"]
    snippet = news["snippet"] or title
    for pattern, replacement in SENSITIVE_REPLACEMENTS:
        title = re.sub(pattern, replacement, title, flags=re.IGNORECASE)
        snippet = re.sub(pattern, replacement, snippet, flags=re.IGNORECASE)
    return title[:85].strip(), snippet[:120].strip()


def rewrite_with_gemini(news: dict) -> tuple[str, str]:
    api_key = os.environ["GEMINI_API_KEY"]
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
                    if line.startswith("JUDUL:"):
                        safe_title = line.replace("JUDUL:", "", 1).strip()[:85]
                    elif line.startswith("RINGKASAN:"):
                        safe_snippet = line.replace("RINGKASAN:", "", 1).strip()[:120]

                return safe_title, safe_snippet
            except errors.APIError as exc:
                status = getattr(exc, "code", None)
                # 503 (overloaded), 429 (rate limit), 500/504 -> retry singkat lalu pindah model
                if status in (429, 500, 503, 504):
                    if attempt == 0:
                        time.sleep(2)
                        continue
                    print(f"Model {model_name} gagal ({status}), coba model berikutnya...")
                    break
                raise

    print("Semua model Gemini sibuk; memakai sanitasi fallback.")
    return sanitize_fallback(news)
