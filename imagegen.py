import os
import re
import time
import base64
import random
import uuid
import requests
from pathlib import Path
from urllib.parse import urlparse
from dotenv import load_dotenv
load_dotenv()
UNSPLASH_API = "https://api.unsplash.com/search/photos"
BASE = Path(__file__).resolve().parent
OUTPUTS = Path(os.getenv("OUTPUTS_DIR", str(BASE / "outputs")))


def persist_image(image_url):
    if not image_url.startswith("https://"):
        raise RuntimeError("Image URL must use HTTPS.")

    OUTPUTS.mkdir(parents=True, exist_ok=True)
    try:
        with requests.get(image_url, stream=True, timeout=60) as response:
            response.raise_for_status()
            content_type = response.headers.get("Content-Type", "").split(";", 1)[0].lower()
            extensions = {
                "image/jpeg": ".jpg",
                "image/png": ".png",
                "image/webp": ".webp",
            }
            extension = extensions.get(content_type)
            if not extension:
                url_extension = Path(urlparse(image_url).path).suffix.lower()
                extension = url_extension if url_extension in (".jpg", ".jpeg", ".png", ".webp") else ".jpg"

            chunks = []
            total = 0
            for chunk in response.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                total += len(chunk)
                if total > 20 * 1024 * 1024:
                    raise RuntimeError("Image download exceeds the 20 MB limit.")
                chunks.append(chunk)
    except requests.RequestException as exc:
        raise RuntimeError(f"Could not download generated image: {exc}") from exc

    if not chunks:
        raise RuntimeError("Image download returned an empty file.")

    image_bytes = b"".join(chunks)
    if not (
        image_bytes.startswith(b"\xff\xd8\xff")
        or image_bytes.startswith(b"\x89PNG\r\n\x1a\n")
        or (
            len(image_bytes) >= 12
            and image_bytes[:4] == b"RIFF"
            and image_bytes[8:12] == b"WEBP"
        )
    ):
        raise RuntimeError("Downloaded file is not a supported image.")

    if image_bytes.startswith(b"\xff\xd8\xff"):
        extension = ".jpg"
    elif image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        extension = ".png"
    else:
        extension = ".webp"

    output_path = OUTPUTS / f"trendpilot_{uuid.uuid4().hex}{extension}"
    output_path.write_bytes(image_bytes)
    return str(output_path)


def search_terms(topic):
    topic = re.sub(r"\s*[-|–]\s*.*$", "", topic or "")
    words = re.findall(r"[a-zA-Z0-9]+", topic)
    return list(dict.fromkeys([
        " ".join(words[:8]),
        " ".join(words[:5]),
        " ".join(words[:3]),
        "India trending news photography",
    ]))
def unsplash_search(topic, excluded_images=None):
    key = os.getenv("UNSPLASH_ACCESS_KEY")
    if not key:
        raise RuntimeError("UNSPLASH_ACCESS_KEY is missing.")
    excluded_images = excluded_images or set()
    headers = {"Authorization": f"Client-ID {key}"}
    last_error = None
    for query in search_terms(topic):
        if not query:
            continue
        for attempt in range(3):
            try:
                response = requests.get(
                    UNSPLASH_API,
                    headers=headers,
                    params={
                        "query": query,
                        "orientation": "portrait",
                        "per_page": 10,
                        "content_filter": "high",
                    },
                    timeout=30,
                )
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt < 2:
                        time.sleep(min(20, 2 ** (attempt + 1)) + random.random())
                        continue
                response.raise_for_status()
                photos = response.json().get("results", [])
                for photo in photos:
                    image_url = photo.get("urls", {}).get("regular")
                    if (
                        image_url
                        and image_url.startswith("https://")
                        and image_url not in excluded_images
                    ):
                        print(f"Unsplash image found: {query}")
                        return image_url
                break
            except requests.RequestException as exc:
                last_error = exc
                if attempt < 2:
                    time.sleep(2 ** (attempt + 1))
                    continue
                print(f"Unsplash search failed ({query}): {exc}")
    if last_error:
        print(f"Unsplash exhausted retries: {last_error}")
    return None
def openai_image_fallback(prompt, topic):
    api_key = (
        os.getenv("IMAGE_API_KEY")
        or os.getenv("OPENAI_API_KEY")
        or os.getenv("AI_API_KEY")
    )
    base = os.getenv(
        "IMAGE_BASE_URL",
        "https://api.openai.com/v1"
    ).rstrip("/")
    model = os.getenv("IMAGE_MODEL", "gpt-image-1").strip()
    if not api_key:
        raise RuntimeError(
            "Image fallback unavailable: IMAGE_API_KEY or OPENAI_API_KEY is missing."
        )
    endpoint = (
        base if base.endswith("/images/generations")
        else base + "/images/generations"
    )
    OUTPUTS.mkdir(parents=True, exist_ok=True)
    response = requests.post(
        endpoint,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json={
            "model": model,
            "prompt": (
                f"{prompt}\n"
                "Create one original photorealistic editorial Instagram image. "
                "Vertical 4:5 composition. No text, logos, collage or grid."
            ),
            "size": "1024x1536",
            "n": 1,
        },
        timeout=180,
    )
    if not response.ok:
        raise RuntimeError(
            f"Image API HTTP {response.status_code}: {response.text[:1500]}"
        )
    result = response.json()
    images = result.get("data", [])
    if not images:
        raise RuntimeError("Image API returned no image.")
    image_data = images[0].get("b64_json")
    if not image_data:
        image_url = images[0].get("url")
        if image_url and image_url.startswith("https://"):
            return image_url
        raise RuntimeError("Image API returned neither image data nor a usable URL.")
    filename = f"trendpilot_{int(time.time())}_{random.randint(1000,9999)}.png"
    output_path = OUTPUTS / filename
    output_path.write_bytes(base64.b64decode(image_data))
    print(f"OpenAI image generated: {output_path}")
    return str(output_path)
def create_post_image(prompt, topic, excluded_images=None):
    try:
        image_url = unsplash_search(topic, excluded_images)
        if image_url:
            return persist_image(image_url)
    except Exception as exc:
        print(f"Unsplash unavailable: {exc}")
    print("Trying OpenAI image-generation fallback...")
    image = openai_image_fallback(prompt, topic)
    if str(image).startswith("https://"):
        return persist_image(image)
    return image
